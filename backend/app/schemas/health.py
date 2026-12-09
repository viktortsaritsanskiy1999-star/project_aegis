from datetime import datetime, timezone, timedelta
from enum import Enum
import math
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, Field, field_validator, model_validator


class HealthResponse(BaseModel):
    """Health check payload showing server status and database connectivity."""
    status: str = Field(default="ok", description="Server operational status")
    app_name: str = Field(description="Name of the backend service")
    app_version: str = Field(description="Backend semantic version")
    environment: str = Field(description="Operating environment")
    database: str = Field(description="Database connectivity status")
    timestamp: datetime = Field(
        default_factory=lambda: datetime.now(timezone.utc),
        description="Current UTC timestamp",
    )


class HealthDataSource(str, Enum):
    """Explicit validated sources for biometric health measurements."""
    WATCH_SENSOR = "watch_sensor"
    MANUAL_INPUT = "manual_input"
    TEST_CHIP = "test_chip"
    SIMULATED = "simulated"
    UNKNOWN = "unknown"


class IngestionMode(str, Enum):
    """
    Explicit telemetry ingestion class separating real-time Mode 2 streams and routine
    scheduled active monitoring packets from delayed background watch sync (queue recovery /
    Health Connect backfill) and historical imports.
    """
    LIVE = "live"
    SCHEDULED_BATCH = "scheduled_batch"
    SYNC_BACKFILL = "sync_backfill"
    HISTORICAL = "historical"


def _is_finite_number_in_range(value: Any, min_val: float, max_val: float, *, strict_min: bool = False) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    fval = float(value)
    if not math.isfinite(fval):
        return False
    if strict_min:
        return min_val < fval <= max_val
    return min_val <= fval <= max_val


def _has_valid_body_composition(bc: Any) -> bool:
    if not isinstance(bc, dict) or not bc:
        return False
    bounds = {
        "weight_kg": (10.0, 400.0),
        "height_cm": (40.0, 280.0),
        "body_fat_pct": (1.0, 80.0),
        "skeletal_muscle_pct": (1.0, 90.0),
        "muscle_mass_pct": (1.0, 90.0),
        "basal_metabolic_rate_kcal": (200.0, 10000.0),
        "body_fat_mass_kg": (0.5, 300.0),
        "fat_free_mass_kg": (5.0, 300.0),
        "fat_free_pct": (10.0, 99.0),
        "skeletal_muscle_mass_kg": (1.0, 200.0),
        "total_body_water_l": (5.0, 150.0),
        "bmi": (5.0, 100.0),
    }
    return any(
        _is_finite_number_in_range(bc.get(k), lo, hi)
        for k, (lo, hi) in bounds.items()
        if k in bc
    )


def _has_valid_nutrition(nut: Any) -> bool:
    if not isinstance(nut, dict) or not nut:
        return False
    bounds = {
        "calories_kcal": (0.0, 25000.0),
        "total_fat_g": (0.0, 1000.0),
        "saturated_fat_g": (0.0, 1000.0),
        "polysaturated_fat_g": (0.0, 1000.0),
        "monosaturated_fat_g": (0.0, 1000.0),
        "trans_fat_g": (0.0, 500.0),
        "carbohydrate_g": (0.0, 2000.0),
        "dietary_fiber_g": (0.0, 500.0),
        "sugar_g": (0.0, 2000.0),
        "protein_g": (0.0, 1000.0),
        "cholesterol_mg": (0.0, 10000.0),
        "sodium_mg": (0.0, 50000.0),
        "potassium_mg": (0.0, 50000.0),
        "vitamin_a_pct": (0.0, 10000.0),
        "vitamin_a_ug": (0.0, 50000.0),
        "vitamin_c_pct": (0.0, 10000.0),
        "vitamin_c_mg": (0.0, 20000.0),
        "calcium_mg": (0.0, 20000.0),
        "iron_mg": (0.0, 1000.0),
        "caffeine_mg": (0.0, 5000.0),
    }
    return any(
        _is_finite_number_in_range(nut.get(k), lo, hi)
        for k, (lo, hi) in bounds.items()
        if k in nut
    )


# HR-04 Phase 3: Canonical Virtual Metric Shelves registry (unified structured storage contract)
VIRTUAL_METRIC_SHELVES: Dict[str, Dict[str, Any]] = {
    "sleep_session": {"units": ("minutes", "score_0_100"), "aggregation_semantics": "session"},
    "energy_score": {"units": ("score_0_100",), "aggregation_semantics": "daily_score"},
    "steps": {"units": ("count",), "aggregation_semantics": "interval"},
    "activity_summary": {"units": ("kcal", "m", "seconds"), "aggregation_semantics": "interval"},
    "floors_climbed": {"units": ("floors",), "aggregation_semantics": "interval"},
    "exercise_session": {"units": ("minutes", "kcal", "m", "bpm", "ml_kg_min"), "aggregation_semantics": "session"},
    "body_composition": {"units": ("kg", "cm", "percent", "kg_m2", "L", "kcal_day"), "aggregation_semantics": "instantaneous"},
    "nutrition_intake": {"units": ("kcal", "g", "mg", "percent_dv"), "aggregation_semantics": "session"},
    "water_intake": {"units": ("ml",), "aggregation_semantics": "interval"},
    "skin_temperature": {"units": ("celsius",), "aggregation_semantics": "interval"},
    "body_temperature": {"units": ("celsius",), "aggregation_semantics": "instantaneous"},
    "nocturnal_spo2": {"units": ("percent",), "aggregation_semantics": "interval"},
    "blood_glucose": {"units": ("mmol_l", "mg_dl"), "aggregation_semantics": "instantaneous"},
}


def has_valid_standalone_wellness_metadata(raw_metadata: Optional[Dict[str, Any]]) -> bool:
    """
    Returns True iff raw_metadata carries at least one technically valid structured
    non-vital wellness metric consumed by WellnessDailyService (all 13 HR-04 Virtual Metric
    Shelves + legacy S3 Health Connect metrics).
    Never accepts empty dicts, booleans, NaN/Inf, or out-of-range garbage values.
    """
    if not isinstance(raw_metadata, dict) or not raw_metadata:
        return False

    if _is_finite_number_in_range(raw_metadata.get("steps"), 0, 300000):
        return True
    if _is_finite_number_in_range(raw_metadata.get("daily_steps"), 0, 300000):
        return True
    if _is_finite_number_in_range(raw_metadata.get("sleep_hours"), 0, 24, strict_min=True):
        return True
    if _is_finite_number_in_range(raw_metadata.get("sleep_score"), 0, 100):
        return True
    if _is_finite_number_in_range(raw_metadata.get("energy_score"), 0, 100):
        return True
    sleep_start = raw_metadata.get("sleep_start")
    sleep_end = raw_metadata.get("sleep_end")
    if isinstance(sleep_start, str) and sleep_start.strip() and isinstance(sleep_end, str) and sleep_end.strip():
        try:
            s_raw = sleep_start.strip()
            e_raw = sleep_end.strip()
            if s_raw.endswith(("Z", "z")):
                s_raw = s_raw[:-1] + "+00:00"
            if e_raw.endswith(("Z", "z")):
                e_raw = e_raw[:-1] + "+00:00"
            s_dt = datetime.fromisoformat(s_raw)
            e_dt = datetime.fromisoformat(e_raw)
            s_utc = s_dt.astimezone(timezone.utc) if s_dt.tzinfo else s_dt.replace(tzinfo=timezone.utc)
            e_utc = e_dt.astimezone(timezone.utc) if e_dt.tzinfo else e_dt.replace(tzinfo=timezone.utc)
            if e_utc > s_utc and (e_utc - s_utc) <= timedelta(hours=24):
                return True
        except ValueError:
            pass
    if _is_finite_number_in_range(raw_metadata.get("activity_minutes"), 0, 1440):
        return True
    if _is_finite_number_in_range(raw_metadata.get("active_time_seconds"), 0, 86400):
        return True
    if _is_finite_number_in_range(raw_metadata.get("distance_meters"), 0, 500000):
        return True
    if _is_finite_number_in_range(raw_metadata.get("floors_climbed"), 0, 5000):
        return True
    if _is_finite_number_in_range(raw_metadata.get("workout_duration_minutes"), 0, 1440, strict_min=True):
        return True
    if _is_finite_number_in_range(raw_metadata.get("vo2_max"), 5.0, 120.0):
        return True
    if _is_finite_number_in_range(raw_metadata.get("hrv_rmssd_ms"), 1, 500):
        return True
    if _is_finite_number_in_range(raw_metadata.get("respiratory_rate"), 4, 80):
        return True
    if _is_finite_number_in_range(raw_metadata.get("skin_temperature_c"), 25.0, 45.0):
        return True
    if _is_finite_number_in_range(raw_metadata.get("body_temperature_c"), 30.0, 45.0):
        return True
    if _is_finite_number_in_range(raw_metadata.get("stress_score"), 0, 100):
        return True
    if _is_finite_number_in_range(raw_metadata.get("water_intake_ml"), 0, 20000):
        return True
    if _is_finite_number_in_range(raw_metadata.get("blood_glucose_mmol_l"), 0.5, 50.0):
        return True
    if _is_finite_number_in_range(raw_metadata.get("blood_glucose_mg_dl"), 10.0, 900.0):
        return True
    if _has_valid_body_composition(raw_metadata.get("body_composition")):
        return True
    if _has_valid_nutrition(raw_metadata.get("nutrition")):
        return True

    extra = raw_metadata.get("extra_metrics")
    if isinstance(extra, dict) and extra:
        extra_bounds = {
            "active_calories_kcal": (0.0, 25000.0),
            "total_calories_kcal": (0.0, 25000.0),
            "distance_meters": (0.0, 500000.0),
            "active_time_seconds": (0.0, 86400.0),
            "floors_climbed": (0.0, 5000.0),
            "water_intake_ml": (0.0, 20000.0),
            "energy_score": (0.0, 100.0),
            "sleep_score": (0.0, 100.0),
            "vo2_max": (5.0, 120.0),
            "body_temperature_c": (30.0, 45.0),
            "blood_glucose_mmol_l": (0.5, 50.0),
            "weight_kg": (10.0, 400.0),
            "body_fat_pct": (1.0, 80.0),
        }
        for ek, (lo, hi) in extra_bounds.items():
            if ek in extra:
                raw_v = extra[ek]
                val = raw_v.get("value") if isinstance(raw_v, dict) else raw_v
                if _is_finite_number_in_range(val, lo, hi):
                    return True

    return False


# Technical physiological bounds (equipment measurement admissibility limits; no clinical alert thresholds)
PULSE_MIN = 20
PULSE_MAX = 300
SYSTOLIC_MIN = 40
SYSTOLIC_MAX = 300
DIASTOLIC_MIN = 20
DIASTOLIC_MAX = 200
SPO2_MIN = 50
SPO2_MAX = 100


class HealthMeasurementCreate(BaseModel):
    """
    Schema for creating or submitting a single biometric health measurement.
    Enforces strict technical admissibility ranges and timestamp sanity without
    imposing artificial clinical diagnostic thresholds.
    """
    cycle_id: Optional[str] = Field(
        default=None,
        min_length=3,
        max_length=64,
        description="Target medical cycle identifier (required unless specified in batch envelope)",
    )
    measured_at: datetime = Field(
        ...,
        description="Authoritative measurement timestamp (UTC or timezone-aware)",
    )
    source: HealthDataSource = Field(
        default=HealthDataSource.WATCH_SENSOR,
        description="Origin of measurement: watch_sensor, manual_input, test_chip, simulated, unknown",
    )
    pulse: Optional[int] = Field(
        default=None,
        ge=PULSE_MIN,
        le=PULSE_MAX,
        description="Heart rate in beats per minute (technical equipment range 20-300)",
    )
    systolic: Optional[int] = Field(
        default=None,
        ge=SYSTOLIC_MIN,
        le=SYSTOLIC_MAX,
        description="Systolic blood pressure in mmHg (technical range 40-300)",
    )
    diastolic: Optional[int] = Field(
        default=None,
        ge=DIASTOLIC_MIN,
        le=DIASTOLIC_MAX,
        description="Diastolic blood pressure in mmHg (technical range 20-200)",
    )
    spo2: Optional[int] = Field(
        default=None,
        ge=SPO2_MIN,
        le=SPO2_MAX,
        description="Blood oxygen saturation percentage (technical range 50-100)",
    )
    session_id: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Optional workout session identifier",
    )
    is_simulated: bool = Field(
        default=False,
        description="Flag indicating simulated or synthetic test data",
    )
    is_historical: Optional[bool] = Field(
        default=None,
        description="Flag indicating historical record; historical records are excluded from live vitals stream",
    )
    ingestion_mode: Optional[IngestionMode] = Field(
        default=None,
        description=(
            "Telemetry delivery class: 'live' (eligible for Mode 2 if fresh), "
            "'sync_backfill' (admissible for Wellness Daily, blocked from live Mode 2), "
            "or 'historical' (retrospective baseline/archive, blocked from Mode 2 and Wellness Daily)."
        ),
    )
    phase: str = Field(
        default="standby",
        max_length=64,
        description="Operational phase (standby, historical, workout, recovery, etc.)",
    )
    note: str = Field(
        default="",
        max_length=255,
        description="Optional note describing the measurement",
    )
    raw_metadata: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Raw device or client metadata (can contain idempotency_key)",
    )

    @field_validator("measured_at", mode="after")
    @classmethod
    def validate_timestamp_sanity(cls, dt: datetime) -> datetime:
        now_utc = datetime.now(timezone.utc)
        target_dt = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        # Clock skew tolerance: allow up to 5 minutes into the future
        if target_dt > now_utc + timedelta(minutes=5):
            raise ValueError(
                f"measured_at timestamp '{dt.isoformat()}' cannot be in the future (server UTC: {now_utc.isoformat()})."
            )
        if target_dt.year < 1970 or target_dt.year > 2100:
            raise ValueError(f"measured_at year {target_dt.year} is outside acceptable range (1970-2100).")
        return target_dt

    @model_validator(mode="after")
    def validate_metrics_presence_and_consistency(self) -> "HealthMeasurementCreate":
        has_core_vitals = not (
            self.pulse is None
            and self.systolic is None
            and self.diastolic is None
            and self.spo2 is None
        )
        if not has_core_vitals and not has_valid_standalone_wellness_metadata(self.raw_metadata):
            raise ValueError(
                "At least one biometric metric (pulse, systolic, diastolic, spo2) or valid structured wellness metric in raw_metadata must be provided."
            )

        if self.systolic is not None and self.diastolic is not None:
            if self.systolic < self.diastolic:
                raise ValueError(
                    f"Systolic blood pressure ({self.systolic} mmHg) cannot be lower than diastolic ({self.diastolic} mmHg)."
                )

        raw_mode = (
            self.raw_metadata.get("ingestion_mode")
            if isinstance(self.raw_metadata, dict)
            else None
        )
        resolved_mode: Optional[IngestionMode] = self.ingestion_mode
        if raw_mode is not None:
            raw_mode_str = str(raw_mode).strip().lower()
            try:
                parsed_raw_mode = IngestionMode(raw_mode_str)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid raw_metadata.ingestion_mode '{raw_mode}'. Must be one of: live, sync_backfill, historical."
                ) from exc
            if resolved_mode is not None and resolved_mode != parsed_raw_mode:
                raise ValueError(
                    f"Conflicting ingestion_mode '{resolved_mode.value}' vs raw_metadata.ingestion_mode '{parsed_raw_mode.value}'."
                )
            resolved_mode = parsed_raw_mode
            self.ingestion_mode = parsed_raw_mode

        if resolved_mode == IngestionMode.HISTORICAL:
            if self.is_historical is False:
                raise ValueError("ingestion_mode='historical' conflicts with is_historical=False.")
            if self.is_historical is None:
                self.is_historical = True
        elif resolved_mode in (IngestionMode.LIVE, IngestionMode.SCHEDULED_BATCH) and self.is_historical is True:
            raise ValueError(f"ingestion_mode='{resolved_mode.value}' conflicts with is_historical=True.")
        elif resolved_mode == IngestionMode.SYNC_BACKFILL and self.is_historical is True:
            raise ValueError("ingestion_mode='sync_backfill' conflicts with is_historical=True.")

        return self


class HealthMeasurementCreateBatch(BaseModel):
    """
    Schema for batch ingestion of biometric measurements (e.g. smartwatch batch sync or historical import).
    """
    cycle_id: str = Field(
        ...,
        min_length=3,
        max_length=64,
        description="Authoritative medical cycle for the batch",
    )
    session_id: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Default session_id for all measurements in batch (if omitted per-item)",
    )
    as_historical: Optional[bool] = Field(
        default=None,
        description="If True, overrides is_historical=True on all items in batch; if False, enforces is_historical=False",
    )
    measurements: List[HealthMeasurementCreate] = Field(
        default_factory=list,
        max_length=5000,
        description="List of measurements to ingest atomically (may be empty only when deleted_record_ids is non-empty)",
    )
    deleted_record_ids: List[str] = Field(
        default_factory=list,
        max_length=2000,
        description="Optional external_record_id / hc_record_id tombstones to soft-delete atomically in the same transaction (HR-04 Phase 3).",
    )
    replace_existing_external_ids: bool = Field(
        default=False,
        description=(
            "HR-04 Phase 3 atomic upsert flag: when True, any incoming non-historical item with a changed value "
            "for an existing external_record_id atomically soft-deletes the prior version and inserts the new one "
            "inside a single DB transaction (zero gap on network drop between reconcile and insert)."
        ),
    )
    telemetry_diagnostics: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Optional aggregated watch/phone pipeline counters (sdk_raw_count, sdk_invalid_count, "
            "sdk_valid_count, queued, sent, acknowledged, persisted, overflow) and explicit "
            "queue_degradation metadata when physical storage exhaustion occurred (HR-02A)."
        ),
    )

    @model_validator(mode="after")
    def validate_batch_ingestion_mode_consistency(self) -> "HealthMeasurementCreateBatch":
        if not self.measurements and not self.deleted_record_ids:
            raise ValueError("Batch must contain at least one measurement or at least one deleted_record_id.")
        if self.as_historical is True:
            for idx, m in enumerate(self.measurements):
                if m.ingestion_mode in (
                    IngestionMode.LIVE,
                    IngestionMode.SCHEDULED_BATCH,
                    IngestionMode.SYNC_BACKFILL,
                ):
                    raise ValueError(
                        f"Batch item at index {idx} specifies ingestion_mode='{m.ingestion_mode.value}' "
                        "which conflicts with batch envelope as_historical=True."
                    )
        elif self.as_historical is False:
            for idx, m in enumerate(self.measurements):
                if m.ingestion_mode == IngestionMode.HISTORICAL:
                    raise ValueError(
                        f"Batch item at index {idx} specifies ingestion_mode='historical' "
                        "which conflicts with batch envelope as_historical=False."
                    )
        return self


class HealthMeasurementResponse(BaseModel):
    """Client-facing response for an individual health measurement."""
    id: int
    cycle_id: str
    session_id: Optional[str] = None
    pulse: Optional[int] = None
    systolic: Optional[int] = None
    diastolic: Optional[int] = None
    spo2: Optional[int] = None
    source: str
    is_simulated: bool
    is_historical: bool
    measured_at: datetime
    ingested_at: datetime
    phase: str
    note: str
    status: str = Field(
        default="recorded",
        description="Processing status: 'recorded' (new) or 'deduplicated' (already present)",
    )


class WatchObservationThresholds(BaseModel):
    """
    Read-only authoritative observation trigger bounds derived strictly from Backend
    `resolve_thresholds` (Argon Chief Physician) and HR-01 `authoritative_clinical_baseline`.
    Used by Watch to trigger priority critical/deviation flush immediately without waiting
    for the next scheduled packet interval. Never overrides Backend medical authority and
    never permits local rolling baseline calculation.
    """
    min_bpm: int
    max_bpm: int
    spike_delta_bpm: int
    critical_low_bpm: int
    critical_high_bpm: int
    source: str = "fallback"
    reference_baseline_bpm: Optional[int] = None
    reference_baseline_source: str = "unavailable"
    reference_baseline_origin: Optional[str] = None
    authoritative_parameters_available: bool = False


class WatchWorkoutConfirmationDirective(BaseModel):
    """
    Authoritative Backend state for the single canonical "Are you exercising?" request
    synchronized across Flutter app, Android notification, and Wear OS notification (S4-C).
    """
    request_id: str
    episode_id: str
    cycle_id: str
    status: str = Field(
        description="pending | answered | expired",
    )
    trigger_pulse: int
    baseline_pulse: int
    measured_at_utc: str
    expires_at_utc: str
    emergency_chat_id: Optional[str] = None
    answered_is_workout: Optional[bool] = None
    session_id: Optional[str] = None


class WatchMonitoringDirective(BaseModel):
    """
    Authoritative server-driven smartwatch monitoring directive derived strictly from
    existing Mode 2 episodes, WorkoutSession status, personalized Pro thresholds, and
    HR-01 authoritative_clinical_baseline (HR-02).
    """
    cycle_id: str
    mode: str = Field(
        default="normal",
        description="Authoritative scenario mode: normal | workout | recovery | mode2",
    )
    hr_upload_cadence_seconds: int = Field(
        default=300,
        ge=15,
        le=600,
        description="Planned HR batch delivery cadence: normal=300s, workout=60s, recovery=120/300s, mode2=30s",
    )
    hr_observation_enabled: bool = Field(
        default=True,
        description="Continuous watch-side observation for immediate priority critical flush",
    )
    activation_gate_status: Optional[str] = Field(
        default=None,
        description=(
            "HR-03A authoritative monitoring activation gate status for cycle_id: "
            "active | awaiting_athena_stage1 | awaiting_athena_stage2 | "
            "consilium_not_completed | cycle_not_active | cycle_not_found"
        ),
    )
    observation_thresholds: WatchObservationThresholds
    authoritative_baseline_bpm: Optional[int] = None
    authoritative_baseline_source: str = "unavailable"
    authoritative_parameters_available: bool = False
    request_spo2: bool = Field(
        default=False,
        description="True when an active Mode 2 episode has not yet received a spot SpO2 reading",
    )
    spo2_request_id: Optional[str] = None
    active_episode_id: Optional[str] = None
    active_session_id: Optional[str] = None
    workout_session_active: bool = False
    active_emergency_chat_id: Optional[str] = None
    emergency_trigger: bool = False
    workout_completion_reason: Optional[str] = None
    workout_completed_at_utc: Optional[str] = None
    workout_confirmation: Optional[WatchWorkoutConfirmationDirective] = None
    monitoring_degraded: bool = Field(
        default=False,
        description="True when watch or phone telemetry queue reported explicit data loss/gap (HR-02A).",
    )
    data_gap_summary: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Explicit gap count, [gap_from_utc_ms, gap_to_utc_ms], and reason when monitoring_degraded=True.",
    )
    generated_at_utc: str


class HealthMeasurementBatchResponse(BaseModel):
    """Client-facing response for batch ingestion."""
    cycle_id: str
    total_received: int
    recorded_count: int
    deduplicated_count: int
    persisted_count: int = Field(
        default=0,
        description="Total records confirmed persisted in Backend DB (recorded_count + deduplicated_count).",
    )
    soft_deleted_count: int = Field(
        default=0,
        description="Records atomically soft-deleted via deleted_record_ids in this batch transaction.",
    )
    replaced_count: int = Field(
        default=0,
        description="Prior record versions atomically superseded via replace_existing_external_ids in this batch transaction.",
    )
    monitoring_degraded: bool = Field(
        default=False,
        description="True if this batch carried explicit queue overflow / data-gap metadata.",
    )
    data_gap_summary: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Normalized queue degradation summary persisted for audit visibility.",
    )
    items: List[HealthMeasurementResponse]
    monitoring_directive: Optional[WatchMonitoringDirective] = None


class VitalsStreamResponse(BaseModel):
    """
    Client-facing representation of the authoritative latest vitals for a medical cycle.
    Provides backward-compatible payload with latest_measured_at and safe semantics of
    unverified/unknown live actuality until an explicit monitoring policy is established.
    """
    cycle_id: str
    blood_pressure: str = Field(default="--/-- mmHg")
    heart_rate: str = Field(default="-- bpm")
    spo2: str = Field(default="--%")
    latest_measured_at: Optional[datetime] = None
    source: Optional[str] = None
    is_live: Optional[bool] = Field(
        default=None,
        description="True if actively streaming live, False if no data, None/null if actuality is unknown without a monitoring policy",
    )
    recency_status: str = Field(
        default="unknown",
        description="Safe telemetry actuality status: 'no_data' or 'unknown'",
    )


class HealthMeasurementReconcileRequest(BaseModel):
    """
    S3 Health Connect incremental sync reconciliation request.
    Soft-deletes non-historical records matching Health Connect DeletionChange or
    UpsertionChange record IDs strictly inside the authenticated patient's target cycle.
    """
    cycle_id: str = Field(
        ...,
        min_length=3,
        max_length=64,
        description="Target medical cycle identifier",
    )
    deleted_record_ids: List[str] = Field(
        default_factory=list,
        max_length=2000,
        description="Health Connect record IDs removed via DeletionChange",
    )
    replaced_record_ids: List[str] = Field(
        default_factory=list,
        max_length=2000,
        description="Health Connect record IDs superseded via UpsertionChange before updated samples are ingested",
    )
    exclude_idempotency_keys: List[str] = Field(
        default_factory=list,
        max_length=2000,
        description="Optional idempotency keys of newly uploaded updated versions that must NEVER be soft-deleted during replacement reconciliation",
    )


class HealthMeasurementReconcileResponse(BaseModel):
    """Summary of soft-deleted and superseded records during Health Connect reconciliation."""
    cycle_id: str
    soft_deleted_count: int = 0
    replaced_count: int = 0


# ==============================================================================
# HR-01: AUTHORITATIVE CLINICAL BASELINE SCHEMAS
# ==============================================================================

class ClinicalBaselineHrSample(BaseModel):
    """
    Single raw timestamped Heart Rate sample sent from smartwatch / Health Connect
    for authoritative server-side clinical baseline calculation (HR-01).
    Raw samples are validated and filtered server-side without client-side averaging.
    """
    bpm: int = Field(..., description="Raw heart rate value in BPM")
    measured_at: datetime = Field(..., description="Original sensor UTC timestamp")
    sample_id: Optional[str] = Field(
        default=None,
        max_length=256,
        description="Deterministic external sample identifier (e.g. hc:hr:<recordId>:<epochMs>)",
    )
    data_origin: Optional[str] = Field(
        default=None,
        max_length=128,
        description="Originating package/app (e.g. com.sec.android.app.shealth)",
    )
    recording_method: Optional[str] = Field(
        default=None,
        max_length=64,
        description="Health Connect recording method (automatically_recorded, active_recorded, manual_entry, unknown)",
    )
    source_device: Optional[str] = Field(
        default=None,
        max_length=128,
        description="Source wearable model/manufacturer string if reported",
    )
    is_reliable_quality: bool = Field(
        default=True,
        description="False when sensor/origin marks sample unreliable or manually entered",
    )
    is_simulated: bool = Field(
        default=False,
        description="Simulated/synthetic samples are strictly excluded from authoritative clinical baseline",
    )


class ClinicalBaselineProvenance(BaseModel):
    """Structured provenance for the authoritative clinical HR baseline."""
    source: str = Field(
        ...,
        description="watch_sensor | manual_input",
    )
    data_origins: List[str] = Field(default_factory=list)
    recording_methods: List[str] = Field(default_factory=list)
    source_devices: List[str] = Field(default_factory=list)
    is_simulated: bool = False
    raw_samples_persisted_count: int = 0
    raw_samples_deduplicated_count: int = 0


class ClinicalBaselineCreateRequest(BaseModel):
    """
    HR-01 request to compute and persist the authoritative clinical HR baseline
    strictly on Backend for a patient's MedicalCycle.
    """
    cycle_id: str = Field(
        ...,
        min_length=3,
        max_length=64,
        description="Target medical cycle identifier",
    )
    mode: Literal["watch_24h_history", "manual_input"] = Field(
        ...,
        description="watch_24h_history (raw 24h watch HR samples) or manual_input (explicit single manual entry)",
    )
    samples: List[ClinicalBaselineHrSample] = Field(
        default_factory=list,
        max_length=20000,
        description="Raw 24-hour HR samples (used when mode == 'watch_24h_history')",
    )
    window_start_utc: Optional[datetime] = Field(
        default=None,
        description="Requested UTC start of the 24-hour baseline window",
    )
    window_end_utc: Optional[datetime] = Field(
        default=None,
        description="Requested UTC end of the 24-hour baseline window",
    )
    samsung_average_hr_bpm: Optional[float] = Field(
        default=None,
        ge=float(PULSE_MIN),
        le=float(PULSE_MAX),
        description="Optional ready Samsung Health / Health Connect 24h average HR if available via existing integration",
    )
    samsung_average_source: Optional[str] = Field(
        default=None,
        max_length=200,
        description="Provenance string for samsung_average_hr_bpm (e.g. health_connect_aggregate_bpm_avg:com.sec.android.app.shealth)",
    )
    manual_pulse_bpm: Optional[int] = Field(
        default=None,
        ge=PULSE_MIN,
        le=PULSE_MAX,
        description="Single manually entered resting pulse (required when mode == 'manual_input')",
    )
    measured_at: Optional[datetime] = Field(
        default=None,
        description="Optional UTC timestamp for manual_input entry",
    )

    @model_validator(mode="after")
    def validate_mode_fields(self) -> "ClinicalBaselineCreateRequest":
        if self.mode == "manual_input":
            if self.manual_pulse_bpm is None:
                raise ValueError("manual_pulse_bpm is required when mode='manual_input'.")
        if self.window_start_utc is not None and self.window_end_utc is not None:
            ws = self.window_start_utc
            we = self.window_end_utc
            if ws.tzinfo is None:
                ws = ws.replace(tzinfo=timezone.utc)
            if we.tzinfo is None:
                we = we.replace(tzinfo=timezone.utc)
            if we <= ws:
                raise ValueError("window_end_utc must be strictly after window_start_utc.")
            if (we - ws) > timedelta(hours=25):
                raise ValueError(
                    "Clinical baseline window cannot exceed 25 hours (24h + 1h DST tolerance)."
                )
        return self


class ClinicalBaselineResponse(BaseModel):
    """
    Authoritative server-computed Clinical HR Baseline for a MedicalCycle (HR-01).
    Shared verbatim between Backend storage, Frontend Baseline Vitals UI, and Primary/NEO Consilium.
    """
    schema_version: int = 1
    patient_id: str
    cycle_id: str
    version: int = 0
    status: Literal["ready", "insufficient_data", "not_found"] = "ready"
    origin: Optional[Literal["watch_24h_history", "manual_input"]] = None
    median_hr_bpm: Optional[int] = Field(
        default=None,
        description="Authoritative integer mathematical median HR (BPM), rounded half-up from exact median",
    )
    median_hr_bpm_exact: Optional[float] = Field(
        default=None,
        description="Exact mathematical median HR (e.g. 72.5 for even sample counts)",
    )
    samsung_average_hr_bpm: Optional[float] = Field(
        default=None,
        description="Optional Samsung Health / Health Connect ready average HR if available",
    )
    samsung_average_source: Optional[str] = Field(
        default=None,
        description="Source identifier for samsung_average_hr_bpm",
    )
    measurement_period_start_utc: Optional[datetime] = None
    measurement_period_end_utc: Optional[datetime] = None
    requested_window_start_utc: Optional[datetime] = None
    requested_window_end_utc: Optional[datetime] = None
    requested_window_hours: float = 24.0
    valid_measurement_count: int = 0
    raw_submitted_count: int = 0
    excluded_invalid_count: int = 0
    excluded_duplicate_count: int = 0
    temporal_coverage_hours: float = 0.0
    covered_hour_buckets: int = 0
    total_hour_buckets: int = 24
    coverage_ratio: float = 0.0
    completeness_status: Literal[
        "full",
        "partial",
        "minimal",
        "empty",
        "manual_single_reading",
        "not_found",
    ] = "not_found"
    completeness_note: str = ""
    computed_at_utc: Optional[datetime] = None
    provenance: Optional[ClinicalBaselineProvenance] = None


class WorkoutSessionTelemetryPoint(BaseModel):
    """Single authoritative valid HR sample belonging strictly to one WorkoutSession (HR-03)."""
    measured_at_utc: datetime
    pulse: int = Field(..., ge=20, le=300)
    external_record_id: Optional[str] = None
    source: str = "watch_sensor"


class WorkoutSessionTelemetryResponse(BaseModel):
    """
    Authoritative Backend full-session telemetry and statistics for a single WorkoutSession (HR-03).

    Guarantees:
    - Single source of truth for WorkoutSession chart and MIN / AVG / MAX.
    - Full session (never a rolling window).
    - Strictly isolated to `(cycle_id, session_id)` and `phase == 'workout'`.
    - Excludes previous workouts, Normal, Recovery, historical Health Connect, simulated, and invalid/0 BPM rows.
    """
    session_id: str
    cycle_id: str
    status: str = Field(description="active | recovering | completed")
    started_at_utc: datetime
    activity_confirmed_at_utc: Optional[datetime] = None
    workout_completed_at_utc: Optional[datetime] = None
    total_valid_count: int = 0
    min_bpm: Optional[int] = None
    avg_bpm: Optional[int] = None
    avg_bpm_exact: Optional[float] = None
    max_bpm: Optional[int] = None
    last_measured_at_utc: Optional[datetime] = None
    generated_at_utc: datetime
    points: List[WorkoutSessionTelemetryPoint] = Field(default_factory=list)
