from datetime import date
from types import SimpleNamespace

import pytest

from app.models import TargetType
from app.services.pace_profile import (
    PaceProfileError,
    pace_bounds,
    pace_key_for_label,
    parse_pace_changes,
    plan_step_updates,
)


def _step(step_id, label, pace_s=None, ef=None, order=1):
    if ef:
        low, high = 1000 / ef[1], 1000 / ef[0]
    elif pace_s:
        low = high = 1000 / pace_s
    else:
        low = high = None
    return SimpleNamespace(
        id=step_id,
        order=order,
        label=label,
        target_type=TargetType.pace if low else TargetType.no_target,
        target_low=low,
        target_high=high,
    )


def _session(steps, session_id=1):
    return SimpleNamespace(id=session_id, date=date(2027, 1, 5), name="Séance", steps=steps)


OLD = pace_bounds(290, 320, {"s60": 220, "tempo": 258})
NEW = pace_bounds(290, 320, {"s60": 231, "tempo": 273})


def test_label_mapping():
    assert pace_key_for_label("Seuil 60") == "s60"
    assert pace_key_for_label("aerobie") == "aerobic"
    assert pace_key_for_label("EF") == "ef"
    assert pace_key_for_label("Récupération") is None


def test_steps_following_profile_are_updated():
    session = _session([_step(1, "Seuil 60", 220), _step(2, "Tempo", 258, order=2), _step(3, "EF", ef=(290, 320), order=3)])
    updates = plan_step_updates([session], OLD, NEW)
    assert {u.step_id for u in updates} == {1, 2}
    s60 = next(u for u in updates if u.step_id == 1)
    assert round(1000 / s60.new_low) == 231
    assert s60.as_preview()["before"] == "3:40" and s60.as_preview()["after"] == "3:51"


def test_manual_step_kept_unless_resync():
    session = _session([_step(1, "Seuil 60", 225)])
    assert plan_step_updates([session], OLD, NEW) == []
    assert [u.step_id for u in plan_step_updates([session], OLD, NEW, resync_all=True)] == [1]


def test_parse_pace_changes():
    assert parse_pace_changes({"s60": "3:51", "ef_fast": "4:50"}) == {"s60": 231, "ef_fast": 290}
    with pytest.raises(PaceProfileError):
        parse_pace_changes({"seuil": "3:51"})
    with pytest.raises(PaceProfileError):
        parse_pace_changes({"s60": "231"})
    with pytest.raises(PaceProfileError):
        parse_pace_changes({"s60": "1:30"})
