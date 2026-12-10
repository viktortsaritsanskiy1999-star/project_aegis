import asyncio
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Literal, Optional
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.database import get_db
from app.models.medical_cycle import MedicalCycle
from app.repositories.anamnesis_draft_repository import AnamnesisDraftRepository
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository, ReportVersionConflictError
from app.schemas.lab_scheduling import (
    LabChangeType,
    LabDocumentRecord,
    LabDocumentStatus,
    LabManualEditRequest,
    LabManualEditResponse,
    LabRevisionPendingTask,
    LabSchedulingStatusResponse,
)
from app.services.lab_scheduling_service import LabSchedulingService
from app.schemas.consilium import (
    AnamnesisQuestionnaireAnswers,
    AnamnesisIntakeClientResponse,
    ClientVitalsThresholds,
    ConsiliumMode,
    EcgVisionIntakeClientResponse,
    LabLedgerStateResponse,
    LabVisionIntakeClientResponse,
    NeoActivationRequest,
    NeoActivationResponse,
    PrimaryConsiliumClientResponse,
    WeeklyConsiliumClientResponse,
    SYSTEM_KEYS,
)
from app.schemas.reports import ClientModelReportResponse
from app.security.auth import (
    GENERIC_CYCLE_ACCESS_DENIED_DETAIL,
    DeviceSession,
    require_device_session,
    require_scopes,
)
from app.security.tokens import (
    SCOPE_CASCADE_INTAKE,
    SCOPE_CASCADE_RUN,
    SCOPE_REPORTS_READ,
)
from app.services.gemini_gateway import GeminiGateway, GeminiGatewayError
from app.services.primary_consilium_service import (
    PrimaryConsiliumService,
    ConsiliumError,
    ConsiliumCycleNotFoundError,
    ConsiliumContextMissingError,
    ConsiliumClinicalReadinessError,
    ConsiliumQualityRejectionError,
    ConsiliumAnamnesisLockedError,
    ConsiliumConcurrencyConflictError,
    ConsiliumM1InFlightError,
    ConsiliumIdempotencyKeyConflictError,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PREPARATORY_ECG_REPORT_TYPE,
)
from app.services.lab_revision_consilium_service import (
    LabRevisionConsiliumService,
    LABORATORY_LEDGER_REPORT_TYPE,
)
from app.services.weekly_consilium_service import (
    WeeklyConsiliumService,
    WEEKLY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
)
from app.services.lab_vision_ocr_service import (
    LabVisionOcrService,
    LabVisionValidationError,
    LabOcrInFlightError,
    LabOcrIdempotencyKeyConflictError,
    PREPARATORY_OCR_REPORT_TYPE,
)
from app.services.ecg_vision_service import (
    EcgVisionService,
    EcgVisionValidationError,
    EcgUnrelatedImageError,
    EcgUploadLimitExceededError,
    EcgVisionInFlightError,
    EcgIdempotencyKeyConflictError,
    TELEMETRY_ECG_MAX_PHOTOS,
)
from app.services.clinical_automation_service import ClinicalAutomationService
from app.services.athena_chat_service import AthenaChatService
from app.services.neo_activation_service import (
    NeoConsiliumActivationService,
    NeoActivationError,
    NeoActivationPreconditionError,
    NeoActivationCycleNotFoundError,
    NeoActivationAccessDeniedError,
)

router = APIRouter(prefix="/api/v1/client", tags=["Client Medical Operations"])


# ==============================================================================
# DEPENDENCIES (OVERRIDEABLE IN TESTS)
# ==============================================================================

def get_gemini_gateway() -> GeminiGateway:
    """Dependency provider for GeminiGateway (overrideable in tests via dependency_overrides)."""
    return GeminiGateway()


def get_server_now_provider() -> Callable[[], datetime]:
    """Dependency provider for authoritative server UTC clock (overrideable in tests)."""
    return lambda: datetime.now(timezone.utc)


def resolve_active_cycle_for_patient(
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
) -> MedicalCycle:
    """
    Enforces active clinical cycle ownership for authenticated mobile client:
    - Resolves active cycle strictly for `session.patient_id`.
    - Never accepts `cycle_id` or `patient_id` parameter from client request body or query string.
    - Raises 404 Not Found if no active cycle exists for this patient.
    """
    repo = MedicalCycleRepository(db)
    active_cycle = repo.get_active_for_patient(session.patient_id)
    if active_cycle is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No active medical cycle found for authenticated patient '{session.patient_id}'.",
        )
    return active_cycle


# ==============================================================================
# SCHEMAS FOR CLIENT CIRCUIT
# ==============================================================================

class ClientAnamnesisIntakeRequest(BaseModel):
    """
    Client request payload for submitting raw questionnaire answers.
    `cycle_id` is optional and ignored if provided: the server resolves or
    provisions the active cycle for `session.patient_id` with Zero Oracle Leakage.
    """
    model_config = ConfigDict(extra="forbid")
    answers: AnamnesisQuestionnaireAnswers
    cycle_id: Optional[str] = Field(default=None, description="Optional; server authoritative session takes precedence")


class ClientReferralStatus(BaseModel):
    """Client-safe view of active referral status without internal clinical reasoning."""
    model_config = ConfigDict(extra="forbid")

    has_active_referral: bool = False
    status: Literal["none", "generating_document", "document_ready", "visit_confirmed"] = "none"
    document_generation_state: Literal["none", "generating", "ready", "temporarily_failed"] = "none"
    urgency: Optional[str] = None
    target_specialties: List[str] = Field(default_factory=list)
    clinical_reason_summary: Optional[str] = None
    document_report_id: Optional[str] = None
    created_at_utc: Optional[str] = None


class ClientCascadeStatusResponse(BaseModel):
    """Status summary of client clinical pipeline readiness for authenticated patient."""
    model_config = ConfigDict(extra="forbid")
    patient_id: str
    device_id: str
    has_active_cycle: bool
    active_cycle_id: Optional[str] = None
    has_preparatory_anamnesis: bool = False
    has_preparatory_vitals: bool = False
    has_preparatory_labs: bool = False
    has_preparatory_ecg: bool = False
    is_consilium_ready: bool = False
    consilium_missing_requirements: List[str] = Field(default_factory=list)
    is_primary_consilium_completed: bool = False
    has_unreviewed_lab_changes: bool = False
    current_weekly_sprint_id: Optional[str] = None
    weekly_sprint_number: Optional[int] = None
    is_weekly_consilium_completed: bool = False
    can_start_next_sprint: bool = False
    next_sprint_id: Optional[str] = None
    current_calendar_week: Optional[int] = None
    current_calendar_day: Optional[int] = None
    has_unanswered_routine_question: bool = False
    active_routine_question_id: Optional[str] = None
    active_routine_question_text: Optional[str] = None
    routine_question_reminders_count: int = 0
    can_send_routine_reminder: bool = False
    latest_curator_message_id: Optional[str] = None
    has_active_referral: bool = False
    referral_status: ClientReferralStatus = Field(default_factory=ClientReferralStatus)
    is_neo_reassessment: bool = False
    reassessment_status: Optional[str] = None
    active_cycle_status: Optional[str] = None
    previous_cycle_id: Optional[str] = None
    is_m1_in_flight: bool = False
    preparatory_anamnesis_version: Optional[int] = None
    preparatory_anamnesis_payload_hash: Optional[str] = None
    in_flight_m1_payload_hash: Optional[str] = None
    m1_lease_expires_at_utc: Optional[str] = None
    is_ecg_in_flight: bool = False
    preparatory_ecg_version: Optional[int] = None
    preparatory_ecg_report_id: Optional[str] = None
    preparatory_ecg_image_hash: Optional[str] = None
    preparatory_ecg_idempotency_key: Optional[str] = None
    in_flight_ecg_image_hash: Optional[str] = None
    in_flight_ecg_idempotency_key: Optional[str] = None
    ecg_lease_expires_at_utc: Optional[str] = None
    telemetry_ecg_attempts_used: int = 0
    telemetry_ecg_attempts_max: int = TELEMETRY_ECG_MAX_PHOTOS
    telemetry_ecg_attempts_remaining: int = TELEMETRY_ECG_MAX_PHOTOS
    is_lab_ocr_in_flight: bool = False
    preparatory_labs_version: Optional[int] = None
    preparatory_labs_report_id: Optional[str] = None
    preparatory_labs_operation_id: Optional[str] = None
    preparatory_labs_document_fingerprint: Optional[str] = None
    preparatory_labs_idempotency_key: Optional[str] = None
    in_flight_lab_ocr_operation_id: Optional[str] = None
    in_flight_lab_ocr_document_fingerprint: Optional[str] = None
    in_flight_lab_ocr_idempotency_key: Optional[str] = None
    lab_ocr_lease_expires_at_utc: Optional[str] = None
    is_primary_consilium_in_flight: bool = False
    primary_consilium_status: Literal[
        "idle",
        "in_flight",
        "prepared",
        "completed",
        "failed",
        "interrupted",
    ] = "idle"
    primary_consilium_stage: Literal[
        "idle",
        "specialists_running",
        "deputy_running",
        "chief_running",
        "finalizing",
        "prepared",
        "completed",
        "failed",
        "interrupted",
    ] = "idle"
    primary_consilium_completed_specialists: List[str] = Field(default_factory=list)
    primary_consilium_total_specialists: int = 8
    primary_consilium_deputy_completed: bool = False
    primary_consilium_chief_completed: bool = False
    primary_consilium_failed_stage: Optional[str] = None
    primary_consilium_error_code: Optional[str] = None
    primary_consilium_in_flight_idempotency_key: Optional[str] = None
    primary_consilium_last_idempotency_key: Optional[str] = None
    primary_consilium_lease_expires_at_utc: Optional[str] = None
    primary_consilium_updated_at_utc: Optional[str] = None


class ClientWeeklyConsiliumRunRequest(BaseModel):
    """
    Client request payload for triggering or recovering Weekly Consilium.
    `cycle_id` is optional and ignored: server authoritative session takes precedence.
    """
    model_config = ConfigDict(extra="forbid")
    sprint_id: Optional[str] = Field(default=None, description="Optional sprint_id")
    report_date: Optional[str] = Field(default=None, description="Optional report_date (YYYY-MM-DD)")
    cycle_id: Optional[str] = Field(default=None, description="Optional; server authoritative session takes precedence")


# ==============================================================================
# RESULT RECOVERY HELPER (IDEMPOTENCY)
# ==============================================================================

def _recover_primary_consilium_client_response(
    db: Session,
    cycle_id: str,
) -> Optional[PrimaryConsiliumClientResponse]:
    """
    Recovers existing client-facing Primary Consilium reports directly from storage.
    Guarantees zero duplicate Gemini API calls on client retries or reconnections.
    """
    report_repo = ModelReportRepository(db)
    overall_reports = report_repo.list_client_facing(
        cycle_id=cycle_id,
        report_type="user_overall_report",
    )
    if not overall_reports:
        return None

    latest_overall = overall_reports[0]
    overall_validated = ClientModelReportResponse.model_validate(latest_overall)
    content = latest_overall.content or {}
    report_date = str(content.get("report_date") or "")
    metrics = content.get("metrics") or {}

    system_reports: Dict[str, ClientModelReportResponse] = {}
    for sys_key in SYSTEM_KEYS:
        sys_reps = report_repo.list_client_facing(
            cycle_id=cycle_id,
            report_type=f"system_user_report_{sys_key}",
        )
        if sys_reps:
            system_reports[sys_key] = ClientModelReportResponse.model_validate(sys_reps[0])

    primary_service = PrimaryConsiliumService(db=db)
    mode = primary_service.detect_consilium_mode(cycle_id)

    return PrimaryConsiliumClientResponse(
        cycle_id=cycle_id,
        mode=mode,
        report_date=report_date or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        overall_report=overall_validated,
        system_reports=system_reports,
        vitals_thresholds=ClientVitalsThresholds(
            min_pessimum_bpm=int(metrics.get("min_pessimum_bpm", 45)),
            max_pessimum_bpm=int(metrics.get("max_pessimum_bpm", 115)),
            max_spike_delta_bpm=int(metrics.get("max_spike_delta_bpm", 25)),
        ),
    )


# ==============================================================================
# ROUTE ENDPOINTS
# ==============================================================================

@router.post(
    "/cascade/intake/anamnesis",
    response_model=AnamnesisIntakeClientResponse,
    summary="Submit raw anamnesis answers from mobile device (Patient-Isolated, Auto-Cycle)",
    description=(
        "Authorized mobile endpoint receiving 17-card questionnaire answers. "
        "Strictly requires `DeviceSession` with `cascade:intake` scope. "
        "If authenticated patient has no active cycle, atomically provisions Cycle 1. "
        "Executes server Anamnesis M1 in blind mode, saves server_only reports, "
        "and returns metadata confirmation without leaking private clinical reasoning."
    ),
)
async def submit_client_anamnesis_intake(
    payload: ClientAnamnesisIntakeRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CASCADE_INTAKE)),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> AnamnesisIntakeClientResponse:
    cycle_repo = MedicalCycleRepository(db)

    # 1. Atomically resolve or provision active cycle for authenticated patient
    cycle, _created = cycle_repo.get_or_create_active_for_patient(session.patient_id)

    def _notify_cycle_archivist_worker() -> None:
        worker = getattr(request.app.state, "automation_worker", None)
        if worker is not None:
            worker.notify()

    # 2. Invoke PrimaryConsiliumService with cross-process SQLite lease & content-hash idempotency
    service = PrimaryConsiliumService(db=db, gateway=gateway, now_provider=now_provider)
    try:
        intake_result = await service.process_anamnesis_intake(
            cycle_id=cycle.cycle_id,
            answers=payload.answers,
            idempotency_key=idempotency_key,
            on_neo_cycle_archival_enqueued=_notify_cycle_archivist_worker,
        )
        AnamnesisDraftRepository(db).mark_finalized_for_cycle(
            patient_id=session.patient_id,
            cycle_id=cycle.cycle_id,
            finalized_answers=payload.answers.model_dump(),
            now_utc=now_provider(),
        )
        if intake_result.idempotent_replay:
            response.headers["X-Aegis-Idempotent-Replay"] = "true"
        return intake_result
    except ConsiliumCycleNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ConsiliumM1InFlightError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={
                "Retry-After": str(exc.retry_after_seconds),
                "X-Aegis-Error-Code": exc.code,
            },
        ) from exc
    except ConsiliumIdempotencyKeyConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={
                "X-Aegis-Error-Code": exc.code,
            },
        ) from exc
    except (
        ConsiliumAnamnesisLockedError,
        ConsiliumConcurrencyConflictError,
        ReportVersionConflictError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except GeminiGatewayError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI Gateway is temporarily unavailable. Please retry later.",
        ) from exc
    except ConsiliumError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@router.get(
    "/cascade/status",
    response_model=ClientCascadeStatusResponse,
    summary="Get clinical readiness status for authenticated patient (Patient-Isolated)",
)
def get_client_cascade_status(
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes("cycle:read")),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> ClientCascadeStatusResponse:
    cycle_repo = MedicalCycleRepository(db)
    active_cycle = cycle_repo.get_active_for_patient(session.patient_id)

    if active_cycle is None:
        return ClientCascadeStatusResponse(
            patient_id=session.patient_id,
            device_id=session.device_id,
            has_active_cycle=False,
            current_weekly_sprint_id=None,
            weekly_sprint_number=None,
            is_weekly_consilium_completed=False,
            can_start_next_sprint=False,
            next_sprint_id=None,
            current_calendar_week=None,
            current_calendar_day=None,
            has_active_referral=False,
            referral_status=ClientReferralStatus(
                has_active_referral=False,
                status="none",
            ),
        )

    cycle_id = active_cycle.cycle_id
    report_repo = ModelReportRepository(db)
    primary_service = PrimaryConsiliumService(db=db, gateway=gateway, now_provider=now_provider)
    lab_service = LabRevisionConsiliumService(db=db, gateway=gateway)
    weekly_service = WeeklyConsiliumService(db=db, gateway=gateway, now_provider=now_provider)

    m1_reports = report_repo.list_server_only(cycle_id=cycle_id, report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE)
    has_m1 = len(m1_reports) > 0
    m1_version = m1_reports[0].version if has_m1 else None
    m1_payload_hash = primary_service.get_latest_m1_payload_hash(cycle_id) if has_m1 else None
    active_m1_lock = primary_service.get_active_m1_in_flight_lock(cycle_id)
    is_m1_in_flight = active_m1_lock is not None
    m1_lock_content = (active_m1_lock.content or {}) if active_m1_lock is not None else {}
    in_flight_m1_hash = m1_lock_content.get("payload_hash") if is_m1_in_flight else None
    m1_lease_expires = m1_lock_content.get("expires_at_utc") if is_m1_in_flight else None
    ecg_service = EcgVisionService(db=db, gateway=gateway, now_provider=now_provider)
    ecg_reports = report_repo.list_server_only(cycle_id=cycle_id, report_type=PREPARATORY_ECG_REPORT_TYPE)
    has_ecg = len(ecg_reports) > 0
    latest_ecg_rep = ecg_reports[0] if has_ecg else None
    latest_ecg_content = (latest_ecg_rep.content or {}) if latest_ecg_rep is not None else {}
    ecg_version = latest_ecg_rep.version if latest_ecg_rep is not None else None
    ecg_report_id = latest_ecg_rep.report_id if latest_ecg_rep is not None else None
    ecg_image_hash = latest_ecg_content.get("image_hash") if latest_ecg_rep is not None else None
    ecg_idem_key = latest_ecg_content.get("idempotency_key") if latest_ecg_rep is not None else None
    active_ecg_lock = ecg_service.get_active_ecg_in_flight_lock(cycle_id)
    is_ecg_in_flight = active_ecg_lock is not None
    ecg_lock_content = (active_ecg_lock.content or {}) if active_ecg_lock is not None else {}
    in_flight_ecg_hash = ecg_lock_content.get("image_hash") if is_ecg_in_flight else None
    in_flight_ecg_idem = ecg_lock_content.get("idempotency_key") if is_ecg_in_flight else None
    ecg_lease_expires = ecg_lock_content.get("expires_at_utc") if is_ecg_in_flight else None
    ecg_attempt_quota = ecg_service.get_telemetry_ecg_attempt_quota(
        cycle_id,
        max_attempts=TELEMETRY_ECG_MAX_PHOTOS,
    )
    lab_ocr_service = LabVisionOcrService(db=db, gateway=gateway, now_provider=now_provider)
    ocr_reports = report_repo.list_server_only(cycle_id=cycle_id, report_type=PREPARATORY_OCR_REPORT_TYPE)
    readiness = primary_service.evaluate_consilium_clinical_readiness(
        cycle_id,
        expected_patient_id=session.patient_id,
    )
    has_m1 = readiness.has_preparatory_anamnesis
    has_vitals = readiness.has_preparatory_vitals
    has_labs = readiness.has_preparatory_labs
    is_consilium_ready = readiness.is_consilium_ready
    consilium_missing_requirements = list(readiness.missing_requirements)
    latest_ocr_rep = ocr_reports[0] if ocr_reports else None
    latest_ocr_content = (latest_ocr_rep.content or {}) if latest_ocr_rep is not None else {}
    labs_ocr_version = latest_ocr_rep.version if latest_ocr_rep is not None else None
    labs_ocr_report_id = latest_ocr_rep.report_id if latest_ocr_rep is not None else None
    labs_ocr_op_id = latest_ocr_content.get("operation_id") if latest_ocr_rep is not None else None
    labs_ocr_doc_fp = latest_ocr_content.get("document_fingerprint") if latest_ocr_rep is not None else None
    labs_ocr_idem_key = latest_ocr_content.get("idempotency_key") if latest_ocr_rep is not None else None
    active_lab_locks = lab_ocr_service.list_active_lab_ocr_in_flight_locks(cycle_id)
    is_lab_ocr_in_flight = len(active_lab_locks) > 0
    lab_lock_content = (active_lab_locks[0].content or {}) if is_lab_ocr_in_flight else {}
    in_flight_lab_op_id = lab_lock_content.get("operation_id") if is_lab_ocr_in_flight else None
    in_flight_lab_doc_fp = lab_lock_content.get("document_fingerprint") if is_lab_ocr_in_flight else None
    in_flight_lab_idem = lab_lock_content.get("idempotency_key") if is_lab_ocr_in_flight else None
    lab_ocr_lease_expires = lab_lock_content.get("expires_at_utc") if is_lab_ocr_in_flight else None
    is_completed = primary_service.is_primary_consilium_completed(cycle_id)
    primary_runtime = primary_service.get_primary_consilium_runtime_status(cycle_id)

    ledger_state = lab_service.get_lab_ledger_state(cycle_id)
    has_unreviewed = ledger_state.has_unreviewed_lab_changes

    weekly_state = weekly_service.get_weekly_sprint_lifecycle_state(cycle_id)

    ref_athena_state = weekly_service.get_referral_state_for_athena(cycle_id)
    if ref_athena_state.get("lifecycle_status") != "none":
        has_active_ref = bool(ref_athena_state.get("has_active_referral", False))
        client_referral = ClientReferralStatus(
            has_active_referral=has_active_ref,
            status=ref_athena_state.get("lifecycle_status", "none"),
            document_generation_state=ref_athena_state.get("document_generation_state", "none"),
            urgency=ref_athena_state.get("urgency"),
            target_specialties=ref_athena_state.get("target_specialties") or [],
            clinical_reason_summary=ref_athena_state.get("clinical_reason_for_referral"),
            document_report_id=ref_athena_state.get("document_report_id"),
            created_at_utc=ref_athena_state.get("created_at_utc"),
        )
    else:
        has_active_ref = False
        client_referral = ClientReferralStatus(
            has_active_referral=False,
            status="none",
            document_generation_state="none",
        )

    athena_service = AthenaChatService(db=db, gateway=gateway, now_provider=now_provider)
    active_q = athena_service.get_active_routine_question(cycle_id)
    has_unanswered_q = active_q is not None and active_q.get("status") == "unanswered"
    active_q_id = active_q.get("question_id") if has_unanswered_q else None
    active_q_text = active_q.get("question_text") if has_unanswered_q else None
    reminders_cnt = int(active_q.get("reminders_count", 0)) if has_unanswered_q else 0
    max_reminders = int(active_q.get("max_reminders", 2)) if has_unanswered_q else 2
    can_remind = has_unanswered_q and (reminders_cnt < max_reminders)
    latest_curator_msg_id = athena_service.get_latest_curator_message_id(cycle_id)

    is_neo = active_cycle.status == "pending_reassessment"
    lineage_reps = report_repo.list_server_only(cycle_id=cycle_id, report_type="neo_cycle_lineage")
    previous_cycle_id: Optional[str] = None
    if lineage_reps:
        is_neo = True
        raw_prev = (lineage_reps[0].content or {}).get("previous_cycle_id")
        if isinstance(raw_prev, str) and raw_prev.strip():
            previous_cycle_id = raw_prev.strip()
    if is_neo:
        if primary_service.is_neo_consilium_activated(cycle_id):
            reassess_status = "activated"
        elif primary_service.is_neo_consilium_prepared(cycle_id):
            reassess_status = "prepared"
        else:
            reassess_status = "pending_reassessment"
    else:
        reassess_status = None

    return ClientCascadeStatusResponse(
        patient_id=session.patient_id,
        device_id=session.device_id,
        has_active_cycle=True,
        active_cycle_id=cycle_id,
        has_preparatory_anamnesis=has_m1,
        has_preparatory_vitals=has_vitals,
        has_preparatory_labs=has_labs,
        has_preparatory_ecg=has_ecg,
        is_consilium_ready=is_consilium_ready,
        consilium_missing_requirements=consilium_missing_requirements,
        is_primary_consilium_completed=is_completed,
        has_unreviewed_lab_changes=has_unreviewed,
        current_weekly_sprint_id=weekly_state.current_weekly_sprint_id,
        weekly_sprint_number=weekly_state.weekly_sprint_number,
        is_weekly_consilium_completed=weekly_state.is_weekly_consilium_completed,
        can_start_next_sprint=weekly_state.can_start_next_sprint,
        next_sprint_id=weekly_state.next_sprint_id,
        current_calendar_week=weekly_state.current_calendar_week,
        current_calendar_day=weekly_state.current_calendar_day,
        has_unanswered_routine_question=has_unanswered_q,
        active_routine_question_id=active_q_id,
        active_routine_question_text=active_q_text,
        routine_question_reminders_count=reminders_cnt,
        can_send_routine_reminder=can_remind,
        latest_curator_message_id=latest_curator_msg_id,
        has_active_referral=has_active_ref,
        referral_status=client_referral,
        is_neo_reassessment=is_neo,
        reassessment_status=reassess_status,
        active_cycle_status=active_cycle.status,
        previous_cycle_id=previous_cycle_id,
        is_m1_in_flight=is_m1_in_flight,
        preparatory_anamnesis_version=m1_version,
        preparatory_anamnesis_payload_hash=m1_payload_hash,
        in_flight_m1_payload_hash=in_flight_m1_hash,
        m1_lease_expires_at_utc=m1_lease_expires,
        is_ecg_in_flight=is_ecg_in_flight,
        preparatory_ecg_version=ecg_version,
        preparatory_ecg_report_id=ecg_report_id,
        preparatory_ecg_image_hash=ecg_image_hash,
        preparatory_ecg_idempotency_key=ecg_idem_key,
        in_flight_ecg_image_hash=in_flight_ecg_hash,
        in_flight_ecg_idempotency_key=in_flight_ecg_idem,
        ecg_lease_expires_at_utc=ecg_lease_expires,
        telemetry_ecg_attempts_used=ecg_attempt_quota["attempts_used"],
        telemetry_ecg_attempts_max=ecg_attempt_quota["attempts_max"],
        telemetry_ecg_attempts_remaining=ecg_attempt_quota["attempts_remaining"],
        is_lab_ocr_in_flight=is_lab_ocr_in_flight,
        preparatory_labs_version=labs_ocr_version,
        preparatory_labs_report_id=labs_ocr_report_id,
        preparatory_labs_operation_id=labs_ocr_op_id,
        preparatory_labs_document_fingerprint=labs_ocr_doc_fp,
        preparatory_labs_idempotency_key=labs_ocr_idem_key,
        in_flight_lab_ocr_operation_id=in_flight_lab_op_id,
        in_flight_lab_ocr_document_fingerprint=in_flight_lab_doc_fp,
        in_flight_lab_ocr_idempotency_key=in_flight_lab_idem,
        lab_ocr_lease_expires_at_utc=lab_ocr_lease_expires,
        **primary_runtime,
    )


@router.post(
    "/cascade/intake/labs",
    response_model=LabVisionIntakeClientResponse,
    summary="Upload laboratory document images and run Vision OCR for authenticated patient (Patient-Isolated, Auto-Cycle)",
    description=(
        "Patient-scoped endpoint receiving 1 to 15 laboratory document images (JPEG, PNG, WEBP, HEIC/HEIF) or PDFs. "
        "Strictly requires authenticated `DeviceSession` with `cascade:intake` scope. "
        "Atomically resolves or provisions the active clinical cycle for the authenticated patient without "
        "allowing arbitrary client-supplied cycle IDs. Validates real document magic bytes and resource limits, "
        "extracts laboratory markers via server-side Gemini Vision OCR under a cross-process SQLite lease, "
        "and atomically synchronizes observations into the versioned laboratory ledger."
    ),
)
@router.post(
    "/labs/upload",
    response_model=LabVisionIntakeClientResponse,
    include_in_schema=False,
)
async def submit_client_lab_document_intake(
    response: Response,
    files: Optional[List[UploadFile]] = File(None),
    file: Optional[UploadFile] = File(None),
    is_correction: bool = Form(default=False),
    sample_date: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CASCADE_INTAKE)),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> LabVisionIntakeClientResponse:
    upload_files: List[UploadFile] = []
    if files:
        upload_files.extend(files)
    elif file:
        upload_files.append(file)

    if not upload_files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one laboratory report image page must be uploaded.",
        )

    # 1. Atomically resolve or provision active cycle for authenticated patient
    cycle_repo = MedicalCycleRepository(db)
    cycle, _created = cycle_repo.get_or_create_active_for_patient(session.patient_id)

    # 2. Process lab documents via LabVisionOcrService with cross-process SQLite lease,
    # operation-level idempotency, atomic document recording, and ledger integration
    service = LabVisionOcrService(
        db=db,
        gateway=gateway,
        now_provider=now_provider,
    )
    try:
        lab_result = await service.process_lab_images(
            cycle_id=cycle.cycle_id,
            files=upload_files,
            is_correction=is_correction,
            sample_date_override=sample_date,
            patient_id=session.patient_id,
            idempotency_key=idempotency_key,
            record_documents=True,
        )
        if lab_result.idempotent_replay:
            response.headers["X-Aegis-Idempotent-Replay"] = "true"
        return lab_result
    except ConsiliumCycleNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except LabOcrInFlightError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={
                "Retry-After": str(exc.retry_after_seconds),
                "X-Aegis-Error-Code": exc.code,
            },
        ) from exc
    except LabOcrIdempotencyKeyConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={"X-Aegis-Error-Code": exc.code},
        ) from exc
    except (ConsiliumConcurrencyConflictError, ReportVersionConflictError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except LabVisionValidationError as exc:
        if isinstance(exc.__cause__, GeminiGatewayError):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Gemini Vision OCR extraction failed. Please retry later: {exc.__cause__}",
            ) from exc
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except GeminiGatewayError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Gemini Vision OCR extraction failed. Please retry later.",
        ) from exc
    except ConsiliumError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get(
    "/labs/state",
    response_model=LabLedgerStateResponse,
    summary="Get laboratory ledger history, operation recovery state, and documents for authenticated patient (Patient-Isolated)",
    description=(
        "Returns full laboratory ledger for patient's active cycle: "
        "all markers with dates, units, reference intervals, version history, "
        "unreviewed laboratory changes flag, and operation-level OCR recovery metadata "
        "(including unconfirmed markers and per-document technical status)."
    ),
)
def get_client_lab_ledger_state(
    operation_id: Optional[str] = Query(default=None, max_length=128),
    idempotency_key: Optional[str] = Query(default=None, max_length=128),
    document_fingerprint: Optional[str] = Query(default=None, max_length=128),
    cycle: MedicalCycle = Depends(resolve_active_cycle_for_patient),
    db: Session = Depends(get_db),
    _scope: DeviceSession = Depends(require_scopes("cycle:read")),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> LabLedgerStateResponse:
    lab_service = LabRevisionConsiliumService(db=db, gateway=gateway, now_provider=now_provider)
    ledger_state = lab_service.get_lab_ledger_state(cycle.cycle_id)
    ocr_service = LabVisionOcrService(db=db, gateway=gateway, now_provider=now_provider)
    return ocr_service.enrich_ledger_state_with_ocr_recovery(
        ledger_state,
        operation_id=operation_id,
        idempotency_key=idempotency_key,
        document_fingerprint=document_fingerprint,
    )

@router.post(
    "/cascade/labs/manual-edit",
    response_model=LabManualEditResponse,
    summary="Submit manual edits or corrections to laboratory markers (with 15-minute debounce change detection)",
    description=(
        "Applies manual patient adjustments or error corrections to laboratory markers. "
        "Strictly verifies meaningful changes against current ledger baseline. "
        "Meaningful changes reset the 15-minute debounce countdown for background Lab Revision. "
        "Empty or identical values (e.g. 4 -> 4) result in NO_CHANGE without timer reset."
    ),
)
async def submit_client_lab_manual_edit(
    payload: LabManualEditRequest,
    cycle: MedicalCycle = Depends(resolve_active_cycle_for_patient),
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CASCADE_INTAKE)),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> LabManualEditResponse:
    scheduling_service = LabSchedulingService(db=db, gateway=gateway, now_provider=now_provider)
    try:
        return scheduling_service.process_manual_edit(
            cycle_id=cycle.cycle_id,
            patient_id=session.patient_id,
            mutations=payload.mutations,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except (ConsiliumConcurrencyConflictError, ReportVersionConflictError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc


@router.get(
    "/cascade/labs/scheduling-status",
    response_model=LabSchedulingStatusResponse,
    summary="Get background Lab Revision scheduling status (debounce, cooldown, readiness, and OCR operation recovery)",
)
def get_client_lab_scheduling_status(
    operation_id: Optional[str] = Query(default=None, max_length=128),
    idempotency_key: Optional[str] = Query(default=None, max_length=128),
    document_fingerprint: Optional[str] = Query(default=None, max_length=128),
    cycle: MedicalCycle = Depends(resolve_active_cycle_for_patient),
    db: Session = Depends(get_db),
    _scope: DeviceSession = Depends(require_scopes("cycle:read")),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> LabSchedulingStatusResponse:
    scheduling_service = LabSchedulingService(db=db, gateway=gateway, now_provider=now_provider)
    return scheduling_service.get_scheduling_status(
        cycle.cycle_id,
        operation_id=operation_id,
        idempotency_key=idempotency_key,
        document_fingerprint=document_fingerprint,
    )



@router.post(
    "/cascade/intake/ecg",
    response_model=EcgVisionIntakeClientResponse,
    summary="Upload electrocardiogram image and run Vision ECG for authenticated patient (Patient-Isolated, Auto-Cycle)",
    description=(
        "Patient-scoped endpoint receiving an electrocardiogram tracing image (JPEG, PNG, WEBP, HEIC/HEIF). "
        "Strictly requires authenticated `DeviceSession` with `cascade:intake` scope. "
        "Atomically resolves or provisions the active clinical cycle for the authenticated patient without "
        "allowing arbitrary client-supplied cycle IDs or patient IDs. Validates real image magic bytes and 10MB limit, "
        "extracts ECG features via server-side Gemini Vision under server_only privacy level, "
        "and securely returns operational metadata without leaking internal clinical hypotheses."
    ),
)
@router.post(
    "/ecg/upload",
    response_model=EcgVisionIntakeClientResponse,
    include_in_schema=False,
)
async def submit_client_ecg_document_intake(
    response: Response,
    file: Optional[UploadFile] = File(None),
    files: Optional[List[UploadFile]] = File(None),
    record_date: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CASCADE_INTAKE)),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> EcgVisionIntakeClientResponse:
    target_file = file
    if target_file is None and files:
        target_file = files[0]

    if not target_file:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="An electrocardiogram image file must be uploaded.",
        )

    # 1. Atomically resolve or provision active cycle for authenticated patient
    cycle_repo = MedicalCycleRepository(db)
    cycle, _created = cycle_repo.get_or_create_active_for_patient(session.patient_id)

    # 2. Process ECG image via EcgVisionService with cross-process SQLite lease & content-hash idempotency
    service = EcgVisionService(
        db=db,
        gateway=gateway,
        now_provider=now_provider,
    )
    try:
        ecg_result = await service.process_ecg_image(
            cycle_id=cycle.cycle_id,
            file=target_file,
            record_date_override=record_date,
            idempotency_key=idempotency_key,
            max_uploads_for_stage=TELEMETRY_ECG_MAX_PHOTOS,
        )
        if ecg_result.idempotent_replay:
            response.headers["X-Aegis-Idempotent-Replay"] = "true"
        return ecg_result
    except ConsiliumCycleNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except EcgVisionInFlightError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={
                "Retry-After": str(exc.retry_after_seconds),
                "X-Aegis-Error-Code": exc.code,
            },
        ) from exc
    except (EcgIdempotencyKeyConflictError, ConsiliumIdempotencyKeyConflictError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={
                "X-Aegis-Error-Code": exc.code,
            },
        ) from exc
    except (ConsiliumConcurrencyConflictError, ReportVersionConflictError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except EcgUploadLimitExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=exc.to_error_detail(),
            headers={"X-Aegis-Error-Code": exc.code},
        ) from exc
    except EcgUnrelatedImageError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=exc.to_error_detail(),
            headers={"X-Aegis-Error-Code": exc.code},
        ) from exc
    except EcgVisionValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    except GeminiGatewayError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Gemini Vision ECG extraction failed. Please retry later.",
        ) from exc
    except ConsiliumError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@router.get(
    "/cascade/ecg/latest",
    response_model=EcgVisionIntakeClientResponse,
    summary="Get latest or specific electrocardiogram intake confirmation for authenticated patient (Patient-Isolated)",
    description=(
        "Returns the latest confirmed electrocardiogram intake metadata for the patient's active cycle, "
        "or verifies a specific uploaded ECG document when `image_hash` or `idempotency_key` is provided. "
        "Strictly requires `cycle:read` scope and patient device session."
    ),
)
@router.get(
    "/ecg/latest",
    response_model=EcgVisionIntakeClientResponse,
    include_in_schema=False,
)
def get_client_latest_ecg(
    image_hash: Optional[str] = Query(default=None, description="Optional SHA-256 hash of a specific uploaded ECG document"),
    idempotency_key: Optional[str] = Query(default=None, description="Optional Idempotency-Key of a specific ECG upload operation"),
    cycle: MedicalCycle = Depends(resolve_active_cycle_for_patient),
    db: Session = Depends(get_db),
    _scope: DeviceSession = Depends(require_scopes("cycle:read")),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> EcgVisionIntakeClientResponse:
    ecg_service = EcgVisionService(db=db, gateway=gateway, now_provider=now_provider)
    active_lock = ecg_service.get_active_ecg_in_flight_lock(cycle.cycle_id)
    is_in_flight = active_lock is not None

    clean_hash = image_hash.strip().lower() if image_hash and image_hash.strip() else None
    clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None

    matched_report = ecg_service.find_ecg_report_for_cycle(
        cycle.cycle_id,
        image_hash=clean_hash,
        idempotency_key=clean_idem,
    )

    if matched_report is None:
        # If the client queried a specific document/operation and it is currently in-flight, return 409 ecg_in_flight
        if active_lock is not None and (clean_hash is not None or clean_idem is not None):
            lock_content = active_lock.content or {}
            in_flight_hash = str(lock_content.get("image_hash") or "").strip().lower() or None
            in_flight_idem = str(lock_content.get("idempotency_key") or "").strip() or None
            matches_in_flight = (
                (clean_hash is not None and in_flight_hash == clean_hash)
                or (clean_idem is not None and in_flight_idem == clean_idem)
            )
            if matches_in_flight:
                exc = EcgVisionInFlightError(
                    f"Vision ECG intake for cycle '{cycle.cycle_id}' is currently in progress "
                    f"(ecg_in_flight, lease active until {lock_content.get('expires_at_utc')}).",
                    cycle_id=cycle.cycle_id,
                    patient_id=cycle.patient_id,
                    image_hash=clean_hash,
                    in_flight_image_hash=in_flight_hash,
                    idempotency_key=clean_idem,
                    in_flight_idempotency_key=in_flight_idem,
                    target_version=lock_content.get("target_version"),
                    expires_at_utc=lock_content.get("expires_at_utc"),
                )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=exc.to_conflict_detail(),
                    headers={
                        "Retry-After": str(exc.retry_after_seconds),
                        "X-Aegis-Error-Code": exc.code,
                    },
                )
        if clean_hash is not None or clean_idem is not None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    f"No electrocardiogram report matching requested document identity "
                    f"found for active cycle '{cycle.cycle_id}'."
                ),
            )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No electrocardiogram report found for active cycle '{cycle.cycle_id}'.",
        )

    ecg_quota = ecg_service.get_telemetry_ecg_attempt_quota(
        cycle.cycle_id,
        max_attempts=TELEMETRY_ECG_MAX_PHOTOS,
    )
    return ecg_service.build_client_response_from_report(
        matched_report,
        patient_id=cycle.patient_id,
        idempotent_replay=False,
        is_in_flight=is_in_flight,
        attempts_used=ecg_quota["attempts_used"],
        attempts_max=ecg_quota["attempts_max"],
    )


class _PrimaryBackgroundTaskEntry:
    def __init__(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        idempotency_key: Optional[str],
        task: "asyncio.Task[PrimaryConsiliumClientResponse]",
    ) -> None:
        self.cycle_id = cycle_id
        self.patient_id = patient_id
        self.idempotency_key = idempotency_key
        self.task = task


_ACTIVE_PRIMARY_CONSILIUM_TASKS: Dict[str, _PrimaryBackgroundTaskEntry] = {}
_PRIMARY_TASK_LAUNCH_LOCKS: Dict[str, asyncio.Lock] = {}


def _get_primary_task_launch_lock(cycle_id: str) -> asyncio.Lock:
    if cycle_id not in _PRIMARY_TASK_LAUNCH_LOCKS:
        _PRIMARY_TASK_LAUNCH_LOCKS[cycle_id] = asyncio.Lock()
    return _PRIMARY_TASK_LAUNCH_LOCKS[cycle_id]


async def shutdown_active_primary_consilium_tasks() -> None:
    """
    Safely cancels and awaits any in-process Primary Consilium background tasks
    owned by this worker process during server shutdown/restart.
    Each cancelled task rolls back its own session, records durable `interrupted`
    state, and releases ONLY its own `lease_owner_id` lock row (never deleting
    leases owned by other worker processes).
    """
    active_entries = list(_ACTIVE_PRIMARY_CONSILIUM_TASKS.values())
    if not active_entries:
        return
    tasks_to_cancel = [
        entry.task for entry in active_entries if not entry.task.done()
    ]
    for task in tasks_to_cancel:
        task.cancel()
    if tasks_to_cancel:
        await asyncio.gather(*tasks_to_cancel, return_exceptions=True)
    _ACTIVE_PRIMARY_CONSILIUM_TASKS.clear()


@router.post(
    "/cascade/run-primary",
    response_model=PrimaryConsiliumClientResponse,
    summary="Run or recover Primary Consilium for authenticated patient (Patient-Isolated)",
    description=(
        "If Primary Consilium was already concluded, safely recovers completed "
        "client-facing reports without repeating Gemini calls (`X-Aegis-Idempotent-Replay: true`). "
        "Fresh executions run in a server background task with an independent SQLAlchemy Session "
        "protected by cross-process SQLite lease, heartbeat renewal, and fencing, continuing safely "
        "even if the mobile HTTP connection drops mid-flight."
    ),
)
async def run_client_primary_consilium(
    request: Request,
    response: Response,
    cycle: MedicalCycle = Depends(resolve_active_cycle_for_patient),
    db: Session = Depends(get_db),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CASCADE_RUN)),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> PrimaryConsiliumClientResponse:
    service = PrimaryConsiliumService(
        db=db,
        gateway=gateway,
        now_provider=now_provider,
    )
    automation_service = ClinicalAutomationService(
        db=db,
        gateway=gateway,
        now_provider=now_provider,
        enable_daily_journal=settings.enable_daily_journal,
        enable_weekly_plan=settings.enable_weekly_plan,
        enable_server_daily_questions=settings.enable_server_daily_questions,
        enable_wellness_daily=settings.enable_wellness_daily,
        enable_wellness_user_finalization=settings.enable_wellness_user_finalization,
        enable_automatic_weekly=settings.enable_automatic_weekly,
        enable_lab_revision=settings.enable_lab_revision,
    )
    target_cycle_id = cycle.cycle_id
    target_patient_id = cycle.patient_id
    app_state = request.app.state
    clean_idempotency_key = (
        idempotency_key.strip()
        if isinstance(idempotency_key, str) and idempotency_key.strip()
        else None
    )

    def _enqueue_and_notify_post_primary(target_db: Session) -> None:
        try:
            auto_svc = (
                automation_service
                if target_db is db
                else ClinicalAutomationService(
                    db=target_db,
                    gateway=gateway,
                    now_provider=now_provider,
                    enable_daily_journal=settings.enable_daily_journal,
                    enable_weekly_plan=settings.enable_weekly_plan,
                    enable_server_daily_questions=settings.enable_server_daily_questions,
                    enable_wellness_daily=settings.enable_wellness_daily,
                    enable_wellness_user_finalization=settings.enable_wellness_user_finalization,
                    enable_automatic_weekly=settings.enable_automatic_weekly,
                    enable_lab_revision=settings.enable_lab_revision,
                )
            )
            auto_svc.enqueue_post_primary_init(
                cycle_id=target_cycle_id,
                patient_id=target_patient_id,
            )
            worker = getattr(app_state, "automation_worker", None)
            if worker is not None and hasattr(worker, "notify"):
                worker.notify()
        except Exception:
            pass

    # 1. Result Recovery Guard: If Primary Consilium is completed or Neo is prepared, recover existing reports immediately
    if service.is_primary_consilium_completed(target_cycle_id) or service.is_neo_consilium_prepared(target_cycle_id):
        recovered = service.recover_completed_response(target_cycle_id)
        if recovered is not None:
            if recovered.mode == ConsiliumMode.INITIAL:
                _enqueue_and_notify_post_primary(db)
            response.headers["X-Aegis-Idempotent-Replay"] = "true"
            return recovered

    # 2. Background Execution & In-Flight Deduplication under distributed SQLite lease and fencing
    try:
        launch_lock = _get_primary_task_launch_lock(target_cycle_id)
        target_task: Optional["asyncio.Task[PrimaryConsiliumClientResponse]"] = None
        is_idempotent_join = False

        async with launch_lock:
            db.expire_all()
            if service.is_primary_consilium_completed(target_cycle_id) or service.is_neo_consilium_prepared(target_cycle_id):
                recovered = service.recover_completed_response(target_cycle_id)
                if recovered is not None:
                    if recovered.mode == ConsiliumMode.INITIAL:
                        _enqueue_and_notify_post_primary(db)
                    response.headers["X-Aegis-Idempotent-Replay"] = "true"
                    return recovered

            existing_entry = _ACTIVE_PRIMARY_CONSILIUM_TASKS.get(target_cycle_id)
            if existing_entry is not None and not existing_entry.task.done():
                if (
                    clean_idempotency_key is not None
                    and existing_entry.idempotency_key == clean_idempotency_key
                ):
                    target_task = existing_entry.task
                    is_idempotent_join = True
                else:
                    active_lock = service._get_active_in_flight_lock(target_cycle_id)
                    expires_iso = (
                        (active_lock.content or {}).get("expires_at_utc")
                        if active_lock is not None
                        else None
                    )
                    raise ConsiliumConcurrencyConflictError(
                        f"Primary Consilium for cycle '{target_cycle_id}' is currently in progress"
                        + (f" (lease active until {expires_iso})." if expires_iso else ".")
                    )
            else:
                active_lock = service._get_active_in_flight_lock(target_cycle_id)
                if active_lock is not None:
                    lock_content = active_lock.content or {}
                    consilium_type = lock_content.get("consilium_type", "primary")
                    prefix = (
                        "Primary Consilium"
                        if consilium_type == "primary"
                        else (
                            "Lab-Revision Consilium"
                            if consilium_type == "lab_revision"
                            else "Weekly Consilium"
                        )
                    )
                    raise ConsiliumConcurrencyConflictError(
                        f"{prefix} for cycle '{target_cycle_id}' is currently in progress "
                        f"(lease active until {lock_content.get('expires_at_utc')})."
                    )

                # C4-E.4 Unified Backend Clinical Readiness Guard:
                # Validate M1 Anamnesis, 4 valid Baseline Vitals (SYS, DIA, PULSE, SpO2),
                # confirmed server Laboratory Data (non-empty shared_labs_table), and no
                # in-flight Lab Vision OCR BEFORE spawning background task or acquiring lease.
                service.assert_consilium_clinical_readiness(
                    cycle_id=target_cycle_id,
                    expected_patient_id=target_patient_id,
                )

                bind = db.get_bind()
                started_event = asyncio.Event()

                async def _run_background_primary_consilium() -> PrimaryConsiliumClientResponse:
                    try:
                        with Session(bind=bind, autocommit=False, autoflush=False) as bg_db:
                            bg_service = PrimaryConsiliumService(
                                db=bg_db,
                                gateway=gateway,
                                now_provider=now_provider,
                            )
                            res = await bg_service.run_primary_consilium(
                                cycle_id=target_cycle_id,
                                idempotency_key=clean_idempotency_key,
                                on_lease_acquired=lambda _owner: started_event.set(),
                            )
                            if res.mode == ConsiliumMode.INITIAL:
                                _enqueue_and_notify_post_primary(bg_db)
                            return res
                    finally:
                        started_event.set()

                bg_task: "asyncio.Task[PrimaryConsiliumClientResponse]" = asyncio.create_task(
                    _run_background_primary_consilium()
                )
                entry = _PrimaryBackgroundTaskEntry(
                    cycle_id=target_cycle_id,
                    patient_id=target_patient_id,
                    idempotency_key=clean_idempotency_key,
                    task=bg_task,
                )
                _ACTIVE_PRIMARY_CONSILIUM_TASKS[target_cycle_id] = entry

                def _on_done(t: "asyncio.Task[Any]") -> None:
                    cur = _ACTIVE_PRIMARY_CONSILIUM_TASKS.get(target_cycle_id)
                    if cur is not None and cur.task is t:
                        _ACTIVE_PRIMARY_CONSILIUM_TASKS.pop(target_cycle_id, None)
                    if not t.cancelled():
                        try:
                            t.exception()
                        except Exception:
                            pass

                bg_task.add_done_callback(_on_done)
                await started_event.wait()
                target_task = bg_task

        assert target_task is not None
        result = await asyncio.shield(target_task)
        if is_idempotent_join:
            response.headers["X-Aegis-Idempotent-Replay"] = "true"
        return result
    except ConsiliumCycleNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ConsiliumClinicalReadinessError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={"X-Aegis-Error-Code": exc.code},
        ) from exc
    except ConsiliumContextMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except (
        ConsiliumConcurrencyConflictError,
        ReportVersionConflictError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ConsiliumQualityRejectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except GeminiGatewayError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Gemini cascade execution failed: {exc}",
        ) from exc
    except ConsiliumError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@router.post(
    "/cascade/run-weekly",
    response_model=WeeklyConsiliumClientResponse,
    summary="Run or recover Weekly Consilium for authenticated patient (Patient-Isolated)",
    description=(
        "Executes or recovers the Weekly Consilium for the authenticated patient's active cycle. "
        "Strictly requires DeviceSession with cascade:run scope. "
        "Protected by distributed SQLite lease, background heartbeat renewal, and fencing. "
        "Idempotent: retries of a completed operation return results directly without re-running Gemini."
    ),
)
async def run_client_weekly_consilium(
    request: Request,
    response: Response,
    payload: Optional[ClientWeeklyConsiliumRunRequest] = None,
    cycle: MedicalCycle = Depends(resolve_active_cycle_for_patient),
    db: Session = Depends(get_db),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CASCADE_RUN)),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> WeeklyConsiliumClientResponse:
    primary_service = PrimaryConsiliumService(
        db=db,
        gateway=gateway,
        now_provider=now_provider,
    )
    if not primary_service.is_primary_consilium_completed(cycle.cycle_id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot run Weekly Consilium for cycle '{cycle.cycle_id}': "
                "Primary Consilium must be completed before running Weekly Consilium."
            ),
        )

    service = WeeklyConsiliumService(
        db=db,
        gateway=gateway,
        now_provider=now_provider,
    )
    sprint_id = payload.sprint_id if payload else None
    report_date = payload.report_date if payload else None

    def _enqueue_and_notify_post_weekly(sprint_number: int) -> None:
        try:
            automation_service = ClinicalAutomationService(
                db=db,
                gateway=gateway,
                now_provider=now_provider,
            )
            automation_service.enqueue_post_weekly_followups(
                cycle_id=cycle.cycle_id,
                patient_id=cycle.patient_id,
                sprint_number=sprint_number,
            )
            worker = getattr(request.app.state, "automation_worker", None)
            if worker is not None and hasattr(worker, "notify"):
                worker.notify()
        except Exception:
            pass

    # Idempotent replay check before running
    if idempotency_key and idempotency_key.strip():
        existing_logs = service.report_repo.list_server_only(
            cycle_id=cycle.cycle_id,
            report_type=WEEKLY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
        )
        for log in existing_logs:
            if (log.content or {}).get("idempotency_key") == idempotency_key.strip():
                recovered = service.recover_completed_response(
                    cycle.cycle_id, sprint_id=log.sprint_id
                )
                if recovered is not None:
                    _enqueue_and_notify_post_weekly(recovered.sprint_number)
                    response.headers["X-Aegis-Idempotent-Replay"] = "true"
                    return recovered

    # 2. Authoritative Period Resolution & Replay / Validation
    lifecycle = service.get_weekly_sprint_lifecycle_state(cycle.cycle_id)
    clean_sprint_id = sprint_id.strip() if sprint_id and sprint_id.strip() else None

    if clean_sprint_id:
        existing_sprint = service.sprint_repo.get(clean_sprint_id)
        if existing_sprint is not None:
            if existing_sprint.cycle_id != cycle.cycle_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Sprint '{clean_sprint_id}' belongs to a different clinical cycle.",
                )
            if existing_sprint.status == "completed":
                recovered = service.recover_completed_response(
                    cycle.cycle_id, sprint_id=clean_sprint_id
                )
                if recovered is not None:
                    _enqueue_and_notify_post_weekly(recovered.sprint_number)
                    response.headers["X-Aegis-Idempotent-Replay"] = "true"
                    return recovered
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Sprint '{clean_sprint_id}' is marked completed but client reports could not be recovered.",
                )
            # Revalidate server-side eligibility for unfinished or pre-created active sprints:
            # An active record in DB must NEVER bypass the fixed 168-hour scheduling boundary!
            if not lifecycle.can_start_next_sprint or clean_sprint_id != lifecycle.next_sprint_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot run weekly consilium for sprint '{clean_sprint_id}': "
                        f"scheduling boundary has not elapsed or sprint transition is not authorized."
                    ),
                )
            target_sprint_id = clean_sprint_id
        else:
            # Client requested a sprint that does not exist in DB yet.
            # Client cannot invent unauthorized sprints or force arrival of next week.
            if not lifecycle.can_start_next_sprint or clean_sprint_id != lifecycle.next_sprint_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot start sprint '{clean_sprint_id}': "
                        f"transition to this weekly sprint is not authorized by server authority."
                    ),
                )
            target_sprint_id = clean_sprint_id
    else:
        # Client did not specify sprint_id -> server resolves authoritative target
        if lifecycle.is_weekly_consilium_completed and lifecycle.current_weekly_sprint_id is not None:
            # Replay latest completed sprint without re-running Gemini
            recovered = service.recover_completed_response(
                cycle.cycle_id, sprint_id=lifecycle.current_weekly_sprint_id
            )
            if recovered is not None:
                _enqueue_and_notify_post_weekly(recovered.sprint_number)
                response.headers["X-Aegis-Idempotent-Replay"] = "true"
                return recovered
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Sprint '{lifecycle.current_weekly_sprint_id}' is completed "
                    "but client reports could not be recovered."
                ),
            )
        elif lifecycle.can_start_next_sprint and lifecycle.next_sprint_id is not None:
            target_sprint_id = lifecycle.next_sprint_id
        else:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Weekly Consilium is not eligible to start for this clinical cycle.",
            )

    try:
        weekly_result = await service.run_weekly_consilium(
            cycle_id=cycle.cycle_id,
            sprint_id=target_sprint_id,
            report_date=report_date,
            idempotency_key=idempotency_key,
        )
        _enqueue_and_notify_post_weekly(weekly_result.sprint_number)
        return weekly_result
    except ConsiliumCycleNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ConsiliumClinicalReadinessError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=exc.to_conflict_detail(),
            headers={"X-Aegis-Error-Code": exc.code},
        ) from exc
    except ConsiliumContextMissingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except (
        ConsiliumConcurrencyConflictError,
        ReportVersionConflictError,
    ) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ConsiliumQualityRejectionError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except GeminiGatewayError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Gemini Weekly cascade execution failed: {exc}",
        ) from exc
    except ConsiliumError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc


@router.post(
    "/cascade/activate-neo",
    response_model=NeoActivationResponse,
    summary="Atomically activate prepared Neo Consilium for authenticated patient (Patient-Isolated)",
    description=(
        "Patient-scoped endpoint that atomically transitions an existing prepared Neo cycle "
        "from 'pending_reassessment' to 'active'. Publishes Athena active strategy, sets schedule anchor T0, "
        "activates new Pro personal vitals thresholds, and enqueues post-primary Athena greeting without repeating "
        "the 10-model consilium cascade. Safe, idempotent, zero oracle leakage."
    ),
)
async def activate_client_neo_consilium(
    request: Request,
    response: Response,
    payload: Optional[NeoActivationRequest] = None,
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CASCADE_RUN)),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
) -> NeoActivationResponse:
    cycle_repo = MedicalCycleRepository(db)

    # 1. Resolve target cycle for authenticated patient
    resolved_cycle_id: Optional[str] = None
    if payload is not None and payload.cycle_id:
        req_cycle_id = payload.cycle_id.strip()
        target_cycle = cycle_repo.get(req_cycle_id)
        if (
            target_cycle is None
            or target_cycle.patient_id is None
            or target_cycle.patient_id != session.patient_id
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=GENERIC_CYCLE_ACCESS_DENIED_DETAIL,
            )
        resolved_cycle_id = req_cycle_id
    else:
        pending_cycle = cycle_repo.get_pending_reassessment_for_patient(session.patient_id)
        if pending_cycle is not None:
            resolved_cycle_id = pending_cycle.cycle_id
        else:
            active_cycle = cycle_repo.get_active_for_patient(session.patient_id)
            if active_cycle is not None:
                resolved_cycle_id = active_cycle.cycle_id
            else:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"No pending reassessment cycle found for authenticated patient '{session.patient_id}'.",
                )

    activation_service = NeoConsiliumActivationService(
        db=db,
        gateway=gateway,
        now_provider=now_provider,
    )

    try:
        result = activation_service.activate_prepared_neo(
            cycle_id=resolved_cycle_id,
            patient_id=session.patient_id,
            idempotency_key=idempotency_key,
        )

        if result.is_idempotent_replay:
            response.headers["X-Aegis-Idempotent-Replay"] = "true"

        # Notify automation worker if present
        try:
            worker = getattr(request.app.state, "automation_worker", None)
            if worker is not None and hasattr(worker, "notify"):
                worker.notify()
        except Exception:
            pass

        return result
    except NeoActivationCycleNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except NeoActivationAccessDeniedError:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=GENERIC_CYCLE_ACCESS_DENIED_DETAIL,
        )
    except NeoActivationPreconditionError as exc:
        if getattr(exc, "conflict_detail", None) is not None:
            headers = (
                {"X-Aegis-Error-Code": exc.error_code}
                if getattr(exc, "error_code", None)
                else None
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=exc.conflict_detail,
                headers=headers,
            ) from exc
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except (ConsiliumConcurrencyConflictError, ReportVersionConflictError) as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ConsiliumError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
