from datetime import datetime
import re
from typing import Any, Dict, List, Literal, Union
from pydantic import BaseModel, Field, ConfigDict, field_validator, model_validator
from app.schemas.privacy import PrivacyLevel

# Strictly primitive scalar types allowed inside client-facing metrics
ClientMetricScalar = Union[str, int, float, bool, None]

# Forbidden internal / SERVER_ONLY clinical tokens that must NEVER appear in CLIENT_FACING Wellness text
FORBIDDEN_CLIENT_WELLNESS_MARKERS = (
    "pro_general_shelf",
    "pro_training_shelf",
    "summary_for_athena",
    "server_only",
    "athena_active_strategy",
    "chief_physician_internal",
    "deputy_synthesis",
    "developer prompt",
    "system instruction",
    "internal handoff",
    "athena_daily_journal",
    "athena_mode2_episode",
    "audit_call_id",
    "wellness_daily_report",
    "mode2",
    "mode 2",
    "prompt a",
    "prompt b",
    "episode_id",
)

_FORBIDDEN_CLIENT_WELLNESS_REGEXES = (
    (re.compile(r"\bathena\b", re.IGNORECASE), "athena"),
)


def _assert_no_internal_leak_in_text(text: str, field_name: str) -> str:
    low = text.lower()
    for marker in FORBIDDEN_CLIENT_WELLNESS_MARKERS:
        if marker in low:
            raise ValueError(
                f"Security Violation: Forbidden internal marker '{marker}' detected in client-facing field '{field_name}'."
            )
    for pattern, label in _FORBIDDEN_CLIENT_WELLNESS_REGEXES:
        if pattern.search(text):
            raise ValueError(
                f"Security Violation: Forbidden internal reference '{label}' detected in client-facing field '{field_name}'."
            )
    return text


def _validate_scalar_metrics(v: Any) -> Dict[str, ClientMetricScalar]:
    if not isinstance(v, dict):
        raise ValueError("metrics must be a dictionary of scalar values.")
    for k, val in v.items():
        if isinstance(val, (dict, list, tuple, set)):
            raise ValueError(
                f"Nested non-scalar structure is forbidden in client metrics key '{k}'."
            )
    return v


class ClientDatedSystemEntry(BaseModel):
    """
    Strict allowlist entry for dated user-facing organ system reports (Human Silhouette).
    Forbids any extra or unapproved fields.
    """
    model_config = ConfigDict(extra="forbid")

    date: str = Field(..., min_length=1, max_length=64)
    summary: str = Field(..., min_length=1)
    has_changes: bool = Field(default=True)


class ClientUserWorkoutReport(BaseModel):
    """
    Strict allowlist structure for user-facing Workout Intelligence reports.
    Forbids internal_analysis, athena_handoff, training_shelf, and any unapproved keys.
    """
    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="Workout Summary", min_length=1, max_length=200)
    summary: str = Field(..., min_length=1)
    report_date: str | None = Field(default=None, max_length=64)
    highlights: List[str] = Field(default_factory=list)
    metrics: Dict[str, ClientMetricScalar] = Field(default_factory=dict)

    @field_validator("metrics", mode="before")
    @classmethod
    def ensure_scalar_metrics_only(cls, v: Any) -> Dict[str, ClientMetricScalar]:
        return _validate_scalar_metrics(v)


class ClientWellnessDataQuality(BaseModel):
    """
    Safe, client-facing data quality and availability metadata for a daily User Wellness Report.
    Strictly excludes internal telemetry IDs, audit logs, and clinical reasoning.
    """
    model_config = ConfigDict(extra="forbid")

    completeness_level: Literal["full", "partial", "limited", "no_data"] = "no_data"
    measured_hours_coverage: float | None = Field(default=None, ge=0.0, le=48.0)
    window_duration_hours: float | None = Field(default=None, ge=0.0, le=48.0)
    is_complete_day_period: bool = True
    total_measurements: int = Field(default=0, ge=0)
    heart_rate_samples: int = Field(default=0, ge=0)
    spo2_samples: int = Field(default=0, ge=0)
    spo2_monitoring_mode: Literal[
        "none", "sparse_spot", "periodic", "continuous_nighttime"
    ] = "none"
    has_sleep_data: bool = False
    has_sleep_stages: bool = False
    has_activity_data: bool = False
    has_workout_data: bool = False
    has_manual_input: bool = False
    has_sensor_data: bool = False
    missing_categories: List[str] = Field(default_factory=list)
    informational_disclaimer: str = Field(
        default="This daily wellness summary is informational only and is not a medical diagnosis or substitute for professional medical care.",
        min_length=1,
        max_length=400,
    )


class ClientUserWellnessReport(BaseModel):
    """
    Strict allowlist structure for CLIENT_FACING daily User Wellness Reports (PROMPT B).
    All numerical metrics originate deterministically from Backend aggregation.
    Strictly forbids internal ATHENA reasoning, training shelves, and developer prompts.
    """
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    calendar_week: int = Field(..., ge=1)
    calendar_day: int = Field(..., ge=1, le=7)
    report_date: str = Field(..., min_length=4, max_length=64)
    period_start_utc: str = Field(..., min_length=10, max_length=64)
    period_end_utc: str = Field(..., min_length=10, max_length=64)
    user_timezone: str = Field(default="UTC", min_length=1, max_length=64)
    status: Literal["ready", "no_data"] = "ready"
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
    data_quality: ClientWellnessDataQuality = Field(default_factory=ClientWellnessDataQuality)

    @field_validator("metrics", mode="before")
    @classmethod
    def ensure_scalar_metrics_only(cls, v: Any) -> Dict[str, ClientMetricScalar]:
        return _validate_scalar_metrics(v)

    @model_validator(mode="after")
    def ensure_no_internal_leakage(self) -> "ClientUserWellnessReport":
        text_fields = {
            "title": self.title,
            "summary": self.summary,
            "activity_overview": self.activity_overview,
            "sleep_overview": self.sleep_overview,
            "heart_rate_overview": self.heart_rate_overview,
            "oxygenation_overview": self.oxygenation_overview,
            "daily_takeaway": self.daily_takeaway,
            "coverage_notice": self.coverage_notice,
        }
        for fname, val in text_fields.items():
            _assert_no_internal_leak_in_text(val, fname)
        for idx, h in enumerate(self.highlights):
            _assert_no_internal_leak_in_text(h, f"highlights[{idx}]")
        for k, val in self.metrics.items():
            _assert_no_internal_leak_in_text(str(k), f"metrics.key({k})")
            if isinstance(val, str):
                _assert_no_internal_leak_in_text(val, f"metrics[{k}]")
        return self


VALID_DASHBOARD_SYSTEM_STATUSES = frozenset({"optimal", "attention", "priority", "noData"})
VALID_DASHBOARD_SYSTEM_IDS = frozenset({
    "nervous",
    "respiratory",
    "gi_tract",
    "immune_blood",
    "endocrine",
    "cardiovascular",
    "renal",
    "musculoskeletal",
})


class ClientReportContent(BaseModel):
    """
    Strict allowlist structure for user-facing client reports.
    Supports both flat user reports and nested {"user_workout_report": {...}} payloads.
    Only explicitly declared user-friendly fields are permitted (extra='forbid').
    Arbitrary dictionaries, nested clinical structures, and internal shelves are rejected.
    """
    model_config = ConfigDict(extra="forbid")

    title: str = Field(default="Aegis Wellness Summary", min_length=1, max_length=200)
    summary: str = Field(..., min_length=1)
    report_date: str | None = Field(default=None, max_length=64)
    system_key: str | None = Field(default=None, max_length=64)
    dashboard_system_id: str | None = Field(default=None, max_length=64)
    system_status: str | None = Field(default=None, max_length=32)
    has_changes: bool | None = Field(default=None)
    highlights: List[str] = Field(default_factory=list)
    metrics: Dict[str, ClientMetricScalar] = Field(default_factory=dict)
    entries: List[ClientDatedSystemEntry] = Field(default_factory=list)
    user_workout_report: ClientUserWorkoutReport | None = Field(default=None)
    user_wellness_report: ClientUserWellnessReport | None = Field(default=None)

    @field_validator("dashboard_system_id", mode="before")
    @classmethod
    def validate_dashboard_system_id(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("dashboard_system_id must be a non-empty string when provided.")
        clean = v.strip()
        if clean not in VALID_DASHBOARD_SYSTEM_IDS:
            raise ValueError(
                f"Invalid dashboard_system_id '{clean}'. Allowed: {sorted(VALID_DASHBOARD_SYSTEM_IDS)}"
            )
        return clean

    @field_validator("system_status", mode="before")
    @classmethod
    def validate_system_status(cls, v: Any) -> str | None:
        if v is None:
            return None
        if not isinstance(v, str) or not v.strip():
            raise ValueError("system_status must be a non-empty string when provided.")
        clean = v.strip()
        if clean.lower() in ("nodata", "no_data"):
            return "noData"
        if clean.lower() in ("optimal", "attention", "priority"):
            return clean.lower()
        if clean not in VALID_DASHBOARD_SYSTEM_STATUSES:
            raise ValueError(
                f"Invalid system_status '{clean}'. Allowed: {sorted(VALID_DASHBOARD_SYSTEM_STATUSES)}"
            )
        return clean

    @model_validator(mode="before")
    @classmethod
    def normalize_workout_envelope(cls, data: Any) -> Any:
        """
        Explicitly normalizes {"user_workout_report": {...}} payloads so top-level
        summary and title are populated when omitted, while preserving user_workout_report
        and enforcing strict allowlist validation on both levels.
        """
        if not isinstance(data, dict) or "user_workout_report" not in data:
            return data

        uwr = data.get("user_workout_report")
        if not isinstance(uwr, dict):
            raise ValueError("user_workout_report must be a structured object.")

        normalized = dict(data)
        if "summary" not in normalized and "summary" in uwr:
            normalized["summary"] = uwr["summary"]
        if "title" not in normalized:
            uwr_title = uwr.get("title")
            normalized["title"] = (
                uwr_title if isinstance(uwr_title, str) and uwr_title.strip() else "Workout Summary"
            )
        return normalized

    @model_validator(mode="before")
    @classmethod
    def normalize_wellness_envelope(cls, data: Any) -> Any:
        """
        Explicitly normalizes {"user_wellness_report": {...}} payloads so top-level
        summary, title, report_date, highlights, and metrics are populated when omitted,
        while preserving user_wellness_report and enforcing strict allowlist validation.
        """
        if not isinstance(data, dict) or "user_wellness_report" not in data:
            return data

        uw = data.get("user_wellness_report")
        if uw is None:
            return data
        if not isinstance(uw, dict):
            raise ValueError("user_wellness_report must be a structured object.")

        normalized = dict(data)
        if "summary" not in normalized and "summary" in uw:
            normalized["summary"] = uw["summary"]
        if "title" not in normalized:
            uw_title = uw.get("title")
            normalized["title"] = (
                uw_title if isinstance(uw_title, str) and uw_title.strip() else "Daily Wellness Summary"
            )
        if "report_date" not in normalized and uw.get("report_date"):
            normalized["report_date"] = uw["report_date"]
        if "highlights" not in normalized and isinstance(uw.get("highlights"), list):
            normalized["highlights"] = uw["highlights"]
        if "metrics" not in normalized and isinstance(uw.get("metrics"), dict):
            normalized["metrics"] = uw["metrics"]
        return normalized

    @field_validator("metrics", mode="before")
    @classmethod
    def ensure_scalar_metrics_only(cls, v: Any) -> Dict[str, ClientMetricScalar]:
        return _validate_scalar_metrics(v)


class ClientModelReportResponse(BaseModel):
    """
    Safe client-facing response schema for model reports.
    Strictly forbids server_only reports and enforces the ClientReportContent allowlist.
    """
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    report_id: str
    cycle_id: str
    sprint_id: str | None = None
    session_id: str | None = None
    model: str
    report_type: str
    privacy_level: PrivacyLevel
    version: int
    content: ClientReportContent
    created_at: datetime

    @field_validator("privacy_level", mode="before")
    @classmethod
    def validate_privacy(cls, v: Any) -> PrivacyLevel:
        if isinstance(v, str):
            return PrivacyLevel.from_str(v)
        return v

    @model_validator(mode="after")
    def ensure_client_facing_only(self) -> "ClientModelReportResponse":
        if self.privacy_level != PrivacyLevel.CLIENT_FACING:
            raise ValueError(
                f"Security Violation: Report '{self.report_id}' has privacy_level='{self.privacy_level.value}' "
                "and cannot be serialized for client delivery."
            )
        return self


class ModelReportCreate(BaseModel):
    """Internal server schema for creating model reports."""
    model_config = ConfigDict(extra="forbid")

    report_id: str = Field(..., min_length=3, max_length=64)
    cycle_id: str = Field(..., min_length=3, max_length=64)
    sprint_id: str | None = None
    session_id: str | None = None
    model: str = Field(..., min_length=1, max_length=64)
    report_type: str = Field(..., min_length=1, max_length=64)
    privacy_level: PrivacyLevel
    version: int = Field(default=1, ge=1)
    content: Dict[str, Any]

    @field_validator("privacy_level", mode="before")
    @classmethod
    def validate_privacy(cls, v: Any) -> PrivacyLevel:
        if isinstance(v, str):
            return PrivacyLevel.from_str(v)
        return v

    @model_validator(mode="after")
    def validate_client_content_allowlist(self) -> "ModelReportCreate":
        if self.privacy_level == PrivacyLevel.CLIENT_FACING:
            ClientReportContent.model_validate(self.content)
        return self
