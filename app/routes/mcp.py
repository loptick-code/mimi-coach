"""Serveur MCP distant et autorisation OAuth pour Mi Coach.

Le serveur est stateless côté MCP. Les tokens manuels restent disponibles pour
les premiers tests de lecture, tandis que les clients MCP compatibles utilisent
OAuth 2.1 + PKCE. Les écritures passent toujours par une proposition stockée,
un aperçu et une confirmation séparée.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from sqlmodel import Session as DBSession
from sqlmodel import select

from app.auth import require_user
from app.db import get_session
from app.models import (
    MCPAuthorizationCode,
    MCPChangeProposal,
    MCPClient,
    MCPRefreshToken,
    MCPToken,
    Session as TrainingSession,
    TrainingPlanState,
    User,
)
from app.services import garmin_data
from app.services.mcp_coaching import (
    coaching_guide,
    connection_instructions,
    session_templates,
)
from app.services.mcp_program_library import (
    MAX_PROGRAM_OPERATIONS,
    ProgramLibraryError,
    build_program_operations,
    format_instructions,
    get_program,
    list_programs,
    resolve_program_id,
)
from app.services.mcp_session_changes import (
    MAX_OPERATIONS,
    OPERATION_SCHEMA,
    SessionChangeError,
    apply_change_plan,
    build_change_plan,
)
from app.services.pace_profile import (
    PaceProfileError,
    apply_pace_profile_change,
    build_pace_profile_change,
)
from app.services.program_import import (
    MAX_PROGRAM_CHARS,
    ProgramImportError,
    apply_program_import,
    build_program_import_plan,
    preview_rows,
)
from app.templates import templates

router = APIRouter()

MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_SERVER_NAME = "Mi Coach"
MCP_SERVER_VERSION = "0.5.0"
MCP_SCOPES = {"profile:read", "plan:read", "activity:read", "garmin:read", "plan:write"}
MCP_READ_SCOPES = {"profile:read", "plan:read", "activity:read", "garmin:read"}
GARMIN_TOOLS = {
    "garmin_list_activities",
    "garmin_get_activity",
    "garmin_get_sleep",
    "garmin_get_daily_health",
    "garmin_get_trends",
    "garmin_get_profile_and_performance",
    "garmin_call",
}
_MAX_TOKENS_PER_USER = 10
_MAX_SESSIONS = 200
_AUTH_CODE_TTL = timedelta(minutes=5)
_ACCESS_TOKEN_TTL = timedelta(hours=24)
_REFRESH_TOKEN_TTL = timedelta(days=90)
# Fenêtre pendant laquelle un refresh token déjà utilisé reste accepté, pour
# tolérer deux renouvellements simultanés du même client.
_REFRESH_REUSE_GRACE = timedelta(minutes=2)
# Scopes standards demandés par certains clients ; acceptés et ignorés.
_IGNORED_SCOPES = {"offline_access", "openid"}
_PROPOSAL_TTL = timedelta(minutes=10)


@dataclass(frozen=True)
class MCPAuthContext:
    user_id: int
    scopes: frozenset[str]
    token_id: int


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    """Les colonnes datetime sans fuseau reviennent naïves : elles sont en UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _new_token() -> str:
    return "mcp_" + secrets.token_urlsafe(32)


def _new_identifier(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(18)


def _base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme).split(",")[0].strip()
    host = request.headers.get("x-forwarded-host", request.url.netloc).split(",")[0].strip()
    return f"{proto}://{host}".rstrip("/")


def _origin_is_allowed(request: Request) -> bool:
    """Bloque les requêtes navigateur cross-origin non autorisées."""
    origin = request.headers.get("origin")
    if not origin:
        return True
    return origin.rstrip("/") == _base_url(request)


def _mcp_headers() -> dict[str, str]:
    return {"MCP-Protocol-Version": MCP_PROTOCOL_VERSION}


def _token_from_request(request: Request, db: DBSession) -> MCPAuthContext | None:
    """Authentifie via bearer token, jamais via le cookie web."""
    authorization = request.headers.get("authorization", "")
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    record = db.exec(
        select(MCPToken).where(MCPToken.token_hash == _hash_token(value.strip()))
    ).first()
    if record is None or record.revoked_at is not None:
        return None
    now = _utc_now()
    if record.expires_at is not None and _as_utc(record.expires_at) <= now:
        return None
    # Écriture limitée à une fois par minute : inutile de verrouiller la
    # ligne du jeton à chaque appel d'outil.
    if record.last_used_at is None or now - _as_utc(record.last_used_at) > timedelta(minutes=1):
        record.last_used_at = now
        db.add(record)
        db.commit()
    return MCPAuthContext(
        user_id=record.user_id,
        scopes=frozenset((record.scope or "").split()),
        token_id=record.id,
    )


def _unauthorized(request: Request, *, invalid: bool) -> JSONResponse:
    """401 uniquement si le jeton manque ou est invalide/expiré.

    C'est le seul signal qui doit déclencher une reconnexion côté client :
    les erreurs métier des outils sont renvoyées dans un résultat isError.
    """
    challenge = f'Bearer resource_metadata="{_base_url(request)}/.well-known/oauth-protected-resource"'
    if invalid:
        challenge += ', error="invalid_token", error_description="Jeton absent, expiré ou révoqué"'
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "error": {"code": -32001, "message": "Bearer token required"},
            "id": None,
        },
        status_code=401,
        headers={"WWW-Authenticate": challenge, **_mcp_headers()},
    )


def _tool_error(message: str) -> dict[str, Any]:
    """Erreur d'exécution d'outil (spécification MCP) : pas une erreur d'authentification."""
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _rpc_error(request_id: Any, code: int, message: str) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "error": {"code": code, "message": message}, "id": request_id},
        headers=_mcp_headers(),
    )


def _rpc_result(request_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "result": result, "id": request_id},
        headers=_mcp_headers(),
    )


def _tool_text(payload: Any) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            }
        ],
        "isError": False,
    }


def _date_or_none(value: Any, field_name: str) -> date | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} doit être une date ISO, par exemple 2026-11-23")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field_name} doit être une date ISO, par exemple 2026-11-23") from exc


def _json_list(value: str | None) -> list[Any]:
    try:
        parsed = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    return parsed if isinstance(parsed, list) else []


def _pace_targets(profile: Any) -> dict[str, Any]:
    try:
        targets = json.loads(profile.pace_targets_json or "{}")
    except (TypeError, json.JSONDecodeError):
        targets = {}
    try:
        manual = json.loads(profile.manual_paces_json or "[]")
    except (TypeError, json.JSONDecodeError):
        manual = []
    return {"calculated": targets, "manual": manual}


def _profile_for_user(db: DBSession, user_id: int):
    from app.models import TrainingProfile

    return db.exec(select(TrainingProfile).where(TrainingProfile.user_id == user_id)).first()


def _profile_payload(user: User, profile: Any, plan_state: TrainingPlanState | None) -> dict[str, Any]:
    return {
        "user": {"id": user.id, "name": user.name, "email": user.email},
        "training_profile": None
        if profile is None
        else {
            "goal": profile.goal,
            "race_date": profile.race_date,
            "experience": profile.experience,
            "current_runs_per_week": profile.current_runs_per_week,
            "longest_run_km": profile.longest_run_km,
            "sessions_per_week": profile.sessions_per_week,
            "available_days": profile.available_days,
            "ef_fast_sec_per_km": profile.ef_fast_sec_per_km,
            "ef_slow_sec_per_km": profile.ef_slow_sec_per_km,
            "pace_targets": _pace_targets(profile),
        },
        "pace_adjustment_pct": user.pace_adjustment_pct,
        "active_plan": None
        if plan_state is None
        else {
            "plan_key": plan_state.plan_key,
            "race_date": plan_state.race_date,
            "generated_at": plan_state.generated_at,
            "generated_session_count": len(_json_list(plan_state.generated_session_ids_json)),
        },
    }


def _step_payload(step: Any) -> dict[str, Any]:
    return {
        "id": step.id,
        "order": step.order,
        "kind": step.kind,
        "repeat_count": step.repeat_count,
        "type": step.type.value if hasattr(step.type, "value") else step.type,
        "label": step.label,
        "duration_type": step.duration_type.value if hasattr(step.duration_type, "value") else step.duration_type,
        "duration_value": step.duration_value,
        "target_type": step.target_type.value if hasattr(step.target_type, "value") else step.target_type,
        "target_low": step.target_low,
        "target_high": step.target_high,
        "parent_repeat_id": step.parent_repeat_id,
        "notes": step.notes,
    }


def _session_payload(session: TrainingSession, include_steps: bool) -> dict[str, Any]:
    # Les descriptions générées contiennent le résumé du plan source, pas
    # nécessairement les allures personnalisées de l'athlète. Les étapes
    # structurées sont la source de vérité, donc ne renvoie pas ce résumé.
    description = session.description
    if description and description.startswith("Plan "):
        description = None
    payload: dict[str, Any] = {
        "id": session.id,
        "date": session.date,
        "name": session.name,
        "description": description,
        "difficulty": session.difficulty,
        "estimated_duration_min": session.estimated_duration_min,
        "estimated_distance_km": session.estimated_distance_km,
        "feedback": session.feedback.value if hasattr(session.feedback, "value") else session.feedback,
        "validated_at": session.validated_at,
        "actual_duration_sec": session.actual_duration_sec,
        "actual_distance_m": session.actual_distance_m,
        "garmin_workout_id": session.garmin_workout_id,
        "garmin_activity_id": session.garmin_activity_id,
        "pushed_at": session.pushed_at,
    }
    if include_steps:
        payload["steps"] = [_step_payload(step) for step in session.steps]
    return payload


def _fingerprint_plan(db: DBSession, user_id: int) -> str:
    sessions = db.exec(
        select(TrainingSession)
        .where(TrainingSession.athlete_id == user_id)
        .order_by(TrainingSession.id)
    ).all()
    value = [
        {
            "id": session.id,
            "updated_at": session.updated_at.isoformat() if session.updated_at else None,
            "validated_at": session.validated_at.isoformat() if session.validated_at else None,
            "steps": [
                {
                    "id": step.id,
                    "type": step.type.value if hasattr(step.type, "value") else step.type,
                    "label": step.label,
                    "duration_type": step.duration_type.value if hasattr(step.duration_type, "value") else step.duration_type,
                    "duration_value": step.duration_value,
                    "target_type": step.target_type.value if hasattr(step.target_type, "value") else step.target_type,
                    "target_low": step.target_low,
                    "target_high": step.target_high,
                    "parent_repeat_id": step.parent_repeat_id,
                }
                for step in session.steps
            ],
        }
        for session in sessions
    ]
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


def _read_annotations() -> dict[str, bool]:
    return {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }


def _preview_annotations() -> dict[str, bool]:
    return {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    }


def _garmin_annotations() -> dict[str, bool]:
    return {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": True,
    }


def _write_annotations() -> dict[str, bool]:
    return {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    }


def _date_prop(description: str) -> dict[str, Any]:
    return {"type": "string", "format": "date", "description": description}


def _names_prop(catalog: dict[str, Any], description: str) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "enum": [*catalog.keys(), "all"]},
        "description": description,
    }


def _garmin_tool_definitions() -> list[dict[str, Any]]:
    """Outils de lecture Garmin Connect, basés sur la connexion Garmin de Mi Coach."""
    timeseries = {
        "type": "boolean",
        "default": False,
        "description": "true pour obtenir les séries temporelles complètes (réponses beaucoup plus lourdes).",
    }
    return [
        {
            "name": "garmin_list_activities",
            "description": (
                "Lister toutes les activités Garmin, tous sports confondus (course, padel, vélo, natation, "
                "musculation, marche, ski...), avec durée, distance, allure, FC, calories, Training Effect, "
                "charge d'entraînement, zones FC et totaux par sport. Filtre facultatif par type, par exemple "
                "'padel', 'running', 'cycling', 'strength'. Période de 366 jours maximum."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "from_date": _date_prop("Début ISO. Par défaut : il y a 30 jours."),
                    "to_date": _date_prop("Fin ISO. Par défaut : aujourd'hui."),
                    "activity_type": {"type": "string", "description": "Filtre souple sur le type Garmin (typeKey) ou le nom, par exemple 'padel'."},
                    "limit": {"type": "integer", "minimum": 1, "maximum": garmin_data.MAX_ACTIVITIES, "default": 100},
                    "include_raw": {"type": "boolean", "default": False, "description": "Inclure le JSON Garmin brut de chaque activité."},
                },
                "additionalProperties": False,
            },
            "annotations": _garmin_annotations(),
        },
        {
            "name": "garmin_get_activity",
            "description": (
                "Lire le détail complet d'une activité Garmin : résumé, laps, intervalles, temps par zone "
                "cardiaque et de puissance, météo, séries de renforcement, équipement et séries temporelles "
                "(FC, allure, altitude, cadence, GPS)."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["activity_id"],
                "properties": {
                    "activity_id": {"type": "string", "description": "Identifiant Garmin de l'activité (activity_id renvoyé par garmin_list_activities)."},
                    "sections": _names_prop(
                        garmin_data.ACTIVITY_SECTIONS,
                        "Sections à lire. Par défaut : summary, splits, hr_zones, weather. 'all' pour tout.",
                    ),
                    "include_timeseries": timeseries,
                },
                "additionalProperties": False,
            },
            "annotations": _garmin_annotations(),
        },
        {
            "name": "garmin_get_sleep",
            "description": (
                "Lire le sommeil nuit par nuit avec moyennes : durée, phases profond/léger/paradoxal/éveil, "
                "score et qualificatifs, horaires, HRV nocturne, FC repos, respiration, SpO2, stress nocturne, "
                "recharge Body Battery. 31 nuits maximum."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "from_date": _date_prop("Première nuit (date du réveil). Par défaut : il y a 7 jours."),
                    "to_date": _date_prop("Dernière nuit (date du réveil). Par défaut : aujourd'hui."),
                },
                "additionalProperties": False,
            },
            "annotations": _garmin_annotations(),
        },
        {
            "name": "garmin_get_daily_health",
            "description": (
                "Lire les données santé et récupération jour par jour : "
                + "; ".join(f"{name} ({label})" for name, (_, label) in garmin_data.DAILY_METRICS.items())
                + ". 31 jours maximum, et 120 combinaisons jours × métriques maximum par appel."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "from_date": _date_prop("Début ISO. Par défaut : aujourd'hui."),
                    "to_date": _date_prop("Fin ISO. Par défaut : from_date."),
                    "metrics": _names_prop(
                        garmin_data.DAILY_METRICS,
                        "Métriques à lire. Par défaut : " + ", ".join(garmin_data.DEFAULT_DAILY_METRICS) + ".",
                    ),
                    "include_timeseries": timeseries,
                },
                "additionalProperties": False,
            },
            "annotations": _garmin_annotations(),
        },
        {
            "name": "garmin_get_trends",
            "description": (
                "Lire des tendances sur une période : "
                + "; ".join(f"{name} ({label})" for name, (_, _, label) in garmin_data.RANGE_METRICS.items())
                + ". 366 jours maximum."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "from_date": _date_prop("Début ISO. Par défaut : il y a 90 jours."),
                    "to_date": _date_prop("Fin ISO. Par défaut : aujourd'hui."),
                    "metrics": _names_prop(
                        garmin_data.RANGE_METRICS,
                        "Métriques à lire. Par défaut : " + ", ".join(garmin_data.DEFAULT_RANGE_METRICS) + ".",
                    ),
                    "include_timeseries": timeseries,
                },
                "additionalProperties": False,
            },
            "annotations": _garmin_annotations(),
        },
        {
            "name": "garmin_get_profile_and_performance",
            "description": (
                "Lire le profil Garmin et les performances : "
                + "; ".join(f"{name} ({label})" for name, (_, label) in garmin_data.PROFILE_SECTIONS.items())
                + "."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sections": _names_prop(
                        garmin_data.PROFILE_SECTIONS,
                        "Sections à lire. Par défaut : " + ", ".join(garmin_data.DEFAULT_PROFILE_SECTIONS) + ".",
                    ),
                },
                "additionalProperties": False,
            },
            "annotations": _garmin_annotations(),
        },
        {
            "name": "garmin_call",
            "description": (
                "Outil avancé : appeler directement une méthode de lecture de python-garminconnect quand aucun "
                "autre outil ne couvre le besoin (badges, défis, équipement, plans Garmin Coach, workouts "
                "planifiés, panneau solaire...). Lecture seule, liste blanche de méthodes."
            ),
            "inputSchema": {
                "type": "object",
                "required": ["method"],
                "properties": {
                    "method": {"type": "string", "enum": sorted(garmin_data.READ_ONLY_METHODS)},
                    "args": {
                        "type": "array",
                        "maxItems": 5,
                        "items": {"type": ["string", "integer", "number"]},
                        "default": [],
                        "description": "Arguments positionnels, dates au format AAAA-MM-JJ.",
                    },
                    "include_timeseries": timeseries,
                },
                "additionalProperties": False,
            },
            "annotations": _garmin_annotations(),
        },
    ]


def _program_library_tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "get_coaching_guide",
            "description": "À appeler en premier : comment fonctionne Mi Coach, méthode des programmes (semaine type, progression, semaines allégées, affûtage), volumes hebdomadaires, consignes des programmes et allures de l'athlète.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": _read_annotations(),
        },
        {
            "name": "get_session_templates",
            "description": "Séances types des programmes Mi Coach. Sans filtre : catalogue des types de séance. Avec filtre : séances avec étapes aux allures de l'athlète, prêtes pour preview_session_changes.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "program_id": {"type": "string", "description": "10k, half ou marathon."},
                    "session_type": {"type": "string", "description": "Texte recherché dans le type ou la description, ex. « VMA », « sortie longue », « allure 10 km », « pyramide »."},
                    "week": {"type": "integer", "minimum": 1, "description": "Semaine du programme."},
                    "template_id": {"type": "string", "description": "Séance précise, ex. 10k-w10-s2."},
                    "include_steps": {"type": "boolean", "description": "Par défaut : étapes incluses si 12 séances au plus."},
                },
                "additionalProperties": False,
            },
            "annotations": _read_annotations(),
        },
        {
            "name": "list_programs",
            "description": "Lister les programmes d'entraînement de l'appli (10 km, semi, marathon) : id, nom, distance cible, semaines, séances par semaine, niveau.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": _read_annotations(),
        },
        {
            "name": "get_program",
            "description": "Lire un programme semaine par semaine et séance par séance, avec les étapes au même format que get_my_training_plan (cibles en m/s) et l'explication du calcul des allures.",
            "inputSchema": {
                "type": "object",
                "required": ["program_id"],
                "properties": {
                    "program_id": {"type": "string", "description": "Id renvoyé par list_programs : 10k, half ou marathon."},
                    "from_week": {"type": "integer", "minimum": 1},
                    "to_week": {"type": "integer", "minimum": 1},
                    "target_pace": {"type": "string", "description": "Allure cible de course du programme, M:SS par km (ex. 3:36)."},
                    "target_time": {"type": "string", "description": "Temps cible sur la distance du programme, MM:SS ou H:MM:SS (ex. 35:59)."},
                    "pace_mode": {
                        "type": "string",
                        "enum": ["target", "profile", "reference"],
                        "description": "target : allures dérivées de target_pace/target_time. profile : allures du profil. reference : allures du plan source. Par défaut : target si une cible est donnée, sinon profile.",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": _read_annotations(),
        },
        {
            "name": "get_program_format_instructions",
            "description": "Renvoyer la spécification du Markdown attendu par preview_program_change (marqueur de version, Première semaine, séances, étapes, répétitions, allures) avec un exemple complet valide.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": _read_annotations(),
        },
    ]


def _preview_apply_program_definition() -> dict[str, Any]:
    return {
        "name": "preview_apply_program",
        "description": (
            "Prévisualiser l'application d'une partie d'un programme (semaines from_week à to_week) au plan de l'utilisateur. "
            "Les séances à remplacer sont reprises dans l'ordre chronologique (leurs ids sont conservés), les séances en trop sont créées ou supprimées. "
            "Renvoie une proposition au format de preview_session_changes, à valider avec apply_session_changes (ou apply_program_change)."
        ),
        "inputSchema": {
            "type": "object",
            "required": ["program_id"],
            "properties": {
                "program_id": {"type": "string", "description": "10k, half ou marathon."},
                "from_week": {"type": "integer", "minimum": 1, "description": "Première semaine du programme à appliquer (défaut 1)."},
                "to_week": {"type": "integer", "minimum": 1, "description": "Dernière semaine du programme à appliquer (défaut : dernière)."},
                "race_date": {"type": "string", "format": "date", "description": "Date de course : la dernière semaine du programme tombe sur la semaine de course."},
                "start_date": {"type": "string", "format": "date", "description": "Alternative à race_date : lundi de la semaine où from_week commence."},
                "replace_session_ids": {"type": "array", "items": {"type": "integer"}, "description": "Ids des séances à remplacer."},
                "replace_from_session_id": {"type": "integer", "description": "Début (inclus) d'une plage d'ids à remplacer."},
                "replace_to_session_id": {"type": "integer", "description": "Fin (incluse) d'une plage d'ids à remplacer."},
                "replace_from_date": {"type": "string", "format": "date"},
                "replace_to_date": {"type": "string", "format": "date"},
                "sessions_per_week": {"type": "integer", "enum": [3, 4], "description": "Défaut : réglage du profil."},
                "target_pace": {"type": "string", "description": "Allure cible de course du programme, M:SS par km (ex. 3:36)."},
                    "target_time": {"type": "string", "description": "Temps cible sur la distance du programme, MM:SS ou H:MM:SS (ex. 35:59)."},
                    "pace_mode": {
                        "type": "string",
                        "enum": ["target", "profile", "reference"],
                        "description": "target : allures dérivées de target_pace/target_time. profile : allures du profil. reference : allures du plan source. Par défaut : target si une cible est donnée, sinon profile.",
                    },
            },
            "additionalProperties": False,
        },
        "annotations": _preview_annotations(),
    }


def _tool_definitions(scopes: frozenset[str]) -> list[dict[str, Any]]:
    tools = [
        {
            "name": "get_my_profile",
            "description": "Lire le profil running et les réglages d'allure de l'utilisateur connecté.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
            "annotations": _read_annotations(),
        },
        {
            "name": "get_my_training_plan",
            "description": "Lire les séances de l'utilisateur connecté, avec les étapes, le ressenti et les informations Garmin.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "from_date": {"type": "string", "format": "date", "description": "Date de début ISO facultative."},
                    "to_date": {"type": "string", "format": "date", "description": "Date de fin ISO facultative."},
                    "include_steps": {"type": "boolean", "default": True},
                },
                "additionalProperties": False,
            },
            "annotations": _read_annotations(),
        },
        {
            "name": "get_my_recent_activities",
            "description": "Lire les séances récentes déjà réalisées, leurs ressentis et les données réellement enregistrées.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "weeks": {"type": "integer", "minimum": 1, "maximum": 24, "default": 8},
                    "include_steps": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
            "annotations": _read_annotations(),
        },
    ]
    if "plan:read" in scopes:
        tools.extend(_program_library_tool_definitions())
    if "garmin:read" in scopes:
        tools.extend(_garmin_tool_definitions())
    if "plan:write" in scopes:
        tools.extend(
            [
                {
                    "name": "preview_session_changes",
                    "description": "Prévisualiser des créations, modifications, déplacements ou suppressions de séances, sans modifier le programme. Renvoie un proposal_id à valider avec apply_session_changes.",
                    "inputSchema": {
                        "type": "object",
                        "required": ["operations"],
                        "properties": {
                            "operations": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": MAX_OPERATIONS,
                                "description": "Opérations create, update, move ou delete (champ action). Les séances validées, avec ressenti, liées à une activité ou envoyées à Garmin sont protégées ; une séance non réalisée reste modifiable même si sa date est passée. Allures : target_low et target_high sont des vitesses en m/s (vitesse = 1000 / secondes par km ; 3:40/km = 4.545), avec target_low = borne lente <= target_high = borne rapide. Pour changer une allure, utiliser update avec pace_updates [{step_id, target_low, target_high}]. Une allure unique (low = high) reçoit automatiquement une marge de ±5 s/km sur la montre. La durée et la distance estimées sont recalculées depuis les étapes.",
                                "items": OPERATION_SCHEMA,
                            }
                        },
                        "additionalProperties": False,
                    },
                    "annotations": _preview_annotations(),
                },
                {
                    "name": "apply_session_changes",
                    "description": "Appliquer des créations, modifications, déplacements ou suppressions après confirmation explicite et vérification anti-conflit.",
                    "inputSchema": {
                        "type": "object",
                        "required": ["proposal_id", "confirm"],
                        "properties": {
                            "proposal_id": {"type": "string"},
                            "confirm": {"type": "boolean"},
                        },
                        "additionalProperties": False,
                    },
                    "annotations": _write_annotations(),
                },
                _preview_apply_program_definition(),
                {
                    "name": "preview_pace_profile_change",
                    "description": "Prévisualiser un changement des allures de référence du profil (EF et zones) et son effet sur les séances futures, sans rien modifier. Le profil est la source des allures : chaque étape future non validée et non envoyée à Garmin qui suivait l'ancienne allure du profil prend la nouvelle. Les étapes réglées à la main sur une autre valeur sont conservées, sauf resync_all_sessions=true. Pour changer une allure de zone (ex. passer le Seuil 60 à 3:45), utiliser cet outil plutôt que modifier les séances une par une.",
                    "annotations": _preview_annotations(),
                    "inputSchema": {
                        "type": "object",
                        "properties": {
                            "paces": {
                                "type": "object",
                                "description": "Allures à changer, au format M:SS en min/km. Clés : ef_fast, ef_slow (bornes rapide et lente de l'EF), s60, s30, vma, tempo, sweet_spot, aerobic, race_10k, race_half, race_marathon. Changer l'EF ne recalcule pas les autres zones.",
                                "additionalProperties": {"type": "string", "pattern": "^\\d{1,2}:\\d{2}$"},
                            },
                            "resync_all_sessions": {
                                "type": "boolean",
                                "default": False,
                                "description": "true pour aligner toutes les étapes futures modifiables sur les allures du profil, y compris celles réglées à la main.",
                            },
                        },
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "apply_pace_profile_change",
                    "description": "Appliquer un changement d'allures du profil (et le recalage des séances futures) après confirmation explicite de l'utilisateur.",
                    "annotations": _write_annotations(),
                    "inputSchema": {
                        "type": "object",
                        "required": ["proposal_id", "confirm"],
                        "properties": {
                            "proposal_id": {"type": "string"},
                            "confirm": {"type": "boolean"},
                        },
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "preview_program_change",
                    "description": "Valider un fichier Markdown Mi Coach, calculer le diff et créer une proposition sans modifier le programme. Le format est décrit par get_program_format_instructions.",
                    "annotations": _preview_annotations(),
                    "inputSchema": {
                        "type": "object",
                        "required": ["markdown"],
                        "properties": {
                            "markdown": {"type": "string", "maxLength": MAX_PROGRAM_CHARS},
                            "overwrite_existing": {"type": "boolean", "default": False},
                        },
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "apply_program_change",
                    "description": "Appliquer une proposition de preview_program_change ou de preview_apply_program après confirmation explicite de l'utilisateur.",
                    "annotations": _write_annotations(),
                    "inputSchema": {
                        "type": "object",
                        "required": ["proposal_id", "confirm"],
                        "properties": {
                            "proposal_id": {"type": "string"},
                            "confirm": {"type": "boolean"},
                        },
                        "additionalProperties": False,
                    },
                },
            ]
        )
    return tools


def _required_scope(tool_name: str) -> str:
    if tool_name == "get_my_profile":
        return "profile:read"
    if tool_name in {
        "get_my_training_plan",
        "list_programs",
        "get_program",
        "get_program_format_instructions",
        "get_coaching_guide",
        "get_session_templates",
    }:
        return "plan:read"
    if tool_name == "get_my_recent_activities":
        return "activity:read"
    if tool_name in GARMIN_TOOLS:
        return "garmin:read"
    return "plan:write"


def _with_garmin_reader(db: DBSession, user: User, action):
    """Ouvre la connexion Garmin déjà stockée dans Mi Coach et exécute ``action``."""
    if not user.garmin_token_encrypted:
        raise ValueError(
            "Garmin n'est pas connecté pour ce compte. Connecte-le dans Mi Coach : Paramètres → Garmin Connect."
        )
    from app.services import garmin_client

    try:
        client = garmin_client.resume_client(user.garmin_token_encrypted)
    except garmin_client.GarminError as exc:
        raise ValueError(str(exc)) from exc
    reader = garmin_data.GarminReader(client)
    try:
        return action(reader)
    except garmin_data.GarminDataError:
        raise
    except Exception as exc:
        raise ValueError(garmin_data.describe_garmin_error(exc)) from exc
    finally:
        new_token = garmin_client.export_token(client)
        if new_token and new_token != user.garmin_token_encrypted:
            try:
                user.garmin_token_encrypted = new_token
                db.add(user)
                db.commit()
            except Exception:
                db.rollback()


def _call_garmin_tool(db: DBSession, user: User, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    today = date.today()
    timeseries = bool(arguments.get("include_timeseries", False))

    if name == "garmin_list_activities":
        end = garmin_data.parse_date(arguments.get("to_date"), "to_date", today)
        start = garmin_data.parse_date(arguments.get("from_date"), "from_date", end - timedelta(days=30))
        activity_type = arguments.get("activity_type")
        if activity_type is not None and not isinstance(activity_type, str):
            raise ValueError("activity_type doit être une chaîne")
        limit = arguments.get("limit", 100)
        include_raw = bool(arguments.get("include_raw", False))
        return _tool_text(
            _with_garmin_reader(
                db, user, lambda r: r.list_activities(start, end, activity_type, limit, include_raw)
            )
        )

    if name == "garmin_get_activity":
        sections = garmin_data.pick_names(
            arguments.get("sections"),
            garmin_data.ACTIVITY_SECTIONS,
            garmin_data.DEFAULT_ACTIVITY_SECTIONS,
            "sections",
        )
        activity_id = arguments.get("activity_id")
        return _tool_text(
            _with_garmin_reader(db, user, lambda r: r.get_activity(activity_id, sections, timeseries))
        )

    if name == "garmin_get_sleep":
        end = garmin_data.parse_date(arguments.get("to_date"), "to_date", today)
        start = garmin_data.parse_date(arguments.get("from_date"), "from_date", end - timedelta(days=6))
        return _tool_text(_with_garmin_reader(db, user, lambda r: r.sleep_history(start, end)))

    if name == "garmin_get_daily_health":
        start = garmin_data.parse_date(arguments.get("from_date"), "from_date", today)
        end = garmin_data.parse_date(arguments.get("to_date"), "to_date", start)
        metrics = garmin_data.pick_names(
            arguments.get("metrics"), garmin_data.DAILY_METRICS, garmin_data.DEFAULT_DAILY_METRICS, "metrics"
        )
        return _tool_text(
            _with_garmin_reader(db, user, lambda r: r.daily_health(start, end, metrics, timeseries))
        )

    if name == "garmin_get_trends":
        end = garmin_data.parse_date(arguments.get("to_date"), "to_date", today)
        start = garmin_data.parse_date(arguments.get("from_date"), "from_date", end - timedelta(days=90))
        metrics = garmin_data.pick_names(
            arguments.get("metrics"), garmin_data.RANGE_METRICS, garmin_data.DEFAULT_RANGE_METRICS, "metrics"
        )
        return _tool_text(
            _with_garmin_reader(db, user, lambda r: r.range_metrics(start, end, metrics, timeseries))
        )

    if name == "garmin_get_profile_and_performance":
        sections = garmin_data.pick_names(
            arguments.get("sections"),
            garmin_data.PROFILE_SECTIONS,
            garmin_data.DEFAULT_PROFILE_SECTIONS,
            "sections",
        )
        return _tool_text(_with_garmin_reader(db, user, lambda r: r.profile(sections)))

    if name == "garmin_call":
        method = arguments.get("method")
        args = arguments.get("args") or []
        return _tool_text(_with_garmin_reader(db, user, lambda r: r.raw_call(method, args, timeseries)))

    raise KeyError(f"Outil inconnu : {name}")


def _find_proposal(db: DBSession, user: User, proposal_id: str, operation: str) -> MCPChangeProposal | None:
    return db.exec(
        select(MCPChangeProposal)
        .where(MCPChangeProposal.proposal_id == proposal_id)
        .where(MCPChangeProposal.user_id == user.id)
        .where(MCPChangeProposal.operation == operation)
    ).first()


def _store_session_proposal(db: DBSession, user: User, plan, *, summary: dict[str, Any] | None = None) -> dict[str, Any]:
    proposal_id = _new_identifier("prop_")
    expires_at = _utc_now() + _PROPOSAL_TTL
    preview: dict[str, Any] = {"proposal_id": proposal_id, "expires_at": expires_at}
    if summary is not None:
        preview["program"] = summary
    preview.update(plan.preview)
    preview["warning"] = (
        "Seules les séances non validées, sans ressenti, sans activité liée et non envoyées à Garmin peuvent être "
        "modifiées ou supprimées. Valide avec apply_session_changes (proposal_id, confirm=true)."
    )
    db.add(
        MCPChangeProposal(
            proposal_id=proposal_id,
            user_id=user.id,
            operation="session_changes",
            payload_json=json.dumps(
                {"operations": plan.operations, "max_operations": max(MAX_OPERATIONS, len(plan.operations))},
                ensure_ascii=False,
                default=str,
            ),
            preview_json=json.dumps(preview, ensure_ascii=False, default=str),
            current_fingerprint=_fingerprint_plan(db, user.id),
            expires_at=expires_at,
        )
    )
    db.commit()
    return preview


def _apply_session_proposal(db: DBSession, user: User, arguments: dict[str, Any]) -> dict[str, Any]:
    proposal_id = arguments.get("proposal_id")
    if not isinstance(proposal_id, str):
        raise ValueError("proposal_id est obligatoire")
    if arguments.get("confirm") is not True:
        raise ValueError("confirm=true est obligatoire pour appliquer une proposition")
    proposal = _find_proposal(db, user, proposal_id, "session_changes")
    if proposal is None:
        raise ValueError("Proposition inconnue ou non accessible")
    now = _utc_now()
    if proposal.applied_at is not None:
        raise ValueError("Cette proposition a déjà été appliquée")
    if _as_utc(proposal.expires_at) <= now:
        raise ValueError("Cette proposition a expiré. Crée un nouvel aperçu")
    if proposal.current_fingerprint != _fingerprint_plan(db, user.id):
        raise ValueError("Le programme a changé depuis l'aperçu. Crée une nouvelle proposition")
    payload = json.loads(proposal.payload_json)
    max_operations = int(payload.get("max_operations") or MAX_OPERATIONS)
    try:
        plan = build_change_plan(db, user, payload["operations"], max_operations=min(max_operations, MAX_PROGRAM_OPERATIONS))
        created = apply_change_plan(db, user, plan)
    except SessionChangeError as exc:
        db.rollback()
        raise ValueError(str(exc)) from exc
    proposal.applied_at = now
    db.add(proposal)
    db.commit()
    return {
        "applied": True,
        "proposal_id": proposal_id,
        "operations": len(plan.operations),
        "created_sessions": created,
    }


def _call_tool(
    db: DBSession,
    user: User,
    auth: MCPAuthContext,
    name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    required_scope = _required_scope(name)
    if required_scope not in auth.scopes:
        raise PermissionError(f"Scope requis : {required_scope}")

    if name in GARMIN_TOOLS:
        return _call_garmin_tool(db, user, name, arguments)

    if name == "get_my_profile":
        return _tool_text(
            _profile_payload(
                user,
                _profile_for_user(db, user.id),
                db.exec(select(TrainingPlanState).where(TrainingPlanState.user_id == user.id)).first(),
            )
        )

    if name == "get_my_training_plan":
        from_date = _date_or_none(arguments.get("from_date"), "from_date")
        to_date = _date_or_none(arguments.get("to_date"), "to_date")
        today = date.today()
        from_date = from_date or today - timedelta(weeks=8)
        to_date = to_date or today + timedelta(weeks=12)
        if from_date > to_date:
            raise ValueError("from_date doit être antérieure ou égale à to_date")
        include_steps = bool(arguments.get("include_steps", True))
        sessions = db.exec(
            select(TrainingSession)
            .where(TrainingSession.athlete_id == user.id)
            .where(TrainingSession.date >= from_date)
            .where(TrainingSession.date <= to_date)
            .order_by(TrainingSession.date, TrainingSession.id)
            .limit(_MAX_SESSIONS + 1)
        ).all()
        truncated = len(sessions) > _MAX_SESSIONS
        return _tool_text(
            {
                "user_id": user.id,
                "from_date": from_date,
                "to_date": to_date,
                "truncated": truncated,
                "sessions": [_session_payload(session, include_steps) for session in sessions[:_MAX_SESSIONS]],
            }
        )

    if name == "get_my_recent_activities":
        weeks = arguments.get("weeks", 8)
        if not isinstance(weeks, int) or isinstance(weeks, bool) or not 1 <= weeks <= 24:
            raise ValueError("weeks doit être un entier compris entre 1 et 24")
        include_steps = bool(arguments.get("include_steps", False))
        today = date.today()
        from_date = today - timedelta(weeks=weeks)
        sessions = db.exec(
            select(TrainingSession)
            .where(TrainingSession.athlete_id == user.id)
            .where(TrainingSession.date >= from_date)
            .where(TrainingSession.date <= today)
            .order_by(TrainingSession.date.desc(), TrainingSession.id.desc())
            .limit(_MAX_SESSIONS)
        ).all()
        return _tool_text(
            {
                "user_id": user.id,
                "from_date": from_date,
                "to_date": today,
                "sessions": [_session_payload(session, include_steps) for session in sessions],
            }
        )

    if name == "list_programs":
        return _tool_text({"programs": list_programs()})

    if name == "get_program":
        try:
            program = get_program(
                resolve_program_id(arguments.get("program_id")),
                from_week=arguments.get("from_week"),
                to_week=arguments.get("to_week"),
                target_pace=arguments.get("target_pace"),
                target_time=arguments.get("target_time"),
                pace_mode=arguments.get("pace_mode"),
                profile=_profile_for_user(db, user.id),
            )
        except ProgramLibraryError as exc:
            raise ValueError(str(exc)) from exc
        return _tool_text(program)

    if name == "get_program_format_instructions":
        return _tool_text(format_instructions())

    if name == "get_coaching_guide":
        return _tool_text(coaching_guide(_profile_for_user(db, user.id)))

    if name == "get_session_templates":
        try:
            templates = session_templates(
                _profile_for_user(db, user.id),
                program_id=arguments.get("program_id"),
                session_type=arguments.get("session_type"),
                template_id=arguments.get("template_id"),
                week=arguments.get("week"),
                include_steps=arguments.get("include_steps"),
            )
        except ProgramLibraryError as exc:
            raise ValueError(str(exc)) from exc
        return _tool_text(templates)

    if name == "preview_session_changes":
        plan = build_change_plan(db, user, arguments.get("operations"))
        return _tool_text(_store_session_proposal(db, user, plan))

    if name == "preview_apply_program":
        try:
            operations, summary = build_program_operations(db, user, _profile_for_user(db, user.id), arguments)
            plan = build_change_plan(db, user, operations, max_operations=MAX_PROGRAM_OPERATIONS)
        except (ProgramLibraryError, SessionChangeError) as exc:
            raise ValueError(str(exc)) from exc
        return _tool_text(_store_session_proposal(db, user, plan, summary=summary))

    if name == "apply_session_changes":
        return _tool_text(_apply_session_proposal(db, user, arguments))

    if name == "preview_pace_profile_change":
        profile = _profile_for_user(db, user.id)
        if profile is None:
            raise ValueError("Le profil running doit être créé avant toute modification.")
        try:
            change = build_pace_profile_change(
                db,
                user.id,
                profile,
                arguments.get("paces"),
                resync_all=bool(arguments.get("resync_all_sessions", False)),
            )
        except PaceProfileError as exc:
            raise ValueError(str(exc)) from exc
        proposal_id = _new_identifier("prop_")
        expires_at = _utc_now() + _PROPOSAL_TTL
        preview = {
            "proposal_id": proposal_id,
            "expires_at": expires_at,
            **change.preview(),
            "warning": "Les séances passées, validées ou déjà envoyées à Garmin ne sont pas modifiées.",
        }
        db.add(
            MCPChangeProposal(
                proposal_id=proposal_id,
                user_id=user.id,
                operation="pace_profile",
                payload_json=json.dumps(
                    {
                        "paces": arguments.get("paces") or {},
                        "resync_all_sessions": bool(arguments.get("resync_all_sessions", False)),
                    },
                    ensure_ascii=False,
                ),
                preview_json=json.dumps(preview, ensure_ascii=False, default=str),
                current_fingerprint=_fingerprint_plan(db, user.id),
                expires_at=expires_at,
            )
        )
        db.commit()
        return _tool_text(preview)

    if name == "apply_pace_profile_change":
        proposal_id = arguments.get("proposal_id")
        if not isinstance(proposal_id, str):
            raise ValueError("proposal_id est obligatoire")
        if arguments.get("confirm") is not True:
            raise ValueError("confirm=true est obligatoire pour appliquer une proposition")
        proposal = db.exec(
            select(MCPChangeProposal)
            .where(MCPChangeProposal.proposal_id == proposal_id)
            .where(MCPChangeProposal.user_id == user.id)
            .where(MCPChangeProposal.operation == "pace_profile")
        ).first()
        if proposal is None:
            raise ValueError("Proposition inconnue ou non accessible")
        now = _utc_now()
        if proposal.applied_at is not None:
            raise ValueError("Cette proposition a déjà été appliquée")
        if proposal.expires_at <= now:
            raise ValueError("Cette proposition a expiré. Crée un nouvel aperçu")
        if proposal.current_fingerprint != _fingerprint_plan(db, user.id):
            raise ValueError("Le programme a changé depuis l'aperçu. Crée une nouvelle proposition")
        profile = _profile_for_user(db, user.id)
        if profile is None:
            raise ValueError("Le profil running doit être créé avant toute modification.")
        payload = json.loads(proposal.payload_json)
        expected = json.loads(proposal.preview_json).get("profile_changes", {})
        try:
            change = build_pace_profile_change(
                db,
                user.id,
                profile,
                payload.get("paces"),
                resync_all=bool(payload.get("resync_all_sessions", False)),
            )
            if change.preview()["profile_changes"] != expected:
                raise PaceProfileError("Le profil a changé depuis l'aperçu. Crée une nouvelle proposition")
            updated = apply_pace_profile_change(db, profile, change)
        except PaceProfileError as exc:
            raise ValueError(str(exc)) from exc
        proposal.applied_at = now
        db.add(proposal)
        db.commit()
        return _tool_text(
            {
                "applied": True,
                "proposal_id": proposal_id,
                "profile_changes": expected,
                "updated_step_count": updated,
            }
        )

    if name == "preview_program_change":
        markdown = arguments.get("markdown")
        if not isinstance(markdown, str):
            raise ValueError("markdown doit être une chaîne de caractères")
        profile = _profile_for_user(db, user.id)
        if profile is None:
            raise ValueError("Le profil running doit être créé avant toute modification.")
        plan = build_program_import_plan(
            db,
            user,
            profile,
            markdown,
            overwrite_existing=bool(arguments.get("overwrite_existing", False)),
        )
        proposal_id = _new_identifier("prop_")
        expires_at = _utc_now() + _PROPOSAL_TTL
        payload = {
            "markdown": markdown,
            "allow_existing": bool(arguments.get("overwrite_existing", False)),
        }
        preview = {
            "proposal_id": proposal_id,
            "expires_at": expires_at,
            "start_date": plan.start_date,
            "week_numbers": plan.week_numbers,
            "session_count": len(plan.workouts),
            "existing_weeks": {
                str(week): len(sessions) for week, sessions in plan.existing_weeks.items()
            },
            "protected_session_count": len(plan.protected_sessions),
            "overwrite_existing": bool(arguments.get("overwrite_existing", False)),
            "sessions": preview_rows(plan),
        }
        db.add(
            MCPChangeProposal(
                proposal_id=proposal_id,
                user_id=user.id,
                operation="program_import",
                payload_json=json.dumps(payload, ensure_ascii=False, default=str),
                preview_json=json.dumps(preview, ensure_ascii=False, default=str),
                current_fingerprint=_fingerprint_plan(db, user.id),
                expires_at=expires_at,
            )
        )
        db.commit()
        if plan.existing_weeks and not payload["allow_existing"]:
            preview["can_apply"] = False
            preview["warning"] = "Des semaines existent déjà. Refais un aperçu avec overwrite_existing=true pour autoriser leur remplacement."
        elif plan.protected_sessions:
            preview["can_apply"] = False
            preview["warning"] = "Le programme touche des séances passées ou validées, qui restent protégées."
        else:
            preview["can_apply"] = True
        return _tool_text(preview)

    if name == "apply_program_change":
        proposal_id = arguments.get("proposal_id")
        if not isinstance(proposal_id, str):
            raise ValueError("proposal_id est obligatoire")
        if arguments.get("confirm") is not True:
            raise ValueError("confirm=true est obligatoire pour appliquer une proposition")
        if _find_proposal(db, user, proposal_id, "session_changes") is not None:
            # Proposition issue de preview_apply_program : même circuit que
            # apply_session_changes.
            return _tool_text(_apply_session_proposal(db, user, arguments))
        proposal = db.exec(
            select(MCPChangeProposal)
            .where(MCPChangeProposal.proposal_id == proposal_id)
            .where(MCPChangeProposal.user_id == user.id)
            .where(MCPChangeProposal.operation == "program_import")
        ).first()
        if proposal is None:
            raise ValueError("Proposition inconnue ou non accessible")
        now = _utc_now()
        if proposal.applied_at is not None:
            raise ValueError("Cette proposition a déjà été appliquée")
        if _as_utc(proposal.expires_at) <= now:
            raise ValueError("Cette proposition a expiré. Crée un nouvel aperçu")
        if proposal.current_fingerprint != _fingerprint_plan(db, user.id):
            raise ValueError("Le programme a changé depuis l'aperçu. Crée une nouvelle proposition")
        payload = json.loads(proposal.payload_json)
        profile = _profile_for_user(db, user.id)
        if profile is None:
            raise ValueError("Le profil running doit être créé avant toute modification.")
        plan = build_program_import_plan(db, user, profile, payload["markdown"], overwrite_existing=True)
        try:
            created = apply_program_import(
                db,
                user,
                profile,
                plan,
                allow_existing=bool(payload.get("allow_existing", False)),
            )
        except ProgramImportError as exc:
            raise ValueError(str(exc)) from exc
        proposal.applied_at = now
        db.add(proposal)
        db.commit()
        return _tool_text(
            {
                "applied": True,
                "proposal_id": proposal_id,
                "created_sessions": [
                    {"id": session.id, "date": session.date, "name": session.name}
                    for session in created
                ],
            }
        )

    raise KeyError(f"Outil inconnu : {name}")


@router.post("/mcp")
async def mcp_endpoint(request: Request, db: DBSession = Depends(get_session)):
    """Endpoint MCP Streamable HTTP stateless."""
    if not _origin_is_allowed(request):
        return JSONResponse({"error": "Origin not allowed"}, status_code=403, headers=_mcp_headers())
    auth = _token_from_request(request, db)
    if auth is None:
        return _unauthorized(request, invalid=bool(request.headers.get("authorization")))
    try:
        payload = await request.json()
    except Exception:
        return _rpc_error(None, -32700, "JSON invalide")
    if not isinstance(payload, dict):
        return _rpc_error(None, -32600, "Requête JSON-RPC invalide")

    request_id = payload.get("id")
    method = payload.get("method")
    params = payload.get("params") or {}
    if not isinstance(method, str) or not isinstance(params, dict):
        return _rpc_error(request_id, -32600, "Requête JSON-RPC invalide")
    user = db.get(User, auth.user_id)
    if user is None:
        return _unauthorized(request, invalid=True)

    if method == "initialize":
        return _rpc_result(
            request_id,
            {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION},
                "instructions": connection_instructions(),
            },
        )
    if method in {"notifications/initialized", "notifications/cancelled"}:
        return Response(status_code=202, headers=_mcp_headers())
    if method == "ping":
        return _rpc_result(request_id, {})
    if method == "tools/list":
        return _rpc_result(request_id, {"tools": _tool_definitions(auth.scopes)})
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str) or not isinstance(arguments, dict):
            return _rpc_error(request_id, -32602, "Paramètres tools/call invalides")
        try:
            return _rpc_result(request_id, _call_tool(db, user, auth, name, arguments))
        except PermissionError as exc:
            # Scope manquant sur un jeton valide : message explicite, sans 401.
            return _rpc_result(request_id, _tool_error(f"{exc}. Reconnecte Mi Coach en accordant ce droit."))
        except (KeyError, TypeError, ValueError, ProgramImportError, SessionChangeError, ProgramLibraryError) as exc:
            db.rollback()
            return _rpc_result(request_id, _tool_error(str(exc)))

    return _rpc_error(request_id, -32601, f"Méthode MCP non supportée : {method}")


# ---------------------------------------------------------------------------
# OAuth 2.1 + PKCE
# ---------------------------------------------------------------------------


def _oauth_metadata(request: Request) -> dict[str, Any]:
    base = _base_url(request)
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": sorted(MCP_SCOPES),
    }


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
async def oauth_protected_resource_metadata(request: Request):
    base = _base_url(request)
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "scopes_supported": sorted(MCP_SCOPES),
    }


@router.get("/.well-known/oauth-authorization-server")
async def oauth_authorization_server_metadata(request: Request):
    return _oauth_metadata(request)


def _valid_redirect_uri(uri: str) -> bool:
    parsed = urlsplit(uri)
    if parsed.scheme == "https" and parsed.netloc:
        return True
    return parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1", "::1"}


@router.post("/oauth/register")
async def oauth_register(request: Request, db: DBSession = Depends(get_session)):
    try:
        payload = await request.json()
    except Exception as exc:
        raise HTTPException(400, "JSON invalide") from exc
    client_name = str(payload.get("client_name") or "Assistant MCP").strip()[:120]
    redirect_uris = payload.get("redirect_uris")
    if not isinstance(redirect_uris, list) or not redirect_uris or any(
        not isinstance(uri, str) or not _valid_redirect_uri(uri) for uri in redirect_uris
    ):
        raise HTTPException(400, "redirect_uris doit contenir des URL HTTPS ou localhost valides")
    client_id = _new_identifier("client_")
    client = MCPClient(
        client_id=client_id,
        client_name=client_name,
        redirect_uris_json=json.dumps(sorted(set(redirect_uris)), ensure_ascii=False),
    )
    db.add(client)
    db.commit()
    return {
        "client_id": client_id,
        "client_name": client_name,
        "redirect_uris": json.loads(client.redirect_uris_json),
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }


def _client(db: DBSession, client_id: str) -> MCPClient:
    client = db.exec(select(MCPClient).where(MCPClient.client_id == client_id)).first()
    if client is None:
        raise HTTPException(400, "client_id inconnu")
    return client


def _authorization_params(request: Request, db: DBSession) -> tuple[MCPClient, dict[str, str], str]:
    query = request.query_params
    required = ["client_id", "redirect_uri", "response_type", "code_challenge", "code_challenge_method"]
    if any(not query.get(name) for name in required):
        raise HTTPException(400, "Paramètres OAuth incomplets")
    client = _client(db, query["client_id"])
    redirect_uri = query["redirect_uri"]
    redirect_uris = _json_list(client.redirect_uris_json)
    if redirect_uri not in redirect_uris:
        raise HTTPException(400, "redirect_uri non enregistré")
    if query["response_type"] != "code" or query["code_challenge_method"] != "S256":
        raise HTTPException(400, "OAuth exige response_type=code et PKCE S256")
    resource = query.get("resource")
    if resource and resource.rstrip("/") != f"{_base_url(request)}/mcp":
        raise HTTPException(400, "resource OAuth invalide")
    requested = set((query.get("scope") or "").split()) - _IGNORED_SCOPES
    if not requested:
        requested = set(MCP_READ_SCOPES)
    if not requested.issubset(MCP_SCOPES):
        raise HTTPException(400, "Scope OAuth inconnu")
    params = {
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "scope": " ".join(sorted(requested)),
        "code_challenge": query["code_challenge"],
        "code_challenge_method": "S256",
        "state": query.get("state") or "",
    }
    return client, params, query.get("resource") or ""


def _oauth_redirect(uri: str, **values: str) -> RedirectResponse:
    parsed = urlsplit(uri)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    query.update({key: value for key, value in values.items() if value != ""})
    destination = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))
    return RedirectResponse(destination, status_code=303)


@router.get("/oauth/authorize")
async def oauth_authorize_page(
    request: Request,
    db: DBSession = Depends(get_session),
):
    client, params, _resource = _authorization_params(request, db)
    user = request.session.get("user_id")
    if not user:
        return_to = request.url.path
        if request.url.query:
            return_to += "?" + request.url.query
        request.session["mcp_oauth_return_to"] = return_to
        return RedirectResponse("/login", status_code=303)
    csrf = secrets.token_urlsafe(24)
    request.session["mcp_oauth_csrf"] = csrf
    return templates.TemplateResponse(
        request,
        "oauth_consent.html",
        {
            "user": db.get(User, user),
            "client": client,
            "params": params,
            "csrf": csrf,
            "scope_labels": {
                "profile:read": "Lire mon profil et mes allures",
                "plan:read": "Lire mon programme et mes séances",
                "activity:read": "Lire mes ressentis et activités",
                "garmin:read": "Lire mes données Garmin : activités de tous sports, sommeil, HRV, stress, Body Battery, santé et performances",
                "plan:write": "Proposer et appliquer des changements de programme",
            },
        },
    )


@router.post("/oauth/authorize")
async def oauth_authorize_decision(
    request: Request,
    csrf: str = Form(...),
    decision: str = Form(...),
    client_id: str = Form(...),
    redirect_uri: str = Form(...),
    scope: str = Form(...),
    code_challenge: str = Form(...),
    code_challenge_method: str = Form(...),
    state: str = Form(""),
    db: DBSession = Depends(get_session),
):
    if request.session.pop("mcp_oauth_csrf", None) != csrf:
        raise HTTPException(400, "Demande OAuth expirée")
    user_id = request.session.get("user_id")
    if not user_id:
        raise HTTPException(401, "Connexion Mi Coach requise")
    client = _client(db, client_id)
    if redirect_uri not in _json_list(client.redirect_uris_json):
        raise HTTPException(400, "redirect_uri non enregistré")
    if code_challenge_method != "S256":
        raise HTTPException(400, "PKCE S256 obligatoire")
    requested_scopes = set(scope.split()) - _IGNORED_SCOPES
    scope = " ".join(sorted(requested_scopes))
    if not requested_scopes or not requested_scopes.issubset(MCP_SCOPES):
        raise HTTPException(400, "Scope OAuth inconnu")
    if decision != "approve":
        return _oauth_redirect(redirect_uri, error="access_denied", state=state)
    raw_code = _new_identifier("code_")
    db.add(
        MCPAuthorizationCode(
            code_hash=_hash_token(raw_code),
            client_id=client_id,
            user_id=user_id,
            redirect_uri=redirect_uri,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            expires_at=_utc_now() + _AUTH_CODE_TTL,
        )
    )
    db.commit()
    return _oauth_redirect(redirect_uri, code=raw_code, state=state)


def _oauth_error(error: str, description: str, status_code: int = 400) -> JSONResponse:
    """Erreur OAuth au format RFC 6749 (error + error_description)."""
    return JSONResponse(
        {"error": error, "error_description": description},
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


def _issue_tokens(db: DBSession, user_id: int, client_id: str, scope: str, now: datetime) -> dict[str, Any]:
    raw_access_token = _new_token()
    raw_refresh_token = "mcpr_" + secrets.token_urlsafe(32)
    db.add(
        MCPToken(
            user_id=user_id,
            token_hash=_hash_token(raw_access_token),
            token_prefix=raw_access_token[:12],
            label=f"OAuth · {client_id[:24]}",
            scope=scope,
            client_id=client_id,
            expires_at=now + _ACCESS_TOKEN_TTL,
        )
    )
    db.add(
        MCPRefreshToken(
            user_id=user_id,
            client_id=client_id,
            token_hash=_hash_token(raw_refresh_token),
            scope=scope,
            expires_at=now + _REFRESH_TOKEN_TTL,
        )
    )
    # Ménage : les jetons d'accès expirés de ce client ne servent plus.
    for expired in db.exec(
        select(MCPToken)
        .where(MCPToken.user_id == user_id)
        .where(MCPToken.client_id == client_id)
        .where(MCPToken.expires_at.is_not(None))
        .where(MCPToken.expires_at < now)
    ).all():
        db.delete(expired)
    db.commit()
    return {
        "access_token": raw_access_token,
        "token_type": "Bearer",
        "expires_in": int(_ACCESS_TOKEN_TTL.total_seconds()),
        "refresh_token": raw_refresh_token,
        "scope": scope,
    }


@router.post("/oauth/token")
async def oauth_token(
    grant_type: str = Form(...),
    code: str | None = Form(None),
    client_id: str | None = Form(None),
    redirect_uri: str | None = Form(None),
    code_verifier: str | None = Form(None),
    refresh_token: str | None = Form(None),
    scope: str | None = Form(None),
    db: DBSession = Depends(get_session),
):
    now = _utc_now()
    if grant_type == "refresh_token":
        if not refresh_token:
            return _oauth_error("invalid_request", "refresh_token manquant")
        record = db.exec(
            select(MCPRefreshToken).where(MCPRefreshToken.token_hash == _hash_token(refresh_token))
        ).first()
        if (
            record is None
            or record.revoked_at is not None
            or _as_utc(record.expires_at) <= now
            or (client_id and client_id != record.client_id)
            or (record.rotated_at is not None and now - _as_utc(record.rotated_at) > _REFRESH_REUSE_GRACE)
        ):
            return _oauth_error("invalid_grant", "refresh_token invalide, expiré ou révoqué")
        granted = set(record.scope.split())
        requested = set((scope or "").split()) - _IGNORED_SCOPES
        if requested and not requested.issubset(granted):
            return _oauth_error("invalid_scope", "Le renouvellement ne peut pas élargir les droits")
        if record.rotated_at is None:
            record.rotated_at = now
            db.add(record)
        return _issue_tokens(db, record.user_id, record.client_id, " ".join(sorted(requested or granted)), now)

    if grant_type != "authorization_code":
        return _oauth_error("unsupported_grant_type", "grant_type non supporté")
    if not (code and client_id and redirect_uri and code_verifier):
        return _oauth_error("invalid_request", "code, client_id, redirect_uri et code_verifier sont obligatoires")
    auth_code = db.exec(
        select(MCPAuthorizationCode)
        .where(MCPAuthorizationCode.code_hash == _hash_token(code))
        .where(MCPAuthorizationCode.client_id == client_id)
        .where(MCPAuthorizationCode.redirect_uri == redirect_uri)
    ).first()
    if auth_code is None or auth_code.consumed_at is not None or _as_utc(auth_code.expires_at) <= now:
        return _oauth_error("invalid_grant", "code OAuth invalide ou expiré")
    digest = hashlib.sha256(code_verifier.encode("utf-8")).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    if not secrets.compare_digest(expected, auth_code.code_challenge):
        return _oauth_error("invalid_grant", "PKCE invalide")
    auth_code.consumed_at = now
    db.add(auth_code)
    return _issue_tokens(db, auth_code.user_id, client_id, auth_code.scope, now)


# ---------------------------------------------------------------------------
# Gestion manuelle des tokens et consentements
# ---------------------------------------------------------------------------


@router.get("/settings/mcp")
async def mcp_settings_page(
    request: Request,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    request.state.user = user
    tokens = db.exec(
        select(MCPToken)
        .where(MCPToken.user_id == user.id)
        .where(MCPToken.revoked_at.is_(None))
        .order_by(MCPToken.created_at.desc())
    ).all()
    return templates.TemplateResponse(
        request,
        "settings_mcp.html",
        {"user": user, "tokens": tokens, "new_token": None, "error": None},
    )


@router.post("/settings/mcp/tokens")
async def create_mcp_token(
    request: Request,
    label: str = Form("Assistant IA"),
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    active_count = len(
        db.exec(
            select(MCPToken)
            .where(MCPToken.user_id == user.id)
            .where(MCPToken.revoked_at.is_(None))
        ).all()
    )
    if active_count >= _MAX_TOKENS_PER_USER:
        return RedirectResponse(url="/settings/mcp?error=limit", status_code=303)
    raw_token = _new_token()
    clean_label = (label or "Assistant IA").strip()[:80] or "Assistant IA"
    db.add(
        MCPToken(
            user_id=user.id,
            token_hash=_hash_token(raw_token),
            token_prefix=raw_token[:12],
            label=clean_label,
            scope="profile:read plan:read activity:read garmin:read",
        )
    )
    db.commit()
    tokens = db.exec(
        select(MCPToken)
        .where(MCPToken.user_id == user.id)
        .where(MCPToken.revoked_at.is_(None))
        .order_by(MCPToken.created_at.desc())
    ).all()
    request.state.user = user
    return templates.TemplateResponse(
        request,
        "settings_mcp.html",
        {"user": user, "tokens": tokens, "new_token": raw_token, "error": None},
    )


@router.post("/settings/mcp/tokens/{token_id}/revoke")
async def revoke_mcp_token(
    token_id: int,
    user: User = Depends(require_user),
    db: DBSession = Depends(get_session),
):
    token = db.get(MCPToken, token_id)
    if token is not None and token.user_id == user.id and token.revoked_at is None:
        now = _utc_now()
        token.revoked_at = now
        db.add(token)
        if token.client_id:
            # Sinon le client pourrait renouveler son accès après révocation.
            for refresh in db.exec(
                select(MCPRefreshToken)
                .where(MCPRefreshToken.user_id == user.id)
                .where(MCPRefreshToken.client_id == token.client_id)
                .where(MCPRefreshToken.revoked_at.is_(None))
            ).all():
                refresh.revoked_at = now
                db.add(refresh)
            for other in db.exec(
                select(MCPToken)
                .where(MCPToken.user_id == user.id)
                .where(MCPToken.client_id == token.client_id)
                .where(MCPToken.revoked_at.is_(None))
            ).all():
                other.revoked_at = now
                db.add(other)
        db.commit()
    return RedirectResponse(url="/settings/mcp?revoked=1", status_code=303)
