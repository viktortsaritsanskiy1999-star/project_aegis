from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.reports import (
    ClientMetricScalar,
    ClientUserWellnessReport,
    ClientWellnessDataQuality,
    _assert_no_internal_leak_in_text,
)

FIRST_DAY_PENDING_PLACEHOLDER: str = (
    "Your first wellness summary will appear here after your first day of monitoring."
)


class WellnessStatus(str, Enum):
    """Execution status of the daily internal Wellness analysis."""
    READY = "ready"
    NO_DATA = "no_data"


class WellnessDayStatus(str, Enum):
    """Client-facing lifecycle status of a day inside the Wellness Journal."""
    PENDING = "pending"
    PROCESSING = "processing"
    READY = "ready"
    NO_DATA = "no_data"
    FAILED_RETRYABLE = "failed_retryable"


class WellnessTriggerType(str, Enum):
    """Trigger source that initiated daily Wellness analysis."""
    WAKE_UP = "wake_up"
    SCHEDULED_MIDDAY = "scheduled_midday"
    COMPLETED_DAY = "completed_day"
    MANUAL = "manual"


class PatientTimezoneSetting(BaseModel):
    """Explicitly configured patient timezone setting."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    cycle_id: str
    patient_id: str
    timezone: str = "UTC"
    updated_at_utc: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class WellnessTimezoneUpdateRequest(BaseModel):
    """Client request to synchronize the patient's IANA timezone for Wellness Daily."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    timezone: str = Field(
        ...,
        min_length=1,
        max_length=64,
        description="Valid IANA timezone identifier (e.g., 'Europe/Moscow', 'UTC')",
    )


class WellnessTimezoneResponse(BaseModel):
    """Confirmed patient timezone response for the active medical cycle."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    cycle_id: str
    timezone: str
    updated_at_utc: str


class WellnessTimeWindow(BaseModel):
    """Temporal boundaries of the analyzed wellness period."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    start_utc: str
    end_utc: str
    user_timezone: str = "UTC"
    calendar_week: int = Field(default=1, ge=1)
    calendar_day: int = Field(default=1, ge=1, le=7)
    is_complete_day: bool = True


class HeartRateContextStats(BaseModel):
    """Deterministic heart rate statistics for a verified physiological context."""
    model_config = ConfigDict(extra="forbid")

    min_bpm: int
    median_bpm: float
    avg_bpm: float
    max_bpm: int
    sample_count: int = Field(..., ge=1)


class PostWorkoutRecoveryStats(BaseModel):
    """Deterministic post-workout heart rate recovery metrics."""
    model_config = ConfigDict(extra="forbid")

    workout_peak_bpm: Optional[int] = None
    recovery_min_bpm: Optional[int] = None
    recovery_avg_bpm: Optional[float] = None
    bpm_drop_from_peak: Optional[int] = None
    recovery_duration_minutes: Optional[float] = None
    recovery_sample_count: int = Field(default=0, ge=0)
    rebound_spike_detected: bool = False


class DeterministicHrEpisode(BaseModel):
    """
    Deterministically detected sustained elevated-rate or low-rate observation.
    Never labeled as a confirmed clinical arrhythmia/tachycardia/bradycardia diagnosis.
    """
    model_config = ConfigDict(extra="forbid")

    episode_index: int = Field(..., ge=1)
    direction: Literal["elevated_rate_observation", "low_rate_observation"]
    start_utc: str
    end_utc: str
    duration_minutes: float = Field(..., ge=0.0)
    sample_count: int = Field(..., ge=2)
    peak_or_nadir_bpm: int
    median_bpm: float
    context: Literal[
        "workout",
        "post_workout_recovery",
        "sleep",
        "resting",
        "active",
        "daytime_unknown_activity",
        "nighttime_unknown_activity",
        "unknown",
    ] = "unknown"
    confidence: Literal["high", "moderate", "low"] = "moderate"
    threshold_used_bpm: int
    threshold_source: str = "fallback"
    notes: Optional[str] = None


class HeartRateSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_bpm: int
    avg_bpm: float
    max_bpm: int
    sample_count: int
    median_bpm: Optional[float] = None
    iqr_bpm: Optional[float] = None
    resting: Optional[HeartRateContextStats] = None
    daytime: Optional[HeartRateContextStats] = None
    nighttime: Optional[HeartRateContextStats] = None
    sleep: Optional[HeartRateContextStats] = None
    active: Optional[HeartRateContextStats] = None
    workout: Optional[HeartRateContextStats] = None
    post_workout_recovery: Optional[PostWorkoutRecoveryStats] = None
    elevated_rate_episodes: List[DeterministicHrEpisode] = Field(default_factory=list)
    low_rate_episodes: List[DeterministicHrEpisode] = Field(default_factory=list)
    isolated_artifact_count: int = Field(default=0, ge=0)
    isolated_artifact_notes: List[str] = Field(default_factory=list)
    # In-range valid HR stats (excluding out-of-range <35 or >210 bpm technical glitches)
    valid_min_bpm: Optional[int] = None
    valid_max_bpm: Optional[int] = None
    valid_median_bpm: Optional[float] = None
    valid_avg_bpm: Optional[float] = None
    valid_sample_count: Optional[int] = None


class BloodPressureSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    min_systolic: int
    avg_systolic: float
    max_systolic: int
    min_diastolic: int
    avg_diastolic: float
    max_diastolic: int
    sample_count: int
    median_systolic: Optional[float] = None
    median_diastolic: Optional[float] = None


class SpO2ContextStats(BaseModel):
    """Deterministic SpO2 statistics for daytime or nighttime/sleep context."""
    model_config = ConfigDict(extra="forbid")

    min_spo2: int
    median_spo2: float
    avg_spo2: float
    max_spo2: int
    sample_count: int = Field(..., ge=1)


class DeterministicSpO2Episode(BaseModel):
    """Deterministically detected sustained low-reading SpO2 episode."""
    model_config = ConfigDict(extra="forbid")

    episode_index: int = Field(..., ge=1)
    start_utc: str
    end_utc: str
    duration_minutes: float = Field(..., ge=0.0)
    sample_count: int = Field(..., ge=2)
    min_spo2: int
    median_spo2: float
    context: Literal["sleep", "nighttime", "daytime", "workout", "unknown"] = "unknown"
    confidence: Literal["high", "moderate", "low"] = "moderate"
    threshold_used_spo2: int = 94
    notes: Optional[str] = None


class SpO2Summary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_spo2: int
    avg_spo2: float
    max_spo2: int
    sample_count: int
    median_spo2: Optional[float] = None
    daytime: Optional[SpO2ContextStats] = None
    nighttime: Optional[SpO2ContextStats] = None
    monitoring_mode: Literal[
        "none", "sparse_spot", "periodic", "continuous_nighttime"
    ] = "sparse_spot"
    low_reading_episodes: List[DeterministicSpO2Episode] = Field(default_factory=list)
    isolated_low_artifacts: int = Field(default=0, ge=0)
    sensor_uncertainty_notes: List[str] = Field(default_factory=list)
    # In-range valid SpO2 stats (excluding out-of-range <65% or >100% sensor glitches)
    valid_min_spo2: Optional[int] = None
    valid_max_spo2: Optional[int] = None
    valid_median_spo2: Optional[float] = None
    valid_avg_spo2: Optional[float] = None
    valid_sample_count: Optional[int] = None


class SleepPhasesSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deep_hours: Optional[float] = None
    rem_hours: Optional[float] = None
    light_hours: Optional[float] = None
    awake_hours: Optional[float] = None


class SleepSessionDetail(BaseModel):
    """A single deduplicated sleep session reported by a verified source."""
    model_config = ConfigDict(extra="forbid")

    session_key: str
    sleep_start_utc: Optional[str] = None
    sleep_end_utc: Optional[str] = None
    duration_hours: float = Field(..., ge=0.0)
    is_confirmed_wake_up: bool = False


class SleepSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sleep_hours: float
    sleep_start_utc: Optional[str] = None
    sleep_end_utc: Optional[str] = None
    phases: Optional[SleepPhasesSummary] = None
    quality: Optional[str] = None
    sleep_score: Optional[float] = None
    is_confirmed_wake_up: bool = False
    sessions: List[SleepSessionDetail] = Field(default_factory=list)
    awakenings_count: Optional[int] = None
    sleep_hr_median_bpm: Optional[float] = None
    sleep_hr_min_bpm: Optional[int] = None
    sleep_spo2_median: Optional[float] = None
    sleep_spo2_min: Optional[int] = None
    quality_is_device_estimate: bool = True
    phases_source_provided: bool = False
    duplicate_sessions_ignored: int = Field(default=0, ge=0)


class WorkoutSessionDetail(BaseModel):
    """A single verified workout session summary."""
    model_config = ConfigDict(extra="forbid")

    workout_type: str = "workout"
    start_utc: Optional[str] = None
    end_utc: Optional[str] = None
    duration_minutes: Optional[float] = None
    avg_bpm: Optional[float] = None
    max_bpm: Optional[int] = None
    recovery_min_bpm: Optional[int] = None
    sample_count: int = Field(default=0, ge=0)
    source_confirmed: bool = True


class ActivitySummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    step_count: Optional[int] = None
    activity_minutes: Optional[int] = None
    workout_type: Optional[str] = None
    workout_avg_bpm: Optional[float] = None
    workout_max_bpm: Optional[int] = None
    recovery_min_bpm: Optional[int] = None
    steps_aggregation_mode: Optional[str] = None
    duplicate_step_records_ignored: int = Field(default=0, ge=0)
    workouts: List[WorkoutSessionDetail] = Field(default_factory=list)
    sedentary_minutes: Optional[int] = None
    distance_meters: Optional[float] = None
    floors_climbed: Optional[float] = None
    active_calories_kcal: Optional[float] = None
    total_calories_kcal: Optional[float] = None


class ScalarMetricDistribution(BaseModel):
    """Deterministic distribution for conditional secondary watch metrics."""
    model_config = ConfigDict(extra="forbid")

    min_value: float
    median_value: float
    avg_value: float
    max_value: float
    total_value: Optional[float] = Field(
        default=None,
        description="Deduplicated daily sum populated strictly for additive interval metrics (e.g. active_calories_kcal, total_calories_kcal).",
    )
    sample_count: int = Field(..., ge=1)
    unit: str
    is_device_estimate: bool = False


class OtherWatchMetricsSummary(BaseModel):
    """Conditionally populated only when verified source records supply these metrics."""
    model_config = ConfigDict(extra="forbid")

    hrv_rmssd_ms: Optional[ScalarMetricDistribution] = None
    respiratory_rate_rpm: Optional[ScalarMetricDistribution] = None
    skin_temperature_c: Optional[ScalarMetricDistribution] = None
    stress_score: Optional[ScalarMetricDistribution] = None
    additional_metrics: Dict[str, ScalarMetricDistribution] = Field(default_factory=dict)


class WellnessThresholdContext(BaseModel):
    """Read-only observation threshold & baseline provenance (never modifies Mode 2 rules)."""
    model_config = ConfigDict(extra="forbid")

    source: Literal["pro", "fallback", "unavailable"] = "fallback"
    source_report_type: str = "default_bounds"
    min_observation_bpm: Optional[int] = None
    max_observation_bpm: Optional[int] = None
    spike_delta_bpm: Optional[int] = None
    baseline_pulse_bpm: Optional[int] = None
    baseline_source: str = "unavailable"
    spo2_low_observation_threshold: int = 94
    diagnostic_interpretation_approved: bool = False
    applied_context_note: str = (
        "Observation bounds are non-diagnostic monitoring references; elevated/low readings "
        "must be described as elevated-rate/low-rate observations rather than confirmed diagnoses."
    )


class MeasurementGap(BaseModel):
    """Explicitly recorded time gap inside the observation window with zero measurements."""
    model_config = ConfigDict(extra="forbid")

    start_utc: str
    end_utc: str
    duration_hours: float = Field(..., ge=0.0)


class WellnessCoverageSummary(BaseModel):
    """Deterministic measurement coverage, gaps, deduplication, and source purity."""
    model_config = ConfigDict(extra="forbid")

    window_duration_hours: float = Field(default=0.0, ge=0.0)
    is_complete_24h_window: bool = False
    active_measurement_hours: int = Field(default=0, ge=0)
    coverage_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    longest_gap_hours: float = Field(default=0.0, ge=0.0)
    measurement_gaps: List[MeasurementGap] = Field(default_factory=list)
    duplicate_measurements_ignored: int = Field(default=0, ge=0)
    excluded_simulated_count: int = Field(default=0, ge=0)
    excluded_historical_count: int = Field(default=0, ge=0)
    missing_categories: List[str] = Field(default_factory=list)


class WellnessPriorDayComparison(BaseModel):
    """Deterministic comparison against recent valid prior days within the SAME active cycle."""
    model_config = ConfigDict(extra="forbid")

    comparable_days_count: int = Field(default=0, ge=0)
    prior_days_window_labels: List[str] = Field(default_factory=list)
    prior_median_bpm_avg: Optional[float] = None
    median_bpm_delta: Optional[float] = None
    prior_resting_median_bpm_avg: Optional[float] = None
    resting_median_bpm_delta: Optional[float] = None
    prior_sleep_hours_avg: Optional[float] = None
    sleep_hours_delta: Optional[float] = None
    prior_step_count_avg: Optional[float] = None
    step_count_delta: Optional[int] = None
    prior_min_spo2_avg: Optional[float] = None
    min_spo2_delta: Optional[float] = None
    longitudinal_notes: List[str] = Field(default_factory=list)


class Mode2ObjectiveMetrics(BaseModel):
    """Category 1: Strictly objective measurements & metrics during Mode 2 episode."""
    model_config = ConfigDict(extra="forbid")

    min_pulse: int = Field(..., ge=20, le=300)
    max_pulse: int = Field(..., ge=20, le=300)
    trigger_pulse: int = Field(..., ge=20, le=300)
    baseline_pulse: int = Field(..., ge=20, le=250)
    pulse_dynamics: List[Dict[str, Any]] = Field(default_factory=list)
    spo2_min: Optional[int] = Field(default=None, ge=50, le=100)
    spo2_max: Optional[int] = Field(default=None, ge=50, le=100)
    spo2_history: List[Dict[str, Any]] = Field(default_factory=list)
    duration_minutes: float = Field(default=0.0, ge=0.0)
    telemetry_samples_count: int = Field(default=0, ge=0)
    telemetry_gaps: List[str] = Field(default_factory=list)


class Mode2UserFacts(BaseModel):
    """Category 2: Verbatim user statements, confirmed workout context, and symptoms."""
    model_config = ConfigDict(extra="forbid")

    workout_context: str = Field(..., description="confirmed_workout, not_working_out, or unknown")
    user_statements: List[str] = Field(default_factory=list)
    confirmed_symptoms: List[str] = Field(default_factory=list)


class Mode2ModelContext(BaseModel):
    """Category 3: Model interpretations, significant changes, and Athena interactions."""
    model_config = ConfigDict(extra="forbid")

    athena_events_count: int = Field(default=0, ge=0)
    significant_changes: List[str] = Field(default_factory=list)
    is_normalized: bool = False
    model_notes: Optional[str] = None


class Mode2EpisodeWellnessSummary(BaseModel):
    """Structured summary of a single Mode 2 episode for Wellness Daily analysis."""
    model_config = ConfigDict(extra="forbid")

    episode_id: str
    started_at_utc: str
    closed_at_utc: Optional[str] = None
    event_type: str
    measurement_source: str
    objective_metrics: Mode2ObjectiveMetrics
    user_facts: Mode2UserFacts
    model_context: Mode2ModelContext


class WellnessBiometricsSummary(BaseModel):
    """Deterministic factual evidence package of verified physical measurements during the window."""
    model_config = ConfigDict(extra="forbid")

    heart_rate: Optional[HeartRateSummary] = None
    blood_pressure: Optional[BloodPressureSummary] = None
    spo2: Optional[SpO2Summary] = None
    sleep: Optional[SleepSummary] = None
    activity: Optional[ActivitySummary] = None
    other_metrics: Optional[OtherWatchMetricsSummary] = None
    threshold_context: Optional[WellnessThresholdContext] = None
    coverage: Optional[WellnessCoverageSummary] = None
    prior_days_comparison: Optional[WellnessPriorDayComparison] = None
    mode2_episodes: List[Mode2EpisodeWellnessSummary] = Field(default_factory=list)
    sources_present: List[str] = Field(default_factory=list)
    has_manual_input: bool = False
    has_sensor_data: bool = False
    total_measurements: int = 0
    questionable_datapoints_count: int = 0


class WellnessEpisodeEvaluation(BaseModel):
    """Gemini Flash evaluation of an individual Mode 2 episode."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    episode_id: str
    workout_context: str
    analysis: str


class WellnessModelOutput(BaseModel):
    """
    Structured Gemini Flash clinical interpretation output for ATHENA (SERVER_ONLY, PROMPT A).
    Backward-compatible with legacy 5-field outputs while supporting all 13 deep handoff sections.
    """
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # 13 PROMPT A structured internal handoff sections
    coverage_and_data_quality: Optional[str] = None
    cardiovascular_findings: Optional[str] = None
    heart_rate_event_analysis: List[str] = Field(default_factory=list)
    oxygenation_findings: Optional[str] = None
    sleep_and_recovery: Optional[str] = None
    physical_activity: Optional[str] = None
    other_available_metrics: Optional[str] = None
    longitudinal_patterns: Optional[str] = None
    mode2_episode_evaluations: List[WellnessEpisodeEvaluation] = Field(default_factory=list)
    important_observations: List[str] = Field(default_factory=list)
    limitations_and_uncertainties: List[str] = Field(default_factory=list)
    possible_follow_up_context: List[str] = Field(default_factory=list)
    summary_for_athena: str = Field(
        ...,
        min_length=1,
        description="Comprehensive factual & physiological handoff for ATHENA clinical context & Section B of Athena Daily Journal",
    )

    # Backward-compatible legacy aliases preserved for AthenaChatService / existing tests
    observed_trends: List[str] = Field(default_factory=list)
    limitations_and_gaps: List[str] = Field(default_factory=list)
    questionable_measurements: List[str] = Field(default_factory=list)
    episode_evaluations: List[WellnessEpisodeEvaluation] = Field(default_factory=list)

    @model_validator(mode="after")
    def sync_legacy_and_deep_fields(self) -> "WellnessModelOutput":
        if self.mode2_episode_evaluations and not self.episode_evaluations:
            self.episode_evaluations = list(self.mode2_episode_evaluations)
        elif self.episode_evaluations and not self.mode2_episode_evaluations:
            self.mode2_episode_evaluations = list(self.episode_evaluations)

        if self.limitations_and_uncertainties and not self.limitations_and_gaps:
            self.limitations_and_gaps = list(self.limitations_and_uncertainties)
        elif self.limitations_and_gaps and not self.limitations_and_uncertainties:
            self.limitations_and_uncertainties = list(self.limitations_and_gaps)

        if self.important_observations and not self.observed_trends:
            self.observed_trends = list(self.important_observations)
        elif self.observed_trends and not self.important_observations:
            self.important_observations = list(self.observed_trends)
        return self


class UserWellnessNarrativeOutput(BaseModel):
    """
    Gemini Flash structured narrative output for PROMPT B (USER WELLNESS REPORT).
    Backend deterministically populates `metrics` and `data_quality` from verified aggregation;
    any metrics returned by the model are treated as informational only and replaced by Backend values.
    """
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(..., min_length=1, max_length=200)
    summary: str = Field(..., min_length=1)
    highlights: List[str] = Field(default_factory=list)
    metrics: Dict[str, ClientMetricScalar] = Field(default_factory=dict)
    activity_overview: str = Field(..., min_length=1)
    sleep_overview: str = Field(..., min_length=1)
    heart_rate_overview: str = Field(..., min_length=1)
    oxygenation_overview: str = Field(..., min_length=1)
    daily_takeaway: str = Field(..., min_length=1)
    coverage_notice: str = Field(..., min_length=1)

    @model_validator(mode="after")
    def validate_no_internal_leakage(self) -> "UserWellnessNarrativeOutput":
        for fname in (
            "title",
            "summary",
            "activity_overview",
            "sleep_overview",
            "heart_rate_overview",
            "oxygenation_overview",
            "daily_takeaway",
            "coverage_notice",
        ):
            _assert_no_internal_leak_in_text(getattr(self, fname), fname)
        for idx, item in enumerate(self.highlights):
            _assert_no_internal_leak_in_text(item, f"highlights[{idx}]")
        return self


class DualWellnessModelOutput(BaseModel):
    """
    Strict combined schema for validated dual-audience completed-day output.
    """
    model_config = ConfigDict(extra="forbid")

    internal_analysis: WellnessModelOutput
    user_report: Optional[UserWellnessNarrativeOutput] = None


class DualWellnessRawEnvelope(BaseModel):
    """
    Transport-level envelope passed to GeminiGateway.generate_structured so that
    `internal_analysis` (PROMPT A) and `user_report` (PROMPT B) are parsed and
    strictly validated INDEPENDENTLY in WellnessDailyService.
    `user_report` is intentionally typed as `Any` on the transport envelope so even
    a non-dict malformed `user_report` (e.g. list/string/bool) NEVER aborts delivery
    of ATHENA's `internal_analysis`.
    """
    model_config = ConfigDict(extra="allow")

    internal_analysis: Optional[Dict[str, Any]] = None
    user_report: Any = None
    summary_for_athena: Optional[str] = None


class WellnessDailyReport(BaseModel):
    """
    Durable, versioned daily Wellness report persisted as SERVER_ONLY in model_reports.
    Strictly separates verified measured facts from Gemini Flash model interpretations.
    """
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    report_id: str
    cycle_id: str
    patient_id: str
    sprint_id: Optional[str] = None
    audit_call_id: Optional[str] = None
    calendar_week: int = Field(default=1, ge=1)
    calendar_day: int = Field(default=1, ge=1, le=7)
    status: WellnessStatus
    trigger: WellnessTriggerType
    window: WellnessTimeWindow
    is_partial_day: bool = False
    window_complete: bool = True
    factual_summary: WellnessBiometricsSummary
    interpretation: Optional[WellnessModelOutput] = None
    summary: Optional[str] = None  # Compatibility helper for AthenaDailyJournal discovery
    assessment: Optional[str] = None  # Compatibility helper for AthenaDailyJournal discovery
    created_at_utc: str


# ==============================================================================
# CLIENT-FACING WELLNESS JOURNAL API SCHEMAS (DESIGN-INDEPENDENT)
# ==============================================================================


class WellnessJournalDayEntry(BaseModel):
    """Single day card/row entry inside a Week folder of the Wellness Journal."""
    model_config = ConfigDict(extra="forbid")

    calendar_week: int = Field(..., ge=1)
    calendar_day: int = Field(..., ge=1, le=7)
    report_date: Optional[str] = None
    period_start_utc: Optional[str] = None
    period_end_utc: Optional[str] = None
    status: WellnessDayStatus
    is_placeholder: bool = False
    placeholder_text: Optional[str] = None
    report_id: Optional[str] = None
    title: Optional[str] = None
    summary: Optional[str] = None
    highlights: List[str] = Field(default_factory=list)
    metrics: Dict[str, ClientMetricScalar] = Field(default_factory=dict)
    data_quality: Optional[ClientWellnessDataQuality] = None
    has_full_report: bool = False
    updated_at_utc: Optional[str] = None


class WellnessJournalWeekGroup(BaseModel):
    """Week folder grouping days in reverse-chronological order (latest ready day on top)."""
    model_config = ConfigDict(extra="forbid")

    week_number: int = Field(..., ge=1)
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    ready_days_count: int = Field(default=0, ge=0)
    total_days_count: int = Field(default=0, ge=0)
    days: List[WellnessJournalDayEntry] = Field(default_factory=list)


class WellnessJournalResponse(BaseModel):
    """
    Read-only response for GET /api/v1/client/wellness/journal.
    Hierarchy: Patient (implicit via JWT) -> Active Medical Cycle -> Week -> Day -> User Report.
    Latest week on top; within each week, latest day on top.
    """
    model_config = ConfigDict(extra="forbid")

    cycle_id: str
    user_timezone: str = "UTC"
    current_week: int = Field(default=1, ge=1)
    current_day: int = Field(default=1, ge=1, le=7)
    is_initial_empty_cycle: bool = False
    total_ready_reports: int = Field(default=0, ge=0)
    weeks: List[WellnessJournalWeekGroup] = Field(default_factory=list)


class WellnessDailyReportDetailResponse(BaseModel):
    """Read-only response for GET /api/v1/client/wellness/reports/{week}/{day} or /by-id/{report_id}."""
    model_config = ConfigDict(extra="forbid")

    cycle_id: str
    calendar_week: int = Field(..., ge=1)
    calendar_day: int = Field(..., ge=1, le=7)
    report_date: Optional[str] = None
    period_start_utc: Optional[str] = None
    period_end_utc: Optional[str] = None
    user_timezone: str = "UTC"
    status: WellnessDayStatus
    is_placeholder: bool = False
    placeholder_text: Optional[str] = None
    report_id: Optional[str] = None
    report: Optional[ClientUserWellnessReport] = None
    created_at_utc: Optional[str] = None


class WellnessSyncStatusResponse(BaseModel):
    """Minimal read-only sync & report readiness status for GET /api/v1/client/wellness/sync-status."""
    model_config = ConfigDict(extra="forbid")

    cycle_id: str
    user_timezone: str = "UTC"
    latest_measurement_at_utc: Optional[str] = None
    latest_measurement_ingested_at_utc: Optional[str] = None
    latest_measurement_source: Optional[str] = None
    latest_ready_report_id: Optional[str] = None
    latest_ready_week: Optional[int] = None
    latest_ready_day: Optional[int] = None
    latest_ready_period_end_utc: Optional[str] = None
    latest_ready_created_at_utc: Optional[str] = None
    journal_state: Literal[
        "pending", "processing", "ready", "no_data", "failed_retryable"
    ] = "pending"
    pending_days_count: int = Field(default=0, ge=0)
    processing_days_count: int = Field(default=0, ge=0)
    ready_days_count: int = Field(default=0, ge=0)
    no_data_days_count: int = Field(default=0, ge=0)
    failed_retryable_days_count: int = Field(default=0, ge=0)
    has_retryable_error: bool = False
