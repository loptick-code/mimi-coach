"""Safe, previewable MCP operations on individual training sessions."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any

from sqlmodel import Session as DBSession
from sqlmodel import delete, select, update

from app.models import (
    DurationType,
    Session,
    SessionFeedback,
    Step,
    StepType,
    TargetType,
    TrainingPlanState,
    User,
)
from app.services.session_cleanup import delete_sessions_safely
from app.services.workout_builder import estimate_duration_and_distance

MAX_OPERATIONS = 20
MAX_STEPS_PER_SESSION = 60
# Champs modifiables par une opération update. Les estimations sont
# recalculées depuis les étapes, mais peuvent aussi être forcées.
UPDATE_FIELDS = {
    "date",
    "name",
    "description",
    "difficulty",
    "steps",
    "pace_updates",
    "estimated_duration_min",
    "estimated_distance_km",
}
CREATE_FIELDS = {
    "date",
    "name",
    "description",
    "difficulty",
    "steps",
    "estimated_duration_min",
    "estimated_distance_km",
}

_STEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Étape à plat. Un groupe répété est une étape kind=repeat avec repeat_count ; ses enfants "
        "suivent et pointent vers lui avec parent_repeat_index (index 0-based du groupe dans cette même liste)."
    ),
    "properties": {
        "kind": {"type": "string", "enum": ["step", "repeat"], "default": "step"},
        "type": {
            "type": "string",
            "enum": [item.value for item in StepType],
            "default": "other",
            "description": "Nature de l'étape. EF et course continue : other.",
        },
        "label": {"type": "string", "maxLength": 120, "description": "Ex. EF, Seuil 60, VMA, Récupération, Allure 10 km."},
        "duration_type": {
            "type": "string",
            "enum": [item.value for item in DurationType],
            "default": "time",
            "description": "time : duration_value en secondes. distance : duration_value en mètres. lap_button : jusqu'à l'appui sur le bouton tour. Pour kind=repeat, laisser time et duration_value null.",
        },
        "duration_value": {"type": ["number", "null"], "minimum": 0},
        "target_type": {"type": "string", "enum": [item.value for item in TargetType], "default": "no_target"},
        "target_low": {
            "type": ["number", "null"],
            "minimum": 0,
            "description": "Borne lente en m/s pour target_type=pace (1000 / secondes par km). Interdit avec no_target.",
        },
        "target_high": {
            "type": ["number", "null"],
            "minimum": 0,
            "description": "Borne rapide en m/s pour target_type=pace. Pour une allure unique, target_low = target_high.",
        },
        "repeat_count": {"type": ["integer", "null"], "minimum": 2, "maximum": 100, "description": "Obligatoire et réservé à kind=repeat."},
        "parent_repeat_index": {"type": ["integer", "null"], "minimum": 0},
        "notes": {"type": ["string", "null"], "maxLength": 500},
    },
    "additionalProperties": False,
}

OPERATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "description": (
        "Une opération. Le champ discriminant s'appelle action (pas op). "
        "create : date + name obligatoires. update : session_id + au moins un champ. "
        "move : session_id + date. delete : session_id. "
        "Les séances validées, avec ressenti, envoyées à Garmin ou liées à une activité réelle sont protégées. "
        "Une séance non réalisée reste modifiable même si sa date est passée ; seule une nouvelle date ne peut pas être dans le passé."
    ),
    "required": ["action"],
    "properties": {
        "action": {"type": "string", "enum": ["create", "update", "move", "delete"]},
        "session_id": {"type": "integer", "description": "Obligatoire pour update, move et delete."},
        "date": {"type": "string", "format": "date", "description": "Date ISO AAAA-MM-JJ."},
        "name": {"type": "string", "maxLength": 100},
        "description": {"type": "string", "maxLength": 2000},
        "difficulty": {"type": "integer", "minimum": 1, "maximum": 4},
        "steps": {
            "type": "array",
            "maxItems": MAX_STEPS_PER_SESSION,
            "items": _STEP_SCHEMA,
            "description": "Remplace toutes les étapes de la séance. La durée et la distance estimées sont recalculées.",
        },
        "pace_updates": {
            "type": "array",
            "description": "update uniquement : changer la cible d'étapes existantes sans recréer la séance.",
            "items": {
                "type": "object",
                "required": ["step_id", "target_low", "target_high"],
                "properties": {
                    "step_id": {"type": "integer"},
                    "target_low": {"type": "number", "minimum": 0},
                    "target_high": {"type": "number", "minimum": 0},
                },
                "additionalProperties": False,
            },
        },
        "estimated_duration_min": {
            "type": "integer",
            "minimum": 0,
            "description": "Facultatif : force la durée estimée. Sinon recalculée depuis les étapes.",
        },
        "estimated_distance_km": {
            "type": "number",
            "minimum": 0,
            "description": "Facultatif : force la distance estimée. Sinon recalculée depuis les étapes.",
        },
    },
    "additionalProperties": False,
}


class SessionChangeError(ValueError):
    pass


@dataclass
class SessionChangePlan:
    operations: list[dict[str, Any]]
    preview: dict[str, Any]


def _parse_date(value: Any, field: str = "date") -> date:
    if not isinstance(value, str):
        raise SessionChangeError(f"{field} doit être une date ISO, par exemple 2026-12-05")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise SessionChangeError(f"{field} doit être une date ISO, par exemple 2026-12-05") from exc


def _editable_session(db: DBSession, user: User, session_id: Any) -> Session:
    if not isinstance(session_id, int) or isinstance(session_id, bool):
        raise SessionChangeError("session_id doit être un entier")
    session = db.exec(
        select(Session).where(Session.id == session_id).where(Session.athlete_id == user.id)
    ).first()
    if session is None:
        raise SessionChangeError(f"Séance introuvable : {session_id}")
    # La date seule ne protège pas une séance : l'athlète suit l'ordre des
    # séances, pas leur calendrier. Seules les séances réalisées, validées ou
    # envoyées à Garmin sont verrouillées.
    if session.validated_at is not None or session.feedback is not None:
        raise SessionChangeError(f"La séance {session_id} est validée et reste protégée")
    if session.pushed_at is not None or session.garmin_workout_id is not None:
        raise SessionChangeError(f"La séance {session_id} a été envoyée à Garmin et reste protégée")
    if session.garmin_activity_id is not None or session.actual_duration_sec is not None:
        raise SessionChangeError(f"La séance {session_id} contient une activité réelle et reste protégée")
    return session


# Allures exprimées en m/s : 1,5 m/s = 11:07/km, 7 m/s = 2:23/km. En dehors,
# il s'agit presque toujours d'une erreur d'unité (secondes/km ou min/km).
MIN_PACE_M_PER_S = 1.5
MAX_PACE_M_PER_S = 7.0


def _check_pace_speed(value: Any, where: str) -> None:
    if value is None:
        return
    if not isinstance(value, (int, float)) or not MIN_PACE_M_PER_S <= value <= MAX_PACE_M_PER_S:
        raise SessionChangeError(
            f"{where} doit être une vitesse en m/s entre {MIN_PACE_M_PER_S} et {MAX_PACE_M_PER_S} "
            "(ex : 3:40/km = 1000/220 = 4.545). Les allures ne sont pas en secondes ni en min/km."
        )


def _validate_step(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise SessionChangeError(f"steps[{index}] doit être un objet")
    kind = raw.get("kind", "step")
    if kind not in {"step", "repeat"}:
        raise SessionChangeError(f"steps[{index}].kind invalide")
    step_type = raw.get("type", "other")
    if step_type not in {item.value for item in StepType}:
        raise SessionChangeError(f"steps[{index}].type invalide")
    duration_type = raw.get("duration_type", "time")
    if duration_type not in {item.value for item in DurationType}:
        raise SessionChangeError(f"steps[{index}].duration_type invalide")
    target_type = raw.get("target_type", "no_target")
    if target_type not in {item.value for item in TargetType}:
        raise SessionChangeError(f"steps[{index}].target_type invalide")
    duration_value = raw.get("duration_value")
    if duration_value is not None and (not isinstance(duration_value, (int, float)) or duration_value < 0):
        raise SessionChangeError(f"steps[{index}].duration_value invalide")
    repeat_count = raw.get("repeat_count")
    if kind == "repeat":
        if not isinstance(repeat_count, int) or isinstance(repeat_count, bool) or not 2 <= repeat_count <= 100:
            raise SessionChangeError(f"steps[{index}].repeat_count doit être compris entre 2 et 100")
    elif repeat_count is not None:
        raise SessionChangeError(f"steps[{index}] ne peut pas avoir repeat_count")
    parent_index = raw.get("parent_repeat_index")
    if parent_index is not None and (not isinstance(parent_index, int) or parent_index < 0 or parent_index >= index):
        raise SessionChangeError(f"steps[{index}].parent_repeat_index invalide")
    result = {
        "kind": kind,
        "type": step_type,
        "label": str(raw.get("label") or "")[:120] or None,
        "duration_type": duration_type,
        "duration_value": duration_value,
        "target_type": target_type,
        "target_low": raw.get("target_low"),
        "target_high": raw.get("target_high"),
        "notes": str(raw.get("notes") or "")[:500] or None,
        "repeat_count": repeat_count,
        "parent_repeat_index": parent_index,
    }
    for field in ("target_low", "target_high"):
        if result[field] is not None and (not isinstance(result[field], (int, float)) or result[field] < 0):
            raise SessionChangeError(f"steps[{index}].{field} invalide")
    if target_type == "no_target" and (result["target_low"] is not None or result["target_high"] is not None):
        raise SessionChangeError(f"steps[{index}] ne peut pas avoir de cibles avec target_type=no_target")
    if target_type == "pace":
        _check_pace_speed(result["target_low"], f"steps[{index}].target_low")
        _check_pace_speed(result["target_high"], f"steps[{index}].target_high")
    return result


def _validate_steps(raw_steps: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_steps, list) or len(raw_steps) > MAX_STEPS_PER_SESSION:
        raise SessionChangeError(f"steps doit être une liste de 0 à {MAX_STEPS_PER_SESSION} étapes")
    steps = [_validate_step(raw, index) for index, raw in enumerate(raw_steps)]
    for index, step in enumerate(steps):
        if step["parent_repeat_index"] is not None:
            parent = steps[step["parent_repeat_index"]]
            if parent["kind"] != "repeat":
                raise SessionChangeError(f"steps[{index}] doit référencer un groupe repeat")
    return steps


def _estimate_field(raw: dict[str, Any], field: str) -> int | float | None:
    if field not in raw or raw[field] is None:
        return None
    value = raw[field]
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise SessionChangeError(f"{field} doit être un nombre positif")
    return int(round(value)) if field == "estimated_duration_min" else round(float(value), 1)


def estimate_from_step_dicts(steps: list[dict[str, Any]]) -> tuple[int, float]:
    """Estime durée (min) et distance (km) depuis des étapes à plat validées.

    Utilise exactement le même calcul que les séances en base, avec des
    objets transitoires : aucune ligne n'est créée.
    """
    transient = []
    for index, raw in enumerate(steps):
        parent_index = raw.get("parent_repeat_index")
        transient.append(
            SimpleNamespace(
                id=index + 1,
                order=index + 1,
                kind=raw.get("kind", "step"),
                repeat_count=raw.get("repeat_count"),
                parent_repeat_id=parent_index + 1 if parent_index is not None else None,
                duration_type=DurationType(raw.get("duration_type", "time")),
                duration_value=raw.get("duration_value"),
                target_type=TargetType(raw.get("target_type", "no_target")),
                target_low=raw.get("target_low"),
                target_high=raw.get("target_high"),
            )
        )
    return estimate_duration_and_distance(transient)


def _validate_pace_updates(db: DBSession, session: Session, raw_updates: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_updates, list) or len(raw_updates) > MAX_STEPS_PER_SESSION:
        raise SessionChangeError("pace_updates doit être une liste valide")
    step_ids = {step.id for step in session.steps}
    updates: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_updates):
        if not isinstance(raw, dict) or not isinstance(raw.get("step_id"), int):
            raise SessionChangeError(f"pace_updates[{index}] est invalide")
        if raw["step_id"] not in step_ids:
            raise SessionChangeError(f"L'étape {raw['step_id']} n'appartient pas à la séance {session.id}")
        low, high = raw.get("target_low"), raw.get("target_high")
        if not isinstance(low, (int, float)) or not isinstance(high, (int, float)) or low < 0 or high < 0:
            raise SessionChangeError(f"pace_updates[{index}] doit contenir target_low et target_high")
        if low > high:
            raise SessionChangeError(f"pace_updates[{index}] doit avoir target_low <= target_high")
        _check_pace_speed(low, f"pace_updates[{index}].target_low")
        _check_pace_speed(high, f"pace_updates[{index}].target_high")
        updates.append({"step_id": raw["step_id"], "target_low": low, "target_high": high})
    return updates


def _session_snapshot(session: Session) -> dict[str, Any]:
    # Ne pas exposer le résumé du plan source, qui peut contenir des allures
    # différentes de celles de l'athlète. Les étapes structurées font foi.
    description = session.description
    if description and description.startswith("Plan "):
        description = None
    return {
        "id": session.id,
        "date": session.date,
        "name": session.name,
        "description": description,
        "difficulty": session.difficulty,
        "estimated_duration_min": session.estimated_duration_min,
        "estimated_distance_km": session.estimated_distance_km,
        "steps": [
            {
                "id": step.id,
                "order": step.order,
                "kind": step.kind,
                "type": step.type.value,
                "label": step.label,
                "duration_type": step.duration_type.value,
                "duration_value": step.duration_value,
                "target_type": step.target_type.value,
                "target_low": step.target_low,
                "target_high": step.target_high,
                "repeat_count": step.repeat_count,
                "parent_repeat_id": step.parent_repeat_id,
            }
            for step in session.steps
        ],
    }


def _snapshot_steps_as_dicts(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convertit des étapes snapshot (parent_repeat_id) en étapes à plat (parent_repeat_index)."""
    index_by_id = {step.get("id"): index for index, step in enumerate(steps) if step.get("id") is not None}
    result = []
    for step in steps:
        item = dict(step)
        if "parent_repeat_index" not in item:
            item["parent_repeat_index"] = index_by_id.get(step.get("parent_repeat_id"))
        result.append(item)
    return result


def _new_session_snapshot(operation: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": None,
        "date": operation["date"],
        "name": operation["name"],
        "description": operation.get("description"),
        "difficulty": operation.get("difficulty", 1),
        "estimated_duration_min": operation["estimated_duration_min"],
        "estimated_distance_km": operation["estimated_distance_km"],
        "steps": operation.get("steps", []),
    }


def build_change_plan(
    db: DBSession,
    user: User,
    operations: Any,
    *,
    max_operations: int = MAX_OPERATIONS,
) -> SessionChangePlan:
    if not isinstance(operations, list) or not operations or len(operations) > max_operations:
        raise SessionChangeError(f"operations doit contenir entre 1 et {max_operations} opérations")
    normalized: list[dict[str, Any]] = []
    preview_operations: list[dict[str, Any]] = []
    touched_ids: set[int] = set()
    for index, raw in enumerate(operations):
        if not isinstance(raw, dict):
            raise SessionChangeError(f"operations[{index}] doit être un objet")
        action = raw.get("action")
        if action not in {"create", "update", "move", "delete"}:
            raise SessionChangeError(f"operations[{index}].action doit être create, update, move ou delete")
        if action == "create":
            if "date" not in raw or not raw.get("name"):
                raise SessionChangeError(f"operations[{index}] create exige date et name")
            unknown = set(raw) - CREATE_FIELDS - {"action"}
            if unknown:
                raise SessionChangeError(f"Champs create inconnus : {', '.join(sorted(unknown))}")
            operation = {
                "action": "create",
                "date": _parse_date(raw["date"]),
                "name": str(raw["name"])[:100],
                "description": str(raw.get("description") or "")[:2000] or None,
                "difficulty": raw.get("difficulty", 1),
                "steps": _validate_steps(raw.get("steps", [])),
            }
            try:
                operation["difficulty"] = int(operation["difficulty"])
            except (TypeError, ValueError) as exc:
                raise SessionChangeError("difficulty doit être un entier compris entre 1 et 4") from exc
            if not 1 <= operation["difficulty"] <= 4:
                raise SessionChangeError("difficulty doit être compris entre 1 et 4")
            if operation["date"] < date.today():
                raise SessionChangeError("Une séance ne peut pas être créée dans le passé")
            estimated_duration, estimated_distance = estimate_from_step_dicts(operation["steps"])
            forced_duration = _estimate_field(raw, "estimated_duration_min")
            forced_distance = _estimate_field(raw, "estimated_distance_km")
            operation["estimated_duration_min"] = forced_duration if forced_duration is not None else estimated_duration
            operation["estimated_distance_km"] = forced_distance if forced_distance is not None else estimated_distance
            normalized.append(operation)
            preview_operations.append({"action": "create", "before": None, "after": _new_session_snapshot(operation)})
            continue

        session = _editable_session(db, user, raw.get("session_id"))
        if session.id in touched_ids:
            raise SessionChangeError(f"La séance {session.id} apparaît plusieurs fois")
        touched_ids.add(session.id)
        before = _session_snapshot(session)
        if action == "delete":
            normalized.append({"action": "delete", "session_id": session.id})
            preview_operations.append({"action": action, "before": before, "after": None})
            continue

        operation = {"action": action, "session_id": session.id}
        if action == "move":
            if "date" not in raw:
                raise SessionChangeError("move exige date")
            operation["date"] = _parse_date(raw["date"])
        else:
            allowed = UPDATE_FIELDS
            unknown = set(raw) - allowed - {"action", "session_id"}
            if unknown:
                raise SessionChangeError(f"Champs update inconnus : {', '.join(sorted(unknown))}")
            if not any(field in raw for field in allowed):
                raise SessionChangeError("update doit contenir au moins une modification")
            if "date" in raw:
                operation["date"] = _parse_date(raw["date"])
            if "name" in raw:
                operation["name"] = str(raw["name"])[:100]
            if "description" in raw:
                operation["description"] = str(raw["description"])[:2000]
            if "difficulty" in raw:
                try:
                    operation["difficulty"] = int(raw["difficulty"])
                except (TypeError, ValueError) as exc:
                    raise SessionChangeError("difficulty doit être un entier compris entre 1 et 4") from exc
                if not 1 <= operation["difficulty"] <= 4:
                    raise SessionChangeError("difficulty doit être compris entre 1 et 4")
            if "steps" in raw:
                operation["steps"] = _validate_steps(raw["steps"])
            if "pace_updates" in raw:
                operation["pace_updates"] = _validate_pace_updates(db, session, raw["pace_updates"])
            for field in ("estimated_duration_min", "estimated_distance_km"):
                forced = _estimate_field(raw, field)
                if forced is not None:
                    operation[field] = forced
        new_date = operation.get("date")
        if new_date is not None and new_date != session.date and new_date < date.today():
            raise SessionChangeError("Une séance ne peut pas être déplacée à une date passée")
        after = copy.deepcopy(before)
        for field in ("date", "name", "description", "difficulty"):
            if field in operation:
                after[field] = operation[field]
        if "steps" in operation:
            after["steps"] = operation["steps"]
        if "pace_updates" in operation:
            for pace_update in operation["pace_updates"]:
                for step in after["steps"]:
                    if step.get("id") == pace_update["step_id"]:
                        step.update({
                            "target_type": TargetType.pace.value,
                            "target_low": pace_update["target_low"],
                            "target_high": pace_update["target_high"],
                        })
        if "steps" in operation or "pace_updates" in operation:
            estimated_duration, estimated_distance = estimate_from_step_dicts(
                _snapshot_steps_as_dicts(after["steps"])
            )
            operation.setdefault("estimated_duration_min", estimated_duration)
            operation.setdefault("estimated_distance_km", estimated_distance)
        for field in ("estimated_duration_min", "estimated_distance_km"):
            if field in operation:
                after[field] = operation[field]
        normalized.append(operation)
        preview_operations.append({"action": action, "before": before, "after": after})

    effective_dates: dict[date, list[dict[str, Any]]] = {}
    for operation in normalized:
        if operation["action"] == "delete":
            continue
        if operation["action"] == "create":
            target_date = operation["date"]
        else:
            target_date = operation.get("date")
            if target_date is None:
                session = db.get(Session, operation["session_id"])
                target_date = session.date if session is not None else None
        if target_date is not None:
            effective_dates.setdefault(target_date, []).append(operation)
    if any(len(items) > 1 for items in effective_dates.values()):
        raise SessionChangeError("Plusieurs opérations prévoient une séance le même jour")
    target_dates = set(effective_dates)
    if target_dates:
        existing = db.exec(
            select(Session)
            .where(Session.athlete_id == user.id)
            .where(Session.date.in_(target_dates))
        ).all()
        touched_ids = {operation.get("session_id") for operation in normalized}
        for session in existing:
            if session.id not in touched_ids:
                raise SessionChangeError(
                    f"Une autre séance existe déjà le {session.date.isoformat()} (id {session.id})"
                )

    return SessionChangePlan(
        operations=normalized,
        preview={"operation_count": len(normalized), "operations": preview_operations},
    )


def _replace_steps(db: DBSession, session: Session, steps: list[dict[str, Any]]) -> list[Step]:
    existing_ids = [
        step_id
        for step_id in db.exec(select(Step.id).where(Step.session_id == session.id)).all()
        if step_id is not None
    ]
    if existing_ids:
        db.exec(update(Step).where(Step.id.in_(existing_ids)).values(parent_repeat_id=None))
        db.exec(delete(Step).where(Step.id.in_(existing_ids)))
        db.flush()
    # Le DELETE en masse marque les anciennes étapes comme supprimées, mais la
    # collection session.steps déjà chargée les référence encore. Sans cette
    # expiration, le prochain db.add(session) cascade vers ces objets et lève
    # « Instance <Step> has been deleted » : c'était l'erreur interne
    # d'apply_session_changes dès qu'une opération remplaçait des étapes.
    db.expire(session, ["steps"])
    created: list[Step] = []
    parent_ids: dict[int, int] = {}
    for index, raw in enumerate(steps):
        step = Step(
            session_id=session.id,
            order=index + 1,
            parent_repeat_id=parent_ids.get(raw["parent_repeat_index"]),
            kind=raw["kind"],
            repeat_count=raw["repeat_count"],
            type=StepType(raw["type"]),
            label=raw["label"],
            duration_type=DurationType(raw["duration_type"]),
            duration_value=raw["duration_value"],
            target_type=TargetType(raw["target_type"]),
            target_low=raw["target_low"],
            target_high=raw["target_high"],
            notes=raw["notes"],
        )
        db.add(step)
        db.flush()
        created.append(step)
        if raw["kind"] == "repeat":
            parent_ids[index] = step.id
    return created


def apply_change_plan(db: DBSession, user: User, plan: SessionChangePlan) -> list[dict[str, Any]]:
    created: list[dict[str, Any]] = []
    deleted_ids: set[int] = set()
    for operation in plan.operations:
        action = operation["action"]
        if action == "create":
            session = Session(
                athlete_id=user.id,
                date=operation["date"],
                name=operation["name"],
                description=operation["description"] or "Créée via un assistant MCP.",
                difficulty=operation["difficulty"],
            )
            db.add(session)
            db.flush()
            steps = _replace_steps(db, session, operation["steps"])
            estimated_duration, estimated_distance = estimate_duration_and_distance(steps)
            session.estimated_duration_min = operation.get("estimated_duration_min", estimated_duration)
            session.estimated_distance_km = operation.get("estimated_distance_km", estimated_distance)
            db.add(session)
            created.append({"id": session.id, "date": session.date, "name": session.name})
            continue

        session = _editable_session(db, user, operation["session_id"])
        if action == "delete":
            deleted_ids.add(session.id)
            delete_sessions_safely(db, [session])
            continue
        if "date" in operation:
            session.date = operation["date"]
        if "name" in operation:
            session.name = operation["name"]
        if "description" in operation:
            session.description = operation["description"]
        if "difficulty" in operation:
            session.difficulty = operation["difficulty"]
        if "steps" in operation:
            _replace_steps(db, session, operation["steps"])
        if "pace_updates" in operation:
            step_ids = {item["step_id"] for item in operation["pace_updates"]}
            for step in db.exec(select(Step).where(Step.id.in_(step_ids))).all():
                update_item = next(item for item in operation["pace_updates"] if item["step_id"] == step.id)
                step.target_type = TargetType.pace
                step.target_low = update_item["target_low"]
                step.target_high = update_item["target_high"]
                db.add(step)
        if "steps" in operation or "pace_updates" in operation:
            db.flush()
            current_steps = db.exec(select(Step).where(Step.session_id == session.id)).all()
            estimated_duration, estimated_distance = estimate_duration_and_distance(list(current_steps))
            session.estimated_duration_min = estimated_duration
            session.estimated_distance_km = estimated_distance
        if "estimated_duration_min" in operation:
            session.estimated_duration_min = operation["estimated_duration_min"]
        if "estimated_distance_km" in operation:
            session.estimated_distance_km = operation["estimated_distance_km"]
        session.updated_at = datetime.now(timezone.utc)
        db.add(session)

    state = db.exec(select(TrainingPlanState).where(TrainingPlanState.user_id == user.id)).first()
    if state is not None and deleted_ids:
        current_ids = [item for item in json.loads(state.generated_session_ids_json or "[]") if int(item) not in deleted_ids]
        state.generated_session_ids_json = json.dumps(current_ids)
        db.add(state)
    db.commit()
    return created
