from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator

from app.schemas.health import HealthDataSource, WatchMonitoringDirective


class Mode2WorkoutContext(str, Enum):
    """Context of physical exertion during Mode 2 pulse episode."""
    UNKNOWN = "unknown"
    CONFIRMED_WORKOUT = "confirmed_workout"
    NOT_WORKING_OUT = "not_working_out"


class Mode2EpisodeStatus(str, Enum):
    """Lifecycle status of a Mode 2 pulse episode."""
    PENDING_CONFIRMATION = "pending_confirmation"
    ACTIVE = "active"
    CLOSED = "closed"


class Mode2TelemetryPoint(BaseModel):
    """Single telemetry measurement point recorded during an active Mode 2 episode."""
    model_config = ConfigDict(extra="forbid")

    timestamp_utc: str
    pulse: int = Field(..., ge=20, le=300)
    spo2: Optional[int] = Field(default=None, ge=50, le=100)
    systolic: Optional[int] = Field(default=None, ge=40, le=300)
    diastolic: Optional[int] = Field(default=None, ge=20, le=200)
    source: str = "watch_sensor"
    phase: Optional[str] = None
    is_simulated: bool = False
    note: Optional[str] = None


class Mode2UserStatement(BaseModel):
    """User statement recorded verbatim with timestamp during an active Mode 2 episode."""
    model_config = ConfigDict(extra="forbid")

    text: str = Field(..., min_length=1)
    timestamp_utc: str
    is_workout_confirmation: Optional[bool] = None
    symptoms: Optional[str] = None
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    source: Optional[str] = Field(default=None, max_length=32)
    is_simulated: Optional[bool] = None


class Mode2AthenaEvent(BaseModel):
    """Athena event or interaction recorded during an active Mode 2 episode."""
    model_config = ConfigDict(extra="forbid")

    event_type: str = Field(..., description="initial_alert, two_minute_summary, significant_change, sustained_normalization, user_statement_reply")
    timestamp_utc: str
    prompt_summary: str
    athena_reply: str
    emergency_trigger: bool = False


class Mode2EpisodeRecord(BaseModel):
    """
    Durable server-side Mode 2 pulse episode record.
    Stored under report_type='athena_mode2_episode', SERVER_ONLY in model_reports.
    Guarantees full history preservation, resilience across server restarts,
    and strict cycle isolation.
    """
    model_config = ConfigDict(extra="forbid")

    episode_id: str = Field(..., description="Unique episode identifier, e.g. 'ep_mode2_{cycle_id}_{uuid}'")
    cycle_id: str
    patient_id: str
    sprint_id: Optional[str] = Field(default=None, description="Linked weekly sprint identifier (sprint_{cycle_id}_w{week})")
    session_id: Optional[str] = Field(default=None, description="Linked workout session identifier")
    status: Mode2EpisodeStatus = Mode2EpisodeStatus.ACTIVE
    trigger_kind: Literal["biometric_mode2", "conversational_emergency", "manual_sos"] = Field(
        default="biometric_mode2",
        description="Distinguishes biometric Mode 2 vitals alerts, conversational emergency episodes, and manual SOS sessions",
    )
    emergency_chat_id: Optional[str] = Field(
        default=None,
        description="Server-assigned emergency Athena chat thread ID (chat_{cycle_id}_emg_{episode_id})",
    )
    calendar_week: Optional[int] = Field(
        default=None,
        ge=1,
        description="Calendar week number when the episode started",
    )
    calendar_day: Optional[int] = Field(
        default=None,
        ge=1,
        le=7,
        description="Calendar day within the week (1..7) when the episode started",
    )
    touched_weeks: List[int] = Field(
        default_factory=list,
        description="All calendar weeks touched by this episode (for cross-week references without duplicating the episode)",
    )
    source_chat_id: Optional[str] = Field(
        default=None,
        description="Original weekly chat_id where a conversational emergency originated",
    )
    origin_user_message_id: Optional[str] = Field(
        default=None,
        description="Message ID of the patient complaint that triggered the episode",
    )
    transfer_message_id: Optional[str] = Field(
        default=None,
        description="Message ID of Athena's transfer message in the source weekly chat",
    )
    clinical_log_report_id: Optional[str] = Field(
        default=None,
        description="Latest or triggering Athena clinical log report_id linked to this episode",
    )
    clinical_log_report_ids: List[str] = Field(
        default_factory=list,
        description="All Athena clinical log report_ids linked to this episode",
    )
    closure_reason: Optional[str] = Field(
        default=None,
        description="Explicit reason for closing the episode",
    )
    closure_initiator: Optional[
        Literal["patient", "system_biometric", "clinical_protocol", "manual", "system_test_detection"]
    ] = Field(
        default=None,
        description="Who initiated episode closure",
    )
    medical_resolution_status: Literal[
        "unresolved_active",
        "patient_exited_unresolved",
        "biometric_normalized_not_cured",
        "confirmed_workout_no_emergency",
        "symptom_stabilized_under_observation",
        "uncertain_requires_followup",
        "not_medically_assessed_test",
    ] = Field(
        default="unresolved_active",
        description="Clinical resolution status; patient chat exit or test-only SOS is never equated with medical recovery",
    )
    danger_signs_at_closure: Optional[bool] = Field(
        default=None,
        description="Whether dangerous signs were still present or unruled-out when the episode closed",
    )
    closure_warning_issued: Optional[str] = Field(
        default=None,
        description="Safety warning issued by Emergency Athena upon closure when danger signs persist",
    )
    started_at_utc: str
    closed_at_utc: Optional[str] = None

    # Baseline & Triggering Measurement
    baseline_pulse: int = Field(..., ge=20, le=250)
    trigger_pulse: int = Field(..., ge=20, le=300)
    trigger_spo2: Optional[int] = Field(default=None, ge=50, le=100)
    trigger_source: str = "unknown"
    trigger_reason: str = Field(..., min_length=1)

    # Aggregated Vitals Metrics
    min_pulse: int = Field(..., ge=20, le=300)
    max_pulse: int = Field(..., ge=20, le=300)
    latest_pulse: int = Field(..., ge=20, le=300)
    latest_spo2: Optional[int] = Field(default=None, ge=50, le=100)

    # Active thresholds applied
    thresholds_applied: Dict[str, Any] = Field(default_factory=dict)

    # Workout context & verbatim statements
    workout_context: Mode2WorkoutContext = Mode2WorkoutContext.UNKNOWN
    user_statements: List[Mode2UserStatement] = Field(default_factory=list)

    # Full Telemetry History & Athena Interactions
    telemetry_samples: List[Mode2TelemetryPoint] = Field(default_factory=list)
    athena_events: List[Mode2AthenaEvent] = Field(default_factory=list)

    # Telemetry Filtering & Normalization State Tracking
    last_notified_at_utc: Optional[str] = None
    last_notified_pulse: Optional[int] = None
    last_notified_spo2: Optional[int] = None
    initial_two_minute_update_sent: bool = False
    consecutive_normal_readings: int = 0
    _idempotent_replay: bool = PrivateAttr(default=False)


class Mode2WorkoutResponseRequest(BaseModel):
    """Client request to clarify physical activity / workout during Mode 2."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    cycle_id: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=64,
        description="Target medical cycle ID (optional when authenticated via patient DeviceSession; verified against session ownership)",
    )
    is_workout: bool
    user_message: Optional[str] = Field(default=None, max_length=2000)
    symptoms: Optional[str] = Field(default=None, max_length=2000)
    idempotency_key: Optional[str] = Field(default=None, max_length=128)
    session_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Optional workout session identifier to bind to the episode and WorkoutSession",
    )
    trigger_pulse: Optional[int] = Field(
        default=None,
        ge=20,
        le=300,
        description="Measured trigger pulse in bpm (technical equipment range 20-300)",
    )
    baseline_pulse: Optional[int] = Field(
        default=None,
        ge=20,
        le=250,
        description="Optional client resting baseline pulse in bpm (server DB resting baseline takes precedence when available)",
    )
    spo2: Optional[int] = Field(
        default=None,
        ge=50,
        le=100,
        description="Optional blood oxygen saturation percentage (technical range 50-100)",
    )
    measured_at: Optional[datetime] = Field(
        default=None,
        description="Optional UTC timestamp when the triggering vitals were measured",
    )
    source: Optional[HealthDataSource] = Field(
        default=None,
        description=(
            "Optional origin of the triggering measurement: watch_sensor, manual_input, "
            "test_chip, simulated, unknown. Omitted source defaults to 'unknown' unless "
            "matched to an existing verified DB measurement; never fabricated as 'watch_sensor'."
        ),
    )
    is_simulated: Optional[bool] = Field(
        default=None,
        description="Optional flag indicating whether the triggering measurement is simulated or synthetic test data.",
    )

    @field_validator("measured_at", mode="after")
    @classmethod
    def validate_measured_at_sanity(cls, dt: Optional[datetime]) -> Optional[datetime]:
        if dt is None:
            return None
        target_dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        if target_dt.year < 1970 or target_dt.year > 2100:
            raise ValueError(f"measured_at year {target_dt.year} is outside acceptable range (1970-2100).")
        return target_dt


class Mode2WorkoutFinishRequest(BaseModel):
    """Client request to finish workout and transition to recovery."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    cycle_id: Optional[str] = Field(default=None, min_length=3, max_length=64)
    session_id: Optional[str] = Field(default=None, max_length=64)


class Mode2EpisodeSummaryResponse(BaseModel):
    """Sanitized client-facing summary of a Mode 2 episode."""
    model_config = ConfigDict(extra="forbid")

    episode_id: str
    cycle_id: str
    session_id: Optional[str] = None
    emergency_chat_id: Optional[str] = None
    status: str
    started_at_utc: str
    closed_at_utc: Optional[str] = None
    baseline_pulse: int
    trigger_pulse: int
    trigger_source: Optional[str] = None
    min_pulse: int
    max_pulse: int
    latest_pulse: int
    latest_spo2: Optional[int] = None
    workout_context: str
    samples_count: int
    events_count: int
    user_statements_count: int
    last_athena_reply: Optional[str] = None
    emergency_trigger: bool = False
    idempotent_replay: bool = False
    monitoring_directive: Optional[WatchMonitoringDirective] = None
