from datetime import datetime, timezone, timedelta
from enum import Enum
import math
from typing import Any, Dict, List, Optional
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
    Explicit telemetry ingestion class separating real-time Mode 2 streams from
    delayed background watch sync (Health Connect / watch batch) and historical imports.
    """
    LIVE = "live"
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


def has_valid_standalone_wellness_metadata(raw_metadata: Optional[Dict[str, Any]]) -> bool:
    """
    Returns True iff raw_metadata carries at least one technically valid structured
    non-vital wellness metric already consumed by WellnessDailyService (sleep, steps,
    activity/workout, HRV, respiratory rate, skin temperature, stress score).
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
    if _is_finite_number_in_range(raw_metadata.get("workout_duration_minutes"), 0, 1440, strict_min=True):
        return True
    if _is_finite_number_in_range(raw_metadata.get("hrv_rmssd_ms"), 1, 500):
        return True
    if _is_finite_number_in_range(raw_metadata.get("respiratory_rate"), 4, 80):
        return True
    if _is_finite_number_in_range(raw_metadata.get("skin_temperature_c"), 25.0, 45.0):
        return True
    if _is_finite_number_in_range(raw_metadata.get("stress_score"), 0, 100):
        return True

    extra = raw_metadata.get("extra_metrics")
    if isinstance(extra, dict) and extra:
        for cal_key in ("active_calories_kcal", "total_calories_kcal"):
            if cal_key in extra:
                raw_cal = extra[cal_key]
                cal_val = raw_cal.get("value") if isinstance(raw_cal, dict) else raw_cal
                if _is_finite_number_in_range(cal_val, 0, 25000):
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
        elif resolved_mode == IngestionMode.LIVE and self.is_historical is True:
            raise ValueError("ingestion_mode='live' conflicts with is_historical=True.")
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
        ...,
        min_length=1,
        max_length=5000,
        description="List of measurements to ingest atomically",
    )

    @model_validator(mode="after")
    def validate_batch_ingestion_mode_consistency(self) -> "HealthMeasurementCreateBatch":
        if self.as_historical is True:
            for idx, m in enumerate(self.measurements):
                if m.ingestion_mode in (IngestionMode.LIVE, IngestionMode.SYNC_BACKFILL):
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


class HealthMeasurementBatchResponse(BaseModel):
    """Client-facing response for batch ingestion."""
    cycle_id: str
    total_received: int
    recorded_count: int
    deduplicated_count: int
    items: List[HealthMeasurementResponse]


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
