"""Tests MCP : bibliothèque de programmes, modifications de séances et OAuth.

Base SQLite en mémoire : aucun service externe.
"""
import asyncio
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import pytest
from sqlalchemy import event
from sqlalchemy.pool import StaticPool
from sqlmodel import Session as DBSession
from sqlmodel import SQLModel, create_engine, select
from starlette.requests import Request

from app.models import (
    MCPChangeProposal,
    MCPRefreshToken,
    MCPToken,
    Session,
    Step,
    TrainingProfile,
    User,
)
from app.routes import mcp
from app.services.mcp_program_library import (
    build_program_operations,
    get_program,
    list_programs,
)
from app.services.mcp_session_changes import (
    SessionChangeError,
    apply_change_plan,
    build_change_plan,
)
from app.services.program_markdown_parser import parse_program_markdown
from app.services.training_paces import calculate_pace_targets
from app.services.workout_text_parser import parse_workout_text

ALL_SCOPES = frozenset({"profile:read", "plan:read", "plan:write", "activities:read", "garmin:read"})


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(engine, "connect")
    def _fk(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    SQLModel.metadata.create_all(engine)
    with DBSession(engine) as session:
        yield session


@pytest.fixture()
def user(db):
    athlete = User(email="val@example.com", name="Val", password_hash="x")
    db.add(athlete)
    db.commit()
    db.refresh(athlete)
    return athlete


def _session(db, user, day, name="Séance", steps=None, **fields):
    session = Session(athlete_id=user.id, date=day, name=name, **fields)
    db.add(session)
    db.flush()
    for index, step in enumerate(steps or [{"duration_value": 600}], start=1):
        db.add(Step(session_id=session.id, order=index, **step))
    db.commit()
    db.refresh(session)
    return session


def _repeat_session(db, user, day):
    session = Session(athlete_id=user.id, date=day, name="Fractionné")
    db.add(session)
    db.flush()
    repeat = Step(session_id=session.id, order=1, kind="repeat", repeat_count=3)
    db.add(repeat)
    db.flush()
    db.add(Step(session_id=session.id, order=2, parent_repeat_id=repeat.id, duration_value=60))
    db.commit()
    db.refresh(session)
    return session


def _through_proposal(db, user, operations, **kwargs):
    """Reproduit le circuit MCP : aperçu, stockage JSON, puis rejeu à l'application."""
    plan = build_change_plan(db, user, operations, **kwargs)
    stored = json.loads(json.dumps({"operations": plan.operations}, default=str))
    db.expire_all()
    plan = build_change_plan(db, user, stored["operations"], **kwargs)
    return plan, apply_change_plan(db, user, plan)


def _call(db, user, name, arguments):
    auth = mcp.MCPAuthContext(user_id=user.id, scopes=ALL_SCOPES, token_id=0)
    result = mcp._call_tool(db, user, auth, name, arguments)
    return json.loads(result["content"][0]["text"])


TODAY = date.today()
WARMUP = {"type": "warmup", "duration_type": "time", "duration_value": 600}


# --- Bug 1 : apply_session_changes -------------------------------------------

def test_apply_replaces_steps_of_session_with_repeat(db, user):
    session = _repeat_session(db, user, TODAY + timedelta(days=3))
    _through_proposal(db, user, [{"action": "update", "session_id": session.id, "steps": [WARMUP]}])
    steps = db.exec(select(Step).where(Step.session_id == session.id)).all()
    assert [(step.type.value, step.duration_value) for step in steps] == [("warmup", 600)]


def test_apply_create_and_move_with_new_steps(db, user):
    session = _repeat_session(db, user, TODAY + timedelta(days=3))
    _, created = _through_proposal(db, user, [
        {"action": "update", "session_id": session.id, "date": (TODAY + timedelta(days=5)).isoformat(), "steps": [WARMUP]},
        {"action": "create", "date": (TODAY + timedelta(days=6)).isoformat(), "name": "Nouvelle",
         "steps": [{"kind": "repeat", "repeat_count": 2}, {"type": "interval", "parent_repeat_index": 0, "duration_value": 60}]},
    ])
    assert len(created) == 1
    db.refresh(session)
    assert session.date == TODAY + timedelta(days=5)


def test_apply_batch_of_twenty_operations(db, user):
    sessions = [_repeat_session(db, user, TODAY + timedelta(days=day)) for day in range(1, 21)]
    operations = [
        {"action": "update", "session_id": session.id, "name": f"S{index}", "steps": [WARMUP]}
        for index, session in enumerate(sessions)
    ]
    plan, _ = _through_proposal(db, user, operations)
    assert len(plan.operations) == 20
    assert db.exec(select(Step).where(Step.kind == "repeat")).all() == []


# --- Bug 3 : estimations -----------------------------------------------------

def test_estimates_recomputed_in_preview_and_after_apply(db, user):
    session = _session(db, user, TODAY + timedelta(days=2), estimated_duration_min=99, estimated_distance_km=20)
    steps = [{"duration_type": "distance", "duration_value": 5000, "target_type": "pace", "target_low": 4.0, "target_high": 4.0}]
    plan = build_change_plan(db, user, [{"action": "update", "session_id": session.id, "steps": steps}])
    after = plan.preview["changes"][0]["after"] if "changes" in plan.preview else plan.operations[0]
    assert after["estimated_duration_min"] == 21
    assert after["estimated_distance_km"] == 5.0
    _through_proposal(db, user, [{"action": "update", "session_id": session.id, "steps": steps}])
    db.refresh(session)
    assert (session.estimated_duration_min, session.estimated_distance_km) == (21, 5.0)


def test_estimates_can_be_forced(db, user):
    session = _session(db, user, TODAY + timedelta(days=2))
    _through_proposal(db, user, [{"action": "update", "session_id": session.id,
                                  "estimated_duration_min": 50, "estimated_distance_km": 10.5}])
    db.refresh(session)
    assert (session.estimated_duration_min, session.estimated_distance_km) == (50, 10.5)


# --- Bug 4 : séances passées -------------------------------------------------

def test_past_unvalidated_session_is_editable(db, user):
    session = _session(db, user, TODAY - timedelta(days=3))
    _through_proposal(db, user, [{"action": "update", "session_id": session.id, "steps": [WARMUP]}])
    _through_proposal(db, user, [{"action": "move", "session_id": session.id, "date": (TODAY + timedelta(days=1)).isoformat()}])
    db.refresh(session)
    assert session.date == TODAY + timedelta(days=1)


def test_validated_or_pushed_sessions_stay_protected(db, user):
    validated = _session(db, user, TODAY - timedelta(days=3), validated_at=datetime.now(timezone.utc))
    pushed = _session(db, user, TODAY + timedelta(days=3), garmin_workout_id="123")
    for session in (validated, pushed):
        with pytest.raises(SessionChangeError):
            build_change_plan(db, user, [{"action": "update", "session_id": session.id, "name": "x"}])


def test_session_cannot_move_into_the_past(db, user):
    session = _session(db, user, TODAY + timedelta(days=3))
    with pytest.raises(SessionChangeError):
        build_change_plan(db, user, [{"action": "move", "session_id": session.id, "date": (TODAY - timedelta(days=1)).isoformat()}])


# --- Bug 5 : schéma ----------------------------------------------------------

def test_preview_session_changes_schema_documents_operations():
    tools = {tool["name"]: tool for tool in mcp._tool_definitions(ALL_SCOPES)}
    items = tools["preview_session_changes"]["inputSchema"]["properties"]["operations"]["items"]
    assert items["properties"]["action"]["enum"] == ["create", "update", "move", "delete"]
    assert items["properties"]["difficulty"]["maximum"] == 4
    step = items["properties"]["steps"]["items"]["properties"]
    assert "parent_repeat_index" in step and "distance" in step["duration_type"]["enum"]
    for name in ("list_programs", "get_program", "preview_apply_program", "get_program_format_instructions"):
        assert name in tools


# --- Programmes --------------------------------------------------------------

def test_list_programs():
    programs = {program["id"]: program for program in list_programs()}
    assert programs["10k"]["weeks"] == 13
    assert programs["10k"]["sessions_per_week"] == 4
    assert {"half", "marathon"} <= set(programs)


def test_get_program_uses_target_pace():
    program = get_program("10k", from_week=9, to_week=13, target_time="35:59")
    assert [week["week"] for week in program["program"]] == [9, 10, 11, 12, 13]
    race = program["program"][-1]["sessions"][-1]
    assert race["is_race"]
    assert race["steps"][0]["pace"] == "3:36/km"
    assert race["steps"][0]["target_high"] == pytest.approx(1000 / 216, abs=0.001)


def test_format_instructions_example_is_valid():
    doc = Path(mcp.__file__).resolve().parents[2] / "docs" / "MI_COACH_LLM_INSTRUCTIONS.md"
    example = re.findall(r"```markdown\n(.*?)```", doc.read_text(encoding="utf-8"), re.S)[-1]
    parsed = parse_program_markdown(example)
    result = parse_workout_text(
        parsed.normalized_text,
        start_date=parsed.start_date,
        pace_targets=calculate_pace_targets("10k", 279, 309),
        ef_range=(279, 309),
    )
    assert len(result.workouts) == 8


def _next_sunday(weeks_ahead: int) -> date:
    return TODAY + timedelta(days=(6 - TODAY.weekday()) % 7 + 7 * weeks_ahead)


def test_preview_apply_program_replaces_sessions_in_order(db, user):
    """Cas réel : 5 dernières semaines du 10 km à la place de 20 séances du plan semi."""
    race = _next_sunday(5)
    first_monday = race - timedelta(days=6, weeks=4)
    old = [
        _repeat_session(db, user, first_monday + timedelta(weeks=week, days=day))
        for week in range(5) for day in (0, 1, 2, 6)
    ]
    kept = _session(db, user, race + timedelta(days=1), name="Semi S7")
    preview = _call(db, user, "preview_apply_program", {
        "program_id": "10k", "from_week": 9, "to_week": 13, "race_date": race.isoformat(),
        "replace_from_session_id": old[0].id, "replace_to_session_id": old[-1].id, "target_pace": "3:36",
    })
    summary = preview["program"]
    assert (summary["updates"], summary["creates"], summary["deletes"]) == (20, 0, 0)
    assert summary["first_date"] == first_monday.isoformat() and summary["last_date"] == race.isoformat()

    applied = _call(db, user, "apply_session_changes", {"proposal_id": preview["proposal_id"], "confirm": True})
    assert applied["applied"] and applied["operations"] == 20
    db.expire_all()
    sessions = db.exec(select(Session).where(Session.athlete_id == user.id).order_by(Session.date)).all()
    assert [session.id for session in sessions[:20]] == [session.id for session in old]
    assert sessions[19].date == race and sessions[19].name.startswith("10KM-S13-4")
    assert sessions[20].id == kept.id and sessions[20].name == "Semi S7"


def test_preview_apply_program_creates_and_deletes_extra_sessions(db, user):
    race = _next_sunday(5)
    old = [_session(db, user, race - timedelta(days=offset)) for offset in (1, 2)]
    operations, summary = build_program_operations(db, user, None, {
        "program_id": "10k", "from_week": 13, "to_week": 13, "race_date": race.isoformat(),
        "replace_session_ids": [old[0].id, old[1].id],
    })
    assert (summary["updates"], summary["creates"]) == (2, 2)
    operations, summary = build_program_operations(db, user, None, {
        "program_id": "10k", "from_week": 13, "to_week": 13, "race_date": race.isoformat(),
        "sessions_per_week": 3, "replace_session_ids": [old[0].id, old[1].id],
    })
    assert summary["program_sessions"] == 3


def test_apply_program_change_accepts_program_proposals(db, user):
    race = _next_sunday(5)
    preview = _call(db, user, "preview_apply_program", {"program_id": "10k", "from_week": 13, "race_date": race.isoformat()})
    applied = _call(db, user, "apply_program_change", {"proposal_id": preview["proposal_id"], "confirm": True})
    assert applied["applied"]
    assert db.exec(select(MCPChangeProposal)).first().applied_at is not None


# --- Bug 2 : authentification ------------------------------------------------

def _request(method="POST", path="/mcp", headers=None, body=b""):
    raw_headers = [(key.lower().encode(), value.encode()) for key, value in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": path, "headers": raw_headers, "query_string": b"",
             "scheme": "https", "server": ("mi-coach.test", 443), "client": ("1.2.3.4", 1), "root_path": ""}

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


def _rpc(db, token, method, params=None):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode()
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}
    if token:
        headers["authorization"] = f"Bearer {token}"
    return asyncio.run(mcp.mcp_endpoint(_request(headers=headers, body=body), db))


def _oauth_tokens(db, user):
    return mcp._issue_tokens(db, user.id, "dust-client", " ".join(sorted(ALL_SCOPES)), mcp._utc_now())


def test_valid_token_never_gets_401_even_on_tool_error(db, user):
    tokens = _oauth_tokens(db, user)
    response = _rpc(db, tokens["access_token"], "tools/call",
                    {"name": "preview_session_changes", "arguments": {"operations": [{"op": "update"}]}})
    assert response.status_code == 200
    payload = json.loads(response.body)
    assert payload["result"]["isError"] is True
    response = _rpc(db, tokens["access_token"], "tools/call", {"name": "list_programs", "arguments": {}})
    assert response.status_code == 200 and not json.loads(response.body)["result"].get("isError")


def test_missing_or_invalid_token_gets_401_with_metadata(db, user):
    for token in (None, "mcp_invalid"):
        response = _rpc(db, token, "tools/list")
        assert response.status_code == 401
        assert "resource_metadata=" in response.headers["www-authenticate"]


def _token_endpoint(db, **form):
    return asyncio.run(mcp.oauth_token(db=db, **{
        "code": None, "client_id": None, "redirect_uri": None, "code_verifier": None,
        "refresh_token": None, "scope": None, **form,
    }))


def test_refresh_token_rotation(db, user):
    tokens = _oauth_tokens(db, user)
    assert tokens["refresh_token"] and tokens["expires_in"] == 86400
    renewed = _token_endpoint(db, grant_type="refresh_token", refresh_token=tokens["refresh_token"], client_id="dust-client")
    assert isinstance(renewed, dict) and renewed["access_token"] != tokens["access_token"]
    assert _rpc(db, renewed["access_token"], "tools/list").status_code == 200
    # L'ancien refresh token reste accepté pendant la fenêtre de grâce, puis plus du tout.
    record = db.exec(select(MCPRefreshToken).where(MCPRefreshToken.rotated_at.is_not(None))).first()
    record.rotated_at = mcp._utc_now() - timedelta(minutes=5)
    db.add(record)
    db.commit()
    rejected = _token_endpoint(db, grant_type="refresh_token", refresh_token=tokens["refresh_token"])
    assert rejected.status_code == 400 and json.loads(rejected.body)["error"] == "invalid_grant"


def test_naive_datetimes_are_read_as_utc():
    naive = datetime(2026, 12, 24, 12, 0)
    assert mcp._as_utc(naive) == datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    aware = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    assert mcp._as_utc(aware) is aware
