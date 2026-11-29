import asyncio
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Awaitable, Callable, Dict, List, Optional
import uuid
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.anamnesis_draft import compute_canonical_m1_payload_hash
from app.schemas.consilium import (
    SYSTEM_KEYS,
    SYSTEM_TITLES,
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
    build_anamnesis_m1_context_from_answers,
    build_system_agent_prompt,
    build_flash_master_prompt,
    build_pro_master_prompt,
    build_neo_system_agent_prompt,
    build_neo_flash_master_prompt,
    build_neo_pro_master_prompt,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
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
CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE = "cycle_consilium_coordination_lock"
NEO_CYCLE_LINEAGE_REPORT_TYPE = "neo_cycle_lineage"
NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE = "neo_consilium_execution_log"


class ConsiliumError(Exception):
    """Base exception for server-side Primary Consilium orchestration."""


class ConsiliumCycleNotFoundError(ConsiliumError):
    """Raised when the requested medical cycle does not exist."""


class ConsiliumContextMissingError(ConsiliumError):
    """
    Raised when required preparatory context (such as Anamnesis M1) is missing
    from server storage. Primary Consilium never re-runs Anamnesis or Vision internally.
    """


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

    def _get_cycle_lock(self, cycle_id: str) -> asyncio.Lock:
        if cycle_id not in self._intake_locks:
            self._intake_locks[cycle_id] = asyncio.Lock()
        return self._intake_locks[cycle_id]

    def _get_intake_lock(self, cycle_id: str) -> asyncio.Lock:
        return self._get_cycle_lock(cycle_id)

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

        # Cleanup expired coordination lock if stale
        if coord_row is not None:
            coord_content = coord_row.content or {}
            stale_owner_id = coord_content.get("lease_owner_id")
            stale_expires_iso = coord_content.get("expires_at_utc")
            expires_dt = self._parse_iso_utc(stale_expires_iso)
            if expires_dt is not None and expires_dt <= now_dt and stale_owner_id and stale_expires_iso:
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
                self.db.execute(stmt)
                self.db.commit()
                coord_row = None

        # Cleanup expired specific lock if stale
        if lock_row is not None:
            lock_content = lock_row.content or {}
            stale_owner_id = lock_content.get("lease_owner_id")
            stale_expires_iso = lock_content.get("expires_at_utc")
            expires_dt = self._parse_iso_utc(stale_expires_iso)
            if expires_dt is not None and expires_dt <= now_dt and stale_owner_id and stale_expires_iso:
                stmt = (
                    delete(ModelReport)
                    .where(ModelReport.report_id == lock_id)
                    .where(ModelReport.content["lease_owner_id"].as_string() == stale_owner_id)
                    .where(ModelReport.content["expires_at_utc"].as_string() == stale_expires_iso)
                )
                self.db.execute(stmt)
                self.db.commit()
                lock_row = None

        # Re-verify active rows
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

    def _acquire_cross_process_lease(
        self, cycle_id: str, idempotency_key: Optional[str] = None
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

        now_dt = self._now_utc()
        expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        coord_id = self._coordination_lock_id(cycle_id)
        lock_id = self._lock_report_id(cycle_id)
        lease_owner_id = f"lease_primary_{uuid.uuid4().hex}"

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
                content={
                    "lease_owner_id": lease_owner_id,
                    "consilium_type": "primary",
                    "idempotency_key": idempotency_key,
                    "acquired_at_utc": now_dt.isoformat(),
                    "renewed_at_utc": now_dt.isoformat(),
                    "expires_at_utc": expires_dt.isoformat(),
                    "renewal_count": 0,
                },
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
                content={
                    "lease_owner_id": lease_owner_id,
                    "consilium_type": "primary",
                    "idempotency_key": idempotency_key,
                    "acquired_at_utc": now_dt.isoformat(),
                    "renewed_at_utc": now_dt.isoformat(),
                    "expires_at_utc": expires_dt.isoformat(),
                    "renewal_count": 0,
                },
                created_at=now_dt,
            )
            self.db.add(coord_report)
            self.db.add(lock_report)
            self.db.commit()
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

    async def _execute_with_lease_renewal(
        self,
        cycle_id: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        """
        Executes an async Gemini gateway call while keeping the SQLite execution lease alive:
        - Renews & verifies `lease_owner_id` before the call;
        - Periodically renews `lease_owner_id` via a background heartbeat using an isolated DB session while awaiting I/O;
        - If heartbeat fails to renew (lease lost or DB error), the error is immediately observed
          by the main executor, cancelling long-running tasks and aborting publication;
        - Renews & verifies `lease_owner_id` immediately after the call returns.
        """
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

    async def process_anamnesis_intake(
        self,
        cycle_id: str,
        answers: AnamnesisQuestionnaireAnswers,
        idempotency_key: Optional[str] = None,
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

        # 4. Reconstruct blind M1 context and invoke Gemini Flash outside the in-process gate lock
        # so concurrent requests immediately observe the SQLite lease and fail fast with 409 m1_in_flight.
        try:
            blind_context = build_anamnesis_m1_context_from_answers(answers)
            prompt = build_anamnesis_prompt(blind_context)

            with audit_scope(
                patient_id=cycle.patient_id or "unassigned_patient",
                cycle_id=cycle_id,
                stage="preparatory_anamnesis_m1",
            ):
                parsed: AnamnesisModelOutput = await self._execute_m1_with_lease_renewal(
                    cycle_id=cycle_id,
                    lease_owner_id=lease_owner_id,
                    coro_factory=lambda: self.gateway.generate_structured(
                        prompt=prompt,
                        response_schema=AnamnesisModelOutput,
                        model=GeminiModelRole.FLASH,
                    ),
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
        ):
            prompt = build_anamnesis_prompt(raw_anamnesis_context)
            parsed: AnamnesisModelOutput = await self.gateway.generate_structured(
                prompt=prompt,
                response_schema=AnamnesisModelOutput,
                model=GeminiModelRole.FLASH,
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

    def _load_latest_vitals_stream(
        self,
        cycle_id: str,
        ecg_summary: str,
        ecg_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        measurements = self.measurement_repo.list_by_cycle(cycle_id=cycle_id, is_historical=False, is_simulated=False, limit=50)
        systolic: Optional[int] = None
        diastolic: Optional[int] = None
        pulse: Optional[int] = None
        spo2: Optional[int] = None

        for m in reversed(measurements):
            if systolic is None and m.systolic is not None:
                systolic = m.systolic
            if diastolic is None and m.diastolic is not None:
                diastolic = m.diastolic
            if pulse is None and m.pulse is not None:
                pulse = m.pulse
            if spo2 is None and m.spo2 is not None:
                spo2 = m.spo2
            if all(v is not None for v in (systolic, diastolic, pulse, spo2)):
                break

        res: Dict[str, Any] = {
            "blood_pressure": f"{systolic if systolic is not None else '--'}/{diastolic if diastolic is not None else '--'} mmHg",
            "heart_rate": f"{pulse if pulse is not None else '--'} bpm",
            "spo2": f"{spo2 if spo2 is not None else '--'}%",
            "ecg_summary": ecg_summary or "Not conducted",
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
    ) -> str:
        """
        Mirrors VaultService.getAggregatedContextForMaster() from Flutter, extended with
        full laboratory_history for complete multi-date trajectory audit and structured ecg_context.
        """
        payload: Dict[str, Any] = {
            "user_view": anamnesis.user_view.model_dump(),
            "training_sandbox": anamnesis.training_sandbox.model_dump(),
            "shared_labs_shelf": shared_labs_table,
        }
        if laboratory_history is not None:
            payload["laboratory_history"] = laboratory_history
        if ecg_context is not None:
            payload["ecg_context"] = (
                ecg_context.to_dict() if hasattr(ecg_context, "to_dict") else dict(ecg_context)
            )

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
            f"Oxygen saturation (SpO2): {vitals_stream['spo2']}",
            f"ECG status: {vitals_stream['ecg_summary']}",
            "",
            "=== CONCLUSIONS OF 8 ORGAN SYSTEM AGENTS ===",
        ]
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

    def get_historical_context_for_cycle(
        self, cycle_id: str, max_characters: int = 8000
    ) -> Any:
        """
        Assembles bounded longitudinal historical context across all prior completed cycles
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
    ) -> PrimaryConsiliumClientResponse:
        """
        Executes the server-side Medical Consilium for `cycle_id`:
        - INITIAL mode: 8 Gemini Flash-Lite -> 1 Gemini Flash -> 1 Gemini Pro.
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

            lease_owner_id = self._acquire_cross_process_lease(
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
            )

            audit_token = set_current_audit_context(
                AuditContext(
                    patient_id=cycle.patient_id,
                    cycle_id=cycle_id,
                    stage="primary_consilium" if consilium_mode == ConsiliumMode.INITIAL else "neo_consilium",
                    input_context_summary={"consilium_mode": consilium_mode.value, "date": resolved_date},
                )
            )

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

                organ_call_ids: Dict[str, Optional[str]] = {}
                deputy_call_id: Optional[str] = None
                chief_call_id: Optional[str] = None

                if consilium_mode == ConsiliumMode.NEO_REASSESSMENT:
                    # Neo Reassessment Path: Fresh + Longitudinal Historical Context
                    historical_summary = self.get_historical_context_for_cycle(cycle_id)

                    # Step 2: 8 Organ Specialists (Gemini Flash-Lite) executed in parallel
                    async def _run_single_neo_specialist(system_key: str) -> NeoSystemAgentOutput:
                        organ_fact = getattr(anamnesis_m1.system_logic, system_key)
                        input_package = {
                            "system_key": system_key,
                            "facts": organ_fact.data,
                            "first_model_short_summary": organ_fact.internal_comment,
                            "shared_labs_table": shared_labs_table,
                            "laboratory_history": laboratory_history,
                            "vitals_stream": vitals_stream,
                            "ecg_context": ecg_context_dict,
                        }
                        system_prompt = self.build_neo_system_prompt(
                            system_key=system_key,
                            input_package=input_package,
                            historical_context=historical_summary.formatted_markdown,
                        )
                        res = await self.gateway.generate_structured(
                            prompt=system_prompt,
                            response_schema=NeoSystemAgentOutput,
                            model=GeminiModelRole.FLASH_LITE,
                        )
                        organ_call_ids[system_key] = getattr(self.gateway, "last_call_id", None)
                        return res

                    async def _run_all_neo_specialists() -> Dict[str, NeoSystemAgentOutput]:
                        tasks = [_run_single_neo_specialist(k) for k in SYSTEM_KEYS]
                        results = await asyncio.gather(*tasks)
                        return dict(zip(SYSTEM_KEYS, results))

                    system_outputs: Dict[str, Any] = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        _run_all_neo_specialists,
                    )

                    # Step 3: Deputy Chief Physician (Gemini Flash) with Neo prompt
                    initial_master_context = self._assemble_context_for_flash(
                        anamnesis=anamnesis_m1,
                        shared_labs_table=shared_labs_table,
                        vitals_stream=vitals_stream,
                        system_outputs=system_outputs,
                        laboratory_history=laboratory_history,
                        ecg_context=ecg_context,
                    )
                    flash_prompt = self.build_neo_flash_prompt(
                        initial_context=initial_master_context,
                        historical_context=historical_summary.formatted_markdown,
                    )
                    flash_output: NeoFlashMasterOutput = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        lambda: self.gateway.generate_structured(
                            prompt=flash_prompt,
                            response_schema=NeoFlashMasterOutput,
                            model=GeminiModelRole.FLASH,
                        ),
                    )
                    deputy_call_id = getattr(self.gateway, "last_call_id", None)

                    # Step 4: Chief Physician (Gemini Pro) with Neo prompt
                    full_master_context = self._assemble_context_for_pro(
                        initial_master_context=initial_master_context,
                        flash_output=flash_output,
                    )
                    pro_prompt = self.build_neo_pro_prompt(
                        full_master_context=full_master_context,
                        historical_context=historical_summary.formatted_markdown,
                    )
                    pro_output: NeoProMasterOutput = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        lambda: self.gateway.generate_structured(
                            prompt=pro_prompt,
                            response_schema=NeoProMasterOutput,
                            model=GeminiModelRole.PRO,
                        ),
                    )
                    chief_call_id = getattr(self.gateway, "last_call_id", None)
                else:
                    # Initial Consilium Path
                    system_outputs = {}
                    for system_key in SYSTEM_KEYS:
                        organ_fact = getattr(anamnesis_m1.system_logic, system_key)
                        input_package = {
                            "system_key": system_key,
                            "facts": organ_fact.data,
                            "first_model_short_summary": organ_fact.internal_comment,
                            "shared_labs_table": shared_labs_table,
                            "laboratory_history": laboratory_history,
                            "vitals_stream": vitals_stream,
                            "ecg_context": ecg_context_dict,
                        }
                        system_prompt = build_system_agent_prompt(system_key, input_package)
                        organ_result: SystemAgentOutput = await self._execute_with_lease_renewal(
                            cycle_id,
                            lease_owner_id,
                            lambda p=system_prompt: self.gateway.generate_structured(
                                prompt=p,
                                response_schema=SystemAgentOutput,
                                model=GeminiModelRole.FLASH_LITE,
                            ),
                        )
                        organ_call_ids[system_key] = getattr(self.gateway, "last_call_id", None)
                        system_outputs[system_key] = organ_result

                    initial_master_context = self._assemble_context_for_flash(
                        anamnesis=anamnesis_m1,
                        shared_labs_table=shared_labs_table,
                        vitals_stream=vitals_stream,
                        system_outputs=system_outputs,
                        laboratory_history=laboratory_history,
                        ecg_context=ecg_context,
                    )
                    flash_prompt = build_flash_master_prompt(initial_master_context)
                    flash_output: FlashMasterOutput = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        lambda: self.gateway.generate_structured(
                            prompt=flash_prompt,
                            response_schema=FlashMasterOutput,
                            model=GeminiModelRole.FLASH,
                        ),
                    )
                    deputy_call_id = getattr(self.gateway, "last_call_id", None)

                    full_master_context = self._assemble_context_for_pro(
                        initial_master_context=initial_master_context,
                        flash_output=flash_output,
                    )
                    pro_prompt = build_pro_master_prompt(full_master_context)
                    pro_output: ProMasterOutput = await self._execute_with_lease_renewal(
                        cycle_id,
                        lease_owner_id,
                        lambda: self.gateway.generate_structured(
                            prompt=pro_prompt,
                            response_schema=ProMasterOutput,
                            model=GeminiModelRole.PRO,
                        ),
                    )
                    chief_call_id = getattr(self.gateway, "last_call_id", None)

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
                    organ_content: Dict[str, Any] = {
                        "agent_role": agent_role.value,
                        "consilium_stage": consilium_stage_str,
                        "clinical_task": GeminiClinicalTask.ORGAN_SPECIALIST.value,
                        "author_model": organ_model_id,
                        "system_key": system_key,
                        "system_view": organ_out.system_view.model_dump(),
                        "system_logic": organ_out.system_logic.model_dump(),
                        "training_sandbox": organ_out.training_sandbox.model_dump(),
                    }
                    if organ_call_ids.get(system_key):
                        organ_content["audit_call_id"] = organ_call_ids[system_key]
                    self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        model=organ_model_id,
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
                    sys_content = {
                        "title": system_title,
                        "summary": verified_summary,
                        "report_date": resolved_date,
                        "system_key": system_key,
                        "has_changes": True,
                        "metrics": {
                            "author_model": deputy_model_id,
                            "reviewed_by_model": chief_model_id,
                            "was_corrected_by_chief": bool(was_corrected),
                            "final_author_model": (
                                chief_model_id if was_corrected else deputy_model_id
                            ),
                            "consilium_stage": consilium_stage_str,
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
            except Exception:
                self.db.rollback()
                self._release_cross_process_lease_safe(cycle_id, lease_owner_id)
                raise
            finally:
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
