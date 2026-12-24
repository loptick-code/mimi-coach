"""Lecture des programmes sources et contexte coach exposé au MCP."""
import asyncio
import json
from datetime import date, timedelta

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session as DBSession
from sqlmodel import SQLModel, create_engine
from starlette.requests import Request

from app.models import User
from app.routes import mcp
from app.services.mcp_coaching import coaching_guide, connection_instructions, session_templates
from app.services.mcp_program_library import ProgramLibraryError
from app.services.mcp_session_changes import build_change_plan
from app.services.training_plan_library import _step_from_segment, get_plan

ALL_SCOPES = frozenset(mcp.MCP_SCOPES)


def _workout(program_id, week, session):
    plan = get_plan(program_id)
    return next(w for w in plan.workouts if w.week_number == week and w.session_number == session)


# --- Lecture des programmes --------------------------------------------------

def test_long_run_entirely_in_ef_gets_ef_target():
    for week, minutes in ((9, 60), (12, 80)):
        workout = _workout("10k", week, 4)
        assert [(step.label, step.target_key) for step in workout.steps] == [("EF", "ef")]
        assert workout.steps[0].duration_seconds == minutes * 60


def test_pyramid_blocks_inherit_race_pace_and_keep_cooldown():
    steps = _workout("10k", 10, 2).steps
    work = [step for step in steps if step.target_key == "race_10k"]
    assert [step.duration_seconds for step in work] == [180, 300, 480, 300, 180]
    assert all(step.label == "Allure 10 km" for step in work)
    recoveries = [step for step in steps if step.step_type == "recovery"]
    assert len(recoveries) == 4 and all(step.label == "Récupération" for step in recoveries)
    assert (steps[-1].label, steps[-1].duration_seconds, steps[-1].target_key) == ("EF", 600, "ef")


def test_explicit_reference_race_pace_becomes_race_zone():
    blocks = [step for step in _workout("10k", 12, 2).steps if step.source_pace_fast == 202]
    assert blocks and all((step.target_key, step.label) == ("race_10k", "Allure 10 km") for step in blocks)


def test_progressive_long_run_blocks_keep_their_own_paces():
    # Égalité fortuite avec une zone (4:28 = Aérobie) : le bloc garde son allure source.
    blocks = [step for step in _workout("half", 5, 4).steps if step.source_pace_fast == 268]
    assert blocks and all(step.target_key is None for step in blocks)


def test_sprint_series_are_expanded():
    steps = _workout("half", 1, 2).steps
    series = next(step for step in steps if step.children)
    assert series.repeat_count == 2
    assert [(child.label, child.duration_seconds) for child in series.children] == [
        ("Sprint", 35), ("Récupération", 180), ("Sprint", 25), ("Récupération", 180), ("Sprint", 15), ("Récupération", 180),
    ]


@pytest.mark.parametrize("segment", ["3 min lent", "2 min lentes", "1 min récup"])
def test_slow_segments_are_recoveries(segment):
    step = _step_from_segment(segment)
    assert step.step_type == "recovery" and step.label == "Récupération"


# --- Contexte coach ----------------------------------------------------------

def test_connection_instructions_come_from_guide():
    text = connection_instructions()
    assert text.startswith("Tu es connecté à Mi Coach")
    assert "get_coaching_guide" in text and "INSTRUCTIONS" not in text


def test_coaching_guide_contents():
    guide = coaching_guide(None)
    programs = {program["id"]: program for program in guide["programs"]}
    assert set(programs) == {"10k", "half", "marathon"}
    assert len(programs["10k"]["weekly_volume"]) == 13
    assert programs["10k"]["weekly_structure"][0]["usual_contents"] == ["Endurance fondamentale"]
    assert any("semaines de récupération" in line for line in programs["half"]["guidance"])
    assert "EF" in guide["athlete_paces"]["zones"]


def test_session_templates_catalog_merges_case_variants():
    types = [entry["session_type"].lower() for entry in session_templates(None)["session_types"]]
    assert len(types) == len(set(types))


def test_session_templates_steps_are_valid_session_changes():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with DBSession(engine) as db:
        user = User(email="a@example.com", name="A", password_hash="x")
        db.add(user)
        db.commit()
        db.refresh(user)
        templates = session_templates(None, program_id="10k", session_type="allure 10 km")["templates"]
        assert templates and all(template["steps"] for template in templates)
        start = date.today() + timedelta(days=1)
        operations = [
            {"action": "create", "date": (start + timedelta(days=index)).isoformat(), "name": template["session_type"], "steps": template["steps"]}
            for index, template in enumerate(templates)
        ]
        plan = build_change_plan(db, user, operations)
        assert len(plan.operations) == len(templates)


def test_session_templates_errors():
    with pytest.raises(ProgramLibraryError):
        session_templates(None, session_type="introuvable xyz")
    with pytest.raises(ProgramLibraryError):
        session_templates(None, template_id="mauvais")
    assert session_templates(None, template_id="10k-w10-s2")["templates"][0]["week"] == 10


def test_mcp_exposes_coaching_tools_and_instructions():
    names = {tool["name"] for tool in mcp._tool_definitions(ALL_SCOPES)}
    assert {"get_coaching_guide", "get_session_templates"} <= names
    assert mcp._required_scope("get_coaching_guide") == "plan:read"

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with DBSession(engine) as db:
        user = User(email="b@example.com", name="B", password_hash="x")
        db.add(user)
        db.commit()
        db.refresh(user)
        tokens = mcp._issue_tokens(db, user.id, "client", " ".join(sorted(ALL_SCOPES)), mcp._utc_now())
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}).encode()
        headers = [(b"content-type", b"application/json"), (b"accept", b"application/json, text/event-stream"),
                   (b"authorization", f"Bearer {tokens['access_token']}".encode())]
        scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": headers, "query_string": b"",
                 "scheme": "https", "server": ("mi-coach.test", 443), "client": ("1.2.3.4", 1), "root_path": ""}

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        response = asyncio.run(mcp.mcp_endpoint(Request(scope, receive), db))
        result = json.loads(response.body)["result"]
        assert result["instructions"] == connection_instructions()
