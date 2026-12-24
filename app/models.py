"""Modeles SQLModel.

Modele simple inspire de Campus Coach :
- User : un compte distinct par personne, avec les mêmes droits
- Session : une seance d'entrainement programmee a une date
- Step : une etape d'une seance (echauffement, intervalle, recup, retour calme)
- RepeatGroup : un groupe d'etapes a repeter N fois (ex : 10 x 1' seuil + 1' lent)

Le modele de step est lineaire avec un champ `parent_repeat_id` qui pointe
vers une ligne de type "repeat" pour materialiser les blocs repetes.
"""

import datetime as _dt
from enum import Enum
from typing import List, Optional

from sqlalchemy import BigInteger, Column
from sqlmodel import Field, Relationship, SQLModel


def _utc_now() -> _dt.datetime:
    """Retourne un timestamp timezone-aware compatible PostgreSQL TIMESTAMPTZ."""
    return _dt.datetime.now(_dt.timezone.utc)


# --- Enums ---


class UserRole(str, Enum):
    """Valeurs conservées pour compatibilité avec le schéma historique."""

    coach = "coach"
    athlete = "athlete"


class StepType(str, Enum):
    """Type d'etape - reflete les categories Campus Coach + Garmin."""

    warmup = "warmup"  # ECHAUFFEMENT
    interval = "interval"  # bloc d'effort (Seuil, VMA, etc)
    recovery = "recovery"  # recup entre intervalles
    cooldown = "cooldown"  # RETOUR CALME / RECUPERATION finale
    other = "other"  # course continue libre


class DurationType(str, Enum):
    time = "time"  # secondes
    distance = "distance"  # metres
    lap_button = "lap_button"  # appui sur le bouton lap


class TargetType(str, Enum):
    no_target = "no_target"
    pace = "pace"  # m/s, plage min-max
    heart_rate = "heart_rate"  # bpm, plage min-max


class SessionFeedback(str, Enum):
    """Ressenti apres une seance, alimente l'adaptation auto."""

    too_easy = "too_easy"
    perfect = "perfect"
    too_hard = "too_hard"


# Effet de chaque feedback sur le pace_adjustment_pct, cumulatif et sans borne.
FEEDBACK_DELTA = {
    SessionFeedback.too_easy: -2.0,
    SessionFeedback.perfect: 0.0,
    SessionFeedback.too_hard: +2.0,
}


# --- Tables ---


class User(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(unique=True, index=True)
    name: str
    password_hash: str
    # Champ historique conservé pour compatibilité DB. Les accès sont basés
    # sur la propriété des séances, pas sur ce rôle.
    role: UserRole = Field(default=UserRole.athlete)

    # Token SSO Garmin chiffre (Fernet) : dump JSON complet du client garminconnect
    # (Client.dumps(), format lie a la version de la lib - voir garminconnect==X.Y.Z
    # dans pyproject.toml/requirements.txt. Un changement de version peut rendre les
    # tokens stockes illisibles ; il faut alors reconnecter le compte Garmin).
    garmin_token_encrypted: Optional[bytes] = Field(default=None)
    garmin_connected_name: Optional[str] = Field(
        default=None,
        description="Nom de l'utilisateur Garmin connecte, affiche dans la UI",
    )

    # Adaptation auto de l'allure :
    # +x => allures plus lentes (paces min/km plus elevees) ; -x => plus rapides
    # Borne +/-10. Ne s'applique qu'aux seances NON encore validees.
    pace_adjustment_pct: float = Field(default=0.0)

    sessions: List["Session"] = Relationship(
        back_populates="athlete",
        sa_relationship_kwargs={"cascade": "all, delete-orphan"},
    )
    training_profile: Optional["TrainingProfile"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={"cascade": "all, delete-orphan", "uselist": False},
    )
    training_plan_state: Optional["TrainingPlanState"] = Relationship(
        back_populates="user",
        sa_relationship_kwargs={"cascade": "all, delete-orphan", "uselist": False},
    )


class TrainingProfile(SQLModel, table=True):
    """Profil d'entraînement propre à un compte.

    Les nouvelles données sont dans une table séparée afin que create_all puisse
    l'ajouter sans modifier les tables existantes ni leurs données.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", unique=True, index=True)
    goal: str = Field(default="10k")  # 10k | half | marathon | other
    race_date: Optional[_dt.date] = Field(default=None)
    experience: str = Field(default="regular")  # beginner | returning | regular
    current_runs_per_week: int = Field(default=3, ge=0, le=7)
    longest_run_km: Optional[float] = Field(default=None, ge=0, le=100)
    sessions_per_week: int = Field(default=4, ge=1, le=6)
    available_days: str = Field(default="")  # liste CSV des jours autorisés
    ef_fast_sec_per_km: Optional[int] = Field(default=None, ge=1)
    ef_slow_sec_per_km: Optional[int] = Field(default=None, ge=1)
    pace_targets_json: str = Field(default="{}")
    manual_paces_json: str = Field(default="[]")

    user: Optional[User] = Relationship(back_populates="training_profile")


class MCPToken(SQLModel, table=True):
    """Jeton personnel pour connecter un assistant MCP au compte Mi Coach.

    La valeur en clair n'est jamais stockée. Elle n'est affichée qu'une seule
    fois lors de sa création, puis seul son hash permet de l'identifier.
    Les tokens manuels sont limités à la lecture ; les tokens OAuth peuvent
    aussi porter le scope d'écriture après consentement explicite.
    """

    __tablename__ = "mcp_token"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    token_hash: str = Field(unique=True, index=True)
    token_prefix: str = Field(default="mcp_", max_length=16)
    label: str = Field(default="Assistant IA", max_length=80)
    scope: str = Field(default="profile:read plan:read activity:read")
    created_at: _dt.datetime = Field(default_factory=_utc_now)
    last_used_at: Optional[_dt.datetime] = Field(default=None)
    revoked_at: Optional[_dt.datetime] = Field(default=None)
    client_id: Optional[str] = Field(default=None, index=True)
    expires_at: Optional[_dt.datetime] = Field(default=None, index=True)


class MCPRefreshToken(SQLModel, table=True):
    """Jeton de renouvellement OAuth d'un assistant MCP.

    Permet au client de renouveler son jeton d'accès sans redemander la
    connexion à l'athlète. Rotation à chaque usage, valeur en clair jamais
    stockée. Révoqué avec les jetons d'accès du même client.
    """

    __tablename__ = "mcp_refresh_token"

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    client_id: str = Field(index=True)
    token_hash: str = Field(unique=True, index=True)
    scope: str = Field(default="")
    created_at: _dt.datetime = Field(default_factory=_utc_now)
    expires_at: _dt.datetime = Field(index=True)
    rotated_at: Optional[_dt.datetime] = Field(default=None)
    revoked_at: Optional[_dt.datetime] = Field(default=None)


class MCPClient(SQLModel, table=True):
    """Client OAuth public enregistré par un assistant MCP."""

    __tablename__ = "mcp_client"

    id: Optional[int] = Field(default=None, primary_key=True)
    client_id: str = Field(unique=True, index=True)
    client_name: str = Field(default="Assistant MCP", max_length=120)
    redirect_uris_json: str = Field(default="[]")
    created_at: _dt.datetime = Field(default_factory=_utc_now)


class MCPAuthorizationCode(SQLModel, table=True):
    """Code OAuth à usage unique, protégé par PKCE."""

    __tablename__ = "mcp_authorization_code"

    id: Optional[int] = Field(default=None, primary_key=True)
    code_hash: str = Field(unique=True, index=True)
    client_id: str = Field(index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    redirect_uri: str
    scope: str
    code_challenge: str
    code_challenge_method: str = Field(default="S256")
    created_at: _dt.datetime = Field(default_factory=_utc_now)
    expires_at: _dt.datetime = Field(index=True)
    consumed_at: Optional[_dt.datetime] = Field(default=None)


class MCPChangeProposal(SQLModel, table=True):
    """Proposition de changement MCP, séparée de son application effective."""

    __tablename__ = "mcp_change_proposal"

    id: Optional[int] = Field(default=None, primary_key=True)
    proposal_id: str = Field(unique=True, index=True)
    user_id: int = Field(foreign_key="user.id", index=True)
    operation: str
    payload_json: str
    preview_json: str
    current_fingerprint: str
    created_at: _dt.datetime = Field(default_factory=_utc_now)
    expires_at: _dt.datetime = Field(index=True)
    applied_at: Optional[_dt.datetime] = Field(default=None)


class TrainingPlanState(SQLModel, table=True):
    """Plan actuellement généré pour un compte.

    La liste des IDs permet de régénérer uniquement les séances produites par
    l'onboarding, sans toucher aux séances saisies manuellement par l'athlète.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", unique=True, index=True)
    plan_key: str
    race_date: _dt.date
    generated_session_ids_json: str = Field(default="[]")
    generated_at: _dt.datetime = Field(default_factory=_utc_now)

    user: Optional[User] = Relationship(back_populates="training_plan_state")


class Session(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    athlete_id: int = Field(foreign_key="user.id", index=True)
    date: _dt.date = Field(index=True)
    name: str  # ex: "Endurance Fondamentale", "Sortie Longue"
    description: Optional[str] = None  # notes sur la séance
    difficulty: int = Field(default=1, ge=1, le=4)  # eclairs 1-4

    # Estimations cachees (calculees par workout_builder, persistees pour la liste)
    estimated_duration_min: Optional[int] = None
    estimated_distance_km: Optional[float] = None

    # Push Garmin
    garmin_workout_id: Optional[int] = Field(default=None, index=True)
    pushed_at: Optional[_dt.datetime] = None
    last_push_error: Optional[str] = None

    # Validation / ressenti
    feedback: Optional[SessionFeedback] = Field(default=None)
    validated_at: Optional[_dt.datetime] = Field(default=None)
    # Snapshot du pace_adjustment_pct au moment de la validation (pour gel)
    pace_adjustment_at_validation: Optional[float] = Field(default=None)

    # Realise (recupere depuis Garmin a la validation)
    # Note : Garmin activity IDs depassent souvent 2^31 (4 milliards+),
    # il FAUT BigInteger sinon Postgres overflow sur INTEGER 32 bits.
    garmin_activity_id: Optional[int] = Field(
        default=None,
        sa_column=Column("garmin_activity_id", BigInteger, nullable=True, index=True),
    )
    actual_duration_sec: Optional[int] = Field(default=None)
    actual_distance_m: Optional[float] = Field(default=None)

    created_at: _dt.datetime = Field(default_factory=_utc_now)
    updated_at: _dt.datetime = Field(default_factory=_utc_now)

    athlete: Optional[User] = Relationship(back_populates="sessions")
    steps: List["Step"] = Relationship(
        back_populates="session",
        sa_relationship_kwargs={
            "cascade": "all, delete-orphan",
            "order_by": "Step.order",
        },
    )


class Step(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    session_id: int = Field(foreign_key="session.id", index=True)
    order: int = Field(index=True)

    # null = etape simple ; non-null = enfant d'un groupe a repeter (parent.kind=="repeat")
    parent_repeat_id: Optional[int] = Field(
        default=None,
        foreign_key="step.id",
    )

    # "step" = etape executable, "repeat" = groupe a repeter (sans duration/target)
    kind: str = Field(default="step")  # "step" | "repeat"
    repeat_count: Optional[int] = Field(default=None)  # uniquement si kind="repeat"

    type: StepType = Field(default=StepType.interval)
    label: Optional[str] = None  # "EF", "Seuil 60", "VMA"

    duration_type: DurationType = Field(default=DurationType.time)
    # secondes (time) ou metres (distance) ; ignore si lap_button
    duration_value: Optional[float] = None

    target_type: TargetType = Field(default=TargetType.no_target)
    # Pour pace: m/s ; pour heart_rate: bpm
    target_low: Optional[float] = None
    target_high: Optional[float] = None

    notes: Optional[str] = None

    session: Optional[Session] = Relationship(back_populates="steps")
