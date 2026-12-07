from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field


class ClinicalReviewStatus(str, Enum):
    NOT_REVIEWED = "NOT_REVIEWED"
    REVIEWED_PASS = "REVIEWED_PASS"
    REVIEWED_FAIL = "REVIEWED_FAIL"
    NEEDS_CLINICAL_REVIEW = "NEEDS_CLINICAL_REVIEW"


class AuditMultimodalAttachment(BaseModel):
    """
    Immutable traceability metadata for a multimodal image/document attachment
    sent to Gemini Vision models without duplicating large raw medical binaries
    inside audit JSON files.
    """
    model_config = ConfigDict(extra="ignore")

    index: int = Field(..., description="Zero-based attachment order in the model request")
    sha256: str = Field(..., description="SHA-256 hex digest of decoded raw attachment bytes")
    mime_type: str = Field(..., description="MIME type sent in inlineData.mimeType")
    size_bytes: int = Field(..., description="Exact decoded byte length of the attachment")
    source_reference: Optional[str] = Field(
        None,
        description="Immutable reference to source document/report/page if available",
    )
    original_recoverable: bool = Field(
        default=False,
        description="True only when original binary bytes are persisted immutably in a linked store",
    )
    recovery_limitation: Optional[str] = Field(
        None,
        description="Explicit explanation when raw binary cannot be reconstructed from hash alone",
    )


class AuditAttemptRecord(BaseModel):
    """
    Record of a single physically executed provider API attempt belonging to a
    logical AI invocation (`AuditRecord.call_id`).
    """
    model_config = ConfigDict(extra="ignore")

    attempt_number: int = Field(..., description="1-based physical attempt index")
    started_at_utc: str = Field(..., description="ISO-8601 UTC start timestamp of this attempt")
    completed_at_utc: str = Field(..., description="ISO-8601 UTC completion timestamp of this attempt")
    latency_ms: float = Field(default=0.0, description="Duration of this physical attempt in milliseconds")
    model_name: str = Field(..., description="Exact resolved Gemini model identifier used in this attempt")
    http_status: Optional[int] = Field(None, description="HTTP status code returned by provider, if any")
    outcome: str = Field(
        ...,
        description="Attempt outcome (SUCCESS, HTTP_ERROR, TIMEOUT, TRANSPORT_ERROR, JSON_DECODE_ERROR, SCHEMA_ERROR, AUTH_OR_BILLING_ERROR)",
    )
    retry_reason: Optional[str] = Field(
        None,
        description="Reason triggering subsequent retry (None for terminal attempt)",
    )
    error_message: Optional[str] = Field(None, description="Sanitized error detail if attempt failed")
    token_usage: Optional[Dict[str, Optional[int]]] = Field(
        None,
        description="Provider-reported token usage for this attempt (None when absent; never fabricated)",
    )
    finish_reason: Optional[str] = Field(
        None,
        description="Provider-reported candidate finishReason for this attempt (None when absent)",
    )
    raw_response_text: Optional[str] = Field(
        None,
        description="Redacted verbatim response text received on this attempt, if available",
    )


class AuditLinkedReportRef(BaseModel):
    """Reference to a persisted SQLite ModelReport produced by or linked to an AI call."""
    model_config = ConfigDict(extra="ignore")

    report_id: str
    report_type: Optional[str] = None
    privacy_level: Optional[str] = None
    version: Optional[int] = None
    linked_at_utc: Optional[str] = None


class AuditRecord(BaseModel):
    """
    Immutable record of a logical Gemini LLM invocation stored as an encrypted audit artifact.
    Preserves exact unparsed model output, structured result, prompt hash/revision,
    structured multi-turn contents, multimodal references, full physical retry history,
    and one-to-many report lineage separately.
    """
    model_config = ConfigDict(extra="ignore")

    call_id: str = Field(..., description="Unique identifier of this logical model invocation")
    patient_id: str = Field(..., description="Target patient identifier")
    cycle_id: str = Field(..., description="Macro-cycle identifier")
    sprint_id: Optional[str] = Field(None, description="Weekly sprint identifier if applicable")
    session_id: Optional[str] = Field(None, description="Workout or clinical session identifier if applicable")
    thread_id: Optional[str] = Field(None, description="Athena chat thread identifier if applicable")
    episode_id: Optional[str] = Field(None, description="Emergency / Mode 2 episode identifier if applicable")
    stage: str = Field(..., description="Pipeline stage or consilium step name")

    model_role: str = Field(..., description="Model cascade role (flash_lite, flash, pro, vision)")
    model_name: str = Field(..., description="Exact resolved Gemini model identifier")
    clinical_task: Optional[str] = Field(None, description="Resolved GeminiClinicalTask value")
    thinking_level: Optional[str] = Field(None, description="Effective thinkingLevel applied to this call")

    max_output_tokens: Optional[int] = Field(None, description="Configured maxOutputTokens for this call")
    response_mime_type: Optional[str] = Field(None, description="Configured responseMimeType for this call")
    request_params: Optional[Dict[str, Any]] = Field(
        None,
        description="Exact effective provider request parameters (absent provider defaults remain omitted/None)",
    )

    git_revision: Optional[str] = Field(None, description="Git commit SHA or build revision if available")
    prompt_builder: Optional[str] = Field(None, description="Identifier of the prompt builder function/module")
    prompt_sha256: Optional[str] = Field(
        None,
        description="SHA-256 hex digest of the exact canonical system instruction + contents sent to the model",
    )

    system_instruction: Optional[str] = Field(None, description="Exact system prompt provided to the model")
    prompt: Optional[str] = Field(None, description="Exact user prompt text when single-turn prompt was sent")
    structured_contents: Optional[List[Dict[str, Any]]] = Field(
        None,
        description="Exact structured multi-turn contents array (inline binary replaced by immutable refs)",
    )
    multimodal_attachments: List[AuditMultimodalAttachment] = Field(
        default_factory=list,
        description="Ordered multimodal attachment hashes, MIME types, sizes, and immutable source refs",
    )
    input_context_summary: Optional[Dict[str, Any]] = Field(None, description="Structured input parameters or context summary")

    raw_response_text: str = Field(..., description="Unaltered verbatim raw response text directly from model")
    cleaned_json_text: Optional[str] = Field(None, description="Raw text stripped only of outer markdown code fences")
    parsed_json: Optional[Dict[str, Any]] = Field(None, description="JSON dictionary successfully parsed from raw text")

    status: str = Field(..., description="Logical invocation outcome status (SUCCESS, SCHEMA_ERROR, JSON_DECODE_ERROR, etc.)")
    schema_name: Optional[str] = Field(None, description="Expected Pydantic response schema name if structured")
    validation_error: Optional[str] = Field(None, description="Validation or decode error message if validation failed")

    token_usage: Optional[Dict[str, Optional[int]]] = Field(
        None,
        description="Provider-reported token usage for final attempt (None when not reported; never fabricated)",
    )
    finish_reason: Optional[str] = Field(
        None,
        description="Provider-reported finishReason for final attempt (None when not reported)",
    )

    started_at_utc: Optional[str] = Field(None, description="ISO-8601 UTC timestamp when logical invocation started")
    completed_at_utc: Optional[str] = Field(None, description="ISO-8601 UTC timestamp when logical invocation completed")
    latency_ms: float = Field(default=0.0, description="End-to-end logical call latency in milliseconds")
    created_at_utc: str = Field(..., description="ISO-8601 timestamp in UTC when inference finished")

    report_id: Optional[str] = Field(None, description="Primary linked ModelReport.report_id in SQLite database")
    privacy_level: Optional[str] = Field(None, description="Primary linked report privacy level (server_only or client_facing)")
    linked_reports: List[AuditLinkedReportRef] = Field(
        default_factory=list,
        description="All persisted SQLite reports (server_only and client_facing) linked to this logical call",
    )
    source_report_ids: List[str] = Field(
        default_factory=list,
        description="Upstream ModelReport.report_id references consumed as input context",
    )
    source_call_ids: List[str] = Field(
        default_factory=list,
        description="Upstream AuditRecord.call_id references consumed by this downstream stage",
    )

    attempt_number: int = Field(default=1, description="Final physical attempt number executed")
    total_attempts: int = Field(default=1, description="Total physical attempts executed for this logical call")
    physical_attempts_count: int = Field(default=1, description="Exact count of physical API attempts executed")
    attempts: List[AuditAttemptRecord] = Field(
        default_factory=list,
        description="Chronological history of every physical attempt associated with this logical call_id",
    )
    error_diagnostic_log: Optional[str] = Field(None, description="Diagnostic notes or retry logs")


class AuditRecordSummary(BaseModel):
    """Lightweight summary of an audit record for navigation trees and lists."""
    model_config = ConfigDict(from_attributes=True)

    call_id: str
    patient_id: str
    cycle_id: str
    sprint_id: Optional[str] = None
    thread_id: Optional[str] = None
    episode_id: Optional[str] = None
    stage: str
    model_role: str
    model_name: str
    clinical_task: Optional[str] = None
    thinking_level: Optional[str] = None
    prompt_builder: Optional[str] = None
    prompt_sha256: Optional[str] = None
    status: str
    schema_name: Optional[str] = None
    latency_ms: float
    created_at_utc: str
    report_id: Optional[str] = None
    linked_report_ids: List[str] = Field(default_factory=list)
    physical_attempts_count: int = 1
    token_usage: Optional[Dict[str, Optional[int]]] = None
    finish_reason: Optional[str] = None
    review_status: str = ClinicalReviewStatus.NOT_REVIEWED.value


class ClinicalReviewUpdateRequest(BaseModel):
    """Payload submitted by a qualified server administrator to record human clinical evaluation."""
    status: ClinicalReviewStatus
    reviewer_id: Optional[str] = Field(None, description="Identifier of the qualified medical/technical reviewer")
    notes: Optional[str] = Field(None, description="Human auditor clinical notes and observations")

    facts_accurate: Optional[bool] = None
    units_correct: Optional[bool] = None
    unjustified_conclusions_found: Optional[bool] = None
    cross_agent_consistent: Optional[bool] = None
    red_flags_identified: Optional[bool] = None
    strategy_aligns_with_inputs: Optional[bool] = None


class ClinicalReviewResponse(BaseModel):
    """Response showing live human quality review status for a call."""
    model_config = ConfigDict(from_attributes=True)

    review_id: str
    call_id: str
    patient_id: str
    cycle_id: str
    sprint_id: Optional[str] = None
    stage: Optional[str] = None
    status: str
    reviewer_id: Optional[str] = None
    reviewed_at: Optional[datetime] = None
    notes: Optional[str] = None

    facts_accurate: Optional[bool] = None
    units_correct: Optional[bool] = None
    unjustified_conclusions_found: Optional[bool] = None
    cross_agent_consistent: Optional[bool] = None
    red_flags_identified: Optional[bool] = None
    strategy_aligns_with_inputs: Optional[bool] = None
    updated_at: Optional[datetime] = None


class PersistedReportDetail(BaseModel):
    """Direct medical report record fetched from SQLite primary database."""
    model_config = ConfigDict(from_attributes=True)

    report_id: str
    cycle_id: str
    sprint_id: Optional[str] = None
    session_id: Optional[str] = None
    model: str
    report_type: str
    privacy_level: str
    version: int
    content: Dict[str, Any]
    created_at: datetime


class CallInspectionDetailResponse(BaseModel):
    """
    Complete inspection view returned to the local administrative dashboard.
    Combines audit record from storage, persisted SQLite medical report(s), and human review.
    """
    call: AuditRecord
    persisted_report: Optional[PersistedReportDetail] = None
    linked_persisted_reports: List[PersistedReportDetail] = Field(default_factory=list)
    review: Optional[ClinicalReviewResponse] = None


class AdminLoginRequest(BaseModel):
    """Request payload for exchanging administrative secret for an ephemeral session token."""
    secret: str = Field(..., description="Server administrative secret (AEGIS_API_SECRET)")


class AdminLoginResponse(BaseModel):
    """Ephemeral session token issued to browser admin console."""
    access_token: str
    token_type: str = "bearer"
    expires_in: int = 7200


class OrganStateSummary(BaseModel):
    """Client-facing state of a single human organ system."""
    system_key: str
    title: str
    status: str = "nominal"  # nominal, attention, critical
    color: str = "#10B981"  # hex color matching Flutter palette
    deficiency_score: int = 0
    summary: str = ""
    highlights: List[str] = Field(default_factory=list)
    metrics: Dict[str, Any] = Field(default_factory=dict)
    report_id: Optional[str] = None
    version: int = 1


class PatientPreviewResponse(BaseModel):
    """
    Exact patient view reproduction dataset matching Flutter mobile app contracts.
    """
    patient_id: str
    cycle_id: str
    active_stage: str
    cascade_status: Dict[str, Any]
    overall_report: Optional[Dict[str, Any]] = None
    system_reports: Dict[str, Dict[str, Any]] = Field(default_factory=dict)
    referral_status: Optional[Dict[str, Any]] = None
    referral_documents: List[Dict[str, Any]] = Field(default_factory=list)
    organ_states: List[OrganStateSummary] = Field(default_factory=list)
    trace_comparison: Dict[str, Any] = Field(default_factory=dict)


class UnifiedTimelineEvent(BaseModel):
    """A single normalized chronological patient event across autonomous processes."""
    event_id: str
    category: str  # TELEMETRY, WORKOUT, EMERGENCY, WELLNESS, ATHENA_CHAT, VISION_OCR, LAB_REVISION, PRIMARY_CONSILIUM, WEEKLY_CONSILIUM, NEO_REASSESSMENT, AI_INFERENCE, CLINICAL_REVIEW
    title: str
    description: str
    virtual_time: Optional[str] = None
    execution_time_utc: str
    status: str = "SUCCESS"  # SUCCESS, WARNING, ERROR, PENDING
    call_id: Optional[str] = None
    report_id: Optional[str] = None
    anomalies: List[str] = Field(default_factory=list)
    details: Dict[str, Any] = Field(default_factory=dict)


class UnifiedTimelineResponse(BaseModel):
    """Chronologically ordered ledger of all synthetic patient events."""
    patient_id: str
    total_events: int
    events: List[UnifiedTimelineEvent]
    anomaly_counts: Dict[str, int] = Field(default_factory=dict)
