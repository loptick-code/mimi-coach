"""Bibliothèque de programmes exposée au MCP.

Lecture seule des modèles de ``training_plan_library`` et construction
d'opérations ``mcp_session_changes`` pour appliquer une partie d'un programme
au plan de l'athlète. Rien n'est écrit ici : l'écriture passe toujours par
une proposition validée ensuite par l'athlète.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from sqlmodel import Session as DBSession
from sqlmodel import select

from app.models import Session, StepType, TrainingProfile, User
from app.services.pace_profile import profile_paces
from app.services.training_paces import (
    PACE_LABELS,
    PACE_REFERENCE_PROFILE,
    REFERENCE_EF_SECONDS_PER_KM,
    calculate_pace_targets,
    scale_ef_range,
    seconds_to_pace,
)
from app.services.training_plan_library import PlanStep, PlanWorkout, get_plan

ROOT = Path(__file__).resolve().parents[2]
FORMAT_INSTRUCTIONS_PATH = ROOT / "docs" / "MI_COACH_LLM_INSTRUCTIONS.md"

# Référence EF commune aux plans 10 km et semi : 4:39-5:09/km.
REFERENCE_EF_RANGE = (REFERENCE_EF_SECONDS_PER_KM - 15, REFERENCE_EF_SECONDS_PER_KM + 15)
MAX_PROGRAM_OPERATIONS = 120


class ProgramLibraryError(ValueError):
    pass


@dataclass(frozen=True)
class ProgramInfo:
    id: str
    name: str
    target_distance: str
    distance_m: int
    race_pace_key: str
    name_prefix: str
    level: str
    source: str


PROGRAMS: dict[str, ProgramInfo] = {
    "10k": ProgramInfo(
        id="10k",
        name="10 km Campus Coach",
        target_distance="10 km",
        distance_m=10_000,
        race_pace_key="race_10k",
        name_prefix="10KM",
        level="Confirmé : référence 10 km en 3:22/km (33:40), EF 4:39-5:09/km",
        source="training_plans/sources/10km_campus_coach_13_weeks.md",
    ),
    "half": ProgramInfo(
        id="half",
        name="Semi-marathon Campus Coach",
        target_distance="semi",
        distance_m=21_100,
        race_pace_key="race_half",
        name_prefix="SEMI",
        level="Confirmé : référence semi en 3:33/km (1:14:52), EF 4:39-5:09/km",
        source="training_plans/sources/semi_marathon_campus_coach_15_weeks.md",
    ),
    "marathon": ProgramInfo(
        id="marathon",
        name="Marathon 16 semaines",
        target_distance="marathon",
        distance_m=42_195,
        race_pace_key="race_marathon",
        name_prefix="MARA",
        level="Confirmé : référence marathon en 4:08/km (2:54:30)",
        source="scripts/import_marathon_16w.py",
    ),
}
_PROGRAM_ALIASES = {
    "10km": "10k", "10 km": "10k", "10k": "10k",
    "semi": "half", "semi-marathon": "half", "half": "half", "21k": "half",
    "marathon": "marathon", "42k": "marathon",
}
_STEP_TYPES = {item.value for item in StepType}


def resolve_program_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProgramLibraryError("program_id est obligatoire (10k, half ou marathon)")
    key = _PROGRAM_ALIASES.get(value.strip().lower(), value.strip().lower())
    if key not in PROGRAMS:
        raise ProgramLibraryError(f"Programme inconnu : {value}. Utilise list_programs.")
    return key


def _sessions_per_week(workouts: list[PlanWorkout]) -> int:
    counts: dict[int, int] = {}
    for workout in workouts:
        counts[workout.week_number] = counts.get(workout.week_number, 0) + 1
    return max(counts.values()) if counts else 0


def list_programs() -> list[dict[str, Any]]:
    result = []
    for info in PROGRAMS.values():
        plan = get_plan(info.id)
        result.append(
            {
                "id": info.id,
                "name": info.name,
                "target_distance": info.target_distance,
                "distance_m": info.distance_m,
                "weeks": plan.weeks,
                "sessions_per_week": _sessions_per_week(plan.workouts),
                "sessions_per_week_options": [3, 4],
                "level": info.level,
                "reference_race_pace": seconds_to_pace(PACE_REFERENCE_PROFILE[info.race_pace_key]),
            }
        )
    return result


# --- Allures -----------------------------------------------------------------

def _parse_clock(value: str) -> int:
    parts = value.strip().split(":")
    if not 2 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        raise ProgramLibraryError(f"Format invalide : {value}. Utilise M:SS ou H:MM:SS")
    numbers = [int(part) for part in parts]
    if any(number >= 60 for number in numbers[1:]):
        raise ProgramLibraryError(f"Format invalide : {value}")
    seconds = 0
    for number in numbers:
        seconds = seconds * 60 + number
    return seconds


def _target_pace_seconds(info: ProgramInfo, target_pace: Any, target_time: Any) -> Optional[int]:
    if target_pace not in (None, ""):
        if not isinstance(target_pace, str):
            raise ProgramLibraryError("target_pace doit être une chaîne M:SS, par exemple 3:36")
        seconds = _parse_clock(re.sub(r"\s*/\s*km\s*$", "", target_pace, flags=re.IGNORECASE))
    elif target_time not in (None, ""):
        if not isinstance(target_time, str):
            raise ProgramLibraryError("target_time doit être une chaîne MM:SS ou H:MM:SS, par exemple 35:59")
        seconds = round(_parse_clock(target_time) / (info.distance_m / 1000))
    else:
        return None
    if not 150 <= seconds <= 600:
        raise ProgramLibraryError("L'allure cible doit être comprise entre 2:30 et 10:00/km")
    return seconds


def _json_dict(raw: Optional[str]) -> dict[str, int]:
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): int(value) for key, value in parsed.items() if isinstance(value, (int, float))}


@dataclass(frozen=True)
class PaceContext:
    mode: str
    ef_fast: int
    ef_slow: int
    targets: dict[str, int]
    source_factor: float
    explanation: str

    def payload(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "explanation": self.explanation,
            "ef": f"{seconds_to_pace(self.ef_fast)}-{seconds_to_pace(self.ef_slow)}/km",
            "targets": {
                PACE_LABELS.get(key, key): f"{seconds_to_pace(seconds)}/km"
                for key, seconds in self.targets.items()
            },
        }


def resolve_paces(
    program_id: str,
    *,
    target_pace: Any = None,
    target_time: Any = None,
    pace_mode: Any = None,
    profile: Optional[TrainingProfile] = None,
) -> PaceContext:
    """Choisit les allures : allure cible, profil de l'athlète, ou référence du plan."""
    info = PROGRAMS[program_id]
    plan = get_plan(program_id)
    target_seconds = _target_pace_seconds(info, target_pace, target_time)
    mode = pace_mode or ("target" if target_seconds else ("profile" if profile and profile.ef_fast_sec_per_km else "reference"))
    if mode not in ("target", "profile", "reference"):
        raise ProgramLibraryError("pace_mode doit valoir target, profile ou reference")

    if mode == "target":
        if target_seconds is None:
            raise ProgramLibraryError("pace_mode=target exige target_pace ou target_time")
        reference_race = PACE_REFERENCE_PROFILE[info.race_pace_key]
        factor = target_seconds / reference_race
        targets = {key: int(round(seconds * factor)) for key, seconds in PACE_REFERENCE_PROFILE.items()}
        targets[info.race_pace_key] = target_seconds
        ef_fast, ef_slow = scale_ef_range(*REFERENCE_EF_RANGE, factor)
        explanation = (
            f"Allure cible {info.target_distance} {seconds_to_pace(target_seconds)}/km. "
            f"Facteur = cible / référence du plan ({seconds_to_pace(reference_race)}/km) = {factor:.3f}, "
            "appliqué à toutes les allures de référence (S60, S30, VMA, tempo, sweet spot, EF...)."
        )
    elif mode == "profile":
        if profile is None or not profile.ef_fast_sec_per_km or not profile.ef_slow_sec_per_km:
            raise ProgramLibraryError("Le profil n'a pas de plage EF : donne target_pace ou utilise pace_mode=reference")
        ef_fast, ef_slow = profile.ef_fast_sec_per_km, profile.ef_slow_sec_per_km
        targets = calculate_pace_targets(program_id, ef_fast, ef_slow)
        # Même source que la propagation des allures (pace_profile) : les
        # zones personnalisées du profil priment sur le calcul depuis l'EF.
        targets.update({key: value for key, value in profile_paces(profile).items() if key in targets})
        explanation = (
            "Allures du profil de l'athlète : EF du profil, allures personnalisées du profil, "
            "sinon allures de référence × (milieu EF profil / 4:54)."
        )
    else:
        ef_fast, ef_slow = REFERENCE_EF_RANGE
        targets = dict(PACE_REFERENCE_PROFILE)
        explanation = "Allures de référence du plan source, sans adaptation."

    source_factor = ((ef_fast + ef_slow) / 2) / plan.reference_ef_seconds
    return PaceContext(mode, ef_fast, ef_slow, targets, source_factor, explanation)


# --- Étapes ------------------------------------------------------------------

def _speed(seconds_per_km: Optional[float]) -> Optional[float]:
    if not seconds_per_km:
        return None
    return round(1000 / seconds_per_km, 3)


def _step_paces(step: PlanStep, paces: PaceContext) -> tuple[Optional[int], Optional[int]]:
    if step.target_key == "ef":
        return paces.ef_fast, paces.ef_slow
    if step.target_key in paces.targets:
        value = paces.targets[step.target_key]
        return value, value
    if step.source_pace_fast is not None:
        fast = round(step.source_pace_fast * paces.source_factor)
        slow = round((step.source_pace_slow or step.source_pace_fast) * paces.source_factor)
        return min(fast, slow), max(fast, slow)
    return None, None


def _flat_step(step: PlanStep, paces: PaceContext, parent_index: Optional[int]) -> dict[str, Any]:
    if step.distance_m is not None:
        duration_type, duration_value = "distance", float(step.distance_m)
    elif step.duration_seconds is not None:
        duration_type, duration_value = "time", float(step.duration_seconds)
    else:
        duration_type, duration_value = "lap_button", None
    fast, slow = _step_paces(step, paces)
    item: dict[str, Any] = {
        "kind": "step",
        "type": step.step_type if step.step_type in _STEP_TYPES else "other",
        "label": (step.label or "")[:120],
        "duration_type": duration_type,
        "duration_value": duration_value,
        "target_type": "pace" if fast else "no_target",
        "target_low": _speed(slow) if fast else None,
        "target_high": _speed(fast) if fast else None,
        "repeat_count": None,
        "parent_repeat_index": parent_index,
        "notes": None,
    }
    return item


def flatten_steps(
    steps: list[PlanStep],
    paces: PaceContext,
    *,
    race_pace_key: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Convertit l'arbre PlanStep au format à plat de get_my_training_plan.

    ``race_pace_key`` : pour la course finale, l'étape sans cible reçoit
    l'allure de course (ex. allure 10 km).
    """
    if race_pace_key is not None:
        steps = [
            PlanStep(**{**step.__dict__, "target_key": race_pace_key})
            if step.target_key is None and step.source_pace_fast is None and not step.children
            else step
            for step in steps
        ]
    result: list[dict[str, Any]] = []
    for step in steps:
        if step.children:
            count = step.repeat_count or 1
            if count >= 2:
                parent_index = len(result)
                result.append({
                    "kind": "repeat", "type": "interval", "label": (step.label or "Répétition")[:120],
                    "duration_type": "time", "duration_value": None, "target_type": "no_target",
                    "target_low": None, "target_high": None, "repeat_count": count,
                    "parent_repeat_index": None, "notes": None,
                })
                result.extend(_flat_step(child, paces, parent_index) for child in step.children)
            else:
                result.extend(_flat_step(child, paces, None) for child in step.children)
        else:
            result.append(_flat_step(step, paces, None))
    return result


def _pace_text(step: dict[str, Any]) -> Optional[str]:
    if step["target_type"] != "pace":
        return None
    fast = seconds_to_pace(round(1000 / step["target_high"]))
    slow = seconds_to_pace(round(1000 / step["target_low"]))
    return f"{fast}/km" if fast == slow else f"{fast}-{slow}/km"


def _is_final_race(program_id: str, workout: PlanWorkout) -> bool:
    plan = get_plan(program_id)
    if workout.week_number != plan.weeks or len(workout.steps) != 1:
        return False
    step = workout.steps[0]
    return step.distance_m is not None and abs(step.distance_m - plan.race_distance_m) < 1


def _race_key(program_id: str, workout: PlanWorkout) -> Optional[str]:
    return PROGRAMS[program_id].race_pace_key if _is_final_race(program_id, workout) else None


def _selected_workouts(program_id: str, from_week: int, to_week: int, sessions_per_week: int) -> list[PlanWorkout]:
    plan = get_plan(program_id)
    return [
        workout
        for workout in plan.workouts
        if from_week <= workout.week_number <= to_week
        and not (sessions_per_week == 3 and workout.session_number == 3)
    ]


def _week_range(program_id: str, from_week: Any, to_week: Any) -> tuple[int, int]:
    weeks = get_plan(program_id).weeks
    start = 1 if from_week in (None, "") else from_week
    end = weeks if to_week in (None, "") else to_week
    for name, value in (("from_week", start), ("to_week", end)):
        if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= weeks:
            raise ProgramLibraryError(f"{name} doit être un entier entre 1 et {weeks}")
    if start > end:
        raise ProgramLibraryError("from_week doit être inférieur ou égal à to_week")
    return start, end


def get_program(
    program_id: str,
    *,
    from_week: Any = None,
    to_week: Any = None,
    target_pace: Any = None,
    target_time: Any = None,
    pace_mode: Any = None,
    profile: Optional[TrainingProfile] = None,
) -> dict[str, Any]:
    info = PROGRAMS[program_id]
    plan = get_plan(program_id)
    start, end = _week_range(program_id, from_week, to_week)
    paces = resolve_paces(program_id, target_pace=target_pace, target_time=target_time, pace_mode=pace_mode, profile=profile)
    weeks: dict[int, list[dict[str, Any]]] = {}
    for workout in _selected_workouts(program_id, start, end, 4):
        steps = flatten_steps(workout.steps, paces, race_pace_key=_race_key(program_id, workout))
        for step in steps:
            step["pace"] = _pace_text(step)
        weeks.setdefault(workout.week_number, []).append(
            {
                "program_session_id": f"{program_id}-w{workout.week_number}-s{workout.session_number}",
                "week": workout.week_number,
                "session_number": workout.session_number,
                "day_offset_from_monday": workout.day_offset,
                "name": workout.name,
                "description": workout.description,
                "difficulty": max(1, min(4, workout.difficulty)),
                "is_race": _is_final_race(program_id, workout),
                "estimated_duration_min": workout.estimated_duration_min,
                "estimated_distance_km": workout.estimated_distance_km,
                "steps": steps,
            }
        )
    return {
        "id": info.id,
        "name": info.name,
        "target_distance": info.target_distance,
        "weeks": plan.weeks,
        "sessions_per_week": _sessions_per_week(plan.workouts),
        "level": info.level,
        "selected_weeks": [start, end],
        "units": "duration_value en secondes (time) ou mètres (distance) ; target_low = borne lente et target_high = borne rapide, en m/s.",
        "paces": paces.payload(),
        "notes": [
            "Les séances 1 et 3 du plan 10 km sont des EF de durée conservative (la source ne les détaille pas).",
            "En mode 3 séances par semaine, la séance 3 est retirée.",
        ] if program_id == "10k" else ["En mode 3 séances par semaine, la séance 3 est retirée."],
        "program": [{"week": week, "sessions": sessions} for week, sessions in sorted(weeks.items())],
    }


# --- Application à un plan existant ------------------------------------------

def _int_list(value: Any, name: str) -> list[int]:
    if not isinstance(value, list) or not all(isinstance(item, int) and not isinstance(item, bool) for item in value):
        raise ProgramLibraryError(f"{name} doit être une liste d'entiers")
    return value


def _date_arg(value: Any, name: str) -> Optional[date]:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ProgramLibraryError(f"{name} doit être une date ISO AAAA-MM-JJ")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ProgramLibraryError(f"{name} doit être une date ISO AAAA-MM-JJ") from exc


def _sessions_to_replace(db: DBSession, user: User, arguments: dict[str, Any]) -> list[Session]:
    query = select(Session).where(Session.athlete_id == user.id)
    ids = arguments.get("replace_session_ids")
    id_from, id_to = arguments.get("replace_from_session_id"), arguments.get("replace_to_session_id")
    date_from = _date_arg(arguments.get("replace_from_date"), "replace_from_date")
    date_to = _date_arg(arguments.get("replace_to_date"), "replace_to_date")
    if ids not in (None, []):
        ids = _int_list(ids, "replace_session_ids")
        sessions = list(db.exec(query.where(Session.id.in_(ids))).all())
        missing = sorted(set(ids) - {session.id for session in sessions})
        if missing:
            raise ProgramLibraryError(f"Séances introuvables : {', '.join(map(str, missing))}")
    elif id_from is not None or id_to is not None:
        if not all(isinstance(value, int) and not isinstance(value, bool) for value in (id_from, id_to)):
            raise ProgramLibraryError("replace_from_session_id et replace_to_session_id doivent être deux entiers")
        if id_from > id_to:
            raise ProgramLibraryError("replace_from_session_id doit être inférieur ou égal à replace_to_session_id")
        sessions = list(db.exec(query.where(Session.id >= id_from).where(Session.id <= id_to)).all())
    elif date_from is not None or date_to is not None:
        if date_from is None or date_to is None or date_from > date_to:
            raise ProgramLibraryError("replace_from_date et replace_to_date doivent former une plage valide")
        sessions = list(db.exec(query.where(Session.date >= date_from).where(Session.date <= date_to)).all())
    else:
        return []
    return sorted(sessions, key=lambda session: (session.date, session.id))


def _schedule_dates(
    program_id: str,
    workouts: list[PlanWorkout],
    race_date: Optional[date],
    start_date: Optional[date],
    from_week: int,
) -> list[date]:
    plan = get_plan(program_id)
    if race_date is not None:
        final_monday = race_date - timedelta(days=race_date.weekday())
        first_monday = final_monday - timedelta(weeks=plan.weeks - 1)
        return [
            race_date if _is_final_race(program_id, workout)
            else first_monday + timedelta(weeks=workout.week_number - 1, days=workout.day_offset)
            for workout in workouts
        ]
    if start_date is None:
        raise ProgramLibraryError("Indique race_date ou start_date")
    monday = start_date - timedelta(days=start_date.weekday())
    return [
        monday + timedelta(weeks=workout.week_number - from_week, days=workout.day_offset)
        for workout in workouts
    ]


def build_program_operations(
    db: DBSession,
    user: User,
    profile: Optional[TrainingProfile],
    arguments: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Construit les opérations create/update/delete appliquant une partie d'un programme.

    Les séances remplacées sont reprises dans l'ordre chronologique : la
    première séance remplacée reçoit la première séance du programme, etc.
    Les ids existants sont conservés. Les séances du programme en trop sont
    créées, les séances remplacées en trop sont supprimées.
    """
    program_id = resolve_program_id(arguments.get("program_id"))
    info = PROGRAMS[program_id]
    plan = get_plan(program_id)
    start, end = _week_range(program_id, arguments.get("from_week"), arguments.get("to_week"))
    sessions_per_week = arguments.get("sessions_per_week")
    if sessions_per_week in (None, ""):
        sessions_per_week = profile.sessions_per_week if profile and profile.sessions_per_week in (3, 4) else 4
    if sessions_per_week not in (3, 4):
        raise ProgramLibraryError("sessions_per_week doit valoir 3 ou 4")
    race_date = _date_arg(arguments.get("race_date"), "race_date")
    start_date = _date_arg(arguments.get("start_date"), "start_date")
    if race_date and start_date:
        raise ProgramLibraryError("Indique race_date ou start_date, pas les deux")
    paces = resolve_paces(
        program_id,
        target_pace=arguments.get("target_pace"),
        target_time=arguments.get("target_time"),
        pace_mode=arguments.get("pace_mode"),
        profile=profile,
    )
    workouts = _selected_workouts(program_id, start, end, sessions_per_week)
    dates = _schedule_dates(program_id, workouts, race_date, start_date, start)
    replaced = _sessions_to_replace(db, user, arguments)

    operations: list[dict[str, Any]] = []
    mapping: list[dict[str, Any]] = []
    for index, (workout, workout_date) in enumerate(zip(workouts, dates)):
        name = f"{info.name_prefix}-S{workout.week_number}-{workout.session_number} · {workout.name}"[:100]
        description = (
            f"Programme {info.name}, semaine {workout.week_number}/{plan.weeks}, séance {workout.session_number}. "
            f"{workout.description}"
        )[:2000]
        fields = {
            "date": workout_date.isoformat(),
            "name": name,
            "description": description,
            "difficulty": max(1, min(4, workout.difficulty)),
            "steps": flatten_steps(workout.steps, paces, race_pace_key=_race_key(program_id, workout)),
        }
        if index < len(replaced):
            operations.append({"action": "update", "session_id": replaced[index].id, **fields})
            mapping.append({"program_session": name, "date": fields["date"], "replaces_session_id": replaced[index].id,
                            "previous": {"date": replaced[index].date, "name": replaced[index].name}})
        else:
            operations.append({"action": "create", **fields})
            mapping.append({"program_session": name, "date": fields["date"], "replaces_session_id": None})
    for session in replaced[len(workouts):]:
        operations.append({"action": "delete", "session_id": session.id})
        mapping.append({"program_session": None, "deletes_session_id": session.id,
                        "previous": {"date": session.date, "name": session.name}})
    if not operations:
        raise ProgramLibraryError("Aucune séance à appliquer")
    if len(operations) > MAX_PROGRAM_OPERATIONS:
        raise ProgramLibraryError(f"Trop d'opérations ({len(operations)}), limite {MAX_PROGRAM_OPERATIONS}. Réduis la plage de semaines.")
    summary = {
        "program_id": program_id,
        "weeks": [start, end],
        "sessions_per_week": sessions_per_week,
        "program_sessions": len(workouts),
        "replaced_sessions": len(replaced),
        "updates": sum(1 for op in operations if op["action"] == "update"),
        "creates": sum(1 for op in operations if op["action"] == "create"),
        "deletes": sum(1 for op in operations if op["action"] == "delete"),
        "first_date": min(dates).isoformat() if dates else None,
        "last_date": max(dates).isoformat() if dates else None,
        "paces": paces.payload(),
        "mapping": mapping,
    }
    return operations, summary


def format_instructions() -> dict[str, Any]:
    return {
        "marker": "<!-- MI_COACH_PROGRAM_VERSION: 1 -->",
        "markdown_instructions": FORMAT_INSTRUCTIONS_PATH.read_text(encoding="utf-8"),
        "usage": "Envoie le Markdown complet à preview_program_change (paramètre markdown), puis apply_program_change avec le proposal_id.",
    }
