"""Contexte coach exposé au MCP : guide de fonctionnement et séances types.

Tout est dérivé des programmes de l'appli (training_plan_library et sources
Markdown) et du profil de l'athlète : rien n'est inventé ici. Le texte
statique vit dans docs/MI_COACH_MCP_GUIDE.md pour rester lisible et
modifiable sans toucher au code.
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path
from typing import Any, Optional

from app.models import TrainingProfile
from app.services.mcp_program_library import (
    PROGRAMS,
    ProgramLibraryError,
    _race_key,
    flatten_steps,
    resolve_paces,
    resolve_program_id,
)
from app.services.mcp_session_changes import estimate_from_step_dicts
from app.services.training_paces import PACE_LABELS, PACE_REFERENCE_PROFILE, seconds_to_pace
from app.services.training_plan_library import DAY_BY_SESSION, PlanWorkout, get_plan

ROOT = Path(__file__).resolve().parents[2]
GUIDE_PATH = ROOT / "docs" / "MI_COACH_MCP_GUIDE.md"
_SOURCE_SECTIONS = ("Repères d’intégration", "Consignes générales", "Synthèse de la progression", "Repères de progression")
_WEEKDAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MAX_TEMPLATES_WITH_STEPS = 12


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", text.lower()).strip()


def guide_markdown() -> str:
    return GUIDE_PATH.read_text(encoding="utf-8")


def connection_instructions() -> str:
    """Instructions envoyées à l'IA dès l'initialisation MCP (section dédiée du guide)."""
    text = guide_markdown()
    match = re.search(r"<!-- INSTRUCTIONS:START -->\n(.*?)\n<!-- INSTRUCTIONS:END -->", text, re.S)
    return match.group(1).strip() if match else text[:4000]


def _source_guidance(program_id: str) -> list[str]:
    """Puces des sections de consignes et de progression du fichier source."""
    source = ROOT / PROGRAMS[program_id].source
    if source.suffix != ".md" or not source.exists():
        return []
    bullets: list[str] = []
    current: Optional[str] = None
    for line in source.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            continue
        if current and any(current.startswith(title) for title in _SOURCE_SECTIONS) and line.startswith("- "):
            bullets.append(line[2:].replace("**", "").strip())
    return bullets


def _week_volumes(workouts: list[PlanWorkout]) -> list[dict[str, Any]]:
    weeks: dict[int, dict[str, float]] = {}
    for workout in workouts:
        week = weeks.setdefault(workout.week_number, {"minutes": 0, "km": 0.0})
        week["minutes"] += workout.estimated_duration_min or 0
        week["km"] += workout.estimated_distance_km or 0
    return [
        {"week": week, "minutes": int(values["minutes"]), "km": round(values["km"], 1)}
        for week, values in sorted(weeks.items())
    ]


def _weekly_structure(program_id: str) -> list[dict[str, Any]]:
    plan = get_plan(program_id)
    titles: dict[int, dict[str, int]] = {}
    for workout in plan.workouts:
        titles.setdefault(workout.session_number, {})
        titles[workout.session_number][workout.name] = titles[workout.session_number].get(workout.name, 0) + 1
    return [
        {
            "session": number,
            "default_day": _WEEKDAYS[DAY_BY_SESSION.get(number, number - 1)],
            "usual_contents": [name for name, _ in sorted(counts.items(), key=lambda item: -item[1])[:5]],
        }
        for number, counts in sorted(titles.items())
    ]


def athlete_zones(profile: Optional[TrainingProfile], program_id: str = "10k") -> dict[str, Any]:
    paces = resolve_paces(program_id, profile=profile)
    zones = {"EF": f"{seconds_to_pace(paces.ef_fast)}-{seconds_to_pace(paces.ef_slow)}/km"}
    zones.update({PACE_LABELS.get(key, key): f"{seconds_to_pace(value)}/km" for key, value in paces.targets.items()})
    return {"source": paces.mode, "explanation": paces.explanation, "zones": zones}


def coaching_guide(profile: Optional[TrainingProfile]) -> dict[str, Any]:
    programs = []
    for program_id, info in PROGRAMS.items():
        plan = get_plan(program_id)
        programs.append(
            {
                "id": program_id,
                "name": info.name,
                "target_distance": info.target_distance,
                "weeks": plan.weeks,
                "level": info.level,
                "weekly_structure": _weekly_structure(program_id),
                "weekly_volume": _week_volumes(plan.workouts),
                "guidance": _source_guidance(program_id),
                "reference_race_pace": f"{seconds_to_pace(PACE_REFERENCE_PROFILE[info.race_pace_key])}/km",
            }
        )
    return {
        "how_mi_coach_works": guide_markdown(),
        "athlete_paces": athlete_zones(profile),
        "programs": programs,
        "next_steps": [
            "get_session_templates pour des séances types prêtes à l'emploi (étapes aux allures de l'athlète).",
            "get_program pour le contenu complet d'un programme, preview_apply_program pour en appliquer une partie.",
        ],
    }


def _session_category(workout: PlanWorkout) -> str:
    return workout.name.strip()


def _phase(workout: PlanWorkout, weeks: int) -> str:
    if workout.week_number == weeks:
        return "semaine de course"
    position = workout.week_number / weeks
    if position <= 1 / 3:
        return "début de programme"
    if position <= 2 / 3:
        return "milieu de programme"
    return "fin de programme"


def session_templates(
    profile: Optional[TrainingProfile],
    *,
    program_id: Any = None,
    session_type: Any = None,
    template_id: Any = None,
    week: Any = None,
    include_steps: Any = None,
) -> dict[str, Any]:
    """Catalogue des séances types des programmes, filtrable.

    Sans filtre : le catalogue résumé (types de séance, où ils apparaissent).
    Avec filtre : les séances correspondantes, étapes converties aux allures
    de l'athlète et directement utilisables dans preview_session_changes.
    """
    program_ids = [resolve_program_id(program_id)] if program_id not in (None, "") else list(PROGRAMS)
    if template_id not in (None, ""):
        match = re.fullmatch(r"(\w+)-w(\d+)-s(\d+)", str(template_id))
        if not match:
            raise ProgramLibraryError("template_id invalide : format attendu 10k-w10-s2")
        program_ids = [resolve_program_id(match.group(1))]
    wanted_type = _norm(session_type) if isinstance(session_type, str) and session_type.strip() else None
    if week not in (None, "") and (not isinstance(week, int) or isinstance(week, bool) or week < 1):
        raise ProgramLibraryError("week doit être un entier positif")

    filtered = any(value not in (None, "") for value in (session_type, template_id, week, program_id))
    if not filtered:
        catalog: dict[str, dict[str, Any]] = {}
        for pid in program_ids:
            plan = get_plan(pid)
            for workout in plan.workouts:
                category = _session_category(workout)
                # « Sortie longue & active » et « Sortie Longue & Active » : même type.
                entry = catalog.setdefault(_norm(category), {"session_type": category, "occurrences": 0, "programs": {}, "example": None})
                entry["occurrences"] += 1
                entry["programs"].setdefault(pid, []).append(workout.week_number)
                if entry["example"] is None:
                    entry["example"] = {"template_id": f"{pid}-w{workout.week_number}-s{workout.session_number}", "description": workout.description}
        return {
            "usage": "Filtre par program_id, session_type, week ou template_id pour obtenir les étapes aux allures de l'athlète.",
            "session_types": sorted(catalog.values(), key=lambda item: -item["occurrences"]),
        }

    templates: list[dict[str, Any]] = []
    for pid in program_ids:
        plan = get_plan(pid)
        for workout in plan.workouts:
            tid = f"{pid}-w{workout.week_number}-s{workout.session_number}"
            if template_id not in (None, "") and tid != str(template_id):
                continue
            if wanted_type and wanted_type not in _norm(workout.name) and wanted_type not in _norm(workout.description):
                continue
            if week not in (None, "") and workout.week_number != week:
                continue
            templates.append({"program_id": pid, "workout": workout, "weeks": plan.weeks, "template_id": tid})
    if not templates:
        raise ProgramLibraryError("Aucune séance type ne correspond. Appelle get_session_templates sans filtre pour voir le catalogue.")

    with_steps = include_steps if isinstance(include_steps, bool) else len(templates) <= MAX_TEMPLATES_WITH_STEPS
    if with_steps and len(templates) > MAX_TEMPLATES_WITH_STEPS:
        raise ProgramLibraryError(f"{len(templates)} séances : précise le filtre (au plus {MAX_TEMPLATES_WITH_STEPS} avec étapes).")
    result = []
    pace_cache: dict[str, Any] = {}
    for item in templates:
        workout, pid = item["workout"], item["program_id"]
        entry: dict[str, Any] = {
            "template_id": item["template_id"],
            "program_id": pid,
            "week": workout.week_number,
            "weeks": item["weeks"],
            "phase": _phase(workout, item["weeks"]),
            "session_number": workout.session_number,
            "session_type": _session_category(workout),
            "description": workout.description,
            "difficulty": max(1, min(4, workout.difficulty)),
        }
        if with_steps:
            paces = pace_cache.setdefault(pid, resolve_paces(pid, profile=profile))
            steps = flatten_steps(workout.steps, paces, race_pace_key=_race_key(pid, workout))
            duration, distance = estimate_from_step_dicts(steps)
            entry.update({"steps": steps, "estimated_duration_min": duration, "estimated_distance_km": distance})
        result.append(entry)
    return {
        "paces": pace_cache[next(iter(pace_cache))].payload() if pace_cache else None,
        "usage": "Les étapes sont au format de preview_session_changes (create/update, champ steps). Adapte durée et volume à l'athlète avant de proposer.",
        "templates": result,
    }
