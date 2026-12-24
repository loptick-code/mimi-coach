"""Allures du profil comme source unique des cibles de séances.

Le profil running porte les allures de référence (EF + zones). Les séances
futures modifiables (non validées, non envoyées à Garmin) suivent ces allures :
quand une allure du profil change, chaque étape qui suivait l'ancienne valeur
du profil prend la nouvelle. Une étape réglée à la main sur une autre valeur
est conservée, sauf resynchronisation explicite.
"""
from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Iterable

from sqlalchemy.orm import selectinload
from sqlmodel import Session as DBSession
from sqlmodel import select

from app.models import Session, Step, TargetType, TrainingProfile
from app.services.training_paces import PACE_LABELS, pace_to_seconds, seconds_to_pace

PROFILE_PACE_FIELDS = ("ef_fast", "ef_slow", *PACE_LABELS.keys())
_SPEED_TOLERANCE = 1e-6


class PaceProfileError(ValueError):
    """Changement d'allures refusé, avec un message lisible par l'agent."""


def _normalize(text: str | None) -> str:
    return (
        unicodedata.normalize("NFKD", text or "")
        .encode("ascii", "ignore")
        .decode("ascii")
        .strip()
        .lower()
    )


_LABEL_TO_KEY = {_normalize(label): key for key, label in PACE_LABELS.items()}
_LABEL_TO_KEY["ef"] = "ef"


def pace_key_for_label(label: str | None) -> str | None:
    """Zone d'allure d'une étape d'après son libellé (« Seuil 60 » -> s60)."""
    return _LABEL_TO_KEY.get(_normalize(label))


def _speed(seconds_per_km: int | float) -> float:
    return 1000.0 / float(seconds_per_km)


def pace_bounds(
    ef_fast: int | None, ef_slow: int | None, targets: dict[str, int]
) -> dict[str, tuple[float, float]]:
    """Cibles (target_low, target_high) en m/s par zone, low = borne lente."""
    bounds: dict[str, tuple[float, float]] = {}
    if ef_fast and ef_slow:
        bounds["ef"] = (_speed(ef_slow), _speed(ef_fast))
    for key, value in targets.items():
        if key in PACE_LABELS and isinstance(value, (int, float)) and value > 0:
            bounds[key] = (_speed(value), _speed(value))
    return bounds


def _json_dict(raw: str | None) -> dict[str, int]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _json_list(raw: str | None) -> list[str]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(item) for item in value] if isinstance(value, list) else []


def profile_paces(profile: TrainingProfile) -> dict[str, int]:
    """Allures du profil à plat : ef_fast, ef_slow et chaque zone, en s/km."""
    paces: dict[str, int] = {}
    if profile.ef_fast_sec_per_km:
        paces["ef_fast"] = int(profile.ef_fast_sec_per_km)
    if profile.ef_slow_sec_per_km:
        paces["ef_slow"] = int(profile.ef_slow_sec_per_km)
    for key, value in _json_dict(profile.pace_targets_json).items():
        if key in PACE_LABELS and isinstance(value, (int, float)) and value > 0:
            paces[key] = int(value)
    return paces


def _bounds_from_paces(paces: dict[str, int]) -> dict[str, tuple[float, float]]:
    return pace_bounds(
        paces.get("ef_fast"),
        paces.get("ef_slow"),
        {key: value for key, value in paces.items() if key in PACE_LABELS},
    )


def _close(a: float | None, b: float) -> bool:
    return a is not None and abs(a - b) <= _SPEED_TOLERANCE


@dataclass
class StepPaceUpdate:
    session_id: int
    session_date: date
    session_name: str
    step_id: int
    label: str
    key: str
    old_low: float | None
    old_high: float | None
    new_low: float
    new_high: float

    def as_preview(self) -> dict[str, Any]:
        def fmt(low: float | None, high: float | None) -> str:
            if not low or not high:
                return "-"
            fast, slow = seconds_to_pace(round(1000 / high)), seconds_to_pace(round(1000 / low))
            return fast if fast == slow else f"{fast}-{slow}"

        return {
            "session_id": self.session_id,
            "date": self.session_date,
            "session": self.session_name,
            "step_id": self.step_id,
            "label": self.label,
            "before": fmt(self.old_low, self.old_high),
            "after": fmt(self.new_low, self.new_high),
        }


def plan_step_updates(
    sessions: Iterable[Any],
    old_bounds: dict[str, tuple[float, float]],
    new_bounds: dict[str, tuple[float, float]],
    resync_all: bool = False,
) -> list[StepPaceUpdate]:
    """Calcule les étapes à recaler, sans rien écrire.

    Une étape est mise à jour si sa zone a une nouvelle cible et si elle
    suivait l'ancienne valeur du profil (ou si `resync_all`). Les étapes
    réglées à la main sur une autre valeur sont laissées telles quelles.
    """
    updates: list[StepPaceUpdate] = []
    for session in sessions:
        for step in sorted(session.steps, key=lambda item: item.order):
            if step.target_type != TargetType.pace:
                continue
            key = pace_key_for_label(step.label)
            if key is None or key not in new_bounds:
                continue
            new_low, new_high = new_bounds[key]
            if _close(step.target_low, new_low) and _close(step.target_high, new_high):
                continue
            if not resync_all:
                old = old_bounds.get(key)
                if old is None or not (_close(step.target_low, old[0]) and _close(step.target_high, old[1])):
                    continue
            updates.append(
                StepPaceUpdate(
                    session_id=session.id,
                    session_date=session.date,
                    session_name=session.name,
                    step_id=step.id,
                    label=step.label or "",
                    key=key,
                    old_low=step.target_low,
                    old_high=step.target_high,
                    new_low=new_low,
                    new_high=new_high,
                )
            )
    return updates


def future_editable_sessions(db: DBSession, user_id: int) -> list[Session]:
    """Séances futures que les allures du profil peuvent encore modifier."""
    return list(
        db.exec(
            select(Session)
            .options(selectinload(Session.steps))
            .where(Session.athlete_id == user_id)
            .where(Session.date >= date.today())
            .where(Session.validated_at.is_(None))
            .where(Session.pushed_at.is_(None))
            .where(Session.garmin_workout_id.is_(None))
            .order_by(Session.date, Session.id)
        ).all()
    )


def has_future_editable_sessions(db: DBSession, user_id: int) -> bool:
    return (
        db.exec(
            select(Session.id)
            .where(Session.athlete_id == user_id)
            .where(Session.date >= date.today())
            .where(Session.validated_at.is_(None))
            .where(Session.pushed_at.is_(None))
            .where(Session.garmin_workout_id.is_(None))
            .limit(1)
        ).first()
        is not None
    )


def apply_step_updates(db: DBSession, updates: list[StepPaceUpdate]) -> int:
    """Écrit les nouvelles cibles. Ne commit pas."""
    if not updates:
        return 0
    steps = {
        step.id: step
        for step in db.exec(select(Step).where(Step.id.in_([u.step_id for u in updates]))).all()
    }
    touched_sessions: set[int] = set()
    for update in updates:
        step = steps.get(update.step_id)
        if step is None:
            continue
        step.target_low, step.target_high = update.new_low, update.new_high
        db.add(step)
        touched_sessions.add(update.session_id)
    now = datetime.now(timezone.utc)
    for session in db.exec(select(Session).where(Session.id.in_(touched_sessions))).all():
        session.updated_at = now
        db.add(session)
    return len(updates)


def propagate_profile_change(
    db: DBSession,
    user_id: int,
    old_bounds: dict[str, tuple[float, float]],
    new_bounds: dict[str, tuple[float, float]],
) -> int:
    """Recale les séances futures après un changement d'allures du profil."""
    if not old_bounds or not new_bounds:
        return 0
    updates = plan_step_updates(future_editable_sessions(db, user_id), old_bounds, new_bounds)
    count = apply_step_updates(db, updates)
    db.commit()
    return count


# --- Changement d'allures demandé par l'agent (MCP) -------------------------


def parse_pace_changes(raw: Any) -> dict[str, int]:
    """Valide `paces` : {"s60": "3:51", "ef_fast": "4:50", ...} en s/km."""
    if not isinstance(raw, dict) or not raw:
        raise PaceProfileError(
            "paces doit être un objet non vide, par exemple {\"s60\": \"3:51\", \"tempo\": \"4:33\"}"
        )
    changes: dict[str, int] = {}
    for key, value in raw.items():
        if key not in PROFILE_PACE_FIELDS:
            raise PaceProfileError(
                f"Allure inconnue : {key}. Clés acceptées : {', '.join(PROFILE_PACE_FIELDS)}"
            )
        try:
            seconds = pace_to_seconds(str(value))
        except (TypeError, ValueError) as exc:
            raise PaceProfileError(f"{key} : allure invalide {value!r}, format attendu M:SS (min/km)") from exc
        if not 140 <= seconds <= 660:
            raise PaceProfileError(f"{key} : {value} est hors des allures plausibles (2:20 à 11:00 /km)")
        changes[key] = seconds
    return changes


@dataclass
class PaceProfileChange:
    old_paces: dict[str, int]
    new_paces: dict[str, int]
    updates: list[StepPaceUpdate] = field(default_factory=list)
    resync_all: bool = False

    def preview(self) -> dict[str, Any]:
        changed = {
            key: {
                "before": seconds_to_pace(self.old_paces.get(key)) if self.old_paces.get(key) else None,
                "after": seconds_to_pace(value),
            }
            for key, value in self.new_paces.items()
            if self.old_paces.get(key) != value
        }
        return {
            "profile_changes": changed,
            "resync_all_sessions": self.resync_all,
            "session_count": len({u.session_id for u in self.updates}),
            "step_count": len(self.updates),
            "steps": [u.as_preview() for u in self.updates],
        }


def build_pace_profile_change(
    db: DBSession,
    user_id: int,
    profile: TrainingProfile,
    raw_paces: Any,
    resync_all: bool = False,
) -> PaceProfileChange:
    changes = parse_pace_changes(raw_paces) if raw_paces else {}
    if not changes and not resync_all:
        raise PaceProfileError("Indique au moins une allure dans paces, ou resync_all_sessions=true")
    old_paces = profile_paces(profile)
    new_paces = {**old_paces, **changes}
    if new_paces.get("ef_fast") and new_paces.get("ef_slow") and new_paces["ef_fast"] >= new_paces["ef_slow"]:
        raise PaceProfileError("ef_fast doit être plus rapide (plus petit en min/km) que ef_slow")
    updates = plan_step_updates(
        future_editable_sessions(db, user_id),
        _bounds_from_paces(old_paces),
        _bounds_from_paces(new_paces),
        resync_all=resync_all,
    )
    return PaceProfileChange(old_paces=old_paces, new_paces=new_paces, updates=updates, resync_all=resync_all)


def apply_pace_profile_change(db: DBSession, profile: TrainingProfile, change: PaceProfileChange) -> int:
    """Enregistre les nouvelles allures du profil puis recale les séances."""
    if profile_paces(profile) != change.old_paces:
        raise PaceProfileError("Le profil a changé depuis l'aperçu. Crée une nouvelle proposition")
    new = change.new_paces
    if "ef_fast" in new:
        profile.ef_fast_sec_per_km = new["ef_fast"]
    if "ef_slow" in new:
        profile.ef_slow_sec_per_km = new["ef_slow"]
    targets = _json_dict(profile.pace_targets_json)
    manual = set(_json_list(profile.manual_paces_json))
    for key in PACE_LABELS:
        if key in new and change.old_paces.get(key) != new[key]:
            targets[key] = new[key]
            manual.add(key)  # une allure choisie explicitement ne doit pas être recalculée depuis l'EF
    profile.pace_targets_json = json.dumps(targets, ensure_ascii=False)
    profile.manual_paces_json = json.dumps(sorted(manual), ensure_ascii=False)
    db.add(profile)
    count = apply_step_updates(db, change.updates)
    db.commit()
    return count
