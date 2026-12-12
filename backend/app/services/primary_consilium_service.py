import asyncio
from datetime import datetime, timedelta, timezone
import inspect
import json
from typing import Any, Awaitable, Callable, Dict, List, Optional
import uuid
import weakref
from sqlalchemy import Column, Integer, MetaData, String, Table, Text, delete, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.anamnesis_draft import compute_canonical_m1_payload_hash
from app.schemas.consilium import (
    SYSTEM_KEYS,
    SYSTEM_TITLES,
    BACKEND_TO_DASHBOARD_SYSTEM_ID,
    OrganSystemStatus,
    ConsiliumMode,
    AegisAgentRole,
    AnamnesisModelOutput,
    AnamnesisQuestionnaireAnswers,
    AnamnesisIntakeClientResponse,
    SystemAgentOutput,
    FlashMasterOutput,
    ProMasterOutput,
    NeoSystemAgentOutput,
    NeoFlashMasterOutput,
    NeoProMasterOutput,
    NeoConsiliumMetadata,
    ClientVitalsThresholds,
    PrimaryConsiliumClientResponse,
)
from app.schemas.privacy import PrivacyLevel
from app.schemas.reports import ClientReportContent, ClientModelReportResponse
from app.services.consilium_prompts import (
    build_anamnesis_prompt,
    build_anamnesis_prompt_parts,
    build_anamnesis_m1_context_from_answers,
    build_primary_system_agent_prompt_parts,
    build_primary_deputy_prompt_parts,
    build_primary_chief_prompt_parts,
    build_flash_master_prompt,
    build_pro_master_prompt,
    build_neo_system_agent_prompt,
    build_neo_system_agent_prompt_parts,
    build_neo_deputy_prompt_parts,
    build_neo_flash_master_prompt,
    build_neo_chief_prompt_parts,
    build_neo_pro_master_prompt,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
    allocate_task_call_id,
    get_current_task_call_id,
    resolve_gateway_report_model,
)
from app.services.audit_trail_service import (
    AuditContext,
    audit_scope,
    set_current_audit_context,
    reset_current_audit_context,
)


RAW_USER_ANAMNESIS_REPORT_TYPE = "raw_user_anamnesis"
PREPARATORY_ANAMNESIS_REPORT_TYPE = "preparatory_anamnesis_m1"
PREPARATORY_OCR_REPORT_TYPE = "preparatory_vision_ocr"
PREPARATORY_ECG_REPORT_TYPE = "preparatory_vision_ecg"
ANAMNESIS_M1_IN_FLIGHT_LOCK_REPORT_TYPE = "anamnesis_m1_in_flight_lock"
ANAMNESIS_M1_LOCK_TTL_SECONDS = 120
ANAMNESIS_M1_RETRY_AFTER_SECONDS = 3
PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE = "primary_consilium_in_flight_lock"
PRIMARY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE = "primary_consilium_execution_log"
PRIMARY_CONSILIUM_LOCK_TTL_SECONDS = 300
PRIMARY_CONSILIUM_LOCK_HEARTBEAT_SECONDS = 2.0
PRIMARY_DEPUTY_MAX_OUTPUT_TOKENS = 65536
PRIMARY_CHIEF_MAX_OUTPUT_TOKENS = 32768
NEO_ORGAN_SPECIALIST_MAX_OUTPUT_TOKENS = 32768
NEO_DEPUTY_MAX_OUTPUT_TOKENS = 65536
NEO_CHIEF_MAX_OUTPUT_TOKENS = 32768
CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE = "cycle_consilium_coordination_lock"
NEO_CYCLE_LINEAGE_REPORT_TYPE = "neo_cycle_lineage"
NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE = "neo_consilium_execution_log"

PRIMARY_CONSILIUM_STAGE_IDLE = "idle"
PRIMARY_CONSILIUM_STAGE_SPECIALISTS = "specialists_running"
PRIMARY_CONSILIUM_STAGE_DEPUTY = "deputy_running"
PRIMARY_CONSILIUM_STAGE_CHIEF = "chief_running"
PRIMARY_CONSILIUM_STAGE_FINALIZING = "finalizing"
PRIMARY_CONSILIUM_STAGE_PREPARED = "prepared"
PRIMARY_CONSILIUM_STAGE_COMPLETED = "completed"
PRIMARY_CONSILIUM_STAGE_FAILED = "failed"
PRIMARY_CONSILIUM_STAGE_INTERRUPTED = "interrupted"

_VALID_IN_FLIGHT_STAGES = frozenset({
    PRIMARY_CONSILIUM_STAGE_SPECIALISTS,
    PRIMARY_CONSILIUM_STAGE_DEPUTY,
    PRIMARY_CONSILIUM_STAGE_CHIEF,
    PRIMARY_CONSILIUM_STAGE_FINALIZING,
})

_PRIMARY_ATTEMPT_STATE_METADATA = MetaData()
_PRIMARY_ATTEMPT_STATE_TABLE = Table(
    "primary_consilium_attempt_states",
    _PRIMARY_ATTEMPT_STATE_METADATA,
    Column("cycle_id", String(64), primary_key=True),
    Column("patient_id", String(64), nullable=True, index=True),
    Column("consilium_mode", String(32), nullable=False, default="initial"),
    Column("lease_owner_id", String(64), nullable=False),
    Column("idempotency_key", String(128), nullable=True),
    Column("status", String(32), nullable=False),
    Column("stage", String(32), nullable=False),
    Column("failed_stage", String(32), nullable=True),
    Column("error_code", String(64), nullable=True),
    Column("completed_specialists_json", Text, nullable=False, default="[]"),
    Column("deputy_completed", Integer, nullable=False, default=0),
    Column("chief_completed", Integer, nullable=False, default=0),
    Column("started_at_utc", String(64), nullable=False),
    Column("updated_at_utc", String(64), nullable=False),
)
_INITIALIZED_ATTEMPT_STATE_BINDS: "weakref.WeakSet[Any]" = weakref.WeakSet()


class ConsiliumError(Exception):
    """Base exception for server-side Primary Consilium orchestration."""


class ConsiliumCycleNotFoundError(ConsiliumError):
    """Raised when the requested medical cycle does not exist."""


class ConsiliumContextMissingError(ConsiliumError):
    """
    Raised when required preparatory context (such as Anamnesis M1) is missing
    from server storage. Primary Consilium never re-runs Anamnesis or Vision internally.
    """


class ConsiliumClinicalReadinessResult:
    """
    Structured server-side clinical readiness evaluation for a medical cycle
    (shared across INITIAL Primary Consilium, NEO_REASSESSMENT Primary Consilium,
    Neo Activation, and GET /api/v1/client/cascade/status).
    """

    def __init__(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        consilium_mode: str,
        has_preparatory_anamnesis: bool,
        is_m1_in_flight: bool,
        anamnesis_error_detail: Optional[str],
        has_preparatory_vitals: bool,
        missing_vitals_fields: List[str],
        invalid_vitals_fields: List[str],
        resolved_vitals: Dict[str, Optional[int]],
        has_preparatory_labs: bool,
        confirmed_lab_markers_count: int,
        is_lab_ocr_in_flight: bool,
        has_preparatory_ecg: bool,
        is_ecg_in_flight: bool,
        missing_requirements: List[str],
    ) -> None:
        self.cycle_id = cycle_id
        self.patient_id = patient_id
        self.consilium_mode = consilium_mode
        self.has_preparatory_anamnesis = bool(has_preparatory_anamnesis)
        self.is_m1_in_flight = bool(is_m1_in_flight)
        self.anamnesis_error_detail = anamnesis_error_detail
        self.has_preparatory_vitals = bool(has_preparatory_vitals)
        self.missing_vitals_fields = list(missing_vitals_fields)
        self.invalid_vitals_fields = list(invalid_vitals_fields)
        self.resolved_vitals = dict(resolved_vitals)
        self.has_preparatory_labs = bool(has_preparatory_labs)
        self.confirmed_lab_markers_count = int(confirmed_lab_markers_count)
        self.is_lab_ocr_in_flight = bool(is_lab_ocr_in_flight)
        self.has_preparatory_ecg = bool(has_preparatory_ecg)
        self.is_ecg_in_flight = bool(is_ecg_in_flight)
        self.missing_requirements = list(missing_requirements)
        self.is_consilium_ready = len(self.missing_requirements) == 0

    def to_status_dict(self) -> Dict[str, Any]:
        return {
            "has_preparatory_anamnesis": self.has_preparatory_anamnesis,
            "has_preparatory_vitals": self.has_preparatory_vitals,
            "has_preparatory_labs": self.has_preparatory_labs,
            "has_preparatory_ecg": self.has_preparatory_ecg,
            "is_consilium_ready": self.is_consilium_ready,
            "consilium_missing_requirements": list(self.missing_requirements),
        }


class ConsiliumClinicalReadinessError(ConsiliumContextMissingError):
    """
    Raised when mandatory clinical readiness requirements for launching or activating
    Primary Consilium (INITIAL or NEO_REASSESSMENT) are not met on the server.
    Maps to HTTP 409 Conflict with structured machine-readable missing_requirements:
    `missing_anamnesis`, `missing_vitals`, `invalid_vitals`, `missing_verified_labs`, `labs_processing`.
    """

    def __init__(
        self,
        message: str,
        *,
        readiness: ConsiliumClinicalReadinessResult,
    ) -> None:
        super().__init__(message)
        self.readiness = readiness
        self.cycle_id = readiness.cycle_id
        self.patient_id = readiness.patient_id
        self.consilium_mode = readiness.consilium_mode
        self.missing_requirements = list(readiness.missing_requirements)
        self.code = (
            self.missing_requirements[0]
            if self.missing_requirements
            else "clinical_readiness_not_met"
        )
        self.missing_vitals_fields = list(readiness.missing_vitals_fields)
        self.invalid_vitals_fields = list(readiness.invalid_vitals_fields)

    def to_conflict_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "error": "consilium_clinical_readiness_not_met",
            "reason": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
            "patient_id": self.patient_id,
            "consilium_mode": self.consilium_mode,
            "is_consilium_ready": False,
            "missing_requirements": list(self.missing_requirements),
            "missing_vitals_fields": list(self.missing_vitals_fields),
            "invalid_vitals_fields": list(self.invalid_vitals_fields),
            "has_preparatory_anamnesis": self.readiness.has_preparatory_anamnesis,
            "has_preparatory_vitals": self.readiness.has_preparatory_vitals,
            "has_preparatory_labs": self.readiness.has_preparatory_labs,
            "has_preparatory_ecg": self.readiness.has_preparatory_ecg,
            "confirmed_lab_markers_count": self.readiness.confirmed_lab_markers_count,
            "is_lab_ocr_in_flight": self.readiness.is_lab_ocr_in_flight,
        }


class ConsiliumQualityRejectionError(ConsiliumError):
    """
    Raised when Chief Physician (Pro) rejects publication of user-facing reports
    during the mandatory quality control review.
    """


class ConsiliumAnamnesisLockedError(ConsiliumError):
    """
    Raised when user attempts to modify or resubmit baseline preparatory Anamnesis
    after Primary Consilium has already been executed for the medical cycle.
    This protects the authoritative preparatory M1 snapshot of the current stage;
    versioned anamnesis tracking across long-term cycles will be designed separately.
    """


class ConsiliumConcurrencyConflictError(ConsiliumError):
    """
    Raised when concurrent worker processes attempt to commit conflicting intake
    versions or answers simultaneously.
    """


class ConsiliumM1InFlightError(ConsiliumConcurrencyConflictError):
    """
    Raised when an Anamnesis M1 generation is already in-flight for the target medical cycle.
    Maps to HTTP 409 Conflict with machine-readable code `m1_in_flight`.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        payload_hash: Optional[str] = None,
        in_flight_payload_hash: Optional[str] = None,
        target_version: Optional[int] = None,
        expires_at_utc: Optional[str] = None,
        retry_after_seconds: int = ANAMNESIS_M1_RETRY_AFTER_SECONDS,
    ) -> None:
        super().__init__(message)
        self.code = "m1_in_flight"
        self.cycle_id = cycle_id
        self.patient_id = patient_id
        self.payload_hash = payload_hash
        self.in_flight_payload_hash = in_flight_payload_hash
        self.same_payload = bool(
            payload_hash
            and in_flight_payload_hash
            and payload_hash == in_flight_payload_hash
        )
        self.target_version = target_version
        self.expires_at_utc = expires_at_utc
        self.retry_after_seconds = max(1, int(retry_after_seconds))

    def to_conflict_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "error": self.code,
            "reason": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
            "patient_id": self.patient_id,
            "in_flight": True,
            "same_payload": self.same_payload,
            "payload_hash": self.payload_hash,
            "in_flight_payload_hash": self.in_flight_payload_hash,
            "target_version": self.target_version,
            "expires_at_utc": self.expires_at_utc,
            "retry_after_seconds": self.retry_after_seconds,
        }


class ConsiliumIdempotencyKeyConflictError(ConsiliumConcurrencyConflictError):
    """
    Raised when a client supplies an invalid Idempotency-Key or reuses an Idempotency-Key
    with a different canonical questionnaire payload_hash on the same cycle.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        idempotency_key: str,
        code: str = "idempotency_key_payload_mismatch",
        expected_payload_hash: Optional[str] = None,
        actual_payload_hash: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.cycle_id = cycle_id
        self.idempotency_key = idempotency_key
        self.expected_payload_hash = expected_payload_hash
        self.actual_payload_hash = actual_payload_hash

    def to_conflict_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "error": self.code,
            "reason": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
            "idempotency_key": self.idempotency_key,
            "expected_payload_hash": self.expected_payload_hash,
            "actual_payload_hash": self.actual_payload_hash,
        }


class PrimaryConsiliumService:
    """
    Server-side orchestrator for the Primary Medical Consilium:
    8 Gemini Flash-Lite (Organ Specialists) -> Gemini Flash (Deputy Chief Physician) -> Gemini Pro (Chief Physician).

    Strictly separates logical agent roles (AegisAgentRole) from physical Gemini models
    and reads preparatory results (Anamnesis M1, Vision OCR, Vision ECG, Vitals)
    from server storage without re-running Anamnesis or Vision inside the consilium.
    """

    _default_intake_locks: Dict[str, asyncio.Lock] = {}

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        lock_registry: Optional[Dict[str, asyncio.Lock]] = None,
        lease_ttl_seconds: int = PRIMARY_CONSILIUM_LOCK_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = PRIMARY_CONSILIUM_LOCK_HEARTBEAT_SECONDS,
        specialist_concurrency: Optional[int] = None,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.cycle_repo = MedicalCycleRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.measurement_repo = HealthMeasurementRepository(db)
        self._intake_locks = lock_registry if lock_registry is not None else self._default_intake_locks
        self.lease_ttl_seconds = max(1, int(lease_ttl_seconds))
        self.lease_heartbeat_interval_seconds = max(0.001, float(lease_heartbeat_interval_seconds))
        raw_concurrency = (
            specialist_concurrency
            if specialist_concurrency is not None
            else getattr(settings, "primary_consilium_specialist_concurrency", 8)
        )
        self.specialist_concurrency = max(1, min(8, int(raw_concurrency)))
        self._lease_update_locks: Dict[str, asyncio.Lock] = {}
        self._active_progress_by_owner: Dict[str, Dict[str, Any]] = {}

    def _get_cycle_lock(self, cycle_id: str) -> asyncio.Lock:
        if cycle_id not in self._intake_locks:
            self._intake_locks[cycle_id] = asyncio.Lock()
        return self._intake_locks[cycle_id]

    def _get_intake_lock(self, cycle_id: str) -> asyncio.Lock:
        return self._get_cycle_lock(cycle_id)

    def _get_lease_update_lock(self, lease_owner_id: str) -> asyncio.Lock:
        if lease_owner_id not in self._lease_update_locks:
            self._lease_update_locks[lease_owner_id] = asyncio.Lock()
        return self._lease_update_locks[lease_owner_id]

    def _ensure_attempt_state_table(self, db: Optional[Session] = None) -> None:
        target_db = db or self.db
        bind = target_db.get_bind()
        if bind is not None and bind not in _INITIALIZED_ATTEMPT_STATE_BINDS:
            _PRIMARY_ATTEMPT_STATE_TABLE.create(bind=bind, checkfirst=True)
            try:
                _INITIALIZED_ATTEMPT_STATE_BINDS.add(bind)
            except TypeError:
                pass

    @staticmethod
    def _sanitize_completed_specialists(raw_list: Any) -> List[str]:
        if not isinstance(raw_list, list):
            return []
        result: List[str] = []
        for item in raw_list:
            if isinstance(item, str) and item in SYSTEM_KEYS and item not in result:
                result.append(item)
        return result

    def _upsert_attempt_state_safe(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        consilium_mode: str,
        lease_owner_id: str,
        idempotency_key: Optional[str],
        status: str,
        stage: str,
        failed_stage: Optional[str],
        error_code: Optional[str],
        completed_specialists: List[str],
        deputy_completed: bool,
        chief_completed: bool,
        started_at_utc: Optional[str] = None,
        updated_at_utc: Optional[str] = None,
        require_matching_owner_if_in_flight: bool = False,
        db: Optional[Session] = None,
    ) -> None:
        """
        Persists technical execution attempt state in `primary_consilium_attempt_states`.
        Uses an isolated short-lived Session when `db` is not supplied so outer
        transactions on `self.db` are never committed or polluted prematurely.
        Enforces fencing: if `require_matching_owner_if_in_flight=True`, a stale worker
        cannot overwrite an active lease owned by a newer worker.
        """
        try:
            now_iso = updated_at_utc or self._now_utc().isoformat()
            clean_specs = self._sanitize_completed_specialists(completed_specialists)
            specs_json = json.dumps(clean_specs)
            bind = (db or self.db).get_bind()
            self._ensure_attempt_state_table(db=db)

            def _apply(sess: Session) -> None:
                if require_matching_owner_if_in_flight:
                    lock_id = self._lock_report_id(cycle_id)
                    active_lock = (
                        sess.query(ModelReport)
                        .filter(ModelReport.report_id == lock_id)
                        .populate_existing()
                        .first()
                    )
                    if active_lock is not None:
                        active_owner = (active_lock.content or {}).get("lease_owner_id")
                        if active_owner and active_owner != lease_owner_id:
                            return

                existing = sess.execute(
                    select(_PRIMARY_ATTEMPT_STATE_TABLE).where(
                        _PRIMARY_ATTEMPT_STATE_TABLE.c.cycle_id == cycle_id
                    )
                ).mappings().first()

                if existing is not None:
                    if (
                        require_matching_owner_if_in_flight
                        and existing["status"] == "in_flight"
                        and existing["lease_owner_id"] != lease_owner_id
                    ):
                        return
                    resolved_started = started_at_utc or existing["started_at_utc"] or now_iso
                    resolved_patient = patient_id if patient_id is not None else existing["patient_id"]
                    sess.execute(
                        update(_PRIMARY_ATTEMPT_STATE_TABLE)
                        .where(_PRIMARY_ATTEMPT_STATE_TABLE.c.cycle_id == cycle_id)
                        .values(
                            patient_id=resolved_patient,
                            consilium_mode=consilium_mode or existing["consilium_mode"] or "initial",
                            lease_owner_id=lease_owner_id,
                            idempotency_key=idempotency_key,
                            status=status,
                            stage=stage,
                            failed_stage=failed_stage,
                            error_code=error_code,
                            completed_specialists_json=specs_json,
                            deputy_completed=1 if deputy_completed else 0,
                            chief_completed=1 if chief_completed else 0,
                            started_at_utc=resolved_started,
                            updated_at_utc=now_iso,
                        )
                    )
                else:
                    sess.execute(
                        _PRIMARY_ATTEMPT_STATE_TABLE.insert().values(
                            cycle_id=cycle_id,
                            patient_id=patient_id,
                            consilium_mode=consilium_mode or "initial",
                            lease_owner_id=lease_owner_id,
                            idempotency_key=idempotency_key,
                            status=status,
                            stage=stage,
                            failed_stage=failed_stage,
                            error_code=error_code,
                            completed_specialists_json=specs_json,
                            deputy_completed=1 if deputy_completed else 0,
                            chief_completed=1 if chief_completed else 0,
                            started_at_utc=started_at_utc or now_iso,
                            updated_at_utc=now_iso,
                        )
                    )

            if db is not None:
                _apply(db)
                db.commit()
            else:
                with Session(bind=bind, autocommit=False, autoflush=False) as safe_sess:
                    _apply(safe_sess)
                    safe_sess.commit()
        except Exception:
            pass

    def _get_attempt_state(self, cycle_id: str) -> Optional[Dict[str, Any]]:
        try:
            self._ensure_attempt_state_table()
            row = self.db.execute(
                select(_PRIMARY_ATTEMPT_STATE_TABLE).where(
                    _PRIMARY_ATTEMPT_STATE_TABLE.c.cycle_id == cycle_id
                )
            ).mappings().first()
            if row is None:
                return None
            try:
                raw_specs = json.loads(row["completed_specialists_json"] or "[]")
            except Exception:
                raw_specs = []
            return {
                "cycle_id": row["cycle_id"],
                "patient_id": row["patient_id"],
                "consilium_mode": row["consilium_mode"],
                "lease_owner_id": row["lease_owner_id"],
                "idempotency_key": row["idempotency_key"],
                "status": row["status"],
                "stage": row["stage"],
                "failed_stage": row["failed_stage"],
                "error_code": row["error_code"],
                "completed_specialists": self._sanitize_completed_specialists(raw_specs),
                "deputy_completed": bool(row["deputy_completed"]),
                "chief_completed": bool(row["chief_completed"]),
                "started_at_utc": row["started_at_utc"],
                "updated_at_utc": row["updated_at_utc"],
            }
        except Exception:
            return None

    def _record_expired_lock_interruption_safe(
        self,
        *,
        cycle_id: str,
        stale_content: Dict[str, Any],
    ) -> None:
        if self.is_primary_consilium_completed(cycle_id) or self.is_neo_consilium_prepared(cycle_id):
            return
        existing = self._get_attempt_state(cycle_id)
        stale_owner_id = str(stale_content.get("lease_owner_id") or "expired_lease")
        stale_stage = stale_content.get("stage")
        if not isinstance(stale_stage, str) or stale_stage not in _VALID_IN_FLIGHT_STAGES:
            stale_stage = (
                existing["stage"]
                if existing and existing.get("stage") in _VALID_IN_FLIGHT_STAGES
                else PRIMARY_CONSILIUM_STAGE_SPECIALISTS
            )
        stale_specs = self._sanitize_completed_specialists(
            stale_content.get("completed_specialists")
            if "completed_specialists" in stale_content
            else (existing.get("completed_specialists") if existing else [])
        )
        stale_deputy = bool(
            stale_content.get(
                "deputy_completed",
                existing.get("deputy_completed", False) if existing else False,
            )
        )
        stale_chief = bool(
            stale_content.get(
                "chief_completed",
                existing.get("chief_completed", False) if existing else False,
            )
        )
        stale_idem = stale_content.get("idempotency_key")
        if stale_idem is None and existing is not None:
            stale_idem = existing.get("idempotency_key")
        stale_patient = stale_content.get("patient_id")
        if stale_patient is None and existing is not None:
            stale_patient = existing.get("patient_id")
        if stale_patient is None:
            cyc = self.cycle_repo.get(cycle_id)
            stale_patient = cyc.patient_id if cyc else None
        stale_mode = str(
            stale_content.get("consilium_mode")
            or (existing.get("consilium_mode") if existing else None)
            or "initial"
        )
        self._upsert_attempt_state_safe(
            cycle_id=cycle_id,
            patient_id=stale_patient,
            consilium_mode=stale_mode,
            lease_owner_id=stale_owner_id,
            idempotency_key=stale_idem,
            status=PRIMARY_CONSILIUM_STAGE_INTERRUPTED,
            stage=PRIMARY_CONSILIUM_STAGE_INTERRUPTED,
            failed_stage=stale_stage,
            error_code="execution_interrupted_or_expired",
            completed_specialists=stale_specs,
            deputy_completed=stale_deputy,
            chief_completed=stale_chief,
            started_at_utc=stale_content.get("acquired_at_utc"),
            require_matching_owner_if_in_flight=False,
        )

    def _now_utc(self) -> datetime:
        dt = self.now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _parse_iso_utc(iso_str: Optional[str]) -> Optional[datetime]:
        if not iso_str or not isinstance(iso_str, str):
            return None
        try:
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _coordination_lock_id(cycle_id: str) -> str:
        return f"lock_consilium_coord_{cycle_id}"[:64]

    @staticmethod
    def _lock_report_id(cycle_id: str) -> str:
        return f"lock_primary_{cycle_id}"[:64]

    def _fetch_fresh_lock_row(self, cycle_id: str) -> Optional[ModelReport]:
        """
        Queries the cross-process lock row directly from SQLite using `.populate_existing()`
        so the current SQLAlchemy Session never relies on a stale cached identity-map copy.
        """
        lock_id = self._lock_report_id(cycle_id)
        return (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )

    def _get_active_in_flight_lock(self, cycle_id: str) -> Optional[ModelReport]:
        """
        Checks for an active cross-process execution lease row in `model_reports`.
        Checks both the cycle coordination lock and primary-specific lock.
        If an expired lease row exists from a crashed or hung worker (> TTL without renewal),
        cleans it up atomically using a WHERE condition matching the exact stale owner and expiration,
        ensuring that a concurrent worker's active or renewed lease is NEVER deleted.
        When an expired Primary Consilium lease is cleaned up, atomically records durable
        `interrupted` technical state so the client never confuses lock absence with completion.
        """
        coord_id = self._coordination_lock_id(cycle_id)
        lock_id = self._lock_report_id(cycle_id)
        now_dt = self._now_utc()

        coord_row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == coord_id)
            .populate_existing()
            .first()
        )
        lock_row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )

        expired_primary_snapshot: Optional[Dict[str, Any]] = None
        expired_primary_deleted = False

        # Cleanup expired coordination lock if stale
        if coord_row is not None:
            coord_content = dict(coord_row.content or {})
            stale_owner_id = coord_content.get("lease_owner_id")
            stale_expires_iso = coord_content.get("expires_at_utc")
            expires_dt = self._parse_iso_utc(stale_expires_iso)
            if expires_dt is not None and expires_dt <= now_dt and stale_owner_id and stale_expires_iso:
                if coord_content.get("consilium_type", "primary") == "primary":
                    expired_primary_snapshot = dict(
                        (lock_row.content or coord_content) if lock_row is not None else coord_content
                    )
                all_cycle_lock_ids = [
                    coord_id,
                    lock_id,
                    f"lock_weekly_{cycle_id}"[:64],
                    f"lock_lab_rev_{cycle_id}"[:64],
                ]
                stmt = (
                    delete(ModelReport)
                    .where(ModelReport.report_id.in_(all_cycle_lock_ids))
                    .where(ModelReport.content["lease_owner_id"].as_string() == stale_owner_id)
                    .where(ModelReport.content["expires_at_utc"].as_string() == stale_expires_iso)
                )
                res = self.db.execute(stmt)
                self.db.commit()
                if res.rowcount and res.rowcount > 0 and expired_primary_snapshot is not None:
                    expired_primary_deleted = True
                coord_row = None

        # Cleanup expired specific lock if stale
        if lock_row is not None:
            lock_content = dict(lock_row.content or {})
            stale_owner_id = lock_content.get("lease_owner_id")
            stale_expires_iso = lock_content.get("expires_at_utc")
            expires_dt = self._parse_iso_utc(stale_expires_iso)
            if expires_dt is not None and expires_dt <= now_dt and stale_owner_id and stale_expires_iso:
                if expired_primary_snapshot is None:
                    expired_primary_snapshot = dict(lock_content)
                stmt = (
                    delete(ModelReport)
                    .where(ModelReport.report_id == lock_id)
                    .where(ModelReport.content["lease_owner_id"].as_string() == stale_owner_id)
                    .where(ModelReport.content["expires_at_utc"].as_string() == stale_expires_iso)
                )
                res = self.db.execute(stmt)
                self.db.commit()
                if res.rowcount and res.rowcount > 0:
                    expired_primary_deleted = True
                lock_row = None

        if expired_primary_deleted and expired_primary_snapshot is not None:
            self._record_expired_lock_interruption_safe(
                cycle_id=cycle_id,
                stale_content=expired_primary_snapshot,
            )

        # Re-verify active rows (prefer primary-specific lock when present)
        fresh_lock = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        if fresh_lock is not None:
            exp = self._parse_iso_utc((fresh_lock.content or {}).get("expires_at_utc"))
            if exp is not None and exp > now_dt:
                return fresh_lock

        fresh_coord = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == coord_id)
            .populate_existing()
            .first()
        )
        if fresh_coord is not None:
            exp = self._parse_iso_utc((fresh_coord.content or {}).get("expires_at_utc"))
            if exp is not None and exp > now_dt:
                return fresh_coord

        return None

    def _acquire_cross_process_lease(
        self,
        cycle_id: str,
        idempotency_key: Optional[str] = None,
        *,
        patient_id: Optional[str] = None,
        consilium_mode: Optional[str] = None,
    ) -> str:
        """
        Acquires an atomic database-level execution lease backed by the SQLite PRIMARY KEY
        constraint on `model_reports.report_id` for both the master cycle coordination lock
        (`report_id = lock_consilium_coord_{cycle_id}`) and primary-specific lock
        (`report_id = lock_primary_{cycle_id}`).
        Guarantees zero cross-consilium race conditions with Weekly Consilium.
        """
        active_lock = self._get_active_in_flight_lock(cycle_id)
        if active_lock is not None:
            lock_content = active_lock.content or {}
            consilium_type = lock_content.get("consilium_type", "primary")
            if consilium_type == "primary":
                prefix = "Primary Consilium"
            elif consilium_type == "lab_revision":
                prefix = "Lab-Revision Consilium"
            else:
                prefix = "Weekly Consilium"
            raise ConsiliumConcurrencyConflictError(
                f"{prefix} for cycle '{cycle_id}' is currently in progress "
                f"(lease active until {lock_content.get('expires_at_utc')})."
            )

        resolved_patient_id = patient_id
        resolved_mode = consilium_mode
        if resolved_patient_id is None or resolved_mode is None:
            cyc = self.cycle_repo.get(cycle_id)
            if cyc is not None:
                if resolved_patient_id is None:
                    resolved_patient_id = cyc.patient_id
                if resolved_mode is None:
                    resolved_mode = (
                        ConsiliumMode.NEO_REASSESSMENT.value
                        if cyc.status == "pending_reassessment"
                        else ConsiliumMode.INITIAL.value
                    )
        if resolved_mode is None:
            resolved_mode = ConsiliumMode.INITIAL.value

        now_dt = self._now_utc()
        expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        coord_id = self._coordination_lock_id(cycle_id)
        lock_id = self._lock_report_id(cycle_id)
        lease_owner_id = f"lease_primary_{uuid.uuid4().hex}"

        initial_content: Dict[str, Any] = {
            "lease_owner_id": lease_owner_id,
            "consilium_type": "primary",
            "patient_id": resolved_patient_id,
            "cycle_id": cycle_id,
            "consilium_mode": resolved_mode,
            "idempotency_key": idempotency_key,
            "stage": PRIMARY_CONSILIUM_STAGE_SPECIALISTS,
            "completed_specialists": [],
            "deputy_completed": False,
            "chief_completed": False,
            "acquired_at_utc": now_dt.isoformat(),
            "renewed_at_utc": now_dt.isoformat(),
            "expires_at_utc": expires_dt.isoformat(),
            "renewal_count": 0,
        }

        try:
            coord_report = ModelReport(
                report_id=coord_id,
                cycle_id=cycle_id,
                sprint_id=None,
                session_id=None,
                model="aegis-concurrency-guard",
                report_type=CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=dict(initial_content),
                created_at=now_dt,
            )
            lock_report = ModelReport(
                report_id=lock_id,
                cycle_id=cycle_id,
                sprint_id=None,
                session_id=None,
                model="aegis-concurrency-guard",
                report_type=PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=dict(initial_content),
                created_at=now_dt,
            )
            self.db.add(coord_report)
            self.db.add(lock_report)
            self.db.commit()

            self._lease_update_locks[lease_owner_id] = asyncio.Lock()
            self._active_progress_by_owner[lease_owner_id] = {
                "patient_id": resolved_patient_id,
                "cycle_id": cycle_id,
                "consilium_mode": resolved_mode,
                "idempotency_key": idempotency_key,
                "stage": PRIMARY_CONSILIUM_STAGE_SPECIALISTS,
                "completed_specialists": [],
                "deputy_completed": False,
                "chief_completed": False,
                "started_at_utc": now_dt.isoformat(),
            }
            self._upsert_attempt_state_safe(
                cycle_id=cycle_id,
                patient_id=resolved_patient_id,
                consilium_mode=resolved_mode,
                lease_owner_id=lease_owner_id,
                idempotency_key=idempotency_key,
                status="in_flight",
                stage=PRIMARY_CONSILIUM_STAGE_SPECIALISTS,
                failed_stage=None,
                error_code=None,
                completed_specialists=[],
                deputy_completed=False,
                chief_completed=False,
                started_at_utc=now_dt.isoformat(),
                updated_at_utc=now_dt.isoformat(),
            )
            return lease_owner_id
        except (IntegrityError, OperationalError):
            self.db.rollback()
            raise ConsiliumConcurrencyConflictError(
                f"Primary Consilium for cycle '{cycle_id}' is currently in progress."
            )

    def _renew_cross_process_lease(
        self, cycle_id: str, lease_owner_id: str, db: Optional[Session] = None
    ) -> None:
        """
        Verifies that `lease_owner_id` still owns the SQLite execution lease and extends
        `expires_at_utc` by `self.lease_ttl_seconds` using an atomic SQLite UPDATE.
        Synchronizes live execution stage & specialist completion progress into the lease row
        and durable attempt state without losing heartbeat or progress updates.
        If the lease was lost or replaced by another owner, res.rowcount is 0,
        raising `ConsiliumConcurrencyConflictError` immediately (fencing guard).
        """
        target_db = db or self.db
        coord_id = self._coordination_lock_id(cycle_id)
        lock_id = self._lock_report_id(cycle_id)
        lock_row = (
            target_db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        lock_content = dict(lock_row.content or {}) if lock_row is not None else {}
        if lock_row is None or lock_content.get("lease_owner_id") != lease_owner_id:
            raise ConsiliumConcurrencyConflictError(
                f"Execution lease '{lease_owner_id}' for cycle '{cycle_id}' is no longer "
                "owned by this worker; aborting stale consilium execution."
            )

        now_dt = self._now_utc()
        new_expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        updated_content = dict(lock_content)
        updated_content["renewed_at_utc"] = now_dt.isoformat()
        updated_content["expires_at_utc"] = new_expires_dt.isoformat()
        updated_content["renewal_count"] = int(updated_content.get("renewal_count", 0)) + 1

        active_prog = self._active_progress_by_owner.get(lease_owner_id)
        if active_prog is not None:
            updated_content["stage"] = active_prog.get("stage", PRIMARY_CONSILIUM_STAGE_SPECIALISTS)
            updated_content["completed_specialists"] = list(
                active_prog.get("completed_specialists") or []
            )
            updated_content["deputy_completed"] = bool(active_prog.get("deputy_completed", False))
            updated_content["chief_completed"] = bool(active_prog.get("chief_completed", False))
            if active_prog.get("patient_id") is not None:
                updated_content["patient_id"] = active_prog["patient_id"]
            if active_prog.get("consilium_mode") is not None:
                updated_content["consilium_mode"] = active_prog["consilium_mode"]

        stmt = (
            update(ModelReport)
            .where(ModelReport.report_id.in_([coord_id, lock_id]))
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            .values(content=updated_content, version=ModelReport.version + 1)
        )
        res = target_db.execute(stmt)
        if res.rowcount != 2:
            target_db.rollback()
            raise ConsiliumConcurrencyConflictError(
                f"Execution lease '{lease_owner_id}' for cycle '{cycle_id}' was partially or completely lost "
                f"(expected 2 lock rows renewed, got {res.rowcount}); aborting stale consilium execution."
            )
        target_db.commit()

        if active_prog is not None:
            self._upsert_attempt_state_safe(
                cycle_id=cycle_id,
                patient_id=active_prog.get("patient_id"),
                consilium_mode=str(active_prog.get("consilium_mode") or "initial"),
                lease_owner_id=lease_owner_id,
                idempotency_key=active_prog.get("idempotency_key"),
                status="in_flight",
                stage=str(active_prog.get("stage") or PRIMARY_CONSILIUM_STAGE_SPECIALISTS),
                failed_stage=None,
                error_code=None,
                completed_specialists=list(active_prog.get("completed_specialists") or []),
                deputy_completed=bool(active_prog.get("deputy_completed", False)),
                chief_completed=bool(active_prog.get("chief_completed", False)),
                started_at_utc=active_prog.get("started_at_utc"),
                updated_at_utc=now_dt.isoformat(),
                require_matching_owner_if_in_flight=True,
                db=target_db,
            )

    async def _update_live_progress_async(
        self,
        cycle_id: str,
        lease_owner_id: str,
        *,
        stage: Optional[str] = None,
        completed_specialist: Optional[str] = None,
        deputy_completed: Optional[bool] = None,
        chief_completed: Optional[bool] = None,
    ) -> None:
        """
        Thread/coroutine-safe progress update synchronized with heartbeat lease renewal
        via per-execution `asyncio.Lock`. Uses an isolated DB session so it never interferes
        with the main session's transaction state while guaranteeing immediate visibility
        to concurrent `GET /api/v1/client/cascade/status` calls.
        """
        lease_lock = self._get_lease_update_lock(lease_owner_id)
        async with lease_lock:
            state = self._active_progress_by_owner.get(lease_owner_id)
            if state is not None:
                if completed_specialist is not None and completed_specialist in SYSTEM_KEYS:
                    specs: List[str] = state.setdefault("completed_specialists", [])
                    if completed_specialist not in specs:
                        specs.append(completed_specialist)
                if stage is not None:
                    state["stage"] = stage
                if deputy_completed is not None:
                    state["deputy_completed"] = bool(deputy_completed)
                if chief_completed is not None:
                    state["chief_completed"] = bool(chief_completed)

            with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as prog_session:
                self._renew_cross_process_lease(
                    cycle_id, lease_owner_id, db=prog_session
                )

    async def _execute_with_lease_renewal(
        self,
        cycle_id: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        """
        Executes an async Gemini gateway call while keeping the SQLite execution lease alive:
        - Renews & verifies `lease_owner_id` before the call (serialized with live progress updates);
        - Periodically renews `lease_owner_id` via a background heartbeat using an isolated DB session while awaiting I/O;
        - If heartbeat fails to renew (lease lost or DB error), the error is immediately observed
          by the main executor, cancelling long-running tasks and aborting publication;
        - Renews & verifies `lease_owner_id` immediately after the call returns.
        """
        lease_lock = self._get_lease_update_lock(lease_owner_id)
        async with lease_lock:
            self._renew_cross_process_lease(cycle_id, lease_owner_id)
        stop_event = asyncio.Event()
        heartbeat_error: List[Exception] = []
        engine = self.db.get_bind()

        call_task = asyncio.create_task(coro_factory())

        async def _heartbeat() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self.lease_heartbeat_interval_seconds,
                    )
                    break
                except asyncio.TimeoutError:
                    if not stop_event.is_set():
                        try:
                            async with lease_lock:
                                if not stop_event.is_set():
                                    with Session(bind=engine, autocommit=False, autoflush=False) as hb_session:
                                        self._renew_cross_process_lease(
                                            cycle_id, lease_owner_id, db=hb_session
                                        )
                        except Exception as exc:
                            heartbeat_error.append(exc)
                            call_task.cancel()
                            break

        hb_task = asyncio.create_task(_heartbeat())
        try:
            try:
                result = await call_task
            except asyncio.CancelledError:
                if heartbeat_error:
                    raise heartbeat_error[0]
                raise
        finally:
            stop_event.set()
            await hb_task

        if heartbeat_error:
            raise heartbeat_error[0]

        async with lease_lock:
            self._renew_cross_process_lease(cycle_id, lease_owner_id)
        return result

    def _verify_and_delete_cross_process_lease_uncommitted(
        self, cycle_id: str, lease_owner_id: str
    ) -> None:
        """
        Fencing check before final atomic persistence: verifies and deletes the SQLite lease
        in the uncommitted transaction using an atomic DELETE matching lease_owner_id.
        If rowcount is 0, the lease was lost or superseded; raises ConsiliumConcurrencyConflictError,
        which triggers a rollback and blocks publication of all client-facing reports.
        Never deletes a lease owned by another worker.
        """
        coord_id = self._coordination_lock_id(cycle_id)
        lock_id = self._lock_report_id(cycle_id)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id.in_([coord_id, lock_id]))
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
        )
        res = self.db.execute(stmt)
        if res.rowcount < 2:
            raise ConsiliumConcurrencyConflictError(
                f"Cannot commit Primary Consilium for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner."
            )

    def _release_cross_process_lease_safe(self, cycle_id: str, lease_owner_id: str) -> None:
        """
        Safely releases the cross-process execution lease on error ONLY if the lock row
        is still owned by `lease_owner_id`. Never deletes a lock acquired by another worker.
        Uses an isolated session with an atomic DELETE matching lease_owner_id.
        """
        try:
            coord_id = self._coordination_lock_id(cycle_id)
            lock_id = self._lock_report_id(cycle_id)
            stmt = (
                delete(ModelReport)
                .where(ModelReport.report_id.in_([coord_id, lock_id]))
                .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            )
            with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as safe_session:
                safe_session.execute(stmt)
                safe_session.commit()
        except Exception:
            pass

    def get_primary_consilium_runtime_status(self, cycle_id: str) -> Dict[str, Any]:
        """
        Resolves the authoritative client-safe live progress and durable recovery state
        for Primary Consilium / Neo Reassessment on `cycle_id`.
        Strictly contains zero clinical data, prompts, or server_only reports.
        """
        active_lock = self._get_active_in_flight_lock(cycle_id)
        lock_content = dict(active_lock.content or {}) if active_lock is not None else {}
        is_primary_lock = (
            active_lock is not None
            and lock_content.get("consilium_type", "primary") == "primary"
        )

        if is_primary_lock:
            raw_stage = lock_content.get("stage")
            stage = (
                raw_stage
                if isinstance(raw_stage, str) and raw_stage in _VALID_IN_FLIGHT_STAGES
                else PRIMARY_CONSILIUM_STAGE_SPECIALISTS
            )
            completed_specs = self._sanitize_completed_specialists(
                lock_content.get("completed_specialists")
            )
            deputy_done = bool(lock_content.get("deputy_completed", False)) or stage in (
                PRIMARY_CONSILIUM_STAGE_CHIEF,
                PRIMARY_CONSILIUM_STAGE_FINALIZING,
            )
            chief_done = bool(lock_content.get("chief_completed", False)) or (
                stage == PRIMARY_CONSILIUM_STAGE_FINALIZING
            )
            idem_key = lock_content.get("idempotency_key")
            return {
                "is_primary_consilium_in_flight": True,
                "primary_consilium_status": "in_flight",
                "primary_consilium_stage": stage,
                "primary_consilium_completed_specialists": completed_specs,
                "primary_consilium_total_specialists": len(SYSTEM_KEYS),
                "primary_consilium_deputy_completed": deputy_done,
                "primary_consilium_chief_completed": chief_done,
                "primary_consilium_failed_stage": None,
                "primary_consilium_error_code": None,
                "primary_consilium_in_flight_idempotency_key": idem_key,
                "primary_consilium_last_idempotency_key": idem_key,
                "primary_consilium_lease_expires_at_utc": lock_content.get("expires_at_utc"),
                "primary_consilium_updated_at_utc": (
                    lock_content.get("renewed_at_utc") or lock_content.get("acquired_at_utc")
                ),
            }

        is_completed = self.is_primary_consilium_completed(cycle_id)
        is_neo_prepared = self.is_neo_consilium_prepared(cycle_id)
        is_neo_activated = self.is_neo_consilium_activated(cycle_id)

        # Two-phase Neo Reassessment guard: prepared != completed
        if is_neo_prepared and not is_neo_activated and not is_completed:
            neo_logs = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
            )
            neo_log_content = (neo_logs[0].content or {}) if neo_logs else {}
            return {
                "is_primary_consilium_in_flight": False,
                "primary_consilium_status": PRIMARY_CONSILIUM_STAGE_PREPARED,
                "primary_consilium_stage": PRIMARY_CONSILIUM_STAGE_PREPARED,
                "primary_consilium_completed_specialists": list(SYSTEM_KEYS),
                "primary_consilium_total_specialists": len(SYSTEM_KEYS),
                "primary_consilium_deputy_completed": True,
                "primary_consilium_chief_completed": True,
                "primary_consilium_failed_stage": None,
                "primary_consilium_error_code": None,
                "primary_consilium_in_flight_idempotency_key": None,
                "primary_consilium_last_idempotency_key": neo_log_content.get("idempotency_key"),
                "primary_consilium_lease_expires_at_utc": None,
                "primary_consilium_updated_at_utc": neo_log_content.get("completed_at_utc"),
            }

        if is_completed:
            exec_logs = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=PRIMARY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
            )
            if not exec_logs:
                exec_logs = self.report_repo.list_server_only(
                    cycle_id=cycle_id,
                    report_type=NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
                )
            log_content = (exec_logs[0].content or {}) if exec_logs else {}
            return {
                "is_primary_consilium_in_flight": False,
                "primary_consilium_status": PRIMARY_CONSILIUM_STAGE_COMPLETED,
                "primary_consilium_stage": PRIMARY_CONSILIUM_STAGE_COMPLETED,
                "primary_consilium_completed_specialists": list(SYSTEM_KEYS),
                "primary_consilium_total_specialists": len(SYSTEM_KEYS),
                "primary_consilium_deputy_completed": True,
                "primary_consilium_chief_completed": True,
                "primary_consilium_failed_stage": None,
                "primary_consilium_error_code": None,
                "primary_consilium_in_flight_idempotency_key": None,
                "primary_consilium_last_idempotency_key": log_content.get("idempotency_key"),
                "primary_consilium_lease_expires_at_utc": None,
                "primary_consilium_updated_at_utc": (
                    log_content.get("activated_at_utc") or log_content.get("completed_at_utc")
                ),
            }

        attempt = self._get_attempt_state(cycle_id)
        if attempt is not None:
            # If an attempt row was left as "in_flight" but no active lock exists and
            # the consilium is neither completed nor prepared, transition it to "interrupted".
            if attempt["status"] == "in_flight":
                interrupted_stage = (
                    attempt["stage"]
                    if attempt.get("stage") in _VALID_IN_FLIGHT_STAGES
                    else PRIMARY_CONSILIUM_STAGE_SPECIALISTS
                )
                self._upsert_attempt_state_safe(
                    cycle_id=cycle_id,
                    patient_id=attempt.get("patient_id"),
                    consilium_mode=str(attempt.get("consilium_mode") or "initial"),
                    lease_owner_id=str(attempt.get("lease_owner_id") or "interrupted_lease"),
                    idempotency_key=attempt.get("idempotency_key"),
                    status=PRIMARY_CONSILIUM_STAGE_INTERRUPTED,
                    stage=PRIMARY_CONSILIUM_STAGE_INTERRUPTED,
                    failed_stage=interrupted_stage,
                    error_code="execution_interrupted_or_expired",
                    completed_specialists=attempt.get("completed_specialists") or [],
                    deputy_completed=bool(attempt.get("deputy_completed", False)),
                    chief_completed=bool(attempt.get("chief_completed", False)),
                    started_at_utc=attempt.get("started_at_utc"),
                )
                attempt = self._get_attempt_state(cycle_id) or attempt

            if attempt["status"] in (
                PRIMARY_CONSILIUM_STAGE_FAILED,
                PRIMARY_CONSILIUM_STAGE_INTERRUPTED,
            ):
                terminal_status = attempt["status"]
                return {
                    "is_primary_consilium_in_flight": False,
                    "primary_consilium_status": terminal_status,
                    "primary_consilium_stage": terminal_status,
                    "primary_consilium_completed_specialists": list(
                        attempt.get("completed_specialists") or []
                    ),
                    "primary_consilium_total_specialists": len(SYSTEM_KEYS),
                    "primary_consilium_deputy_completed": bool(
                        attempt.get("deputy_completed", False)
                    ),
                    "primary_consilium_chief_completed": bool(
                        attempt.get("chief_completed", False)
                    ),
                    "primary_consilium_failed_stage": attempt.get("failed_stage"),
                    "primary_consilium_error_code": attempt.get("error_code"),
                    "primary_consilium_in_flight_idempotency_key": None,
                    "primary_consilium_last_idempotency_key": attempt.get("idempotency_key"),
                    "primary_consilium_lease_expires_at_utc": None,
                    "primary_consilium_updated_at_utc": attempt.get("updated_at_utc"),
                }

        return {
            "is_primary_consilium_in_flight": False,
            "primary_consilium_status": PRIMARY_CONSILIUM_STAGE_IDLE,
            "primary_consilium_stage": PRIMARY_CONSILIUM_STAGE_IDLE,
            "primary_consilium_completed_specialists": [],
            "primary_consilium_total_specialists": len(SYSTEM_KEYS),
            "primary_consilium_deputy_completed": False,
            "primary_consilium_chief_completed": False,
            "primary_consilium_failed_stage": None,
            "primary_consilium_error_code": None,
            "primary_consilium_in_flight_idempotency_key": None,
            "primary_consilium_last_idempotency_key": None,
            "primary_consilium_lease_expires_at_utc": None,
            "primary_consilium_updated_at_utc": None,
        }

    def recover_completed_response(
        self, cycle_id: str
    ) -> Optional[PrimaryConsiliumClientResponse]:
        """
        Recovers existing client-facing Primary Consilium reports directly from storage.
        Guarantees zero duplicate Gemini API calls on client retries or reconnections.
        """
        overall_reports = self.report_repo.list_client_facing(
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
            sys_reps = self.report_repo.list_client_facing(
                cycle_id=cycle_id,
                report_type=f"system_user_report_{sys_key}",
            )
            if sys_reps:
                system_reports[sys_key] = ClientModelReportResponse.model_validate(sys_reps[0])

        mode = self.detect_consilium_mode(cycle_id)

        return PrimaryConsiliumClientResponse(
            cycle_id=cycle_id,
            mode=mode,
            report_date=report_date or self._now_utc().strftime("%Y-%m-%d"),
            overall_report=overall_validated,
            system_reports=system_reports,
            vitals_thresholds=ClientVitalsThresholds(
                min_pessimum_bpm=int(metrics.get("min_pessimum_bpm", 45)),
                max_pessimum_bpm=int(metrics.get("max_pessimum_bpm", 115)),
                max_spike_delta_bpm=int(metrics.get("max_spike_delta_bpm", 25)),
            ),
        )

    def is_neo_consilium_prepared(self, cycle_id: str) -> bool:
        """
        Returns True if Neo Consilium has already been executed and prepared
        for this medical cycle (i.e. neo_consilium_execution_log exists in server_only storage).
        """
        logs = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
        )
        if not logs:
            return False
        content = logs[0].content or {}
        return bool(content.get("is_prepared", True))

    def is_neo_consilium_activated(self, cycle_id: str) -> bool:
        """
        Returns True if Neo Consilium has been formally activated for this medical cycle.
        """
        logs = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
        )
        if not logs:
            return False
        content = logs[0].content or {}
        return bool(content.get("is_activated", False)) or content.get("status") == "activated"

    def is_primary_consilium_completed(self, cycle_id: str) -> bool:
        """
        Returns True if Primary Consilium has already been successfully executed
        and published for this medical cycle.
        For Neo cycles, returns False while the cycle is in 'pending_reassessment' status
        (unconfirmed prepared assessment until Stage 8B.2C activation).
        """
        cycle = self.cycle_repo.get(cycle_id)
        if cycle and cycle.status == "pending_reassessment":
            return False

        client_facing = self.report_repo.get_latest_version_number(
            cycle_id=cycle_id,
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
        )
        if client_facing > 0:
            return True
        internal = self.report_repo.get_latest_version_number(
            cycle_id=cycle_id,
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
        )
        return internal > 0

    def validate_consilium_mode(
        self,
        cycle: Any,
        requested_mode: Optional[ConsiliumMode] = None,
    ) -> ConsiliumMode:
        """
        Validates and resolves the authoritative ConsiliumMode for `cycle`.
        Enforces strict server-side rules:
        - If cycle has neo_cycle_lineage or status == 'pending_reassessment', server_mode is NEO_REASSESSMENT.
        - Otherwise, server_mode is INITIAL.
        - If requested_mode is specified and contradicts server_mode, raises ConsiliumError (explicit rejection).
        - If server_mode is NEO_REASSESSMENT but cycle.status != 'pending_reassessment', raises ConsiliumError.
        - If cycle is completed, raises ConsiliumError if attempting to rerun.
        """
        server_mode = self.detect_consilium_mode(cycle.cycle_id)

        if requested_mode is not None and requested_mode != server_mode:
            raise ConsiliumError(
                f"Requested consilium mode '{requested_mode.value}' contradicts "
                f"server-determined mode '{server_mode.value}' for cycle '{cycle.cycle_id}'."
            )

        if server_mode == ConsiliumMode.NEO_REASSESSMENT:
            if cycle.status != "pending_reassessment":
                raise ConsiliumError(
                    f"Neo reassessment can only be executed when cycle status is 'pending_reassessment' "
                    f"(current status: '{cycle.status}' for cycle '{cycle.cycle_id}')."
                )
        elif cycle.status == "completed":
            raise ConsiliumError(
                f"Medical cycle '{cycle.cycle_id}' is completed and cannot be re-executed."
            )

        return server_mode

    @staticmethod
    def _m1_lock_report_id(cycle_id: str) -> str:
        return f"lock_m1_{cycle_id}"[:64]

    @staticmethod
    def _normalize_idempotency_key(
        idempotency_key: Optional[str],
        *,
        cycle_id: str,
    ) -> Optional[str]:
        if idempotency_key is None:
            return None
        if not isinstance(idempotency_key, str):
            raise ConsiliumIdempotencyKeyConflictError(
                "Idempotency-Key must be a valid string.",
                cycle_id=cycle_id,
                idempotency_key=str(idempotency_key),
                code="invalid_idempotency_key",
            )
        cleaned = idempotency_key.strip()
        if not cleaned:
            raise ConsiliumIdempotencyKeyConflictError(
                "Idempotency-Key header cannot be empty or whitespace-only when provided.",
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                code="invalid_idempotency_key",
            )
        if len(cleaned) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ConsiliumIdempotencyKeyConflictError(
                "Idempotency-Key header contains invalid characters or exceeds 128 characters.",
                cycle_id=cycle_id,
                idempotency_key=cleaned[:128],
                code="invalid_idempotency_key",
            )
        return cleaned

    @staticmethod
    def _extract_raw_report_payload_hash(raw_report: Optional[ModelReport]) -> Optional[str]:
        if raw_report is None or not isinstance(raw_report.content, dict):
            return None
        stored_hash = raw_report.content.get("payload_hash")
        if isinstance(stored_hash, str) and len(stored_hash.strip()) == 64:
            return stored_hash.strip()
        raw_answers = raw_report.content.get("answers")
        if isinstance(raw_answers, dict):
            return compute_canonical_m1_payload_hash(raw_answers)
        return None

    def get_latest_raw_anamnesis(self, cycle_id: str) -> Optional[ModelReport]:
        reports = (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == RAW_USER_ANAMNESIS_REPORT_TYPE,
                ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
            )
            .order_by(ModelReport.version.desc(), ModelReport.created_at.desc())
            .populate_existing()
            .all()
        )
        return reports[0] if reports else None

    def get_latest_m1_report(self, cycle_id: str) -> Optional[ModelReport]:
        reports = (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == PREPARATORY_ANAMNESIS_REPORT_TYPE,
                ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
            )
            .order_by(ModelReport.version.desc(), ModelReport.created_at.desc())
            .populate_existing()
            .all()
        )
        return reports[0] if reports else None

    def get_latest_m1_payload_hash(self, cycle_id: str) -> Optional[str]:
        latest_raw = self.get_latest_raw_anamnesis(cycle_id)
        return self._extract_raw_report_payload_hash(latest_raw)

    def get_active_m1_in_flight_lock(self, cycle_id: str) -> Optional[ModelReport]:
        """
        Checks for an active cross-process Anamnesis M1 execution lease row in `model_reports`.
        If an expired M1 lease row exists from a crashed or stalled worker (> TTL without renewal),
        atomically deletes it matching exact stale `lease_owner_id` and `expires_at_utc`.
        """
        lock_id = self._m1_lock_report_id(cycle_id)
        now_dt = self._now_utc()

        lock_row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        if lock_row is not None:
            lock_content = lock_row.content or {}
            stale_owner_id = lock_content.get("lease_owner_id")
            stale_expires_iso = lock_content.get("expires_at_utc")
            expires_dt = self._parse_iso_utc(stale_expires_iso)
            if (
                expires_dt is not None
                and expires_dt <= now_dt
                and stale_owner_id
                and stale_expires_iso
            ):
                stmt = (
                    delete(ModelReport)
                    .where(ModelReport.report_id == lock_id)
                    .where(ModelReport.content["lease_owner_id"].as_string() == stale_owner_id)
                    .where(ModelReport.content["expires_at_utc"].as_string() == stale_expires_iso)
                )
                self.db.execute(stmt)
                self.db.commit()
                lock_row = None

        fresh_lock = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        if fresh_lock is not None:
            exp = self._parse_iso_utc((fresh_lock.content or {}).get("expires_at_utc"))
            if exp is not None and exp > now_dt:
                return fresh_lock
        return None

    def _raise_m1_in_flight_from_lock(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        payload_hash: str,
        idempotency_key: Optional[str],
        lock_row: ModelReport,
    ) -> None:
        lock_content = lock_row.content or {}
        in_flight_hash = lock_content.get("payload_hash")
        in_flight_idem_key = lock_content.get("idempotency_key")
        if (
            idempotency_key
            and in_flight_idem_key
            and idempotency_key == in_flight_idem_key
            and in_flight_hash
            and in_flight_hash != payload_hash
        ):
            raise ConsiliumIdempotencyKeyConflictError(
                f"Idempotency-Key '{idempotency_key}' is already in-flight for cycle '{cycle_id}' "
                "with a different questionnaire payload_hash.",
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                expected_payload_hash=in_flight_hash,
                actual_payload_hash=payload_hash,
            )
        expires_iso = lock_content.get("expires_at_utc")
        target_ver = lock_content.get("target_version")
        raise ConsiliumM1InFlightError(
            f"Anamnesis M1 intake for cycle '{cycle_id}' is currently in progress "
            f"(m1_in_flight, lease active until {expires_iso}).",
            cycle_id=cycle_id,
            patient_id=patient_id or lock_content.get("patient_id"),
            payload_hash=payload_hash,
            in_flight_payload_hash=in_flight_hash,
            target_version=int(target_ver) if isinstance(target_ver, int) else None,
            expires_at_utc=expires_iso,
        )

    def _acquire_m1_cross_process_lease(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        payload_hash: str,
        target_version: int,
        idempotency_key: Optional[str] = None,
    ) -> str:
        """
        Atomically acquires the SQLite execution lease `lock_m1_{cycle_id}` in `model_reports`.
        Stores strictly non-medical operational metadata (no raw answers or PHI).
        Commits immediately so no SQLite write transaction is held during the Gemini call.
        """
        active_lock = self.get_active_m1_in_flight_lock(cycle_id)
        if active_lock is not None:
            self._raise_m1_in_flight_from_lock(
                cycle_id=cycle_id,
                patient_id=patient_id,
                payload_hash=payload_hash,
                idempotency_key=idempotency_key,
                lock_row=active_lock,
            )

        now_dt = self._now_utc()
        m1_ttl = min(self.lease_ttl_seconds, ANAMNESIS_M1_LOCK_TTL_SECONDS)
        expires_dt = now_dt + timedelta(seconds=m1_ttl)
        lock_id = self._m1_lock_report_id(cycle_id)
        lease_owner_id = f"lease_m1_{uuid.uuid4().hex}"

        try:
            lock_report = ModelReport(
                report_id=lock_id,
                cycle_id=cycle_id,
                sprint_id=None,
                session_id=None,
                model="aegis-concurrency-guard",
                report_type=ANAMNESIS_M1_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "lease_owner_id": lease_owner_id,
                    "operation": "anamnesis_m1",
                    "patient_id": patient_id,
                    "cycle_id": cycle_id,
                    "payload_hash": payload_hash,
                    "idempotency_key": idempotency_key,
                    "target_version": int(target_version),
                    "acquired_at_utc": now_dt.isoformat(),
                    "renewed_at_utc": now_dt.isoformat(),
                    "expires_at_utc": expires_dt.isoformat(),
                    "renewal_count": 0,
                },
                created_at=now_dt,
            )
            self.db.add(lock_report)
            self.db.commit()
            return lease_owner_id
        except IntegrityError as exc:
            self.db.rollback()
            active_lock = self.get_active_m1_in_flight_lock(cycle_id)
            if active_lock is not None:
                self._raise_m1_in_flight_from_lock(
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    payload_hash=payload_hash,
                    idempotency_key=idempotency_key,
                    lock_row=active_lock,
                )
            raise ConsiliumM1InFlightError(
                f"Anamnesis M1 intake for cycle '{cycle_id}' is currently in progress (m1_in_flight).",
                cycle_id=cycle_id,
                patient_id=patient_id,
                payload_hash=payload_hash,
                target_version=target_version,
            ) from exc
        except OperationalError as exc:
            self.db.rollback()
            try:
                active_lock = self.get_active_m1_in_flight_lock(cycle_id)
            except Exception:
                active_lock = None
            if active_lock is not None:
                self._raise_m1_in_flight_from_lock(
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    payload_hash=payload_hash,
                    idempotency_key=idempotency_key,
                    lock_row=active_lock,
                )
            raise ConsiliumConcurrencyConflictError(
                f"Concurrent intake transaction conflict for cycle '{cycle_id}': {exc}"
            ) from exc

    def _renew_m1_cross_process_lease(
        self, cycle_id: str, lease_owner_id: str, db: Optional[Session] = None
    ) -> None:
        target_db = db or self.db
        lock_id = self._m1_lock_report_id(cycle_id)
        lock_row = (
            target_db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        lock_content = dict(lock_row.content or {}) if lock_row is not None else {}
        if lock_row is None or lock_content.get("lease_owner_id") != lease_owner_id:
            raise ConsiliumConcurrencyConflictError(
                f"Anamnesis M1 lease '{lease_owner_id}' for cycle '{cycle_id}' is no longer "
                "owned by this worker; aborting stale M1 execution."
            )

        now_dt = self._now_utc()
        m1_ttl = min(self.lease_ttl_seconds, ANAMNESIS_M1_LOCK_TTL_SECONDS)
        new_expires_dt = now_dt + timedelta(seconds=m1_ttl)
        updated_content = dict(lock_content)
        updated_content["renewed_at_utc"] = now_dt.isoformat()
        updated_content["expires_at_utc"] = new_expires_dt.isoformat()
        updated_content["renewal_count"] = int(updated_content.get("renewal_count", 0)) + 1

        stmt = (
            update(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            .values(content=updated_content, version=ModelReport.version + 1)
        )
        res = target_db.execute(stmt)
        if res.rowcount != 1:
            target_db.rollback()
            raise ConsiliumConcurrencyConflictError(
                f"Anamnesis M1 lease '{lease_owner_id}' for cycle '{cycle_id}' was lost "
                f"(expected 1 lock row renewed, got {res.rowcount}); aborting stale M1 execution."
            )
        target_db.commit()

    async def _execute_m1_with_lease_renewal(
        self,
        cycle_id: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        stop_event = asyncio.Event()
        heartbeat_error: List[Exception] = []
        engine = self.db.get_bind()

        call_task = asyncio.create_task(coro_factory())

        async def _heartbeat() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self.lease_heartbeat_interval_seconds,
                    )
                    break
                except asyncio.TimeoutError:
                    if not stop_event.is_set():
                        try:
                            with Session(bind=engine, autocommit=False, autoflush=False) as hb_session:
                                self._renew_m1_cross_process_lease(
                                    cycle_id, lease_owner_id, db=hb_session
                                )
                        except Exception as exc:
                            heartbeat_error.append(exc)
                            call_task.cancel()
                            break

        hb_task = asyncio.create_task(_heartbeat())
        try:
            try:
                result = await call_task
            except asyncio.CancelledError:
                if heartbeat_error:
                    raise heartbeat_error[0]
                raise
        finally:
            stop_event.set()
            await hb_task

        if heartbeat_error:
            raise heartbeat_error[0]

        return result

    def _verify_and_delete_m1_cross_process_lease_uncommitted(
        self, cycle_id: str, lease_owner_id: str
    ) -> None:
        """
        Fencing check before final atomic persistence of M1 reports:
        verifies and deletes `lock_m1_{cycle_id}` in the uncommitted transaction matching `lease_owner_id`.
        If rowcount != 1, the lease expired and was lost or superseded; raises ConsiliumConcurrencyConflictError
        to prevent a stale worker from overwriting a newer owner's result.
        """
        lock_id = self._m1_lock_report_id(cycle_id)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
        )
        res = self.db.execute(stmt)
        if res.rowcount != 1:
            raise ConsiliumConcurrencyConflictError(
                f"Cannot commit Anamnesis M1 for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner."
            )

    def _release_m1_cross_process_lease_safe(
        self, cycle_id: str, lease_owner_id: str
    ) -> None:
        try:
            lock_id = self._m1_lock_report_id(cycle_id)
            stmt = (
                delete(ModelReport)
                .where(ModelReport.report_id == lock_id)
                .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            )
            with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as safe_session:
                safe_session.execute(stmt)
                safe_session.commit()
        except Exception:
            pass

    def _check_idempotency_key_history_for_cycle(
        self,
        *,
        cycle_id: str,
        idempotency_key: Optional[str],
        payload_hash: str,
    ) -> None:
        if not idempotency_key:
            return
        raw_reports = (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == RAW_USER_ANAMNESIS_REPORT_TYPE,
                ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
            )
            .order_by(ModelReport.version.desc())
            .populate_existing()
            .all()
        )
        for rep in raw_reports:
            if not isinstance(rep.content, dict):
                continue
            rep_key = rep.content.get("idempotency_key")
            if rep_key and rep_key == idempotency_key:
                rep_hash = self._extract_raw_report_payload_hash(rep)
                if rep_hash and rep_hash != payload_hash:
                    raise ConsiliumIdempotencyKeyConflictError(
                        f"Idempotency-Key '{idempotency_key}' was already used for cycle '{cycle_id}' "
                        "with different questionnaire answers.",
                        cycle_id=cycle_id,
                        idempotency_key=idempotency_key,
                        expected_payload_hash=rep_hash,
                        actual_payload_hash=payload_hash,
                    )

    def _trigger_neo_cycle_archivist_if_eligible(
        self,
        cycle: Any,
        *,
        on_enqueued: Optional[Callable[[], None]] = None,
    ) -> Optional[str]:
        """
        HR-05 Phase 4B — Authoritative Cycle Archivist trigger on completed NEO anamnesis intake.

        Fires ONLY when:
        1. `cycle` is a NEO reassessment cycle with a valid `neo_cycle_lineage.previous_cycle_id`
           belonging to the same patient (`cycle.patient_id`).
        2. The closed previous cycle (`source_cycle_id`) has prior ATHENA conversational history.
        3. Strictly idempotent by `(patient_id, source_cycle_id)`: at most ONE logical background
           job (`ATHENA_CYCLE_MEMORY_ARCHIVAL`) and ONE `athena_lifetime_memory` version per transition.

        Runs BEFORE Gemini M1 execution and wakes `ClinicalAutomationWorker` immediately so Cycle
        Archivist executes in parallel with M1, Labs OCR, ECG Vision, 8 specialists, NEON, and ARGON
        without ever blocking the medical pipeline. NEVER passes the NEO anamnesis to Archivist.
        """
        if not cycle.patient_id:
            return None
        try:
            lineage_rows = self.report_repo.list_server_only(
                cycle_id=cycle.cycle_id,
                report_type=NEO_CYCLE_LINEAGE_REPORT_TYPE,
            )
            if not lineage_rows:
                return None
            source_cycle_id = ""
            for lr in reversed(lineage_rows):
                if isinstance(lr.content, dict):
                    cand = str(lr.content.get("previous_cycle_id") or "").strip()
                    if cand:
                        source_cycle_id = cand
                        break
            if not source_cycle_id or source_cycle_id == cycle.cycle_id:
                return None

            from app.services.clinical_automation_service import ClinicalAutomationService

            auto_svc = ClinicalAutomationService(
                db=self.db,
                gateway=self.gateway,
                now_provider=self.now_provider,
            )
            job = auto_svc.enqueue_athena_cycle_memory_archival(
                target_cycle_id=cycle.cycle_id,
                source_cycle_id=source_cycle_id,
                patient_id=cycle.patient_id,
            )
            if job is not None and on_enqueued is not None:
                try:
                    on_enqueued()
                except Exception:
                    pass
            return job.job_id if job is not None else None
        except Exception as exc:
            import logging

            logging.getLogger("aegis.primary_consilium").warning(
                "Non-blocking Cycle Archivist enqueue skipped for cycle '%s': %s",
                cycle.cycle_id,
                exc,
            )
            return None

    async def process_anamnesis_intake(
        self,
        cycle_id: str,
        answers: AnamnesisQuestionnaireAnswers,
        idempotency_key: Optional[str] = None,
        on_neo_cycle_archival_enqueued: Optional[Callable[[], None]] = None,
    ) -> AnamnesisIntakeClientResponse:
        """
        Processes raw questionnaire answers from the client with cross-process SQLite lease,
        canonical SHA-256 payload_hash verification, and strict in-flight conflict detection:
        1. Validates that the medical cycle exists and is not archived/completed.
        2. Validates optional client Idempotency-Key and checks for key-reuse payload mismatch.
        3. Idempotently returns existing version (`idempotent_replay=True`, 0 Gemini calls) if
           the latest committed M1 for `cycle_id` already has the exact same `payload_hash`
           (including for prepared Neo cycles before Primary Consilium lock).
        4. Rejects modification (`ConsiliumAnamnesisLockedError`) if Primary Consilium (or
           prepared/activated Neo Consilium with changed answers) has already concluded.
        5. Acquires an atomic cross-process SQLite lease (`lock_m1_{cycle_id}`) and commits it
           BEFORE invoking Gemini Flash (M1). Any concurrent request while M1 is in-flight
           immediately receives `ConsiliumM1InFlightError` (`HTTP 409`, `code="m1_in_flight"`)
           with 0 duplicate Gemini calls.
        6. Renews the lease via background heartbeat during Gemini I/O and performs an
           uncommitted fencing DELETE (`WHERE lease_owner_id = :owner`) in the final commit
           transaction alongside `raw_user_anamnesis` and `preparatory_anamnesis_m1`.
        """
        cycle = self.cycle_repo.get_fresh(cycle_id)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        if cycle.status == "completed":
            raise ConsiliumAnamnesisLockedError(
                f"Medical cycle '{cycle_id}' is already completed and archived; "
                "anamnesis intake cannot modify a historical cycle."
            )

        clean_idempotency_key = self._normalize_idempotency_key(
            idempotency_key,
            cycle_id=cycle_id,
        )
        payload_hash = compute_canonical_m1_payload_hash(answers)

        # 1. Reject alteration of baseline preparatory anamnesis if Primary Consilium was already executed
        if self.is_primary_consilium_completed(cycle_id):
            raise ConsiliumAnamnesisLockedError(
                f"Anamnesis baseline snapshot cannot be modified: Primary Consilium has already "
                f"been executed and published for cycle '{cycle_id}'."
            )

        gate_lock = self._get_intake_lock(cycle_id)
        async with gate_lock:
            if self.is_primary_consilium_completed(cycle_id):
                raise ConsiliumAnamnesisLockedError(
                    f"Anamnesis baseline snapshot cannot be modified: Primary Consilium has already "
                    f"been executed and published for cycle '{cycle_id}'."
                )

            # Check if client reused an Idempotency-Key with different answers on this cycle
            self._check_idempotency_key_history_for_cycle(
                cycle_id=cycle_id,
                idempotency_key=clean_idempotency_key,
                payload_hash=payload_hash,
            )

            # 2. Check for duplicate/identical submission within this cycle (idempotency)
            latest_raw = self.get_latest_raw_anamnesis(cycle_id)
            latest_hash = self._extract_raw_report_payload_hash(latest_raw)
            if latest_raw is not None and latest_hash == payload_hash:
                m1_report = self.get_latest_m1_report(cycle_id)
                if m1_report is not None:
                    return AnamnesisIntakeClientResponse(
                        cycle_id=cycle_id,
                        status="processed",
                        intake_version=m1_report.version,
                        created_at_utc=(
                            m1_report.created_at.isoformat()
                            if m1_report.created_at
                            else self._now_utc().isoformat()
                        ),
                        payload_hash=payload_hash,
                        idempotent_replay=True,
                    )

            # If Neo Consilium (10-model cascade) was already prepared/activated and answers changed, lock M1
            if self.is_neo_consilium_prepared(cycle_id) or self.is_neo_consilium_activated(cycle_id):
                raise ConsiliumAnamnesisLockedError(
                    f"Anamnesis baseline snapshot cannot be modified: Neo Consilium has already "
                    f"been prepared for reassessment cycle '{cycle_id}'."
                )

            base_version = latest_raw.version if latest_raw is not None else 0
            target_version = base_version + 1

            # 3. Acquire cross-process SQLite lease BEFORE calling Gemini (raises ConsiliumM1InFlightError if busy)
            lease_owner_id = self._acquire_m1_cross_process_lease(
                cycle_id=cycle_id,
                patient_id=cycle.patient_id,
                payload_hash=payload_hash,
                target_version=target_version,
                idempotency_key=clean_idempotency_key,
            )

            # Double-check after lease acquisition in case a prior owner committed right before lease check
            post_lock_raw = self.get_latest_raw_anamnesis(cycle_id)
            post_lock_hash = self._extract_raw_report_payload_hash(post_lock_raw)
            if post_lock_raw is not None and post_lock_hash == payload_hash:
                m1_report = self.get_latest_m1_report(cycle_id)
                if m1_report is not None:
                    self._release_m1_cross_process_lease_safe(cycle_id, lease_owner_id)
                    return AnamnesisIntakeClientResponse(
                        cycle_id=cycle_id,
                        status="processed",
                        intake_version=m1_report.version,
                        created_at_utc=(
                            m1_report.created_at.isoformat()
                            if m1_report.created_at
                            else self._now_utc().isoformat()
                        ),
                        payload_hash=payload_hash,
                        idempotent_replay=True,
                    )
            if post_lock_raw is not None and post_lock_raw.version != base_version:
                base_version = post_lock_raw.version
                target_version = base_version + 1

        # 3b. HR-05 Phase 4B: Immediately enqueue isolated Cycle Archivist (Hydrogen MEDIUM) for
        # eligible NEO transitions BEFORE calling M1 so Lifetime Memory builds in parallel with
        # M1, labs/ECG preparation, 8 specialists, NEON, and ARGON (never blocks medical branch,
        # never receives NEO anamnesis, strictly idempotent by patient_id + source_cycle_id).
        self._trigger_neo_cycle_archivist_if_eligible(
            cycle,
            on_enqueued=on_neo_cycle_archival_enqueued,
        )

        # 4. Reconstruct blind M1 context and invoke Gemini Flash outside the in-process gate lock
        # so concurrent requests immediately observe the SQLite lease and fail fast with 409 m1_in_flight.
        try:
            blind_context = build_anamnesis_m1_context_from_answers(answers)
            system_instruction, user_prompt = build_anamnesis_prompt_parts(blind_context)

            with audit_scope(
                patient_id=cycle.patient_id or "unassigned_patient",
                cycle_id=cycle_id,
                stage="preparatory_anamnesis_m1",
                prompt_builder="consilium_prompts.build_anamnesis_prompt_parts",
                audit_service=getattr(self.gateway, "audit_service", None),
            ) as m1_audit_ctx:
                parsed: AnamnesisModelOutput = await self._execute_m1_with_lease_renewal(
                    cycle_id=cycle_id,
                    lease_owner_id=lease_owner_id,
                    coro_factory=lambda: self.gateway.generate_structured(
                        system_instruction=system_instruction,
                        prompt=user_prompt,
                        response_schema=AnamnesisModelOutput,
                        model=GeminiModelRole.FLASH,
                        clinical_task=GeminiClinicalTask.ANAMNESIS_M1,
                    ),
                )
                m1_audit_call_id = (
                    m1_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
                )
        except Exception:
            self._release_m1_cross_process_lease_safe(cycle_id, lease_owner_id)
            raise

        # 5. Atomic database transaction with lease fencing verification
        async with gate_lock:
            raw_version = target_version
            prefix_raw = f"rep_{cycle_id}_{RAW_USER_ANAMNESIS_REPORT_TYPE}_v{raw_version}"
            raw_id = (
                prefix_raw
                if len(prefix_raw) <= 64
                else f"rep_{raw_version}_{RAW_USER_ANAMNESIS_REPORT_TYPE}_{cycle_id}"[:64]
            )
            prefix_m1 = f"rep_{cycle_id}_{PREPARATORY_ANAMNESIS_REPORT_TYPE}_v{raw_version}"
            m1_id = (
                prefix_m1
                if len(prefix_m1) <= 64
                else f"rep_{raw_version}_{PREPARATORY_ANAMNESIS_REPORT_TYPE}_{cycle_id}"[:64]
            )

            try:
                if self.is_primary_consilium_completed(cycle_id):
                    self._release_m1_cross_process_lease_safe(cycle_id, lease_owner_id)
                    raise ConsiliumAnamnesisLockedError(
                        f"Anamnesis baseline snapshot cannot be modified: Primary Consilium has already "
                        f"been executed and published for cycle '{cycle_id}'."
                    )

                self._verify_and_delete_m1_cross_process_lease_uncommitted(
                    cycle_id, lease_owner_id
                )

                raw_content: Dict[str, Any] = {
                    "answers": answers.model_dump(),
                    "payload_hash": payload_hash,
                    "lease_owner_id": lease_owner_id,
                    "source": "client_intake_questionnaire",
                }
                if clean_idempotency_key:
                    raw_content["idempotency_key"] = clean_idempotency_key

                self.report_repo.create(
                    report_id=raw_id,
                    cycle_id=cycle_id,
                    model="client-anamnesis-intake",
                    report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                    content=raw_content,
                    version=raw_version,
                    commit=False,
                )

                m1_payload = parsed.model_dump()
                m1_payload["agent_role"] = AegisAgentRole.ANAMNESIS_M1.value
                if m1_audit_call_id:
                    m1_payload["audit_call_id"] = m1_audit_call_id
                with audit_scope(
                    patient_id=cycle.patient_id or "unassigned_patient",
                    cycle_id=cycle_id,
                    stage="preparatory_anamnesis_m1",
                    audit_service=getattr(self.gateway, "audit_service", None),
                ):
                    m1_report = self.report_repo.create(
                        report_id=m1_id,
                        cycle_id=cycle_id,
                        model=resolve_gateway_report_model(
                            self.gateway,
                            GeminiModelRole.FLASH,
                            GeminiClinicalTask.ANAMNESIS_M1,
                        ),
                        report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                        content=m1_payload,
                        version=raw_version,
                        commit=False,
                    )

                self.db.commit()
                self.db.refresh(m1_report)
            except ConsiliumAnamnesisLockedError:
                self.db.rollback()
                raise
            except Exception as exc:
                self.db.rollback()
                self._release_m1_cross_process_lease_safe(cycle_id, lease_owner_id)
                raise ConsiliumConcurrencyConflictError(
                    f"Concurrent intake transaction conflict for cycle '{cycle_id}': {exc}"
                ) from exc

            created_at_utc = (
                m1_report.created_at.isoformat()
                if m1_report.created_at
                else self._now_utc().isoformat()
            )

            return AnamnesisIntakeClientResponse(
                cycle_id=cycle_id,
                status="processed",
                intake_version=m1_report.version,
                created_at_utc=created_at_utc,
                payload_hash=payload_hash,
                idempotent_replay=False,
            )

    # ==========================================================================
    # PREPARATORY CONTEXT HELPERS (STANDALONE — NEVER CALLED INSIDE CONSILIUM)
    # ==========================================================================

    async def run_preparatory_blind_anamnesis(
        self,
        cycle_id: str,
        raw_anamnesis_context: Dict[str, Any],
    ) -> ModelReport:
        """
        Standalone preparatory step for Anamnesis (M1, role='anamnesis_m1').
        Strips all laboratory fields to enforce strict blind mode, invokes Gemini Flash
        as the Anamnesis M1 agent, and stores the verified result as a server_only report.
        NOTE: Never called inside run_primary_consilium().
        """
        cycle = self.cycle_repo.get(cycle_id)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        with audit_scope(
            patient_id=cycle.patient_id,
            cycle_id=cycle_id,
            stage="preparatory_anamnesis_m1",
            prompt_builder="consilium_prompts.build_anamnesis_prompt_parts",
            audit_service=getattr(self.gateway, "audit_service", None),
        ):
            system_instruction, user_prompt = build_anamnesis_prompt_parts(raw_anamnesis_context)
            parsed: AnamnesisModelOutput = await self.gateway.generate_structured(
                system_instruction=system_instruction,
                prompt=user_prompt,
                response_schema=AnamnesisModelOutput,
                model=GeminiModelRole.FLASH,
                clinical_task=GeminiClinicalTask.ANAMNESIS_M1,
            )
            return self.save_preparatory_anamnesis_result(
                cycle_id=cycle_id,
                anamnesis_output=parsed,
            )

    def save_preparatory_anamnesis_result(
        self,
        cycle_id: str,
        anamnesis_output: AnamnesisModelOutput | Dict[str, Any],
    ) -> ModelReport:
        """
        Stores an already-verified Anamnesis (M1) result as a server_only report
        tagged with logical role AegisAgentRole.ANAMNESIS_M1.
        """
        if not self.cycle_repo.get(cycle_id):
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        validated = (
            anamnesis_output
            if isinstance(anamnesis_output, AnamnesisModelOutput)
            else AnamnesisModelOutput.model_validate(anamnesis_output)
        )
        payload = validated.model_dump()
        payload["agent_role"] = AegisAgentRole.ANAMNESIS_M1.value

        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ANAMNESIS_M1,
            ),
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=payload,
        )

    def save_preparatory_ocr_labs(
        self,
        cycle_id: str,
        shared_labs_table: Dict[str, Any],
        created_at: Optional[datetime] = None,
    ) -> ModelReport:
        """
        Stores verified Vision OCR extracted laboratory table as a server_only report
        tagged with logical role AegisAgentRole.VISION_OCR.
        """
        if not self.cycle_repo.get(cycle_id):
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.LAB_RECONCILER,
            ),
            report_type=PREPARATORY_OCR_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": AegisAgentRole.VISION_OCR.value,
                "shared_labs_table": dict(shared_labs_table),
            },
            created_at=created_at,
        )

    def save_preparatory_ecg_summary(
        self,
        cycle_id: str,
        ecg_summary: str,
    ) -> ModelReport:
        """
        Stores verified Vision ECG parameter summary as a server_only report
        tagged with logical role AegisAgentRole.VISION_ECG.
        """
        if not self.cycle_repo.get(cycle_id):
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ECG_VISION,
            ),
            report_type=PREPARATORY_ECG_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": AegisAgentRole.VISION_ECG.value,
                "ecg_summary": str(ecg_summary).strip() or "Not conducted",
            },
        )

    # ==========================================================================
    # INTERNAL CONTEXT LOADERS FROM SERVER STORAGE
    # ==========================================================================

    def _load_preparatory_anamnesis(self, cycle_id: str) -> AnamnesisModelOutput:
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        )
        if not reports:
            raise ConsiliumContextMissingError(
                f"Cannot run Primary Consilium for cycle '{cycle_id}': verified Anamnesis (M1) "
                f"report ('{PREPARATORY_ANAMNESIS_REPORT_TYPE}') is missing in server storage."
            )
        latest_content = dict(reports[0].content or {})
        stored_role = latest_content.pop("agent_role", None)
        latest_content.pop("audit_call_id", None)
        if stored_role != AegisAgentRole.ANAMNESIS_M1.value:
            raise ConsiliumContextMissingError(
                f"Invalid agent_role '{stored_role}' on preparatory Anamnesis M1 report; "
                f"expected '{AegisAgentRole.ANAMNESIS_M1.value}'."
            )
        return AnamnesisModelOutput.model_validate(latest_content)

    def _load_preparatory_labs(self, cycle_id: str) -> Dict[str, Any]:
        from app.services.lab_context_service import assemble_consilium_laboratory_context

        lab_ctx = assemble_consilium_laboratory_context(self.db, cycle_id)
        return dict(lab_ctx.shared_labs_table)

    def _load_preparatory_ecg_context(self, cycle_id: str):
        from app.services.ecg_context_service import assemble_consilium_ecg_context

        return assemble_consilium_ecg_context(self.db, cycle_id)

    def _load_preparatory_ecg(self, cycle_id: str) -> str:
        return self._load_preparatory_ecg_context(cycle_id).ecg_summary

    def _resolve_cycle_baseline_vitals_metrics(
        self,
        cycle_id: str,
    ) -> Dict[str, Optional[int]]:
        """
        Resolves the latest 4 Baseline Vitals (systolic, diastolic, pulse, spo2)
        strictly belonging to `cycle_id` from server storage.
        - Never inherits measurements from another patient or a previous medical cycle.
        - Excludes synthetic/simulated measurements (`is_simulated=False`).
        - HR-01: When an authoritative `authoritative_clinical_baseline` record exists
          for `cycle_id` (status='ready'), uses its server-computed `median_hr_bpm`
          directly as `pulse` without recalculating another median and without allowing
          subsequent operational live HR telemetry to overwrite clinical baseline.
        - Legacy fallback (when no authoritative clinical baseline record exists):
          prefers live (`is_historical=False`) measurements for `cycle_id`, and fills any
          unset metric from `is_historical=True` measurements recorded for the same `cycle_id`.
        """
        from app.services.clinical_baseline_service import ClinicalBaselineService

        systolic: Optional[int] = None
        diastolic: Optional[int] = None
        pulse: Optional[int] = None
        spo2: Optional[int] = None

        auth_baseline = ClinicalBaselineService(
            self.db, now_provider=self.now_provider
        ).get_latest_baseline(cycle_id=cycle_id)
        if (
            auth_baseline is not None
            and auth_baseline.status == "ready"
            and auth_baseline.median_hr_bpm is not None
        ):
            pulse = int(auth_baseline.median_hr_bpm)

        # HR-05 Phase 4A: O(1)-RAM targeted vital lookup prevents high-frequency operational
        # watch HR chunks from shadowing/pushing out manual BP (SYS/DIA) or SpO2 records
        # while strictly preserving authoritative HR-01 baseline `pulse` when already set above.
        live_latest = self.measurement_repo.get_latest_vital_metrics(
            cycle_id=cycle_id,
            is_historical=False,
            is_simulated=False,
        )
        if systolic is None and live_latest.get("systolic") is not None:
            systolic = live_latest["systolic"]
        if diastolic is None and live_latest.get("diastolic") is not None:
            diastolic = live_latest["diastolic"]
        if pulse is None and live_latest.get("pulse") is not None:
            pulse = live_latest["pulse"]
        if spo2 is None and live_latest.get("spo2") is not None:
            spo2 = live_latest["spo2"]

        if not all(v is not None for v in (systolic, diastolic, pulse, spo2)):
            hist_measurements = self.measurement_repo.list_by_cycle(
                cycle_id=cycle_id,
                is_historical=True,
                is_simulated=False,
                limit=100,
            )
            autofill_pulses = [
                int(m.pulse)
                for m in hist_measurements
                if m.cycle_id == cycle_id
                and m.pulse is not None
                and (m.note or "").strip() == "baseline_watch_autofill"
            ]
            autofill_spo2s = [
                int(m.spo2)
                for m in hist_measurements
                if m.cycle_id == cycle_id
                and m.spo2 is not None
                and (m.note or "").strip() == "baseline_watch_autofill"
            ]
            if pulse is None and autofill_pulses:
                sorted_p = sorted(autofill_pulses)
                pulse = sorted_p[(len(sorted_p) - 1) // 2]
            if spo2 is None and autofill_spo2s:
                sorted_s = sorted(autofill_spo2s)
                spo2 = sorted_s[(len(sorted_s) - 1) // 2]

            if not all(v is not None for v in (systolic, diastolic, pulse, spo2)):
                hist_latest = self.measurement_repo.get_latest_vital_metrics(
                    cycle_id=cycle_id,
                    is_historical=True,
                    is_simulated=False,
                )
                if systolic is None and hist_latest.get("systolic") is not None:
                    systolic = hist_latest["systolic"]
                if diastolic is None and hist_latest.get("diastolic") is not None:
                    diastolic = hist_latest["diastolic"]
                if pulse is None and hist_latest.get("pulse") is not None:
                    pulse = hist_latest["pulse"]
                if spo2 is None and hist_latest.get("spo2") is not None:
                    spo2 = hist_latest["spo2"]

        if pulse is None or spo2 is None:
            sim_hist_measurements = self.measurement_repo.list_by_cycle(
                cycle_id=cycle_id,
                is_historical=True,
                is_simulated=True,
                limit=100,
            )
            sim_autofill_pulses = [
                int(m.pulse)
                for m in sim_hist_measurements
                if m.cycle_id == cycle_id
                and m.pulse is not None
                and (m.note or "").strip() == "baseline_watch_autofill"
            ]
            sim_autofill_spo2s = [
                int(m.spo2)
                for m in sim_hist_measurements
                if m.cycle_id == cycle_id
                and m.spo2 is not None
                and (m.note or "").strip() == "baseline_watch_autofill"
            ]
            if pulse is None and sim_autofill_pulses:
                sorted_p = sorted(sim_autofill_pulses)
                pulse = sorted_p[(len(sorted_p) - 1) // 2]
            if spo2 is None and sim_autofill_spo2s:
                sorted_s = sorted(sim_autofill_spo2s)
                spo2 = sorted_s[(len(sorted_s) - 1) // 2]

        return {
            "systolic": systolic,
            "diastolic": diastolic,
            "pulse": pulse,
            "spo2": spo2,
        }

    def evaluate_consilium_clinical_readiness(
        self,
        cycle_id: str,
        *,
        expected_patient_id: Optional[str] = None,
    ) -> ConsiliumClinicalReadinessResult:
        """
        Unified server-side clinical readiness evaluator for INITIAL and NEO_REASSESSMENT:
        1. Completed & valid Anamnesis M1 for `cycle_id` (and not currently in-flight).
        2. Four valid Baseline Vitals (SYS, DIA, PULSE, SpO2) for `cycle_id` within approved bounds
           (40 <= SYS <= 300, 20 <= DIA <= 200, SYS > DIA, 20 <= PULSE <= 300, 50 <= SpO2 <= 100).
        3. Confirmed server laboratory biomarkers for `cycle_id` (non-empty `shared_labs_table`).
        4. No unfinished in-flight Lab Vision OCR operation for `cycle_id`.
        5. ECG is strictly OPTIONAL (never blocks readiness when absent).
        """
        from app.schemas.health import (
            DIASTOLIC_MAX,
            DIASTOLIC_MIN,
            PULSE_MAX,
            PULSE_MIN,
            SPO2_MAX,
            SPO2_MIN,
            SYSTOLIC_MAX,
            SYSTOLIC_MIN,
        )
        from app.services.ecg_vision_service import EcgVisionService
        from app.services.lab_context_service import assemble_consilium_laboratory_context
        from app.services.lab_vision_ocr_service import LabVisionOcrService

        cycle = self.cycle_repo.get(cycle_id)
        if cycle is None:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        if (
            expected_patient_id is not None
            and expected_patient_id.strip()
            and cycle.patient_id is not None
            and cycle.patient_id != expected_patient_id.strip()
        ):
            raise ConsiliumContextMissingError(
                f"Medical cycle '{cycle_id}' does not belong to patient '{expected_patient_id}'."
            )

        consilium_mode = self.detect_consilium_mode(cycle_id)
        missing_requirements: List[str] = []

        # 1. Anamnesis M1 check
        active_m1_lock = self.get_active_m1_in_flight_lock(cycle_id)
        is_m1_in_flight = active_m1_lock is not None
        anamnesis_error_detail: Optional[str] = None
        has_valid_m1 = False
        try:
            m1_reports = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
            )
            if not m1_reports or m1_reports[0].cycle_id != cycle_id:
                anamnesis_error_detail = (
                    f"Verified Anamnesis (M1) report ('{PREPARATORY_ANAMNESIS_REPORT_TYPE}') "
                    f"is missing in server storage for cycle '{cycle_id}'."
                )
            else:
                latest_content = dict(m1_reports[0].content or {})
                stored_role = latest_content.pop("agent_role", None)
                latest_content.pop("audit_call_id", None)
                if stored_role != AegisAgentRole.ANAMNESIS_M1.value:
                    anamnesis_error_detail = (
                        f"Invalid agent_role '{stored_role}' on preparatory Anamnesis M1 report; "
                        f"expected '{AegisAgentRole.ANAMNESIS_M1.value}'."
                    )
                else:
                    AnamnesisModelOutput.model_validate(latest_content)
                    has_valid_m1 = True
        except Exception as exc:
            anamnesis_error_detail = f"Preparatory Anamnesis M1 validation failed: {exc}"

        has_preparatory_anamnesis = has_valid_m1 and not is_m1_in_flight
        if not has_preparatory_anamnesis:
            missing_requirements.append("missing_anamnesis")

        # 2. Baseline Vitals check (SYS, DIA, PULSE, SpO2 strictly for cycle_id)
        resolved_vitals = self._resolve_cycle_baseline_vitals_metrics(cycle_id)
        missing_vitals_fields: List[str] = [
            key
            for key in ("systolic", "diastolic", "pulse", "spo2")
            if resolved_vitals.get(key) is None
        ]
        invalid_vitals_fields: List[str] = []
        sys_val = resolved_vitals.get("systolic")
        dia_val = resolved_vitals.get("diastolic")
        pulse_val = resolved_vitals.get("pulse")
        spo2_val = resolved_vitals.get("spo2")

        if sys_val is not None:
            try:
                if not (SYSTOLIC_MIN <= int(sys_val) <= SYSTOLIC_MAX):
                    invalid_vitals_fields.append("systolic")
            except (TypeError, ValueError):
                invalid_vitals_fields.append("systolic")

        if dia_val is not None:
            try:
                if not (DIASTOLIC_MIN <= int(dia_val) <= DIASTOLIC_MAX):
                    invalid_vitals_fields.append("diastolic")
            except (TypeError, ValueError):
                invalid_vitals_fields.append("diastolic")

        if (
            sys_val is not None
            and dia_val is not None
            and "systolic" not in invalid_vitals_fields
            and "diastolic" not in invalid_vitals_fields
        ):
            if int(sys_val) <= int(dia_val):
                invalid_vitals_fields.append("blood_pressure_relation")

        if pulse_val is not None:
            try:
                if not (PULSE_MIN <= int(pulse_val) <= PULSE_MAX):
                    invalid_vitals_fields.append("pulse")
            except (TypeError, ValueError):
                invalid_vitals_fields.append("pulse")

        if spo2_val is not None:
            try:
                if not (SPO2_MIN <= int(spo2_val) <= SPO2_MAX):
                    invalid_vitals_fields.append("spo2")
            except (TypeError, ValueError):
                invalid_vitals_fields.append("spo2")

        if missing_vitals_fields:
            missing_requirements.append("missing_vitals")
        if invalid_vitals_fields:
            missing_requirements.append("invalid_vitals")

        has_preparatory_vitals = (
            len(missing_vitals_fields) == 0 and len(invalid_vitals_fields) == 0
        )

        # 3 & 4. Confirmed Laboratory Data & In-Flight Lab Vision OCR check for cycle_id
        lab_ocr_service = LabVisionOcrService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        active_lab_locks = lab_ocr_service.list_active_lab_ocr_in_flight_locks(cycle_id)
        is_lab_ocr_in_flight = len(active_lab_locks) > 0

        lab_context = assemble_consilium_laboratory_context(self.db, cycle_id)
        confirmed_lab_markers_count = (
            len(lab_context.shared_labs_table)
            if isinstance(lab_context.shared_labs_table, dict)
            else 0
        )
        has_preparatory_labs = (
            confirmed_lab_markers_count > 0 and not is_lab_ocr_in_flight
        )

        if is_lab_ocr_in_flight:
            missing_requirements.append("labs_processing")
        if confirmed_lab_markers_count == 0:
            missing_requirements.append("missing_verified_labs")

        # 5. Optional ECG check (never blocks Consilium readiness when absent)
        ecg_service = EcgVisionService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        ecg_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=PREPARATORY_ECG_REPORT_TYPE,
        )
        has_preparatory_ecg = len(ecg_reports) > 0
        is_ecg_in_flight = ecg_service.get_active_ecg_in_flight_lock(cycle_id) is not None

        return ConsiliumClinicalReadinessResult(
            cycle_id=cycle_id,
            patient_id=cycle.patient_id,
            consilium_mode=consilium_mode.value,
            has_preparatory_anamnesis=has_preparatory_anamnesis,
            is_m1_in_flight=is_m1_in_flight,
            anamnesis_error_detail=anamnesis_error_detail,
            has_preparatory_vitals=has_preparatory_vitals,
            missing_vitals_fields=missing_vitals_fields,
            invalid_vitals_fields=invalid_vitals_fields,
            resolved_vitals=resolved_vitals,
            has_preparatory_labs=has_preparatory_labs,
            confirmed_lab_markers_count=confirmed_lab_markers_count,
            is_lab_ocr_in_flight=is_lab_ocr_in_flight,
            has_preparatory_ecg=has_preparatory_ecg,
            is_ecg_in_flight=is_ecg_in_flight,
            missing_requirements=missing_requirements,
        )

    def assert_consilium_clinical_readiness(
        self,
        cycle_id: str,
        *,
        expected_patient_id: Optional[str] = None,
    ) -> ConsiliumClinicalReadinessResult:
        """
        Enforces the unified C4-E.4 server-side clinical readiness guard before creating
        a new Primary Consilium attempt (both INITIAL and NEO_REASSESSMENT) or activating Neo.
        Raises `ConsiliumClinicalReadinessError` (409 Conflict) with machine-readable
        `missing_requirements` if any mandatory requirement is not met.
        """
        readiness = self.evaluate_consilium_clinical_readiness(
            cycle_id=cycle_id,
            expected_patient_id=expected_patient_id,
        )
        if readiness.is_consilium_ready:
            return readiness

        reasons: List[str] = []
        if "missing_anamnesis" in readiness.missing_requirements:
            if readiness.is_m1_in_flight:
                reasons.append(
                    f"preparatory Anamnesis (M1) generation is still in progress for cycle '{cycle_id}' (missing_anamnesis)"
                )
            elif readiness.anamnesis_error_detail:
                reasons.append(f"{readiness.anamnesis_error_detail} (missing_anamnesis)")
            else:
                reasons.append(
                    f"verified Anamnesis (M1) report ('{PREPARATORY_ANAMNESIS_REPORT_TYPE}') is missing for cycle '{cycle_id}' (missing_anamnesis)"
                )
        if "missing_vitals" in readiness.missing_requirements:
            missing_str = ", ".join(readiness.missing_vitals_fields)
            reasons.append(
                f"mandatory Baseline Vitals [{missing_str}] are missing for cycle '{cycle_id}' (missing_vitals)"
            )
        if "invalid_vitals" in readiness.missing_requirements:
            invalid_str = ", ".join(readiness.invalid_vitals_fields)
            reasons.append(
                f"Baseline Vitals [{invalid_str}] are outside valid physiological bounds for cycle '{cycle_id}' (invalid_vitals)"
            )
        if "labs_processing" in readiness.missing_requirements:
            reasons.append(
                f"server laboratory OCR processing is still in progress for cycle '{cycle_id}' (labs_processing)"
            )
        if "missing_verified_labs" in readiness.missing_requirements:
            reasons.append(
                f"confirmed laboratory biomarkers ('laboratory_ledger' / 'shared_labs_table') are missing for cycle '{cycle_id}' (missing_verified_labs)"
            )

        joined_reasons = "; ".join(reasons)
        raise ConsiliumClinicalReadinessError(
            f"Cannot run Primary Consilium for cycle '{cycle_id}': {joined_reasons}.",
            readiness=readiness,
        )

    def _load_Latest_vitals_compat(self, cycle_id: str) -> Dict[str, Optional[int]]:
        return self._resolve_cycle_baseline_vitals_metrics(cycle_id)

    def _load_latest_vitals_stream(
        self,
        cycle_id: str,
        ecg_summary: str,
        ecg_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        from app.services.clinical_baseline_service import ClinicalBaselineService

        resolved = self._resolve_cycle_baseline_vitals_metrics(cycle_id)
        systolic = resolved.get("systolic")
        diastolic = resolved.get("diastolic")
        pulse = resolved.get("pulse")
        spo2 = resolved.get("spo2")

        res: Dict[str, Any] = {
            "blood_pressure": f"{systolic if systolic is not None else '--'}/{diastolic if diastolic is not None else '--'} mmHg",
            "heart_rate": f"{pulse if pulse is not None else '--'} bpm",
            "spo2": f"{spo2 if spo2 is not None else '--'}%",
            "ecg_summary": ecg_summary or "Not conducted",
        }
        auth_baseline = ClinicalBaselineService(
            self.db, now_provider=self.now_provider
        ).get_latest_baseline(cycle_id=cycle_id)
        if (
            auth_baseline is not None
            and auth_baseline.status == "ready"
            and auth_baseline.median_hr_bpm is not None
        ):
            res["heart_rate"] = f"{auth_baseline.median_hr_bpm} bpm"
            res["clinical_baseline_hr"] = {
                "origin": auth_baseline.origin,
                "median_hr_bpm": auth_baseline.median_hr_bpm,
                "median_hr_bpm_exact": auth_baseline.median_hr_bpm_exact,
                "samsung_average_hr_bpm": auth_baseline.samsung_average_hr_bpm,
                "samsung_average_source": auth_baseline.samsung_average_source,
                "measurement_period_start_utc": (
                    auth_baseline.measurement_period_start_utc.isoformat()
                    if auth_baseline.measurement_period_start_utc is not None
                    else None
                ),
                "measurement_period_end_utc": (
                    auth_baseline.measurement_period_end_utc.isoformat()
                    if auth_baseline.measurement_period_end_utc is not None
                    else None
                ),
                "valid_measurement_count": auth_baseline.valid_measurement_count,
                "temporal_coverage_hours": auth_baseline.temporal_coverage_hours,
                "covered_hour_buckets": auth_baseline.covered_hour_buckets,
                "total_hour_buckets": auth_baseline.total_hour_buckets,
                "coverage_ratio": auth_baseline.coverage_ratio,
                "completeness_status": auth_baseline.completeness_status,
                "completeness_note": auth_baseline.completeness_note,
                "computed_at_utc": (
                    auth_baseline.computed_at_utc.isoformat()
                    if auth_baseline.computed_at_utc is not None
                    else None
                ),
            }
        if ecg_context is not None:
            res["ecg_context"] = (
                ecg_context.to_dict() if hasattr(ecg_context, "to_dict") else dict(ecg_context)
            )
        return res

    @staticmethod
    def _assemble_context_for_flash(
        anamnesis: AnamnesisModelOutput,
        shared_labs_table: Dict[str, Any],
        vitals_stream: Dict[str, Any],
        system_outputs: Dict[str, SystemAgentOutput],
        laboratory_history: Optional[List[Dict[str, Any]]] = None,
        ecg_context: Optional[Any] = None,
        assessment_date: Optional[str] = None,
    ) -> str:
        """
        Mirrors VaultService.getAggregatedContextForMaster() from Flutter, extended with
        full laboratory_history for complete multi-date trajectory audit, structured ecg_context,
        and HR-01 authoritative clinical_baseline_hr factual metadata when available.
        """
        payload: Dict[str, Any] = {
            "user_view": anamnesis.user_view.model_dump(),
            "training_sandbox": anamnesis.training_sandbox.model_dump(),
            "shared_labs_shelf": shared_labs_table,
        }
        if assessment_date:
            payload["assessment_date"] = assessment_date
        if laboratory_history is not None:
            payload["laboratory_history"] = laboratory_history
        if ecg_context is not None:
            payload["ecg_context"] = (
                ecg_context.to_dict() if hasattr(ecg_context, "to_dict") else dict(ecg_context)
            )
        clinical_baseline_hr = vitals_stream.get("clinical_baseline_hr")
        if isinstance(clinical_baseline_hr, dict):
            payload["clinical_baseline_hr"] = clinical_baseline_hr

        lines = [
            "=== ANAMNESIS AND INPUT DATA ===",
            json.dumps(
                payload,
                ensure_ascii=False,
            ),
            "",
            "=== VITAL MARKERS (SMART WATCH / LIVE) ===",
            f"Blood pressure: {vitals_stream['blood_pressure']}",
            f"Heart rate (Pulse): {vitals_stream['heart_rate']}",
        ]
        if isinstance(clinical_baseline_hr, dict):
            origin = clinical_baseline_hr.get("origin") or "unknown"
            med_bpm = clinical_baseline_hr.get("median_hr_bpm")
            med_exact = clinical_baseline_hr.get("median_hr_bpm_exact")
            s_avg = clinical_baseline_hr.get("samsung_average_hr_bpm")
            s_src = clinical_baseline_hr.get("samsung_average_source")
            p_start = clinical_baseline_hr.get("measurement_period_start_utc") or "N/A"
            p_end = clinical_baseline_hr.get("measurement_period_end_utc") or "N/A"
            valid_n = clinical_baseline_hr.get("valid_measurement_count", 0)
            cov_h = clinical_baseline_hr.get("covered_hour_buckets", 0)
            tot_h = clinical_baseline_hr.get("total_hour_buckets", 24)
            span_h = clinical_baseline_hr.get("temporal_coverage_hours", 0.0)
            comp_status = clinical_baseline_hr.get("completeness_status") or "unknown"
            comp_note = clinical_baseline_hr.get("completeness_note") or ""
            lines.append(
                f"Authoritative HR baseline: {med_bpm} bpm "
                f"(exact median: {med_exact} bpm, origin: {origin})"
            )
            if s_avg is not None:
                lines.append(
                    f"Samsung Health / Health Connect average HR: {s_avg} bpm "
                    f"(source: {s_src or 'health_connect_aggregate'})"
                )
            else:
                lines.append("Samsung Health / Health Connect average HR: unavailable")
            lines.append(f"HR baseline measurement period (UTC): {p_start} to {p_end}")
            lines.append(
                f"HR baseline valid measurements: {valid_n} "
                f"(coverage: {cov_h}/{tot_h}h buckets, {span_h}h span, completeness: {comp_status})"
            )
            if comp_note:
                lines.append(f"HR baseline completeness note: {comp_note}")
        lines.extend(
            [
                f"Oxygen saturation (SpO2): {vitals_stream['spo2']}",
                f"ECG status: {vitals_stream['ecg_summary']}",
                "",
                "=== CONCLUSIONS OF 8 ORGAN SYSTEM AGENTS ===",
            ]
        )
        for key in SYSTEM_KEYS:
            sys_out = system_outputs[key]
            lines.append(f"--- BLOCK: {key.upper()} ---")
            lines.append(f"Main conclusion: {sys_out.system_logic.system_general_shelf}")
            lines.append(f"Training log: {sys_out.training_sandbox.system_training_shelf}")
            lines.append("")
        return "\n".join(lines)

    @staticmethod
    def _assemble_context_for_pro(
        initial_master_context: str,
        flash_output: FlashMasterOutput,
    ) -> str:
        """
        Mirrors VaultService.getAggregatedContextForMasterWithFlash() and includes
        Flash's 8 draft user_system_reports so Chief Physician (Pro) can audit and correct them.
        """
        lines = [
            initial_master_context,
            "=== SYNTHESIS (GEMINI FLASH) ===",
            "Main conclusion:",
            flash_output.flash_general_shelf,
            "",
            "Training output:",
            flash_output.flash_training_shelf,
            "",
            "=== DRAFT 8 USER SYSTEM REPORTS FROM DEPUTY FLASH (FOR PRO QUALITY REVIEW) ===",
            json.dumps(flash_output.user_system_reports.to_dict(), ensure_ascii=False),
            "",
        ]
        return "\n".join(lines)

    # ==========================================================================
    # NEO REASSESSMENT SUPPORT (STAGE 8B.2A)
    # ==========================================================================

    def detect_consilium_mode(self, cycle_id: str) -> ConsiliumMode:
        """
        Determines whether the given medical cycle runs in INITIAL or NEO_REASSESSMENT mode.
        A cycle is in NEO_REASSESSMENT mode if:
        1. It contains a server_only 'neo_cycle_lineage' report (created during start_neo_reassessment).
        2. Or its status is 'pending_reassessment'.
        Otherwise, returns ConsiliumMode.INITIAL.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        lineage_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=NEO_CYCLE_LINEAGE_REPORT_TYPE,
        )
        if lineage_reports:
            return ConsiliumMode.NEO_REASSESSMENT

        if cycle.status == "pending_reassessment":
            return ConsiliumMode.NEO_REASSESSMENT

        return ConsiliumMode.INITIAL

    @staticmethod
    def _callable_accepts_kwarg(func: Any, kwarg_name: str) -> bool:
        try:
            sig = inspect.signature(func)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
            if param.name == kwarg_name:
                return True
        return False

    def get_historical_context_for_cycle(
        self,
        cycle_id: str,
        max_characters: Optional[int] = None,
        *,
        current_cycle_lab_fingerprints: Optional[set] = None,
    ) -> Any:
        """
        Assembles complete longitudinal historical context across all prior completed cycles
        for the cycle's patient, excluding cycle_id.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        from app.services.historical_context_service import HistoricalContextService

        hist_service = HistoricalContextService(self.db, self.now_provider)
        return hist_service.build_historical_context(
            patient_id=cycle.patient_id,
            exclude_cycle_id=cycle_id,
            max_characters=max_characters,
            current_cycle_lab_fingerprints=current_cycle_lab_fingerprints,
        )

    def build_neo_system_prompt(
        self,
        system_key: str,
        input_package: Dict[str, Any],
        historical_context: Optional[str] = None,
    ) -> str:
        """Builds the prompt for an organ specialist in Neo reassessment mode."""
        return build_neo_system_agent_prompt(
            system_key=system_key,
            input_package=input_package,
            historical_context=historical_context,
        )

    def build_neo_flash_prompt(
        self,
        initial_context: str,
        historical_context: str,
    ) -> str:
        """Builds the prompt for Deputy Chief Physician in Neo reassessment mode."""
        return build_neo_flash_master_prompt(
            initial_context=initial_context,
            historical_context=historical_context,
        )

    def build_neo_pro_prompt(
        self,
        full_master_context: str,
        historical_context: str,
    ) -> str:
        """Builds the prompt for Chief Physician in Neo reassessment mode."""
        return build_neo_pro_master_prompt(
            full_master_context=full_master_context,
            historical_context=historical_context,
        )

    async def _run_organ_specialists_parallel(
        self,
        *,
        cycle_id: str,
        lease_owner_id: str,
        consilium_mode: ConsiliumMode,
        anamnesis_m1: AnamnesisModelOutput,
        shared_labs_table: Dict[str, Any],
        laboratory_history: Optional[List[Dict[str, Any]]],
        vitals_stream: Dict[str, Any],
        ecg_context_dict: Dict[str, Any],
        historical_markdown: Optional[str] = None,
        historical_summary: Optional[Any] = None,
        assessment_date: Optional[str] = None,
        current_prep_source_report_ids: Optional[List[str]] = None,
    ) -> tuple[Dict[str, Any], Dict[str, str], Dict[str, str]]:
        """
        Executes all 8 Organ Specialists (Gemini Flash-Lite) in parallel with bounded concurrency
        (`self.specialist_concurrency`, up to 8 simultaneous requests) under active cross-process
        lease heartbeat renewal.

        Shared orchestration mechanism for both ConsiliumMode.INITIAL and ConsiliumMode.NEO_REASSESSMENT,
        preserving each mode's distinct prompt builder and Pydantic response schema:
        - INITIAL (P-05): `build_primary_system_agent_prompt_parts` (`systemInstruction` + `contents`) -> `SystemAgentOutput`
        - NEO_REASSESSMENT (P-38): `build_neo_system_agent_prompt_parts` (`systemInstruction` + escaped
          `<NEO_CURRENT_CLINICAL_DATA>` & `<NEO_HISTORICAL_CLINICAL_DATA>` `contents`, `max_output_tokens=32768`,
          `clinical_task=GeminiClinicalTask.ORGAN_SPECIALIST`) -> `NeoSystemAgentOutput`

        Guarantees:
        - Deterministic mapping of responses to `system_key` regardless of task completion order.
        - Per-task isolated `call_id` and `author_model` attribution (never reading shared mutable
          `gateway.last_call_id`).
        - Immediate cancellation and cleanup of remaining specialist tasks if any single specialist
          fails or if the execution lease heartbeat is lost.
        """
        semaphore = asyncio.Semaphore(self.specialist_concurrency)
        response_schema = (
            NeoSystemAgentOutput
            if consilium_mode == ConsiliumMode.NEO_REASSESSMENT
            else SystemAgentOutput
        )
        aborting = {"flag": False}

        async def _run_single_specialist(
            system_key: str,
        ) -> tuple[str, Any, str, str]:
            organ_fact = getattr(anamnesis_m1.system_logic, system_key)
            input_package = {
                "system_key": system_key,
                "facts": organ_fact.data,
                "first_model_short_summary": organ_fact.internal_comment,
                "shared_labs_table": dict(shared_labs_table),
                "laboratory_history": (
                    list(laboratory_history) if laboratory_history is not None else None
                ),
                "vitals_stream": dict(vitals_stream),
                "ecg_context": dict(ecg_context_dict),
            }
            if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                specialist_hist_ctx: Any = (
                    historical_summary.build_specialist_historical_payload(system_key)
                    if (
                        historical_summary is not None
                        and hasattr(historical_summary, "build_specialist_historical_payload")
                    )
                    else historical_markdown
                )
                system_instruction, user_prompt = build_neo_system_agent_prompt_parts(
                    system_key=system_key,
                    input_package=input_package,
                    historical_context=specialist_hist_ctx,
                    assessment_date=assessment_date,
                )
            else:
                system_instruction, user_prompt = build_primary_system_agent_prompt_parts(
                    system_key,
                    input_package,
                )

            async with semaphore:
                if aborting["flag"]:
                    raise asyncio.CancelledError()
                from app.services.audit_trail_service import get_current_audit_context

                parent_ctx = get_current_audit_context()
                assigned_call_id = allocate_task_call_id()
                organ_prompt_builder = (
                    "consilium_prompts.build_neo_system_agent_prompt_parts"
                    if consilium_mode == ConsiliumMode.NEO_REASSESSMENT
                    else "consilium_prompts.build_primary_system_agent_prompt_parts"
                )
                neo_extra_kwargs: Dict[str, Any] = {}
                if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "system_instruction"):
                        neo_extra_kwargs["system_instruction"] = system_instruction
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "clinical_task"):
                        neo_extra_kwargs["clinical_task"] = GeminiClinicalTask.ORGAN_SPECIALIST
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "max_output_tokens"):
                        neo_extra_kwargs["max_output_tokens"] = NEO_ORGAN_SPECIALIST_MAX_OUTPUT_TOKENS

                if parent_ctx is not None:
                    # FIX-01H: For NEO P-38 specialists, record strictly the current preparatory reports
                    # plus shared historical sources and ONLY this specialist's own organ historical reports
                    # (never the 7 withheld unrelated organ specialist archives).
                    if (
                        consilium_mode == ConsiliumMode.NEO_REASSESSMENT
                        and historical_summary is not None
                        and hasattr(historical_summary, "get_specialist_source_report_ids")
                    ):
                        spec_source_ids: List[str] = []
                        seen_spec_src = set()
                        for rid in (current_prep_source_report_ids or []):
                            if isinstance(rid, str) and rid and rid not in seen_spec_src:
                                seen_spec_src.add(rid)
                                spec_source_ids.append(rid)
                        for rid in historical_summary.get_specialist_source_report_ids(system_key):
                            if isinstance(rid, str) and rid and rid not in seen_spec_src:
                                seen_spec_src.add(rid)
                                spec_source_ids.append(rid)
                    else:
                        spec_source_ids = list(parent_ctx.source_report_ids or [])

                    with audit_scope(
                        patient_id=parent_ctx.patient_id,
                        cycle_id=parent_ctx.cycle_id,
                        sprint_id=parent_ctx.sprint_id,
                        stage=f"{parent_ctx.stage}_organ_{system_key}",
                        prompt_builder=organ_prompt_builder,
                        source_report_ids=spec_source_ids,
                        audit_service=parent_ctx.audit_service or getattr(self.gateway, "audit_service", None),
                    ):
                        if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                            res = await self.gateway.generate_structured(
                                prompt=user_prompt,
                                response_schema=response_schema,
                                model=GeminiModelRole.FLASH_LITE,
                                **neo_extra_kwargs,
                            )
                        else:
                            res = await self.gateway.generate_structured(
                                system_instruction=system_instruction,
                                prompt=user_prompt,
                                response_schema=response_schema,
                                model=GeminiModelRole.FLASH_LITE,
                                clinical_task=GeminiClinicalTask.ORGAN_SPECIALIST,
                            )
                else:
                    if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                        res = await self.gateway.generate_structured(
                            prompt=user_prompt,
                            response_schema=response_schema,
                            model=GeminiModelRole.FLASH_LITE,
                            **neo_extra_kwargs,
                        )
                    else:
                        res = await self.gateway.generate_structured(
                            system_instruction=system_instruction,
                            prompt=user_prompt,
                            response_schema=response_schema,
                            model=GeminiModelRole.FLASH_LITE,
                            clinical_task=GeminiClinicalTask.ORGAN_SPECIALIST,
                        )
                task_call_id = get_current_task_call_id() or assigned_call_id
                task_model_id = resolve_gateway_report_model(
                    self.gateway,
                    GeminiModelRole.FLASH_LITE,
                    GeminiClinicalTask.ORGAN_SPECIALIST,
                )
                if not aborting["flag"]:
                    await self._update_live_progress_async(
                        cycle_id,
                        lease_owner_id,
                        completed_specialist=system_key,
                    )
                return system_key, res, task_call_id, task_model_id

        async def _execute_all_specialists() -> tuple[
            Dict[str, Any], Dict[str, str], Dict[str, str]
        ]:
            tasks = [
                asyncio.create_task(_run_single_specialist(sys_key))
                for sys_key in SYSTEM_KEYS
            ]
            try:
                completed_tuples = await asyncio.gather(*tasks)
            except BaseException:
                aborting["flag"] = True
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            raw_outputs: Dict[str, Any] = {}
            raw_call_ids: Dict[str, str] = {}
            raw_model_ids: Dict[str, str] = {}
            for sys_key, out_obj, cid, mid in completed_tuples:
                raw_outputs[sys_key] = out_obj
                raw_call_ids[sys_key] = cid
                raw_model_ids[sys_key] = mid

            if set(raw_outputs.keys()) != set(SYSTEM_KEYS) or any(
                raw_outputs.get(k) is None for k in SYSTEM_KEYS
            ):
                raise ConsiliumError(
                    f"Incomplete organ specialist outputs for cycle '{cycle_id}'; "
                    "aborting before Deputy Chief Physician synthesis."
                )

            ordered_outputs = {k: raw_outputs[k] for k in SYSTEM_KEYS}
            ordered_call_ids = {k: raw_call_ids[k] for k in SYSTEM_KEYS}
            ordered_model_ids = {k: raw_model_ids[k] for k in SYSTEM_KEYS}
            return ordered_outputs, ordered_call_ids, ordered_model_ids

        return await self._execute_with_lease_renewal(
            cycle_id,
            lease_owner_id,
            _execute_all_specialists,
        )

    # ==========================================================================
    # PRIMARY CONSILIUM ORCHESTRATION (8 FLASH-LITE -> DEPUTY FLASH -> PRO)
    # ==========================================================================

    async def run_primary_consilium(
        self,
        cycle_id: str,
        report_date: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        allow_version_bump: bool = False,
        mode: Optional[ConsiliumMode] = None,
        on_lease_acquired: Optional[Callable[[str], None]] = None,
    ) -> PrimaryConsiliumClientResponse:
        """
        Executes the server-side Medical Consilium for `cycle_id`:
        - INITIAL mode: 8 Gemini Flash-Lite (parallel) -> 1 Gemini Flash -> 1 Gemini Pro.
        - NEO_REASSESSMENT mode: 8 Gemini Flash-Lite (parallel) -> 1 Gemini Flash (Neo Deputy) -> 1 Gemini Pro (Neo Chief).
        Reads saved preparatory context (Anamnesis M1, Vision OCR labs, Vision ECG, Vitals)
        and historical context (for Neo) without re-running Anamnesis or Vision internally.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        consilium_mode = self.validate_consilium_mode(cycle, requested_mode=mode)

        if consilium_mode == ConsiliumMode.INITIAL:
            if self.is_primary_consilium_completed(cycle_id):
                from app.services.lab_revision_consilium_service import LabRevisionConsiliumService

                lab_service = LabRevisionConsiliumService(db=self.db, gateway=self.gateway)
                ledger_state = lab_service.get_lab_ledger_state(cycle_id)
                if ledger_state.has_unreviewed_lab_changes:
                    raise ConsiliumError(
                        f"Primary Consilium has already been completed for cycle '{cycle_id}', and new laboratory "
                        f"markers (ledger v{ledger_state.ledger_version}) are pending review. "
                        "These markers cannot be evaluated via Primary Consilium; run Full Lab-Revision Consilium instead."
                    )
                if not allow_version_bump:
                    recovered = self.recover_completed_response(cycle_id)
                    if recovered is not None:
                        return recovered
        elif consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
            if self.is_neo_consilium_prepared(cycle_id) and not allow_version_bump:
                recovered = self.recover_completed_response(cycle_id)
                if recovered is not None:
                    return recovered

        resolved_date = (
            report_date.strip()
            if isinstance(report_date, str) and report_date.strip()
            else self._now_utc().strftime("%Y-%m-%d")
        )

        cycle_lock = self._get_cycle_lock(cycle_id)
        async with cycle_lock:
            # Re-check after acquiring in-process lock (handles intra-process concurrent callers)
            if consilium_mode == ConsiliumMode.INITIAL:
                if self.is_primary_consilium_completed(cycle_id) and not allow_version_bump:
                    recovered = self.recover_completed_response(cycle_id)
                    if recovered is not None:
                        return recovered
            elif consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                if self.is_neo_consilium_prepared(cycle_id) and not allow_version_bump:
                    recovered = self.recover_completed_response(cycle_id)
                    if recovered is not None:
                        return recovered

            # C4-E.4 Unified Backend Clinical Readiness Guard:
            # Verify M1 Anamnesis, 4 valid Baseline Vitals (SYS, DIA, PULSE, SpO2),
            # confirmed server Laboratory Data (non-empty shared_labs_table), and no
            # in-flight Lab Vision OCR BEFORE acquiring an execution lease or calling Gemini.
            self.assert_consilium_clinical_readiness(
                cycle_id=cycle_id,
                expected_patient_id=cycle.patient_id,
            )

            lease_owner_id = self._acquire_cross_process_lease(
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                patient_id=cycle.patient_id,
                consilium_mode=consilium_mode.value,
            )
            if on_lease_acquired is not None:
                try:
                    on_lease_acquired(lease_owner_id)
                except Exception:
                    pass

            primary_audit_ctx = AuditContext(
                patient_id=cycle.patient_id,
                cycle_id=cycle_id,
                stage="primary_consilium" if consilium_mode == ConsiliumMode.INITIAL else "neo_consilium",
                input_context_summary={"consilium_mode": consilium_mode.value, "date": resolved_date},
                audit_service=getattr(self.gateway, "audit_service", None),
            )
            audit_token = set_current_audit_context(primary_audit_ctx)

            try:
                # 1. Load already-saved preparatory results from DB (never re-run M1 or Vision here)
                from app.services.lab_context_service import assemble_consilium_laboratory_context
                from app.services.ecg_context_service import assemble_consilium_ecg_context

                anamnesis_m1 = self._load_preparatory_anamnesis(cycle_id)
                lab_context = assemble_consilium_laboratory_context(self.db, cycle_id)
                shared_labs_table = lab_context.shared_labs_table
                laboratory_history = lab_context.laboratory_history
                ecg_context = self._load_preparatory_ecg_context(cycle_id)
                ecg_summary = ecg_context.ecg_summary
                vitals_stream = self._load_latest_vitals_stream(
                    cycle_id, ecg_summary, ecg_context=ecg_context
                )
                ecg_context_dict = ecg_context.to_dict()

                # Populate upstream preparatory report lineage (M1, Lab Ledger/OCR, ECG)
                prep_source_rids: List[str] = []
                for rtype in (
                    PREPARATORY_ANAMNESIS_REPORT_TYPE,
                    "laboratory_ledger",
                    "preparatory_vision_ocr",
                    "preparatory_vision_ecg",
                ):
                    latest_r = self.report_repo.get_latest_by_type(
                        cycle_id=cycle_id,
                        report_type=rtype,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                    )
                    if latest_r is not None and latest_r.report_id not in prep_source_rids:
                        prep_source_rids.append(latest_r.report_id)
                primary_audit_ctx.source_report_ids = prep_source_rids

                organ_call_ids: Dict[str, str] = {}
                organ_model_ids: Dict[str, str] = {}
                deputy_call_id: Optional[str] = None
                chief_call_id: Optional[str] = None

                if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                    from app.services.historical_context_service import (
                        build_lab_observation_fingerprint,
                    )

                    # Snapshot current-cycle preparatory report IDs BEFORE appending full historical IDs
                    # so each P-38 specialist's audit lineage records only its supplied context (FIX-01H),
                    # while primary_audit_ctx retains complete historical lineage for P-39 Neon and P-40 Argon.
                    current_prep_source_rids = list(prep_source_rids)

                    # FIX-01F + AFLC01-PD-01: Collect strictly cycle-scoped authoritative `observation_id`
                    # fingerprints from the current cycle so genuinely identical same-cycle observations are
                    # not duplicated, while NEVER removing prior-cycle observations sharing a local obs_id.
                    current_lab_fps = set()
                    if isinstance(laboratory_history, list):
                        for obs in laboratory_history:
                            if isinstance(obs, dict) and str(obs.get("observation_id") or "").strip():
                                current_lab_fps.add(
                                    build_lab_observation_fingerprint(obs, cycle_id=cycle_id)
                                )
                    if isinstance(shared_labs_table, dict):
                        for mk, mv in shared_labs_table.items():
                            if isinstance(mv, dict) and str(mv.get("observation_id") or "").strip():
                                mv_copy = dict(mv)
                                mv_copy.setdefault("marker_key", mk)
                                current_lab_fps.add(
                                    build_lab_observation_fingerprint(mv_copy, cycle_id=cycle_id)
                                )

                    # Neo Reassessment Path: Fresh + Complete Longitudinal Historical Context
                    historical_summary = self.get_historical_context_for_cycle(
                        cycle_id,
                        current_cycle_lab_fingerprints=current_lab_fps or None,
                    )
                    # NEO-HISTORY-02: Serialize the complete structured historical snapshot ONCE as UTF-8 JSON
                    # (`ensure_ascii=False`) for direct delivery to P-39 Neon and P-40 Argon so higher-level
                    # models receive full field-level parity with P-38 specialists plus all 8 specialist archives
                    # without sending duplicate Markdown+JSON copies or truncating any records.
                    full_historical_context_for_masters = (
                        historical_summary.serialize_full_historical_payload()
                        if hasattr(historical_summary, "serialize_full_historical_payload")
                        else (
                            json.dumps(
                                historical_summary.build_full_historical_payload(),
                                ensure_ascii=False,
                            )
                            if hasattr(historical_summary, "build_full_historical_payload")
                            else historical_summary.formatted_markdown
                        )
                    )
                    if isinstance(primary_audit_ctx.input_context_summary, dict):
                        primary_audit_ctx.input_context_summary.update({
                            "historical_prior_cycles_count": historical_summary.prior_cycles_count,
                            "historical_character_count": historical_summary.character_count,
                            "historical_full_json_character_count": len(full_historical_context_for_masters),
                            "historical_exceeds_diagnostic_threshold": bool(
                                getattr(historical_summary, "exceeds_diagnostic_threshold", False)
                            ),
                        })

                    # Record complete historical source report IDs in parent audit lineage (for P-39/P-40)
                    for h_rid in getattr(historical_summary, "source_report_ids", None) or []:
                        if isinstance(h_rid, str) and h_rid and h_rid not in primary_audit_ctx.source_report_ids:
                            primary_audit_ctx.source_report_ids.append(h_rid)
                    # Backward-compatible fallback for any mock exposing `.cycles`
                    for hist_cycle in getattr(historical_summary, "cycles", None) or []:
                        for h_rid in getattr(hist_cycle, "source_report_ids", None) or []:
                            if isinstance(h_rid, str) and h_rid and h_rid not in primary_audit_ctx.source_report_ids:
                                primary_audit_ctx.source_report_ids.append(h_rid)
                        h_cid = getattr(hist_cycle, "cycle_id", None)
                        if isinstance(h_cid, str) and h_cid:
                            for h_rt in ("chief_physician_internal", "athena_active_strategy"):
                                h_rep = self.report_repo.get_latest_by_type(
                                    cycle_id=h_cid,
                                    report_type=h_rt,
                                    privacy_level=PrivacyLevel.SERVER_ONLY,
                                )
                                if h_rep is not None and h_rep.report_id not in primary_audit_ctx.source_report_ids:
                                    primary_audit_ctx.source_report_ids.append(h_rep.report_id)

                    # Step 2: 8 Organ Specialists (Gemini Flash-Lite) executed in parallel
                    (
                        system_outputs,
                        organ_call_ids,
                        organ_model_ids,
                    ) = await self._run_organ_specialists_parallel(
                        cycle_id=cycle_id,
                        lease_owner_id=lease_owner_id,
                        consilium_mode=ConsiliumMode.NEO_REASSESSMENT,
                        anamnesis_m1=anamnesis_m1,
                        shared_labs_table=shared_labs_table,
                        laboratory_history=laboratory_history,
                        vitals_stream=vitals_stream,
                        ecg_context_dict=ecg_context_dict,
                        historical_markdown=historical_summary.formatted_markdown,
                        historical_summary=historical_summary,
                        assessment_date=resolved_date,
                        current_prep_source_report_ids=current_prep_source_rids,
                    )

                    await self._update_live_progress_async(
                        cycle_id,
                        lease_owner_id,
                        stage=PRIMARY_CONSILIUM_STAGE_DEPUTY,
                    )

                    # Step 3: Deputy Chief Physician (Gemini Flash / Neon, P-39) receives FULL structured JSON historical context directly
                    initial_master_context = self._assemble_context_for_flash(
                        anamnesis=anamnesis_m1,
                        shared_labs_table=shared_labs_table,
                        vitals_stream=vitals_stream,
                        system_outputs=system_outputs,
                        laboratory_history=laboratory_history,
                        ecg_context=ecg_context,
                        assessment_date=resolved_date,
                    )
                    flash_system_instruction, flash_user_prompt = build_neo_deputy_prompt_parts(
                        initial_context=initial_master_context,
                        historical_context=full_historical_context_for_masters,
                    )

                    neo_deputy_extra_kwargs: Dict[str, Any] = {}
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "system_instruction"):
                        neo_deputy_extra_kwargs["system_instruction"] = flash_system_instruction
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "clinical_task"):
                        neo_deputy_extra_kwargs["clinical_task"] = GeminiClinicalTask.NEO_DEPUTY
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "max_output_tokens"):
                        neo_deputy_extra_kwargs["max_output_tokens"] = NEO_DEPUTY_MAX_OUTPUT_TOKENS

                    async def _run_neo_deputy() -> tuple[NeoFlashMasterOutput, str]:
                        assigned_cid = allocate_task_call_id()
                        with audit_scope(
                            patient_id=primary_audit_ctx.patient_id,
                            cycle_id=cycle_id,
                            stage="neo_consilium_deputy",
                            prompt_builder="consilium_prompts.build_neo_deputy_prompt_parts",
                            source_report_ids=list(primary_audit_ctx.source_report_ids or []),
                            source_call_ids=list(organ_call_ids.values()),
                            audit_service=primary_audit_ctx.audit_service,
                        ):
                            out: NeoFlashMasterOutput = await self.gateway.generate_structured(
                                prompt=flash_user_prompt,
                                response_schema=NeoFlashMasterOutput,
                                model=GeminiModelRole.FLASH,
                                **neo_deputy_extra_kwargs,
                            )
                        return out, (get_current_task_call_id() or assigned_cid)

                    flash_output, deputy_call_id = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        _run_neo_deputy,
                    )

                    await self._update_live_progress_async(
                        cycle_id,
                        lease_owner_id,
                        stage=PRIMARY_CONSILIUM_STAGE_CHIEF,
                        deputy_completed=True,
                    )

                    # Step 4: Chief Physician (Gemini Pro / Argon, P-40) receives FULL structured JSON historical context directly
                    full_master_context = self._assemble_context_for_pro(
                        initial_master_context=initial_master_context,
                        flash_output=flash_output,
                    )
                    pro_system_instruction, pro_user_prompt = build_neo_chief_prompt_parts(
                        full_master_context=full_master_context,
                        historical_context=full_historical_context_for_masters,
                    )

                    neo_chief_extra_kwargs: Dict[str, Any] = {}
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "system_instruction"):
                        neo_chief_extra_kwargs["system_instruction"] = pro_system_instruction
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "clinical_task"):
                        neo_chief_extra_kwargs["clinical_task"] = GeminiClinicalTask.NEO_CHIEF
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "max_output_tokens"):
                        neo_chief_extra_kwargs["max_output_tokens"] = NEO_CHIEF_MAX_OUTPUT_TOKENS

                    async def _run_neo_chief() -> tuple[NeoProMasterOutput, str]:
                        assigned_cid = allocate_task_call_id()
                        with audit_scope(
                            patient_id=primary_audit_ctx.patient_id,
                            cycle_id=cycle_id,
                            stage="neo_consilium_chief",
                            prompt_builder="consilium_prompts.build_neo_chief_prompt_parts",
                            source_report_ids=list(primary_audit_ctx.source_report_ids or []),
                            source_call_ids=[
                                *list(organ_call_ids.values()),
                                *([deputy_call_id] if deputy_call_id else []),
                            ],
                            audit_service=primary_audit_ctx.audit_service,
                        ):
                            out: NeoProMasterOutput = await self.gateway.generate_structured(
                                prompt=pro_user_prompt,
                                response_schema=NeoProMasterOutput,
                                model=GeminiModelRole.PRO,
                                **neo_chief_extra_kwargs,
                            )
                        return out, (get_current_task_call_id() or assigned_cid)

                    pro_output, chief_call_id = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        _run_neo_chief,
                    )
                else:
                    # Initial Consilium Path: 8 Organ Specialists (Gemini Flash-Lite) executed in parallel
                    (
                        system_outputs,
                        organ_call_ids,
                        organ_model_ids,
                    ) = await self._run_organ_specialists_parallel(
                        cycle_id=cycle_id,
                        lease_owner_id=lease_owner_id,
                        consilium_mode=ConsiliumMode.INITIAL,
                        anamnesis_m1=anamnesis_m1,
                        shared_labs_table=shared_labs_table,
                        laboratory_history=laboratory_history,
                        vitals_stream=vitals_stream,
                        ecg_context_dict=ecg_context_dict,
                    )

                    await self._update_live_progress_async(
                        cycle_id,
                        lease_owner_id,
                        stage=PRIMARY_CONSILIUM_STAGE_DEPUTY,
                    )

                    initial_master_context = self._assemble_context_for_flash(
                        anamnesis=anamnesis_m1,
                        shared_labs_table=shared_labs_table,
                        vitals_stream=vitals_stream,
                        system_outputs=system_outputs,
                        laboratory_history=laboratory_history,
                        ecg_context=ecg_context,
                        assessment_date=resolved_date,
                    )
                    flash_system_instruction, flash_user_prompt = build_primary_deputy_prompt_parts(
                        initial_master_context
                    )

                    async def _run_initial_deputy() -> tuple[FlashMasterOutput, str]:
                        assigned_cid = allocate_task_call_id()
                        with audit_scope(
                            patient_id=primary_audit_ctx.patient_id,
                            cycle_id=cycle_id,
                            stage="primary_consilium_deputy",
                            prompt_builder="consilium_prompts.build_primary_deputy_prompt_parts",
                            source_report_ids=list(primary_audit_ctx.source_report_ids or []),
                            source_call_ids=list(organ_call_ids.values()),
                            audit_service=primary_audit_ctx.audit_service,
                        ):
                            out: FlashMasterOutput = await self.gateway.generate_structured(
                                system_instruction=flash_system_instruction,
                                prompt=flash_user_prompt,
                                response_schema=FlashMasterOutput,
                                model=GeminiModelRole.FLASH,
                                clinical_task=GeminiClinicalTask.PRIMARY_DEPUTY,
                                max_output_tokens=PRIMARY_DEPUTY_MAX_OUTPUT_TOKENS,
                            )
                        return out, (get_current_task_call_id() or assigned_cid)

                    flash_output, deputy_call_id = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        _run_initial_deputy,
                    )

                    await self._update_live_progress_async(
                        cycle_id,
                        lease_owner_id,
                        stage=PRIMARY_CONSILIUM_STAGE_CHIEF,
                        deputy_completed=True,
                    )

                    full_master_context = self._assemble_context_for_pro(
                        initial_master_context=initial_master_context,
                        flash_output=flash_output,
                    )
                    pro_system_instruction, pro_user_prompt = build_primary_chief_prompt_parts(
                        full_master_context
                    )

                    async def _run_initial_chief() -> tuple[ProMasterOutput, str]:
                        assigned_cid = allocate_task_call_id()
                        with audit_scope(
                            patient_id=primary_audit_ctx.patient_id,
                            cycle_id=cycle_id,
                            stage="primary_consilium_chief",
                            prompt_builder="consilium_prompts.build_primary_chief_prompt_parts",
                            source_report_ids=list(primary_audit_ctx.source_report_ids or []),
                            source_call_ids=[
                                *list(organ_call_ids.values()),
                                *([deputy_call_id] if deputy_call_id else []),
                            ],
                            audit_service=primary_audit_ctx.audit_service,
                        ):
                            out: ProMasterOutput = await self.gateway.generate_structured(
                                system_instruction=pro_system_instruction,
                                prompt=pro_user_prompt,
                                response_schema=ProMasterOutput,
                                model=GeminiModelRole.PRO,
                                clinical_task=GeminiClinicalTask.PRIMARY_CHIEF,
                                max_output_tokens=PRIMARY_CHIEF_MAX_OUTPUT_TOKENS,
                            )
                        return out, (get_current_task_call_id() or assigned_cid)

                    pro_output, chief_call_id = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        _run_initial_chief,
                    )

                # 5. Chief Physician Quality Gate (BEFORE any client_facing report is created)
                if not pro_output.flash_quality_review.approved_for_publication:
                    reason = (
                        pro_output.flash_quality_review.rejection_reason
                        or "Chief Physician (Pro) rejected publication of user-facing reports."
                    )
                    raise ConsiliumQualityRejectionError(reason)

                # Deterministically apply Pro's corrections over Flash's 8 draft user system reports
                final_user_system_texts: Dict[str, str] = flash_output.user_system_reports.to_dict()
                for corrected_key, corrected_text in (
                    pro_output.flash_quality_review.corrected_user_system_reports.items()
                ):
                    if corrected_key not in SYSTEM_KEYS:
                        raise ConsiliumQualityRejectionError(
                            f"Invalid system key '{corrected_key}' in Pro quality review."
                        )
                    if not isinstance(corrected_text, str) or not corrected_text.strip():
                        raise ConsiliumQualityRejectionError(
                            f"Empty corrected report text for system '{corrected_key}'."
                        )
                    final_user_system_texts[corrected_key] = corrected_text.strip()

                # Verify completeness of all 8 user system reports before staging DB writes
                if set(final_user_system_texts.keys()) != set(SYSTEM_KEYS) or any(
                    not isinstance(final_user_system_texts.get(k), str)
                    or not final_user_system_texts[k].strip()
                    for k in SYSTEM_KEYS
                ):
                    raise ConsiliumQualityRejectionError(
                        "Incomplete 8-system user reports after quality review; aborting publication."
                    )

                await self._update_live_progress_async(
                    cycle_id,
                    lease_owner_id,
                    stage=PRIMARY_CONSILIUM_STAGE_FINALIZING,
                    deputy_completed=True,
                    chief_completed=True,
                )

                # 6. Atomic single-transaction persistence of all reports and lease cleanup:
                # Fencing check & atomic removal of execution lease in uncommitted transaction
                self._verify_and_delete_cross_process_lease_uncommitted(cycle_id, lease_owner_id)

                organ_model_id = resolve_gateway_report_model(
                    self.gateway,
                    GeminiModelRole.FLASH_LITE,
                    GeminiClinicalTask.ORGAN_SPECIALIST,
                )
                deputy_task = (
                    GeminiClinicalTask.NEO_DEPUTY
                    if consilium_mode == ConsiliumMode.NEO_REASSESSMENT
                    else GeminiClinicalTask.PRIMARY_DEPUTY
                )
                deputy_model_id = resolve_gateway_report_model(
                    self.gateway,
                    GeminiModelRole.FLASH,
                    deputy_task,
                )
                chief_task = (
                    GeminiClinicalTask.NEO_CHIEF
                    if consilium_mode == ConsiliumMode.NEO_REASSESSMENT
                    else GeminiClinicalTask.PRIMARY_CHIEF
                )
                chief_model_id = resolve_gateway_report_model(
                    self.gateway,
                    GeminiModelRole.PRO,
                    chief_task,
                )

                consilium_stage_str = (
                    "neo_consilium"
                    if consilium_mode == ConsiliumMode.NEO_REASSESSMENT
                    else "primary_consilium"
                )
                corrected_keys_set = set(
                    pro_output.flash_quality_review.corrected_user_system_reports.keys()
                )

                for system_key in SYSTEM_KEYS:
                    organ_out = system_outputs[system_key]
                    agent_role = AegisAgentRole.for_system_key(system_key)
                    sys_organ_model_id = organ_model_ids.get(system_key) or organ_model_id
                    organ_content: Dict[str, Any] = {
                        "agent_role": agent_role.value,
                        "consilium_stage": consilium_stage_str,
                        "clinical_task": GeminiClinicalTask.ORGAN_SPECIALIST.value,
                        "author_model": sys_organ_model_id,
                        "system_key": system_key,
                        "system_view": organ_out.system_view.model_dump(),
                        "system_logic": organ_out.system_logic.model_dump(),
                        "training_sandbox": organ_out.training_sandbox.model_dump(),
                    }
                    if organ_call_ids.get(system_key):
                        organ_content["audit_call_id"] = organ_call_ids[system_key]
                    self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        model=sys_organ_model_id,
                        report_type=agent_role.value,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                        content=organ_content,
                        commit=False,
                    )

                deputy_content: Dict[str, Any] = {
                    "agent_role": AegisAgentRole.DEPUTY_CHIEF_PHYSICIAN.value,
                    "consilium_stage": consilium_stage_str,
                    "clinical_task": deputy_task.value,
                    "author_model": deputy_model_id,
                    "flash_general_shelf": flash_output.flash_general_shelf,
                    "flash_training_shelf": flash_output.flash_training_shelf,
                    "draft_user_system_reports": flash_output.user_system_reports.to_dict(),
                }
                if deputy_call_id:
                    deputy_content["audit_call_id"] = deputy_call_id
                if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                    deputy_content["mode"] = ConsiliumMode.NEO_REASSESSMENT.value

                self.report_repo.create_next_version(
                    cycle_id=cycle_id,
                    model=deputy_model_id,
                    report_type="deputy_chief_physician_internal",
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                    content=deputy_content,
                    commit=False,
                )

                evaluated_ledger_version = (
                    lab_context.ledger_version if not lab_context.is_synthetic_fallback else 0
                )

                resolved_dashboard_statuses = pro_output.resolve_dashboard_system_statuses()

                chief_content: Dict[str, Any] = {
                    "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
                    "consilium_stage": consilium_stage_str,
                    "clinical_task": chief_task.value,
                    "author_model": chief_model_id,
                    "reviewed_deputy_model": deputy_model_id,
                    "corrected_system_keys": sorted(list(corrected_keys_set)),
                    "pro_general_shelf": pro_output.pro_general_shelf,
                    "pro_training_shelf": pro_output.pro_training_shelf,
                    "vitals_thresholds": pro_output.vitals_thresholds.model_dump(),
                    "flash_quality_review": pro_output.flash_quality_review.model_dump(),
                    "system_statuses": dict(resolved_dashboard_statuses),
                    "evaluated_ledger_version": evaluated_ledger_version,
                    "is_synthetic_fallback": bool(lab_context.is_synthetic_fallback),
                }
                if chief_call_id:
                    chief_content["audit_call_id"] = chief_call_id
                if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                    chief_content["mode"] = ConsiliumMode.NEO_REASSESSMENT.value
                    chief_content["is_activated"] = False

                self.report_repo.create_next_version(
                    cycle_id=cycle_id,
                    model=chief_model_id,
                    report_type="chief_physician_internal",
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                    content=chief_content,
                    commit=False,
                )

                now_utc = self._now_utc()
                if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                    neo_meta = NeoConsiliumMetadata(
                        mode=ConsiliumMode.NEO_REASSESSMENT,
                        new_cycle_id=cycle_id,
                        previous_cycle_id=historical_summary.prior_cycle_ids[-1] if historical_summary.prior_cycle_ids else None,
                        prior_cycles_count=historical_summary.prior_cycles_count,
                        prior_cycle_ids=historical_summary.prior_cycle_ids,
                        historical_character_count=historical_summary.character_count,
                        is_historical_condensed=historical_summary.is_condensed,
                        abnormal_labs_count=historical_summary.abnormal_labs_count,
                        referrals_count=historical_summary.referrals_count,
                    )
                    log_content = {
                        "status": "prepared",
                        "is_prepared": True,
                        "is_activated": False,
                        "completed_at_utc": now_utc.isoformat(),
                        "lease_owner_id": lease_owner_id,
                        "idempotency_key": idempotency_key,
                        "evaluated_ledger_version": evaluated_ledger_version,
                        "report_date": resolved_date,
                        "metadata": neo_meta.model_dump(),
                    }
                    log_report_type = NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE
                else:
                    log_content = {
                        "completed_at_utc": now_utc.isoformat(),
                        "lease_owner_id": lease_owner_id,
                        "idempotency_key": idempotency_key,
                        "evaluated_ledger_version": evaluated_ledger_version,
                        "report_date": resolved_date,
                    }
                    log_report_type = PRIMARY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE

                self.report_repo.create_next_version(
                    cycle_id=cycle_id,
                    model=chief_model_id,
                    report_type=log_report_type,
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                    content=log_content,
                    created_at=now_utc,
                    commit=False,
                )

                client_system_reports: Dict[str, ClientModelReportResponse] = {}
                for system_key in SYSTEM_KEYS:
                    verified_summary = final_user_system_texts[system_key]
                    was_corrected = system_key in corrected_keys_set
                    system_title = f"{SYSTEM_TITLES[system_key]} Overview"
                    canonical_dashboard_id = BACKEND_TO_DASHBOARD_SYSTEM_ID[system_key]
                    chief_system_status = resolved_dashboard_statuses.get(
                        canonical_dashboard_id,
                        OrganSystemStatus.NO_DATA.value,
                    )
                    sys_content = {
                        "title": system_title,
                        "summary": verified_summary,
                        "report_date": resolved_date,
                        "system_key": system_key,
                        "dashboard_system_id": canonical_dashboard_id,
                        "system_status": chief_system_status,
                        "has_changes": True,
                        "metrics": {
                            "author_model": deputy_model_id,
                            "reviewed_by_model": chief_model_id,
                            "status_author_model": chief_model_id,
                            "was_corrected_by_chief": bool(was_corrected),
                            "final_author_model": (
                                chief_model_id if was_corrected else deputy_model_id
                            ),
                            "consilium_stage": consilium_stage_str,
                            "dashboard_system_id": canonical_dashboard_id,
                            "system_status": chief_system_status,
                        },
                        "entries": [
                            {
                                "date": resolved_date,
                                "summary": verified_summary,
                                "has_changes": True,
                            }
                        ],
                    }
                    ClientReportContent.model_validate(sys_content)
                    saved_sys_report = self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        model=deputy_model_id,
                        report_type=f"system_user_report_{system_key}",
                        privacy_level=PrivacyLevel.CLIENT_FACING,
                        content=sys_content,
                        commit=False,
                    )
                    client_system_reports[system_key] = ClientModelReportResponse.model_validate(
                        saved_sys_report
                    )

                overall_content = {
                    "title": pro_output.user_overall_report.title,
                    "summary": pro_output.user_overall_report.summary,
                    "report_date": resolved_date,
                    "highlights": list(pro_output.user_overall_report.highlights),
                    "metrics": {
                        "min_pessimum_bpm": pro_output.vitals_thresholds.min_pessimum_bpm,
                        "max_pessimum_bpm": pro_output.vitals_thresholds.max_pessimum_bpm,
                        "max_spike_delta_bpm": pro_output.vitals_thresholds.max_spike_delta_bpm,
                        "author_model": chief_model_id,
                        "consilium_stage": consilium_stage_str,
                    },
                }
                ClientReportContent.model_validate(overall_content)
                saved_overall_report = self.report_repo.create_next_version(
                    cycle_id=cycle_id,
                    model=chief_model_id,
                    report_type="user_overall_report",
                    privacy_level=PrivacyLevel.CLIENT_FACING,
                    content=overall_content,
                    commit=False,
                )
                validated_overall = ClientModelReportResponse.model_validate(saved_overall_report)

                self.db.commit()

                terminal_success_stage = (
                    PRIMARY_CONSILIUM_STAGE_PREPARED
                    if consilium_mode == ConsiliumMode.NEO_REASSESSMENT
                    else PRIMARY_CONSILIUM_STAGE_COMPLETED
                )
                self._upsert_attempt_state_safe(
                    cycle_id=cycle_id,
                    patient_id=cycle.patient_id,
                    consilium_mode=consilium_mode.value,
                    lease_owner_id=lease_owner_id,
                    idempotency_key=idempotency_key,
                    status=terminal_success_stage,
                    stage=terminal_success_stage,
                    failed_stage=None,
                    error_code=None,
                    completed_specialists=list(SYSTEM_KEYS),
                    deputy_completed=True,
                    chief_completed=True,
                    updated_at_utc=now_utc.isoformat(),
                )
            except BaseException as exc:
                self.db.rollback()
                prog_snapshot = dict(self._active_progress_by_owner.get(lease_owner_id) or {})
                failed_stage = str(
                    prog_snapshot.get("stage") or PRIMARY_CONSILIUM_STAGE_SPECIALISTS
                )
                completed_specs = list(prog_snapshot.get("completed_specialists") or [])
                deputy_done = bool(prog_snapshot.get("deputy_completed", False))
                chief_done = bool(prog_snapshot.get("chief_completed", False))
                terminal_status, error_code = self._classify_consilium_failure(
                    exc=exc,
                    failed_stage=failed_stage,
                )
                self._upsert_attempt_state_safe(
                    cycle_id=cycle_id,
                    patient_id=cycle.patient_id,
                    consilium_mode=consilium_mode.value,
                    lease_owner_id=lease_owner_id,
                    idempotency_key=idempotency_key,
                    status=terminal_status,
                    stage=terminal_status,
                    failed_stage=failed_stage,
                    error_code=error_code,
                    completed_specialists=completed_specs,
                    deputy_completed=deputy_done,
                    chief_completed=chief_done,
                    started_at_utc=prog_snapshot.get("started_at_utc"),
                    require_matching_owner_if_in_flight=True,
                )
                self._release_cross_process_lease_safe(cycle_id, lease_owner_id)
                raise
            finally:
                self._active_progress_by_owner.pop(lease_owner_id, None)
                self._lease_update_locks.pop(lease_owner_id, None)
                reset_current_audit_context(audit_token)

        return PrimaryConsiliumClientResponse(
            cycle_id=cycle_id,
            mode=consilium_mode,
            report_date=resolved_date,
            overall_report=validated_overall,
            system_reports=client_system_reports,
            vitals_thresholds=ClientVitalsThresholds(
                min_pessimum_bpm=pro_output.vitals_thresholds.min_pessimum_bpm,
                max_pessimum_bpm=pro_output.vitals_thresholds.max_pessimum_bpm,
                max_spike_delta_bpm=pro_output.vitals_thresholds.max_spike_delta_bpm,
            ),
        )

    @staticmethod
    def _classify_consilium_failure(
        *,
        exc: BaseException,
        failed_stage: str,
    ) -> tuple[str, str]:
        from app.services.gemini_gateway import GeminiGatewayError

        if isinstance(exc, asyncio.CancelledError):
            return PRIMARY_CONSILIUM_STAGE_INTERRUPTED, "execution_interrupted_or_shutdown"
        if isinstance(exc, ConsiliumConcurrencyConflictError):
            return PRIMARY_CONSILIUM_STAGE_INTERRUPTED, "lease_lost_or_superseded"
        if isinstance(exc, ConsiliumContextMissingError):
            return PRIMARY_CONSILIUM_STAGE_FAILED, "preparatory_context_missing"
        if isinstance(exc, ConsiliumQualityRejectionError):
            return PRIMARY_CONSILIUM_STAGE_FAILED, "chief_quality_gate_rejected"
        if isinstance(exc, GeminiGatewayError):
            if failed_stage == PRIMARY_CONSILIUM_STAGE_SPECIALISTS:
                return PRIMARY_CONSILIUM_STAGE_FAILED, "specialist_gateway_error"
            if failed_stage == PRIMARY_CONSILIUM_STAGE_DEPUTY:
                return PRIMARY_CONSILIUM_STAGE_FAILED, "deputy_gateway_error"
            if failed_stage == PRIMARY_CONSILIUM_STAGE_CHIEF:
                return PRIMARY_CONSILIUM_STAGE_FAILED, "chief_gateway_error"
            return PRIMARY_CONSILIUM_STAGE_FAILED, "gemini_gateway_error"
        if failed_stage == PRIMARY_CONSILIUM_STAGE_SPECIALISTS:
            return PRIMARY_CONSILIUM_STAGE_FAILED, "specialist_execution_error"
        if failed_stage == PRIMARY_CONSILIUM_STAGE_DEPUTY:
            return PRIMARY_CONSILIUM_STAGE_FAILED, "deputy_execution_error"
        if failed_stage == PRIMARY_CONSILIUM_STAGE_CHIEF:
            return PRIMARY_CONSILIUM_STAGE_FAILED, "chief_execution_error"
        if failed_stage == PRIMARY_CONSILIUM_STAGE_FINALIZING:
            return PRIMARY_CONSILIUM_STAGE_FAILED, "persistence_error"
        return PRIMARY_CONSILIUM_STAGE_FAILED, "consilium_execution_error"
