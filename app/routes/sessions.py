"""Routes d'affichage et de CRUD des seances."""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlmodel import Session as DBSession
from sqlmodel import select

from app.auth import current_user, require_user
from app.db import get_session
from app.models import (
    FEEDBACK_DELTA,
    DurationType,
    Session,
    SessionFeedback,
    Step,
    StepType,
    TargetType,
    TrainingProfile,
    User,
)
from app.services import garmin_client
from app.services.session_cleanup import delete_sessions_safely
from app.services.workout_builder import (
    estimate_duration_and_distance,
    pace_str_to_min_per_km,
    pace_min_per_km_to_m_per_s,
)
from app.services.training_paces import PACE_LABELS, calculate_pace_targets, scale_ef_range, seconds_to_pace
from app.templates import templates

router = APIRouter()

_PLAN_PREFIX_RE = re.compile(r"^(?:Semaine\s+(?P<week_long>\d+)|S(?P<week_short>\d+))\s*·\s*(?P<rest>.*)$", re.IGNORECASE)
_SESSION_NUMBER_RE = re.compile(r"^Séance\s+(?P<number>[1-6])\b", re.IGNORECASE)
_DAY_TO_SESSION = {0: 1, 1: 2, 2: 3, 6: 4}
_TARGET_LABELS = {"ef": "EF", **PACE_LABELS}


def _pace_options(profile: TrainingProfile | None) -> list[dict[str, str]]:
    """Construit les cibles proposées dans le formulaire depuis le profil.

    Les allures enregistrées dans le profil (y compris celles réglées à la
    main) priment sur le calcul automatique depuis l'EF.
    """
    targets: dict[str, int] = {}
    if profile is not None and profile.ef_fast_sec_per_km and profile.ef_slow_sec_per_km:
        try:
            targets = calculate_pace_targets(
                profile.goal,
                profile.ef_fast_sec_per_km,
                profile.ef_slow_sec_per_km,
            )
        except ValueError:
            targets = {}
    if profile is not None:
        try:
            stored = json.loads(profile.pace_targets_json or "{}")
        except (TypeError, json.JSONDecodeError):
            stored = {}
        if isinstance(stored, dict):
            for key, value in stored.items():
                if key in PACE_LABELS and isinstance(value, (int, float)) and value > 0:
                    targets[key] = int(value)

    options = [{"key": "no_target", "label": "Sans cible", "fast": "", "slow": ""}]
    if profile is not None and profile.ef_fast_sec_per_km and profile.ef_slow_sec_per_km:
        options.append({
            "key": "ef",
            "label": "EF",
            "fast": seconds_to_pace(profile.ef_fast_sec_per_km),
            "slow": seconds_to_pace(profile.ef_slow_sec_per_km),
        })
    for key, label in PACE_LABELS.items():
        value = targets.get(key)
        options.append({
            "key": key,
            "label": label,
            "fast": seconds_to_pace(value),
            "slow": seconds_to_pace(value),
        })
    # Cible libre : conserve une allure définie par l'agent ou saisie à la main.
    options.append({"key": "custom", "label": "Personnalisée", "fast": "", "slow": ""})
    return options


def _target_key_from_label(label: str | None) -> str:
    normalized = unicodedata.normalize("NFKD", label or "").encode("ascii", "ignore").decode("ascii").lower()
    if normalized == "ef":
        return "ef"
    for key, target_label in PACE_LABELS.items():
        expected = unicodedata.normalize("NFKD", target_label).encode("ascii", "ignore").decode("ascii").lower()
        if normalized == expected:
            return key
    return "no_target"


def _normalize_manual_step(raw_type: object, raw_label: object) -> tuple[StepType, str | None]:
    """Conserve les mêmes conventions que les plans et l'import texte."""
    step_type = _safe_enum(StepType, raw_type, StepType.interval)
    label = str(raw_label or "").strip()[:50] or None
    normalized = unicodedata.normalize("NFKD", label or "").encode("ascii", "ignore").decode("ascii").lower()
    if step_type in (StepType.warmup, StepType.cooldown) or re.search(
        r"\b(?:echauffement|warm ?up|retour au calme|cool ?down)\b", normalized
    ):
        return StepType.other, "EF"
    if re.search(r"\b(?:rapide|sprint|lignes droites|aux sensations|effort libre)\b", normalized):
        return StepType.interval, "Sprint"
    return step_type, label


def _session_display_meta(sessions: list[Session]) -> dict[int, dict[str, object]]:
    """Normalise les anciens noms S13 et les nouveaux noms Semaine 13."""
    metadata: dict[int, dict[str, object]] = {}
    for session in sessions:
        raw_name = (session.name or "Séance").strip()
        match = _PLAN_PREFIX_RE.match(raw_name)
        plan_week = None
        rest = raw_name
        if match:
            plan_week = int(match.group("week_long") or match.group("week_short"))
            rest = (match.group("rest") or "").strip()

        number_match = _SESSION_NUMBER_RE.match(rest)
        if number_match:
            session_number = int(number_match.group("number"))
            title = rest[number_match.end():].lstrip(" ·:-") or rest
        else:
            session_number = _DAY_TO_SESSION.get(session.date.weekday())
            title = rest

        normalized = unicodedata.normalize("NFKD", raw_name).encode("ascii", "ignore").decode("ascii").lower()
        is_race = bool(re.search(r"\b(?:course|competition|marathon|semi[- ]marathon|10\s*km)\b", normalized))
        if is_race:
            label = "Course"
        elif plan_week is not None and session_number is not None:
            label = f"Semaine {plan_week} · Séance {session_number}"
        elif session_number is not None:
            label = f"Séance {session_number}"
        else:
            label = "Séance"

        metadata[session.id] = {
            "label": label,
            "title": title,
            "plan_week": plan_week,
            "session_number": session_number,
            "is_race": is_race,
        }
    return metadata


def _update_current_profile_from_feedback(
    profile: TrainingProfile | None,
    old_feedback: SessionFeedback | None,
    new_feedback: SessionFeedback,
) -> None:
    """Met à jour l'EF visible et les allures auto sans toucher aux valeurs manuelles."""
    if profile is None or profile.ef_fast_sec_per_km is None or profile.ef_slow_sec_per_km is None:
        return

    fast = profile.ef_fast_sec_per_km
    slow = profile.ef_slow_sec_per_km
    if old_feedback is not None and FEEDBACK_DELTA[old_feedback]:
        fast, slow = scale_ef_range(fast, slow, 1 / (1 + FEEDBACK_DELTA[old_feedback] / 100))
    if FEEDBACK_DELTA[new_feedback]:
        fast, slow = scale_ef_range(fast, slow, 1 + FEEDBACK_DELTA[new_feedback] / 100)

    profile.ef_fast_sec_per_km = fast
    profile.ef_slow_sec_per_km = slow
    try:
        manual_keys = set(json.loads(profile.manual_paces_json or "[]"))
    except json.JSONDecodeError:
        manual_keys = set()
    try:
        targets = json.loads(profile.pace_targets_json or "{}")
    except json.JSONDecodeError:
        targets = {}
    auto_targets = calculate_pace_targets(profile.goal, fast, slow)
    targets.update({key: value for key, value in auto_targets.items() if key not in manual_keys})
    profile.pace_targets_json = json.dumps(targets, ensure_ascii=False)


def _week_bounds(reference: date) -> tuple[date, date]:
    """Retourne (lundi, dimanche) de la semaine contenant `reference`."""
    monday = reference - timedelta(days=reference.weekday())
    sunday = monday + timedelta(days=6)
    return monday, sunday


@router.get("/")
async def home(
    request: Request,
    week: Optional[str] = None,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    """Vue 'Cette semaine' (par defaut) - liste des seances."""
    profile = db.exec(
        select(TrainingProfile).where(TrainingProfile.user_id == user.id)
    ).first()
    if (
        profile is None
        or profile.race_date is None
        or profile.ef_fast_sec_per_km is None
        or profile.ef_slow_sec_per_km is None
    ):
        return RedirectResponse(url="/onboarding", status_code=303)

    today = date.today()
    if week:
        try:
            today = date.fromisoformat(week)
        except ValueError:
            pass
    monday, sunday = _week_bounds(today)

    athlete = user

    sessions = db.exec(
        select(Session)
        .where(Session.athlete_id == athlete.id)
        .where(Session.date >= monday)
        .where(Session.date <= sunday)
        .order_by(Session.date)
    ).all()

    total_duration = sum((s.estimated_duration_min or 0) for s in sessions)
    total_distance = sum((s.estimated_distance_km or 0) for s in sessions)

    # Progression : ce qui est fait (séance validée par l'athlète)
    done_sessions = [s for s in sessions if s.feedback is not None]
    done_count = len(done_sessions)
    done_duration = sum((s.estimated_duration_min or 0) for s in done_sessions)
    done_distance = sum((s.estimated_distance_km or 0) for s in done_sessions)

    prev_week = (monday - timedelta(days=7)).isoformat()
    next_week = (monday + timedelta(days=7)).isoformat()

    return templates.TemplateResponse(
        request,
        "week.html",
        {
            "user": user,
            "athlete": athlete,
            "monday": monday,
            "sunday": sunday,
            "sessions": sessions,
            "session_meta": _session_display_meta(sessions),
            "total_count": len(sessions),
            "total_duration": total_duration,
            "total_distance": total_distance,
            "done_count": done_count,
            "done_duration": done_duration,
            "done_distance": done_distance,
            "prev_week": prev_week,
            "next_week": next_week,
            "is_current_week": monday <= date.today() <= sunday,
        },
    )


@router.get("/stats")
async def stats(
    request: Request,
    period: str = "month",
    year: Optional[int] = None,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    """Stats masquees pour le moment - redirige vers la page d'accueil."""
    return RedirectResponse(url="/", status_code=303)
    # Code original conserve ci-dessous, reactivable en supprimant le return ci-dessus.
    today = date.today()
    athlete = user

    if period not in ("month", "year", "all"):
        period = "month"
    target_year = year or today.year

    # Bornes du periode + label affichable
    if period == "month":
        start = today.replace(day=1)
        if start.month == 12:
            end = date(start.year + 1, 1, 1) - timedelta(days=1)
        else:
            end = date(start.year, start.month + 1, 1) - timedelta(days=1)
        period_label = today.strftime("%B %Y")
    elif period == "year":
        start = date(target_year, 1, 1)
        end = date(target_year, 12, 31)
        period_label = str(target_year)
    else:  # all
        start = date(2000, 1, 1)
        end = date(2100, 1, 1)
        period_label = "Tout"

    sessions = db.exec(
        select(Session)
        .where(Session.athlete_id == athlete.id)
        .where(Session.date >= start)
        .where(Session.date <= end)
        .order_by(Session.date)
    ).all()

    # Totaux planifies (toutes les seances du periode)
    planned_count = len(sessions)
    planned_duration_min = sum((s.estimated_duration_min or 0) for s in sessions)
    planned_distance_km = sum((s.estimated_distance_km or 0) for s in sessions)

    # Totaux realises (seules les seances avec actuals Garmin)
    done = [s for s in sessions if s.actual_duration_sec and s.actual_distance_m]
    done_count = len(done)
    done_duration_sec = sum(s.actual_duration_sec or 0 for s in done)
    done_distance_m = sum(s.actual_distance_m or 0 for s in done)
    done_avg_pace_sec_per_km = (
        int(done_duration_sec / (done_distance_m / 1000))
        if done_distance_m > 0
        else 0
    )

    # Validees (feedback non null) - peut-etre sans actuals
    validated_count = sum(1 for s in sessions if s.feedback is not None)

    # Breakdown mensuel (uniquement pour year/all)
    monthly_breakdown: list[dict] = []
    if period in ("year", "all") and sessions:
        from collections import defaultdict
        buckets: dict[tuple[int, int], dict] = defaultdict(
            lambda: {"count": 0, "duration_sec": 0, "distance_m": 0, "planned_km": 0.0}
        )
        for s in sessions:
            key = (s.date.year, s.date.month)
            buckets[key]["planned_km"] += s.estimated_distance_km or 0
            if s.actual_duration_sec and s.actual_distance_m:
                buckets[key]["count"] += 1
                buckets[key]["duration_sec"] += s.actual_duration_sec
                buckets[key]["distance_m"] += s.actual_distance_m
        for (yr, mo), v in sorted(buckets.items()):
            monthly_breakdown.append({
                "year": yr,
                "month": mo,
                "label": date(yr, mo, 1).strftime("%B %Y"),
                "count": v["count"],
                "duration_min": int(v["duration_sec"] / 60),
                "distance_km": v["distance_m"] / 1000,
                "planned_km": v["planned_km"],
            })

    # Evolution allure EF : un point par seance EF realisee
    # Filtre sur les seances dont le nom contient "Endurance" (couvre EF + EF active).
    ef_points: list[dict] = []
    for s in sessions:
        if not s.actual_duration_sec or not s.actual_distance_m:
            continue
        name_lower = (s.name or "").lower()
        if "endurance" not in name_lower:
            continue
        km = s.actual_distance_m / 1000
        if km <= 0:
            continue
        pace_sec = int(s.actual_duration_sec / km)
        ef_points.append({
            "date": s.date,
            "date_iso": s.date.isoformat(),
            "date_label": s.date.strftime("%d %b"),
            "pace_sec": pace_sec,
            "pace_label": f"{pace_sec // 60}:{pace_sec % 60:02d}",
            "name": s.name,
        })

    return templates.TemplateResponse(
        request,
        "stats.html",
        {
            "user": user,
            "athlete": athlete,
            "period": period,
            "period_label": period_label,
            "year": target_year,
            "today_year": today.year,
            "planned_count": planned_count,
            "planned_duration_min": planned_duration_min,
            "planned_distance_km": planned_distance_km,
            "done_count": done_count,
            "done_duration_sec": done_duration_sec,
            "done_distance_km": done_distance_m / 1000,
            "done_avg_pace_sec_per_km": done_avg_pace_sec_per_km,
            "validated_count": validated_count,
            "monthly_breakdown": monthly_breakdown,
            "ef_points": ef_points,
        },
    )


@router.get("/sessions/{session_id}")
async def session_detail(
    request: Request,
    session_id: int,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    s = db.get(Session, session_id)
    if s is None:
        raise HTTPException(404)
    if s.athlete_id != user.id:
        raise HTTPException(404)

    athlete = db.get(User, s.athlete_id)

    # Ajustement effectif sur cette seance :
    # - Si validee : on fige l'ajustement applique au moment de la validation
    # - Sinon : ajustement courant de l'athlete (s'applique aux futures seances)
    if s.feedback is not None:
        applied_adj = s.pace_adjustment_at_validation or 0.0
    else:
        applied_adj = (athlete.pace_adjustment_pct or 0.0) if athlete else 0.0

    return templates.TemplateResponse(
        request,
        "session_detail.html",
        {
            "user": user,
            "session": s,
            "session_meta": _session_display_meta([s])[s.id],
            "athlete": athlete,
            "applied_adjustment_pct": applied_adj,
            "can_edit": True,
        },
    )


@router.post("/sessions/{session_id}/feedback")
async def submit_feedback(
    session_id: int,
    feedback: str = Form(...),
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    """Valide une seance + enregistre le ressenti.

    Le ressenti met a jour le pace_adjustment_pct global de l'athlete
    (sauf si la seance etait deja validee, auquel cas on revient sur l'ancien
    delta avant d'appliquer le nouveau).
    """
    s = db.get(Session, session_id)
    if s is None:
        raise HTTPException(404)
    if s.athlete_id != user.id:
        raise HTTPException(404)

    try:
        new_fb = SessionFeedback(feedback)
    except ValueError:
        raise HTTPException(400, "Feedback invalide")

    athlete = db.get(User, s.athlete_id)
    if athlete is None:
        raise HTTPException(404)
    profile = db.exec(select(TrainingProfile).where(TrainingProfile.user_id == athlete.id)).first()

    # Annule l'effet du feedback precedent s'il existe (revient a l'etat pre-validation)
    if s.feedback is not None:
        athlete.pace_adjustment_pct = (athlete.pace_adjustment_pct or 0.0) - FEEDBACK_DELTA[s.feedback]
    _update_current_profile_from_feedback(profile, s.feedback, new_fb)

    # Snapshot AVANT le nouveau delta : ce sont les allures avec lesquelles
    # cette seance a ete prescrite/courue.
    snapshot = athlete.pace_adjustment_pct or 0.0

    # Applique le nouveau feedback aux futures séances uniquement. L'ajustement
    # est cumulatif, sans modifier le plan source.
    athlete.pace_adjustment_pct = (athlete.pace_adjustment_pct or 0.0) + FEEDBACK_DELTA[new_fb]

    s.feedback = new_fb
    s.validated_at = datetime.now(timezone.utc)
    s.pace_adjustment_at_validation = snapshot

    db.add(athlete)
    if profile is not None:
        db.add(profile)
    db.add(s)
    db.commit()
    return RedirectResponse(
        url=f"/sessions/{session_id}?success=feedback#validation",
        status_code=303,
    )


@router.get("/sessions/{session_id}/pick-garmin")
async def pick_garmin_page(
    request: Request,
    session_id: int,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    """Liste les activites Garmin recentes pour qu'on choisisse laquelle assigner."""
    s = db.get(Session, session_id)
    if s is None:
        raise HTTPException(404)
    if s.athlete_id != user.id:
        raise HTTPException(404)

    athlete = db.get(User, s.athlete_id)
    if athlete is None or not athlete.garmin_token_encrypted:
        return RedirectResponse(
            url=f"/sessions/{session_id}?error=garmin_not_connected#validation",
            status_code=303,
        )

    def _persist_token(new_token: bytes) -> None:
        athlete.garmin_token_encrypted = new_token
        db.add(athlete)
        db.commit()

    error: Optional[str] = None
    activities: list = []
    try:
        activities = garmin_client.fetch_recent_running_activities(
            athlete.garmin_token_encrypted,
            limit=5,
            on_token_refreshed=_persist_token,
        )
    except garmin_client.GarminError as exc:
        error = str(exc)
    except Exception as exc:
        # Filet de securite : on rend une erreur lisible plutot qu'un 500 nu
        error = f"Erreur inattendue ({type(exc).__name__}) : {exc}"

    return templates.TemplateResponse(
        request,
        "pick_garmin.html",
        {
            "user": user,
            "session": s,
            "athlete": athlete,
            "activities": activities,
            "error": error,
        },
    )


@router.post("/sessions/{session_id}/pick-garmin")
async def pick_garmin_submit(
    session_id: int,
    activity_id: int = Form(...),
    duration_sec: int = Form(...),
    distance_m: float = Form(...),
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    """Assigne l'activite Garmin choisie comme realise de la seance."""
    s = db.get(Session, session_id)
    if s is None:
        raise HTTPException(404)
    if s.athlete_id != user.id:
        raise HTTPException(404)

    if duration_sec <= 0 or distance_m <= 0:
        return RedirectResponse(
            url=f"/sessions/{session_id}?error=invalid_actuals#validation",
            status_code=303,
        )

    s.garmin_activity_id = activity_id
    s.actual_duration_sec = duration_sec
    s.actual_distance_m = distance_m
    db.add(s)
    db.commit()
    return RedirectResponse(
        url=f"/sessions/{session_id}?success=actuals_imported#validation",
        status_code=303,
    )


@router.post("/sessions/{session_id}/manual-actuals")
async def manual_actuals(
    session_id: int,
    duration_min: float = Form(...),
    distance_km: float = Form(...),
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    """Saisie manuelle de la duree et distance reelles (si pas de trace Garmin)."""
    s = db.get(Session, session_id)
    if s is None:
        raise HTTPException(404)
    if s.athlete_id != user.id:
        raise HTTPException(404)

    if duration_min <= 0 or distance_km <= 0:
        return RedirectResponse(
            url=f"/sessions/{session_id}?error=invalid_actuals#validation",
            status_code=303,
        )

    s.actual_duration_sec = int(duration_min * 60)
    s.actual_distance_m = float(distance_km * 1000)
    # Garde garmin_activity_id a None pour signaler que c'est une saisie manuelle
    s.garmin_activity_id = None
    db.add(s)
    db.commit()
    return RedirectResponse(
        url=f"/sessions/{session_id}?success=manual_actuals#validation",
        status_code=303,
    )


@router.post("/sessions/{session_id}/unvalidate")
async def unvalidate(
    session_id: int,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    """Annule la validation - revient en arriere sur l'ajustement."""
    s = db.get(Session, session_id)
    if s is None:
        raise HTTPException(404)
    if s.athlete_id != user.id:
        raise HTTPException(404)

    athlete = db.get(User, s.athlete_id)
    if s.feedback is not None and athlete is not None:
        athlete.pace_adjustment_pct = (athlete.pace_adjustment_pct or 0.0) - FEEDBACK_DELTA[s.feedback]
        db.add(athlete)
        profile = db.exec(select(TrainingProfile).where(TrainingProfile.user_id == athlete.id)).first()
        if profile is not None:
            _update_current_profile_from_feedback(profile, s.feedback, SessionFeedback.perfect)
            db.add(profile)
    s.feedback = None
    s.validated_at = None
    s.pace_adjustment_at_validation = None
    # Annuler la validation doit aussi détacher le réalisé lié, notamment
    # l'activité Garmin choisie. La séance planifiée reste en place.
    s.garmin_activity_id = None
    s.actual_duration_sec = None
    s.actual_distance_m = None
    db.add(s)
    db.commit()
    return RedirectResponse(url=f"/sessions/{session_id}", status_code=303)


# --- Gestion du programme personnel ---


@router.get("/admin")
async def admin_home(
    request: Request,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    athlete = user
    today = date.today()
    sessions_list = db.exec(
        select(Session)
        .where(Session.athlete_id == athlete.id)
        .where(Session.date >= today - timedelta(days=14))
        .order_by(Session.date)
    ).all()

    session_meta = _session_display_meta(sessions_list)

    # Regroupe par semaine calendaire. Une séance créée manuellement doit
    # rejoindre la semaine du programme correspondant à sa date, même si son
    # nom ne contient pas de numéro de semaine.
    weeks: list[dict] = []
    seen_weeks: dict[date, dict] = {}
    for s in sessions_list:
        meta = session_meta[s.id]
        monday, sunday = _week_bounds(s.date)
        plan_week = meta["plan_week"]
        key = monday
        if key not in seen_weeks:
            group = {
                "plan_week": plan_week,
                "monday": monday,
                "sunday": sunday,
                "sessions": [],
                "is_current": False,
                "is_future": True,
            }
            seen_weeks[key] = group
            weeks.append(group)
        group = seen_weeks[key]
        group["sessions"].append(s)
        if group["plan_week"] is None and plan_week is not None:
            group["plan_week"] = plan_week
        group["monday"] = min(group["monday"], monday)
        group["sunday"] = max(group["sunday"], sunday)
        group["is_current"] = group["is_current"] or monday <= today <= sunday
        group["is_future"] = group["is_future"] and s.date > today

    for group in weeks:
        group["sessions"].sort(
            key=lambda session: (
                session_meta[session.id]["session_number"] is None,
                session_meta[session.id]["session_number"] or 99,
                session.date,
            )
        )
    weeks.sort(key=lambda group: group["monday"])

    # Calcule totaux par semaine
    for w in weeks:
        w["total_duration"] = sum((s.estimated_duration_min or 0) for s in w["sessions"])
        w["total_distance"] = sum((s.estimated_distance_km or 0) for s in w["sessions"])
        w["done_count"] = sum(1 for s in w["sessions"] if s.feedback is not None)

    return templates.TemplateResponse(
        request,
        "admin.html",
        {
            "user": user,
            "athlete": athlete,
            "weeks": weeks,
            "session_meta": session_meta,
            "total_sessions": len(sessions_list),
        },
    )


@router.get("/admin/sessions/new")
async def admin_new_session(
    request: Request,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    athlete = user
    profile = db.exec(select(TrainingProfile).where(TrainingProfile.user_id == user.id)).first()
    return templates.TemplateResponse(
        request,
        "session_form.html",
        {
            "user": user,
            "athlete": athlete,
            "session": None,
            "today": date.today().isoformat(),
            "pace_options": _pace_options(profile),
        },
    )


@router.get("/admin/sessions/{session_id}/edit")
async def admin_edit_session(
    request: Request,
    session_id: int,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    s = db.get(Session, session_id)
    if s is None or s.athlete_id != user.id:
        raise HTTPException(404)
    athlete = db.get(User, s.athlete_id)
    profile = db.exec(select(TrainingProfile).where(TrainingProfile.user_id == user.id)).first()
    return templates.TemplateResponse(
        request,
        "session_form.html",
        {"user": user, "athlete": athlete, "session": s, "pace_options": _pace_options(profile)},
    )


@router.post("/admin/sessions")
async def admin_create_session(
    request: Request,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    """Cree (ou met a jour si session_id present) une seance avec ses steps.

    Le formulaire envoie un payload structure (encoded en form fields :
        session_id, date, name, description, difficulty,
        steps[i].kind, steps[i].type, steps[i].label,
        steps[i].duration_type, steps[i].duration_value,
        steps[i].target_type, steps[i].target_low, steps[i].target_high,
        steps[i].repeat_count, steps[i].parent_idx
    )
    Pour rester simple sans JS lourd cote client, on parse les champs steps[i].xxx
    via les form fields multiples.
    """
    form = await request.form()
    raw_session_id = form.get("session_id")
    athlete = user
    profile = db.exec(select(TrainingProfile).where(TrainingProfile.user_id == user.id)).first()
    pace_option_map = {option["key"]: option for option in _pace_options(profile)}

    if raw_session_id:
        try:
            session_id_int = int(raw_session_id)
        except (TypeError, ValueError):
            raise HTTPException(400, "ID de séance invalide")
        s = db.get(Session, session_id_int)
        if s is None or s.athlete_id != user.id:
            raise HTTPException(404)
        # Supprimer les steps existants
        for old in list(s.steps):
            db.delete(old)
        db.flush()
    else:
        s = Session(athlete_id=athlete.id, date=date.today(), name="")

    raw_date = form.get("date")
    if not raw_date:
        raise HTTPException(400, "Date requise")
    try:
        s.date = date.fromisoformat(str(raw_date))
    except ValueError:
        raise HTTPException(400, "Date invalide (format attendu : AAAA-MM-JJ)")
    s.name = str(form.get("name") or "Seance").strip()[:100]
    # Les étapes structurées remplacent la description libre.
    s.description = None
    try:
        s.difficulty = max(1, min(4, int(form.get("difficulty") or 1)))
    except (TypeError, ValueError):
        s.difficulty = 1

    db.add(s)
    db.flush()  # garantir s.id

    # Parse les steps
    steps_raw = _parse_steps(form)
    new_steps: list[Step] = []
    repeat_id_by_idx: dict[int, int] = {}

    for idx, raw in enumerate(steps_raw):
        kind = raw.get("kind") or "step"
        step_type, label = _normalize_manual_step(raw.get("type"), raw.get("label"))
        step = Step(
            session_id=s.id,
            order=idx + 1,
            kind=kind,
            label=label,
            type=step_type,
        )

        if kind == "repeat":
            try:
                step.repeat_count = max(1, int(raw.get("repeat_count") or 1))
            except ValueError:
                step.repeat_count = 1
        else:
            step.duration_type = _safe_enum(
                DurationType, raw.get("duration_type"), DurationType.time
            )
            try:
                step.duration_value = float(raw.get("duration_value") or 0) or None
            except ValueError:
                step.duration_value = None
            # En "time", l'utilisateur entre des minutes -> convertir en secondes
            if step.duration_type == DurationType.time and step.duration_value:
                step.duration_value = step.duration_value * 60

            target_key = str(raw.get("target_key") or "no_target")
            is_pace_key = target_key in _TARGET_LABELS or target_key == "custom"
            target_type = TargetType.pace if is_pace_key else _safe_enum(
                TargetType, raw.get("target_type"), TargetType.no_target
            )
            step.target_type = target_type
            if target_key in _TARGET_LABELS:
                step.label = _TARGET_LABELS[target_key]
            if target_type == TargetType.pace:
                # Les valeurs envoyées par le formulaire font foi : elles
                # reprennent l'allure enregistrée de l'étape (par exemple
                # modifiée par l'agent) ou celle du profil si l'athlète a
                # changé de zone. Le profil ne sert que de repli.
                selected_option = pace_option_map.get(target_key) or {}
                target_low_raw = raw.get("target_low") or selected_option.get("fast")
                target_high_raw = raw.get("target_high") or selected_option.get("slow")
                try:
                    low = pace_min_per_km_to_m_per_s(
                        pace_str_to_min_per_km(str(target_low_raw or ""))
                    )
                except (ValueError, ZeroDivisionError):
                    low = None
                try:
                    high = pace_min_per_km_to_m_per_s(
                        pace_str_to_min_per_km(str(target_high_raw or ""))
                    )
                except (ValueError, ZeroDivisionError):
                    high = None
                # Si une seule allure est saisie, on la met dans low+high
                if low and not high:
                    high = low
                if high and not low:
                    low = high
                # Garmin attend low <= high (en m/s : plus lent = plus petit)
                if low and high and low > high:
                    low, high = high, low
                step.target_low = low
                step.target_high = high
            elif target_type == TargetType.heart_rate:
                try:
                    step.target_low = float(raw.get("target_low") or 0) or None
                    step.target_high = float(raw.get("target_high") or 0) or None
                except ValueError:
                    pass

            # Lien parent_repeat (optionnel) - par index
            parent_idx = raw.get("parent_idx")
            if parent_idx is not None and parent_idx != "":
                try:
                    pidx = int(parent_idx)
                    parent_id = repeat_id_by_idx.get(pidx)
                    if parent_id:
                        step.parent_repeat_id = parent_id
                except ValueError:
                    pass

        db.add(step)
        db.flush()
        new_steps.append(step)
        if kind == "repeat":
            repeat_id_by_idx[idx] = step.id

    # Recalcule duree/distance
    duration_min, distance_km = estimate_duration_and_distance(new_steps)
    s.estimated_duration_min = duration_min
    s.estimated_distance_km = distance_km

    db.add(s)
    db.commit()
    return RedirectResponse(url="/admin", status_code=303)


@router.post("/admin/sessions/{session_id}/delete")
async def admin_delete_session(
    session_id: int,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    s = db.get(Session, session_id)
    if s is None or s.athlete_id != user.id:
        raise HTTPException(404)
    delete_sessions_safely(db, [s])
    db.commit()
    return RedirectResponse(url="/admin", status_code=303)


# --- Helpers ---


def _safe_enum(enum_cls, value, default):
    if value is None:
        return default
    try:
        return enum_cls(value)
    except ValueError:
        return default


def _parse_steps(form) -> list[dict]:
    """Recolte les champs `steps[i].xxx` en list[dict].

    On lit les valeurs multivaluees via getlist pour preserver les indices.
    """
    items: dict[int, dict] = {}
    for key in form.keys():
        if not key.startswith("steps["):
            continue
        try:
            after = key[len("steps[") :]
            idx_str, rest = after.split("].", 1)
            idx = int(idx_str)
        except (ValueError, IndexError):
            continue
        items.setdefault(idx, {})[rest] = form.get(key)
    return [items[i] for i in sorted(items)]
