"""Lecture complète des données Garmin Connect pour le serveur MCP.

Ce module réutilise la connexion Garmin déjà stockée dans Mi Coach (token
chiffré de ``python-garminconnect``) et expose, en lecture seule :

- toutes les activités, tous sports confondus (course, padel, vélo, etc.) ;
- le détail d'une activité (splits, zones FC, météo, séries de muscu...) ;
- les données santé quotidiennes (sommeil, HRV, stress, Body Battery...) ;
- les tendances sur une période (pas, poids, endurance score...) ;
- les performances et le profil (records, VO2 max, prédictions...).

Le module ne dépend pas de FastAPI ni de la base : le routeur MCP lui passe
un client Garmin déjà authentifié. Les appels sont faits en mode « best
effort » : une métrique indisponible (montre non compatible, donnée absente,
endpoint non supporté) est signalée dans ``errors`` sans faire échouer le
reste de la réponse.
"""

from __future__ import annotations

import datetime as _dt
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

# Budget de temps total pour un appel MCP (Vercel coupe à 30 s).
DEFAULT_TIME_BUDGET_SEC = 22.0
MAX_ACTIVITY_RANGE_DAYS = 366
MAX_DAILY_RANGE_DAYS = 31
MAX_ACTIVITIES = 300
# Au-delà, une liste est considérée comme une série temporelle et résumée.
MAX_LIST_ITEMS = 60


class GarminDataError(ValueError):
    """Paramètre invalide pour une lecture Garmin."""


# ---------------------------------------------------------------------------
# Catalogues de métriques
# ---------------------------------------------------------------------------

# Métriques journalières : nom MCP -> (méthode garminconnect, description)
DAILY_METRICS: dict[str, tuple[str, str]] = {
    "summary": ("get_user_summary", "Résumé du jour : pas, calories, distance, FC repos, stress, Body Battery, minutes intensives"),
    "stats_and_body": ("get_stats_and_body", "Statistiques du jour et composition corporelle"),
    "heart_rate": ("get_heart_rates", "Fréquence cardiaque sur la journée, min, max et repos"),
    "resting_hr": ("get_rhr_day", "Fréquence cardiaque au repos"),
    "sleep": ("get_sleep_data", "Sommeil de la nuit se terminant ce jour : score, phases, FC, respiration, HRV"),
    "hrv": ("get_hrv_data", "Variabilité cardiaque nocturne (HRV) et statut"),
    "stress": ("get_stress_data", "Stress moyen, maximum et répartition"),
    "all_day_stress": ("get_all_day_stress", "Stress et Body Battery détaillés sur la journée"),
    "body_battery_events": ("get_body_battery_events", "Événements Body Battery : sommeil, activités, récupération"),
    "respiration": ("get_respiration_data", "Fréquence respiratoire"),
    "spo2": ("get_spo2_data", "Oxymétrie de pouls (SpO2)"),
    "steps": ("get_steps_data", "Pas par tranche de 15 minutes"),
    "floors": ("get_floors", "Étages montés et descendus"),
    "intensity_minutes": ("get_intensity_minutes_data", "Minutes intensives modérées et soutenues"),
    "hydration": ("get_hydration_data", "Hydratation"),
    "training_readiness": ("get_training_readiness", "Disponibilité à l'entraînement (Training Readiness)"),
    "morning_training_readiness": ("get_morning_training_readiness", "Training Readiness au réveil"),
    "training_status": ("get_training_status", "Statut d'entraînement, charge aiguë/chronique, focus de charge"),
    "max_metrics": ("get_max_metrics", "VO2 max course et vélo, adaptation chaleur et altitude"),
    "fitness_age": ("get_fitnessage_data", "Âge physique"),
    "all_day_events": ("get_all_day_events", "Événements de la journée (activités détectées, siestes...)"),
    "daily_weigh_ins": ("get_daily_weigh_ins", "Pesées du jour"),
    "lifestyle": ("get_lifestyle_logging_data", "Journal lifestyle (alcool, caféine...)"),
    "nutrition_food_log": ("get_nutrition_daily_food_log", "Journal alimentaire"),
    "nutrition_meals": ("get_nutrition_daily_meals", "Repas du jour"),
    "menstrual": ("get_menstrual_data_for_date", "Données du cycle menstruel"),
    "activities": ("get_activities_fordate", "Activités enregistrées ce jour"),
}

DEFAULT_DAILY_METRICS = [
    "summary",
    "sleep",
    "hrv",
    "resting_hr",
    "stress",
    "body_battery_events",
    "training_readiness",
    "training_status",
]

# Métriques sur une période : nom MCP -> (méthode, style d'arguments, description)
# Styles : "range" = (start, end) ; "end_weeks" = (end, weeks) ; "none" = ()
RANGE_METRICS: dict[str, tuple[str, str, str]] = {
    "daily_steps": ("get_daily_steps", "range", "Pas par jour"),
    "weekly_steps": ("get_weekly_steps", "end_weeks", "Pas par semaine"),
    "weekly_stress": ("get_weekly_stress", "end_weeks", "Stress moyen par semaine"),
    "weekly_intensity_minutes": ("get_weekly_intensity_minutes", "range", "Minutes intensives par semaine"),
    "body_battery": ("get_body_battery", "range", "Body Battery par jour (charge, dépense, niveaux)"),
    "body_composition": ("get_body_composition", "range", "Poids, IMC, masse grasse, masse musculaire"),
    "weigh_ins": ("get_weigh_ins", "range", "Toutes les pesées"),
    "blood_pressure": ("get_blood_pressure", "range", "Tension artérielle"),
    "endurance_score": ("get_endurance_score", "range", "Endurance Score"),
    "hill_score": ("get_hill_score", "range", "Hill Score"),
    "running_tolerance": ("get_running_tolerance", "range", "Tolérance à la charge de course"),
    "race_predictions": ("get_race_predictions", "range", "Historique des prédictions de course"),
    "menstrual_calendar": ("get_menstrual_calendar_data", "range", "Calendrier du cycle menstruel"),
    "progress_summary": ("get_progress_summary_between_dates", "range", "Cumul de distance par type d'activité"),
}

DEFAULT_RANGE_METRICS = ["daily_steps", "body_battery", "body_composition", "endurance_score", "race_predictions"]

# Données sans date : nom MCP -> (méthode, description)
PROFILE_SECTIONS: dict[str, tuple[str, str]] = {
    "full_name": ("get_full_name", "Nom du compte Garmin"),
    "unit_system": ("get_unit_system", "Système d'unités"),
    "user_profile": ("get_user_profile", "Profil Garmin"),
    "user_settings": ("get_userprofile_settings", "Réglages : poids, taille, FC max, zones, seuils"),
    "personal_records": ("get_personal_record", "Records personnels tous sports"),
    "race_predictions": ("get_race_predictions", "Prédictions actuelles 5 km, 10 km, semi, marathon"),
    "lactate_threshold": ("get_lactate_threshold", "Seuil lactique : FC et allure"),
    "cycling_ftp": ("get_cycling_ftp", "FTP vélo"),
    "devices": ("get_devices", "Appareils Garmin"),
    "primary_training_device": ("get_primary_training_device", "Appareil d'entraînement principal"),
    "device_last_used": ("get_device_last_used", "Dernier appareil synchronisé"),
    "activity_types": ("get_activity_types", "Liste des types d'activités Garmin"),
    "activity_count": ("count_activities", "Nombre total d'activités"),
    "last_activity": ("get_last_activity", "Dernière activité"),
    "goals": ("get_goals", "Objectifs actifs"),
    "earned_badges": ("get_earned_badges", "Badges obtenus"),
    "training_plans": ("get_training_plans", "Plans d'entraînement Garmin Coach"),
    "workouts": ("get_workouts", "Entraînements enregistrés dans Garmin Connect"),
}

DEFAULT_PROFILE_SECTIONS = [
    "full_name",
    "user_settings",
    "personal_records",
    "race_predictions",
    "lactate_threshold",
    "primary_training_device",
    "activity_count",
]

# Sections du détail d'activité : nom MCP -> (méthode, description)
ACTIVITY_SECTIONS: dict[str, tuple[str, str]] = {
    "summary": ("get_activity", "Résumé complet de l'activité"),
    "splits": ("get_activity_splits", "Tours / laps"),
    "typed_splits": ("get_activity_typed_splits", "Splits typés (intervalles, récupérations)"),
    "split_summaries": ("get_activity_split_summaries", "Résumé par type de split"),
    "hr_zones": ("get_activity_hr_in_timezones", "Temps passé par zone cardiaque"),
    "power_zones": ("get_activity_power_in_timezones", "Temps passé par zone de puissance"),
    "weather": ("get_activity_weather", "Météo pendant l'activité"),
    "exercise_sets": ("get_activity_exercise_sets", "Séries et répétitions (renforcement)"),
    "gear": ("get_activity_gear", "Équipement utilisé"),
    "details": ("get_activity_details", "Séries temporelles (FC, allure, altitude, cadence...) et trace GPS"),
}

DEFAULT_ACTIVITY_SECTIONS = ["summary", "splits", "hr_zones", "weather"]

# Méthodes de lecture autorisées dans l'outil avancé ``garmin_call``.
# Uniquement des lectures : aucune méthode set_/add_/delete_/upload_.
READ_ONLY_METHODS: frozenset[str] = frozenset(
    {method for method, _ in DAILY_METRICS.values()}
    | {method for method, _, _ in RANGE_METRICS.values()}
    | {method for method, _ in PROFILE_SECTIONS.values()}
    | {method for method, _ in ACTIVITY_SECTIONS.values()}
    | {
        "get_stats",
        "get_activities",
        "get_activities_by_date",
        "get_available_badges",
        "get_in_progress_badges",
        "get_adhoc_challenges",
        "get_badge_challenges",
        "get_available_badge_challenges",
        "get_non_completed_badge_challenges",
        "get_inprogress_virtual_challenges",
        "get_device_settings",
        "get_device_solar_data",
        "get_device_alarms",
        "get_gear",
        "get_gear_stats",
        "get_gear_defaults",
        "get_gear_activities",
        "get_workout_by_id",
        "get_scheduled_workouts",
        "get_scheduled_workout_by_id",
        "get_training_plan_by_id",
        "get_adaptive_training_plan_by_id",
        "get_pregnancy_summary",
    }
)


# ---------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------


def parse_date(value: Any, field_name: str, default: _dt.date | None = None) -> _dt.date:
    if value in (None, ""):
        if default is None:
            raise GarminDataError(f"{field_name} est obligatoire (format AAAA-MM-JJ)")
        return default
    if not isinstance(value, str):
        raise GarminDataError(f"{field_name} doit être une date ISO, par exemple 2026-12-20")
    try:
        return _dt.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise GarminDataError(f"{field_name} doit être une date ISO, par exemple 2026-12-20") from exc


def check_range(start: _dt.date, end: _dt.date, max_days: int) -> None:
    if start > end:
        raise GarminDataError("from_date doit être antérieure ou égale à to_date")
    if (end - start).days + 1 > max_days:
        raise GarminDataError(f"La période est limitée à {max_days} jours par appel")


def pick_names(value: Any, catalog: dict[str, Any], default: list[str], field_name: str) -> list[str]:
    """Valide une liste de noms de métriques. ``["all"]`` sélectionne tout."""
    if value in (None, [], ""):
        return list(default)
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise GarminDataError(f"{field_name} doit être une liste de noms")
    if "all" in value:
        return list(catalog)
    unknown = [item for item in value if item not in catalog]
    if unknown:
        raise GarminDataError(
            f"{field_name} inconnus : {', '.join(unknown)}. Valeurs possibles : {', '.join(catalog)}, all"
        )
    return list(dict.fromkeys(value))


def daterange(start: _dt.date, end: _dt.date) -> list[_dt.date]:
    return [start + _dt.timedelta(days=offset) for offset in range((end - start).days + 1)]


def shrink(value: Any, max_items: int = MAX_LIST_ITEMS, _depth: int = 0) -> Any:
    """Réduit les longues séries temporelles pour garder des réponses lisibles.

    Une liste de plus de ``max_items`` éléments est remplacée par un résumé :
    nombre d'éléments, premiers et derniers éléments. Les structures sont
    parcourues récursivement.
    """
    if _depth > 12:
        return value
    if isinstance(value, dict):
        return {key: shrink(item, max_items, _depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        if len(value) > max_items:
            head = [shrink(item, max_items, _depth + 1) for item in value[:3]]
            tail = [shrink(item, max_items, _depth + 1) for item in value[-3:]]
            return {
                "_series_truncated": True,
                "count": len(value),
                "first": head,
                "last": tail,
                "hint": "Repasse include_timeseries=true pour obtenir la série complète.",
            }
        return [shrink(item, max_items, _depth + 1) for item in value]
    return value


def _round(value: Any, digits: int = 1) -> Any:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(float(value), digits)
    return value


def _pace_min_per_km(speed_mps: Any) -> str | None:
    if not isinstance(speed_mps, (int, float)) or speed_mps <= 0:
        return None
    seconds = round(1000.0 / float(speed_mps))
    return f"{seconds // 60}:{seconds % 60:02d}/km"


def _get(data: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(data, dict):
            return None
        data = data.get(key)
    return data


def _drop_none(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if value is not None}


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


def activity_type_key(activity: dict[str, Any]) -> str:
    return str(_get(activity, "activityType", "typeKey") or "").lower()


def matches_activity_type(activity: dict[str, Any], wanted: str | None) -> bool:
    """Filtre souple : ``padel`` trouve ``padel``, ``run`` trouve ``trail_running``..."""
    if not wanted:
        return True
    needle = wanted.strip().lower().replace(" ", "_")
    type_key = activity_type_key(activity)
    name = str(activity.get("activityName") or "").lower()
    return needle in type_key or needle.replace("_", " ") in name


def normalize_activity(activity: dict[str, Any]) -> dict[str, Any]:
    """Résumé compact et homogène d'une activité, quel que soit le sport."""
    duration = activity.get("duration")
    distance = activity.get("distance")
    speed = activity.get("averageSpeed")
    type_key = activity_type_key(activity)
    is_foot = any(word in type_key for word in ("run", "walk", "hik"))
    return _drop_none(
        {
            "activity_id": activity.get("activityId"),
            "name": activity.get("activityName"),
            "type": type_key or None,
            "start_local": activity.get("startTimeLocal"),
            "duration_min": _round(duration / 60 if isinstance(duration, (int, float)) else None),
            "moving_duration_min": _round(
                activity["movingDuration"] / 60 if isinstance(activity.get("movingDuration"), (int, float)) else None
            ),
            "distance_km": _round(distance / 1000 if isinstance(distance, (int, float)) and distance else None, 2),
            "avg_pace": _pace_min_per_km(speed) if is_foot else None,
            "avg_speed_kmh": _round(speed * 3.6 if isinstance(speed, (int, float)) and speed else None),
            "avg_hr": activity.get("averageHR"),
            "max_hr": activity.get("maxHR"),
            "calories": _round(activity.get("calories"), 0),
            "elevation_gain_m": _round(activity.get("elevationGain"), 0),
            "aerobic_training_effect": _round(activity.get("aerobicTrainingEffect")),
            "anaerobic_training_effect": _round(activity.get("anaerobicTrainingEffect")),
            "training_effect_label": activity.get("trainingEffectLabel"),
            "training_load": _round(activity.get("activityTrainingLoad"), 0),
            "avg_cadence": _round(
                activity.get("averageRunningCadenceInStepsPerMinute") or activity.get("averageBikingCadenceInRevPerMinute"),
                0,
            ),
            "avg_power_w": _round(activity.get("avgPower"), 0),
            "normalized_power_w": _round(activity.get("normPower"), 0),
            "steps": activity.get("steps"),
            "moderate_intensity_min": activity.get("moderateIntensityMinutes"),
            "vigorous_intensity_min": activity.get("vigorousIntensityMinutes"),
            "body_battery_delta": activity.get("differenceBodyBattery"),
            "hr_zones_sec": _drop_none(
                {f"z{zone}": activity.get(f"hrTimeInZone_{zone}") for zone in range(1, 6)}
            )
            or None,
            "vo2max": activity.get("vO2MaxValue"),
            "location": activity.get("locationName"),
            "device_id": activity.get("deviceId"),
            "manual": activity.get("manualActivity") or None,
            "description": activity.get("description"),
        }
    )


def normalize_sleep(cdate: _dt.date, payload: Any) -> dict[str, Any]:
    """Résumé d'une nuit à partir de ``get_sleep_data``."""
    dto = _get(payload, "dailySleepDTO") or {}
    scores = dto.get("sleepScores") or {}

    def minutes(key: str) -> Any:
        value = dto.get(key)
        return round(value / 60) if isinstance(value, (int, float)) else None

    def to_iso(ms: Any) -> str | None:
        if not isinstance(ms, (int, float)):
            return None
        return (
            _dt.datetime.fromtimestamp(ms / 1000, tz=_dt.timezone.utc)
            .replace(tzinfo=None)
            .isoformat(timespec="minutes")
        )

    return _drop_none(
        {
            "date": cdate.isoformat(),
            "sleep_start_local": to_iso(dto.get("sleepStartTimestampLocal")),
            "sleep_end_local": to_iso(dto.get("sleepEndTimestampLocal")),
            "total_sleep_min": minutes("sleepTimeSeconds"),
            "deep_min": minutes("deepSleepSeconds"),
            "light_min": minutes("lightSleepSeconds"),
            "rem_min": minutes("remSleepSeconds"),
            "awake_min": minutes("awakeSleepSeconds"),
            "nap_min": minutes("napTimeSeconds"),
            "awake_count": dto.get("awakeCount"),
            "sleep_score": _get(scores, "overall", "value"),
            "sleep_score_qualifier": _get(scores, "overall", "qualifierKey"),
            "score_details": _drop_none(
                {
                    key: _get(scores, key, "qualifierKey")
                    for key in (
                        "totalDuration",
                        "stress",
                        "awakeCount",
                        "remPercentage",
                        "restlessness",
                        "lightPercentage",
                        "deepPercentage",
                    )
                }
            )
            or None,
            "avg_sleep_stress": dto.get("avgSleepStress"),
            "avg_respiration": dto.get("averageRespirationValue"),
            "avg_spo2": dto.get("averageSpO2Value"),
            "avg_overnight_hrv": _get(payload, "avgOvernightHrv"),
            "hrv_status": _get(payload, "hrvStatus"),
            "resting_hr": _get(payload, "restingHeartRate"),
            "body_battery_change": _get(payload, "bodyBatteryChange"),
            "restless_moments": _get(payload, "restlessMomentsCount"),
            "sleep_need_min": _get(dto, "sleepNeed", "actual"),
            "feedback": dto.get("sleepScoreFeedback"),
            "insight": dto.get("sleepScoreInsight"),
        }
    )


# ---------------------------------------------------------------------------
# Lecteur
# ---------------------------------------------------------------------------


@dataclass
class CallBudget:
    seconds: float = DEFAULT_TIME_BUDGET_SEC
    started: float = field(default_factory=time.monotonic)

    def remaining(self) -> float:
        return self.seconds - (time.monotonic() - self.started)

    def exhausted(self) -> bool:
        return self.remaining() <= 0


class GarminReader:
    """Appels Garmin en lecture seule, tolérants aux erreurs partielles."""

    def __init__(self, client: Any, budget: CallBudget | None = None, max_workers: int = 4):
        self.client = client
        self.budget = budget or CallBudget()
        self.max_workers = max_workers

    # -- bas niveau --------------------------------------------------------

    def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        if method not in READ_ONLY_METHODS:
            raise GarminDataError(f"Méthode Garmin non autorisée : {method}")
        func: Callable[..., Any] | None = getattr(self.client, method, None)
        if func is None:
            raise GarminDataError(
                f"Méthode {method} indisponible avec la version installée de garminconnect"
            )
        return func(*args, **kwargs)

    def _safe(self, method: str, *args: Any, **kwargs: Any) -> tuple[Any, str | None]:
        if self.budget.exhausted():
            return None, "Temps de réponse dépassé, réduis la période ou le nombre de métriques"
        try:
            return self.call(method, *args, **kwargs), None
        except GarminDataError as exc:
            return None, str(exc)
        except Exception as exc:  # Garmin renvoie des erreurs très variées
            return None, describe_garmin_error(exc)

    def _parallel(self, jobs: list[tuple[str, str, tuple[Any, ...]]]) -> tuple[dict[str, Any], dict[str, str]]:
        """Exécute ``[(clé, méthode, args)]`` en parallèle, dans le budget."""
        results: dict[str, Any] = {}
        errors: dict[str, str] = {}
        if not jobs:
            return results, errors
        with ThreadPoolExecutor(max_workers=min(self.max_workers, len(jobs))) as pool:
            futures = {key: pool.submit(self._safe, method, *args) for key, method, args in jobs}
            for key, future in futures.items():
                try:
                    value, error = future.result(timeout=max(self.budget.remaining(), 0.1))
                except Exception:
                    value, error = None, "Temps de réponse dépassé"
                if error:
                    errors[key] = error
                else:
                    results[key] = value
        return results, errors

    # -- activités ---------------------------------------------------------

    def list_activities(
        self,
        start: _dt.date,
        end: _dt.date,
        activity_type: str | None = None,
        limit: int = 100,
        include_raw: bool = False,
    ) -> dict[str, Any]:
        check_range(start, end, MAX_ACTIVITY_RANGE_DAYS)
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_ACTIVITIES:
            raise GarminDataError(f"limit doit être un entier entre 1 et {MAX_ACTIVITIES}")
        raw = self.call("get_activities_by_date", start.isoformat(), end.isoformat())
        activities = [a for a in (raw or []) if isinstance(a, dict) and matches_activity_type(a, activity_type)]
        activities.sort(key=lambda a: str(a.get("startTimeLocal") or ""), reverse=True)
        by_type: dict[str, dict[str, float]] = {}
        for activity in activities:
            key = activity_type_key(activity) or "unknown"
            bucket = by_type.setdefault(key, {"count": 0, "duration_min": 0.0, "distance_km": 0.0, "calories": 0.0})
            bucket["count"] += 1
            bucket["duration_min"] += float(activity.get("duration") or 0) / 60
            bucket["distance_km"] += float(activity.get("distance") or 0) / 1000
            bucket["calories"] += float(activity.get("calories") or 0)
        for bucket in by_type.values():
            for metric in ("duration_min", "distance_km", "calories"):
                bucket[metric] = round(bucket[metric], 1)
        selected = activities[:limit]
        return {
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "activity_type_filter": activity_type,
            "total_matching": len(activities),
            "returned": len(selected),
            "truncated": len(activities) > limit,
            "totals_by_type": by_type,
            "activities": [
                {**normalize_activity(a), **({"raw": a} if include_raw else {})} for a in selected
            ],
        }

    def get_activity(
        self,
        activity_id: Any,
        sections: list[str],
        include_timeseries: bool = False,
    ) -> dict[str, Any]:
        if isinstance(activity_id, bool) or not isinstance(activity_id, (int, str)) or not str(activity_id).isdigit():
            raise GarminDataError("activity_id doit être l'identifiant numérique Garmin de l'activité")
        aid = str(activity_id)
        jobs = []
        for section in sections:
            method = ACTIVITY_SECTIONS[section][0]
            args: tuple[Any, ...] = (aid,)
            if section == "details":
                args = (aid, 2000 if include_timeseries else 300, 4000 if include_timeseries else 500)
            jobs.append((section, method, args))
        results, errors = self._parallel(jobs)
        if "summary" in results and isinstance(results["summary"], dict):
            summary_dto = results["summary"].get("summaryDTO") or {}
            flat = {**results["summary"], **summary_dto}
            flat.setdefault("activityType", results["summary"].get("activityTypeDTO"))
            results["overview"] = normalize_activity(flat)
        payload = {"activity_id": int(aid), "sections": results, "errors": errors}
        return payload if include_timeseries else shrink(payload)

    # -- santé -------------------------------------------------------------

    def daily_health(
        self,
        start: _dt.date,
        end: _dt.date,
        metrics: list[str],
        include_timeseries: bool = False,
    ) -> dict[str, Any]:
        check_range(start, end, MAX_DAILY_RANGE_DAYS)
        days = daterange(start, end)
        jobs = [
            (f"{day.isoformat()}|{metric}", DAILY_METRICS[metric][0], (day.isoformat(),))
            for day in days
            for metric in metrics
        ]
        if len(jobs) > 120:
            raise GarminDataError(
                "Trop d'appels Garmin pour une seule requête (jours × métriques > 120). "
                "Réduis la période ou le nombre de métriques."
            )
        results, errors = self._parallel(jobs)
        by_day: dict[str, dict[str, Any]] = {day.isoformat(): {} for day in days}
        errors_by_day: dict[str, dict[str, str]] = {}
        for key, value in results.items():
            day, metric = key.split("|", 1)
            if metric == "sleep":
                by_day[day]["sleep_summary"] = normalize_sleep(_dt.date.fromisoformat(day), value)
            if metric == "activities" and isinstance(value, dict):
                listed = _get(value, "ActivitiesForDay", "payload") or []
                by_day[day]["activities_summary"] = [normalize_activity(a) for a in listed if isinstance(a, dict)]
            by_day[day][metric] = value
        for key, error in errors.items():
            day, metric = key.split("|", 1)
            errors_by_day.setdefault(day, {})[metric] = error
        payload = {
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "metrics": metrics,
            "days": by_day,
            "errors": errors_by_day,
        }
        return payload if include_timeseries else shrink(payload)

    def sleep_history(self, start: _dt.date, end: _dt.date) -> dict[str, Any]:
        check_range(start, end, MAX_DAILY_RANGE_DAYS)
        days = daterange(start, end)
        results, errors = self._parallel(
            [(day.isoformat(), "get_sleep_data", (day.isoformat(),)) for day in days]
        )
        nights = [normalize_sleep(day, results[day.isoformat()]) for day in days if day.isoformat() in results]
        scored = [n for n in nights if isinstance(n.get("total_sleep_min"), (int, float))]

        def average(key: str) -> Any:
            values = [n[key] for n in nights if isinstance(n.get(key), (int, float))]
            return round(sum(values) / len(values), 1) if values else None

        return {
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "nights_with_data": len(scored),
            "averages": _drop_none(
                {
                    "total_sleep_min": average("total_sleep_min"),
                    "deep_min": average("deep_min"),
                    "rem_min": average("rem_min"),
                    "sleep_score": average("sleep_score"),
                    "avg_overnight_hrv": average("avg_overnight_hrv"),
                    "resting_hr": average("resting_hr"),
                    "avg_sleep_stress": average("avg_sleep_stress"),
                }
            ),
            "nights": nights,
            "errors": errors,
        }

    def range_metrics(
        self,
        start: _dt.date,
        end: _dt.date,
        metrics: list[str],
        include_timeseries: bool = False,
    ) -> dict[str, Any]:
        check_range(start, end, MAX_ACTIVITY_RANGE_DAYS)
        weeks = max(1, min(52, ((end - start).days + 6) // 7))
        jobs = []
        for metric in metrics:
            method, style, _ = RANGE_METRICS[metric]
            if style == "end_weeks":
                args: tuple[Any, ...] = (end.isoformat(), weeks)
            else:
                args = (start.isoformat(), end.isoformat())
            jobs.append((metric, method, args))
        results, errors = self._parallel(jobs)
        payload = {
            "from_date": start.isoformat(),
            "to_date": end.isoformat(),
            "metrics": results,
            "errors": errors,
        }
        return payload if include_timeseries else shrink(payload)

    def profile(self, sections: list[str]) -> dict[str, Any]:
        jobs = []
        for section in sections:
            method = PROFILE_SECTIONS[section][0]
            jobs.append((section, method, ()))
        results, errors = self._parallel(jobs)
        return shrink({"sections": results, "errors": errors}, max_items=200)

    def raw_call(self, method: str, args: list[Any], include_timeseries: bool = False) -> dict[str, Any]:
        if not isinstance(method, str) or method not in READ_ONLY_METHODS:
            raise GarminDataError(
                "method doit être une méthode de lecture autorisée. Valeurs possibles : "
                + ", ".join(sorted(READ_ONLY_METHODS))
            )
        if not isinstance(args, list) or len(args) > 5 or not all(
            isinstance(item, (str, int, float)) and not isinstance(item, bool) for item in args
        ):
            raise GarminDataError("args doit être une liste de 5 valeurs simples maximum")
        value, error = self._safe(method, *args)
        payload = {"method": method, "args": args, "result": value, "error": error}
        return payload if include_timeseries else shrink(payload)


def describe_garmin_error(exc: Exception) -> str:
    name = type(exc).__name__
    message = str(exc)[:300]
    lowered = (name + " " + message).lower()
    if "toomanyrequests" in lowered or "429" in lowered:
        return "Garmin limite temporairement les requêtes (429). Réessaie dans quelques minutes."
    if "authentication" in lowered or "401" in lowered:
        return "Session Garmin expirée. Reconnecte Garmin dans Mi Coach (Paramètres → Garmin Connect)."
    if "404" in lowered or "no data" in lowered:
        return "Aucune donnée Garmin pour cette demande (fonction non disponible sur la montre ou rien d'enregistré)."
    return f"{name} : {message}"
