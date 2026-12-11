import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid
from sqlalchemy import delete, select, text as sql_text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import (
    ModelReportRepository,
    ReportVersionConflictError,
)
from app.repositories.sprint_repository import WeeklySprintRepository
from app.schemas.consilium import (
    SYSTEM_KEYS,
    SYSTEM_TITLES,
    AegisAgentRole,
    WeeklyFlashMasterOutput,
    WeeklyProMasterOutput,
    ProReferralDecision,
    AthenaClinicalLogEntry,
    ActiveAthenaStrategyContext,
    AthenaSessionState,
    WeeklyConsiliumClientResponse,
    WeeklySprintLifecycleState,
    validate_no_guaranteed_unchanged_claim,
)
from app.schemas.chat import (
    AthenaChatThreadRecord,
    AthenaChatThreadStatus,
    AthenaChatThreadType,
    AthenaHierarchyCategory,
    AthenaHierarchyCategoryNode,
    AthenaHierarchyRecordRef,
    AthenaHierarchyTreeResponse,
    AthenaHierarchyWeekNode,
)
from app.schemas.privacy import PrivacyLevel
from app.schemas.reports import ClientModelReportResponse
from app.services.consilium_prompts import (
    build_weekly_flash_prompt,
    build_weekly_pro_prompt,
    build_athena_system_prompt,
    build_athena_referral_context_block,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
    resolve_gateway_report_model,
)
from app.services.audit_trail_service import (
    AuditContext,
    set_current_audit_context,
    reset_current_audit_context,
)
from app.services.primary_consilium_service import (
    ConsiliumError,
    ConsiliumCycleNotFoundError,
    ConsiliumContextMissingError,
    ConsiliumQualityRejectionError,
    ConsiliumConcurrencyConflictError,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PREPARATORY_OCR_REPORT_TYPE,
    PREPARATORY_ECG_REPORT_TYPE,
)


class ConsiliumCycleInactiveError(ConsiliumError):
    """
    Stage 8B.1: Raised when an in-flight or background Consilium attempts to commit
    state onto a cycle that has transitioned out of 'active' (e.g. closed/completed
    due to Neo reassessment start). Subclasses ConsiliumError.
    """


ATHENA_CLINICAL_LOG_REPORT_TYPE = "athena_clinical_log"
ATHENA_CHAT_HISTORY_REPORT_TYPE = "athena_chat_history"
ATHENA_CHAT_THREADS_REPORT_TYPE = "athena_chat_threads"
ATHENA_ACTIVE_STRATEGY_REPORT_TYPE = "athena_active_strategy"
WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE = "weekly_deputy_internal"
WEEKLY_CHIEF_INTERNAL_REPORT_TYPE = "weekly_chief_physician_internal"
WEEKLY_OVERALL_CLIENT_REPORT_TYPE = "weekly_user_overall_report"
REFERRAL_LIFECYCLE_STATE_REPORT_TYPE = "referral_lifecycle_state"
REFERRAL_REMINDER_INTERVAL_HOURS: int = 168
REFERRAL_WRAPUP_DEDUP_WINDOW_HOURS: int = 144

WEEKLY_CONSILIUM_LOCK_TTL_SECONDS: int = 120
WEEKLY_CONSILIUM_LOCK_HEARTBEAT_SECONDS: float = 15.0
WEEKLY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE: str = "weekly_consilium_in_flight_lock"
WEEKLY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE: str = "weekly_consilium_execution_log"
CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE: str = "cycle_consilium_coordination_lock"
ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE: str = "athena_schedule_anchor"
WEEKLY_SPRINT_HOURS: int = 168
WEEKLY_DEPUTY_MAX_OUTPUT_TOKENS: int = 65536
WEEKLY_CHIEF_MAX_OUTPUT_TOKENS: int = 32768


class ConsiliumSprintConflictError(ConsiliumConcurrencyConflictError):
    pass


class AthenaChatArchivedError(ConsiliumError):
    """
    Raised when attempting to append a new message to an Athena chat thread
    whose status is ARCHIVED_READ_ONLY.
    """
    def __init__(self, message: str, *, cycle_id: str, chat_id: str):
        super().__init__(message)
        self.cycle_id = cycle_id
        self.chat_id = chat_id
        self.status_code = 409


class WeeklyConsiliumService:
    """
    Server-side orchestrator for the Weekly Medical Consilium (Stage 3.3):
    Strictly executes: Gemini Flash (Deputy Chief Physician) -> Gemini Pro (Chief Physician).
    - Never calls the 8 Flash-Lite organ specialists, Vision OCR/ECG, or Anamnesis M1.
    - Reads previous internal conclusions, active strategy, 7-day Athena diary, and new vitals.
    - Generates 8 dated user-facing Atlas system updates (with friendly messages when no new info is present)
      and a separate weekly overall report for the Client Vault.
    - Persists the updated active Athena strategy linked to cycle_id, sprint_id, and version,
      ensuring subsequent Athena interactions always refresh their system instruction without
      losing chat history.
    - Protected by distributed SQLite execution lease, heartbeat renewal, and fencing.
    """

    _default_weekly_locks: Dict[str, asyncio.Lock] = {}

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        lock_registry: Optional[Dict[str, asyncio.Lock]] = None,
        lease_ttl_seconds: int = WEEKLY_CONSILIUM_LOCK_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = WEEKLY_CONSILIUM_LOCK_HEARTBEAT_SECONDS,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.cycle_repo = MedicalCycleRepository(db)
        self.sprint_repo = WeeklySprintRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.measurement_repo = HealthMeasurementRepository(db)
        self._weekly_locks = lock_registry if lock_registry is not None else self._default_weekly_locks
        self.lease_ttl_seconds = max(1, int(lease_ttl_seconds))
        self.lease_heartbeat_interval_seconds = max(0.001, float(lease_heartbeat_interval_seconds))

    def _get_weekly_lock(self, cycle_id: str) -> asyncio.Lock:
        if cycle_id not in self._weekly_locks:
            self._weekly_locks[cycle_id] = asyncio.Lock()
        return self._weekly_locks[cycle_id]

    def _now_utc(self) -> datetime:
        dt = self.now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _coordination_lock_id(cycle_id: str) -> str:
        return f"lock_consilium_coord_{cycle_id}"[:64]

    @staticmethod
    def _lock_report_id(cycle_id: str) -> str:
        return f"lock_weekly_{cycle_id}"[:64]

    def _fetch_fresh_lock_row(self, cycle_id: str) -> Optional[ModelReport]:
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
        Checks both the cycle coordination lock and weekly-specific lock.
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
            expires_dt = self._parse_iso_datetime_utc(stale_expires_iso)
            if expires_dt is not None and expires_dt <= now_dt and stale_owner_id and stale_expires_iso:
                all_cycle_lock_ids = [
                    coord_id,
                    lock_id,
                    f"lock_primary_{cycle_id}"[:64],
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
            expires_dt = self._parse_iso_datetime_utc(stale_expires_iso)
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
            exp = self._parse_iso_datetime_utc((fresh_coord.content or {}).get("expires_at_utc"))
            if exp is not None and exp > now_dt:
                return fresh_coord

        fresh_lock = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        if fresh_lock is not None:
            exp = self._parse_iso_datetime_utc((fresh_lock.content or {}).get("expires_at_utc"))
            if exp is not None and exp > now_dt:
                return fresh_lock

        return None

    def _acquire_cross_process_lease(
        self, cycle_id: str, idempotency_key: Optional[str] = None
    ) -> str:
        """
        Acquires an atomic database-level execution lease backed by the SQLite PRIMARY KEY
        constraint on `model_reports.report_id` for both the master cycle coordination lock
        (`report_id = lock_consilium_coord_{cycle_id}`) and weekly-specific lock
        (`report_id = lock_weekly_{cycle_id}`).
        Guarantees zero cross-consilium race conditions with Primary Consilium.
        """
        active_lock = self._get_active_in_flight_lock(cycle_id)
        if active_lock is not None:
            lock_content = active_lock.content or {}
            consilium_type = lock_content.get("consilium_type", "weekly")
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
        lease_owner_id = f"lease_weekly_{uuid.uuid4().hex}"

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
                    "consilium_type": "weekly",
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
                report_type=WEEKLY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "lease_owner_id": lease_owner_id,
                    "consilium_type": "weekly",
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
                f"Weekly Consilium for cycle '{cycle_id}' is currently in progress."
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
        Verifies ownership and atomically deletes the SQLite execution lease (both coordination
        and weekly-specific lock rows) inside an UNCOMMITTED transaction before persisting reports.
        If another worker stole the lease (e.g. heartbeat stalled > TTL), rowcount is 0,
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
                f"Cannot commit Weekly Consilium for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner."
            )

    def _release_cross_process_lease_safe(self, cycle_id: str, lease_owner_id: str) -> None:
        """
        Safely deletes the SQLite execution lease on execution failure or abnormal termination.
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


    def is_weekly_consilium_completed(self, cycle_id: str, sprint_number: int) -> bool:
        """Checks if Weekly Consilium Step A is completed and valid for sprint_number."""
        sprint_id = f"sprint_{cycle_id}_w{sprint_number}"
        return self.recover_completed_response(cycle_id, sprint_id=sprint_id) is not None

    def recover_completed_response(
        self, cycle_id: str, sprint_id: Optional[str] = None
    ) -> Optional[WeeklyConsiliumClientResponse]:
        """
        Recovers existing client-facing Weekly Consilium reports directly from storage.
        Guarantees zero duplicate Gemini API calls on client retries or reconnections.
        """
        if sprint_id is not None and sprint_id.strip():
            clean_sprint = sprint_id.strip()
            existing_sprint = self.sprint_repo.get(clean_sprint)
            if existing_sprint is not None and existing_sprint.cycle_id != cycle_id:
                raise ConsiliumSprintConflictError(
                    f"Sprint '{clean_sprint}' belongs to cycle '{existing_sprint.cycle_id}', not '{cycle_id}'."
                )

        overall_reports = self.report_repo.list_client_facing(
            cycle_id=cycle_id,
            report_type=WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
        )
        if not overall_reports:
            return None

        target_report: Optional[ModelReport] = None
        if sprint_id is not None and sprint_id.strip():
            clean_sprint = sprint_id.strip()
            for r in overall_reports:
                if r.sprint_id == clean_sprint:
                    target_report = r
                    break
            if target_report is None:
                return None
        else:
            target_report = overall_reports[0]

        overall_validated = ClientModelReportResponse.model_validate(target_report)
        content = target_report.content or {}
        report_date = str(content.get("report_date") or self._now_utc().strftime("%Y-%m-%d"))
        metrics = content.get("metrics") or {}
        resolved_sprint_number = int(metrics.get("sprint_number", 1))
        resolved_sprint_id = target_report.sprint_id or f"sprint_{cycle_id}_w{resolved_sprint_number}"

        expected_sprint_id = target_report.sprint_id or resolved_sprint_id
        system_reports: Dict[str, ClientModelReportResponse] = {}
        for sys_key in SYSTEM_KEYS:
            sys_reps = self.report_repo.list_client_facing(
                cycle_id=cycle_id,
                report_type=f"system_user_report_{sys_key}",
            )
            matching_rep = None
            for s in sys_reps:
                if s.sprint_id == expected_sprint_id:
                    matching_rep = s
                    break
            if matching_rep is not None:
                system_reports[sys_key] = ClientModelReportResponse.model_validate(matching_rep)

        if len(system_reports) != len(SYSTEM_KEYS):
            return None

        return WeeklyConsiliumClientResponse(
            cycle_id=cycle_id,
            sprint_id=resolved_sprint_id,
            sprint_number=resolved_sprint_number,
            report_date=report_date,
            overall_report=overall_validated,
            system_reports=system_reports,
        )

    def record_schedule_anchor(
        self,
        cycle_id: str,
        anchor_dt: Optional[datetime] = None,
        source: str = "first_daily_question",
        sprint_id: Optional[str] = None,
        commit: bool = True,
    ) -> ModelReport:
        """
        Persists authoritative schedule anchor for cycle_id.
        Represents the first confirmed meaningful daily question/message of Athena after Primary Consilium.
        If an anchor report already exists for this cycle, returns the initial confirmed record T0 without creating a new version.
        """
        if not self.cycle_repo.get(cycle_id):
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        existing_anchors = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
        )
        if existing_anchors:
            return min(
                existing_anchors,
                key=lambda r: (r.version, r.created_at or datetime.min.replace(tzinfo=timezone.utc)),
            )

        effective_dt = anchor_dt or self._now_utc()
        if effective_dt.tzinfo is None:
            effective_dt = effective_dt.replace(tzinfo=timezone.utc)
        else:
            effective_dt = effective_dt.astimezone(timezone.utc)

        try:
            return self.report_repo.create_next_version(
                cycle_id=cycle_id,
                sprint_id=sprint_id,
                model=resolve_gateway_report_model(
                    self.gateway,
                    GeminiModelRole.FLASH,
                    GeminiClinicalTask.ATHENA_GREETING,
                ),
                report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "agent_role": AegisAgentRole.ATHENA_CURATOR.value,
                    "anchor_timestamp_utc": effective_dt.isoformat(),
                    "source": source,
                    "created_at_utc": self._now_utc().isoformat(),
                },
                expected_version=1,
                max_retries=0,
                commit=commit,
            )
        except (ReportVersionConflictError, IntegrityError, OperationalError):
            if not commit:
                raise
            self.db.rollback()
            self.db.expire_all()
            existing_anchors = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
            )
            if existing_anchors:
                return min(
                    existing_anchors,
                    key=lambda r: (r.version, r.created_at or datetime.min.replace(tzinfo=timezone.utc)),
                )
            raise

    def find_schedule_anchor_timestamp(self, cycle_id: str) -> Optional[datetime]:
        """
        Locates the confirmed anchor UTC timestamp for the cycle's 168-hour weekly schedule grid.
        Defined as the first confirmed meaningful daily question/message of Athena after Primary Consilium.

        Rules:
        1. Exclusively uses 'athena_schedule_anchor' server-only report (single source of truth).
        2. Uses the initial confirmed record T0 (version 1 / earliest), never latest version.
        3. Never falls back on user text strings [Daily Pulse] / [Daily Question] or clinical logs.
        4. If none found, returns None (never guesses the start date).
        """
        anchor_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
        )
        if anchor_reports:
            sorted_anchors = sorted(
                anchor_reports,
                key=lambda r: (r.version, r.created_at or datetime.min.replace(tzinfo=timezone.utc)),
            )
            for r in sorted_anchors:
                content = r.content or {}
                raw_ts = content.get("anchor_timestamp_utc")
                dt = self._parse_iso_datetime_utc(raw_ts)
                if dt is not None:
                    return dt

        return None

    def get_authoritative_calendar_schedule(
        self, cycle_id: str, as_of: Optional[datetime] = None
    ) -> Tuple[Optional[int], Optional[int], Optional[datetime]]:
        """
        Calculates authoritative calendar schedule from persisted Athena schedule anchor T0:
        - current_calendar_week: N = max(1, int(hours_elapsed // 168) + 1)
        - current_calendar_day: 1..7 within week N: min(7, max(1, int((hours_elapsed % 168) // 24) + 1))
        - next_weekly_boundary_dt: anchor_dt + N * 168 hours
        If anchor_dt is not found (prior to first post-Primary question), returns (None, None, None).
        """
        anchor_dt = self.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            return (None, None, None)

        effective_dt = as_of or self._now_utc()
        if effective_dt.tzinfo is None:
            effective_dt = effective_dt.replace(tzinfo=timezone.utc)
        else:
            effective_dt = effective_dt.astimezone(timezone.utc)

        if effective_dt < anchor_dt:
            return (1, 1, anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS))

        hours_elapsed = (effective_dt - anchor_dt).total_seconds() / 3600.0
        week_n = max(1, int(hours_elapsed // WEEKLY_SPRINT_HOURS) + 1)
        hours_in_week = hours_elapsed % WEEKLY_SPRINT_HOURS
        day_n = min(7, max(1, int(hours_in_week // 24) + 1))
        next_boundary = anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS * week_n)

        return (week_n, day_n, next_boundary)

    def get_weekly_sprint_lifecycle_state(
        self, cycle_id: str
    ) -> WeeklySprintLifecycleState:
        """
        Calculates authoritative server lifecycle state for weekly sprints in an active cycle
        based on fixed 168-hour periods anchored at Athena's first confirmed daily question.
        - Point of reference (anchor): first confirmed daily question/message of Athena after Primary Consilium.
        - Fixed 168-hour grid: period N boundary = anchor_dt + N * 168h.
        - Early requests before 168h boundary are rejected (can_start_next_sprint=False).
        - Late execution does NOT shift subsequent schedule boundaries.
        - Patient answer count does not determine or delay the schedule.
        - If anchor event does not exist, refuses to guess start date (can_start_next_sprint=False).
        """
        from app.services.primary_consilium_service import PrimaryConsiliumService

        primary_service = PrimaryConsiliumService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        if not primary_service.is_primary_consilium_completed(cycle_id):
            return WeeklySprintLifecycleState(
                current_weekly_sprint_id=None,
                weekly_sprint_number=None,
                is_weekly_consilium_completed=False,
                can_start_next_sprint=False,
                next_sprint_id=None,
                current_calendar_week=None,
                current_calendar_day=None,
            )

        anchor_dt = self.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            # Anchor not established yet -> schedule cannot start.
            # Do NOT guess start date.
            return WeeklySprintLifecycleState(
                current_weekly_sprint_id=None,
                weekly_sprint_number=None,
                is_weekly_consilium_completed=False,
                can_start_next_sprint=False,
                next_sprint_id=None,
                current_calendar_week=None,
                current_calendar_day=None,
            )

        now_dt = self._now_utc()
        cal_week, cal_day, _ = self.get_authoritative_calendar_schedule(cycle_id, as_of=now_dt)
        existing_sprints = self.sprint_repo.list_by_cycle(cycle_id)

        # Inspect completed sprints with valid recovered reports
        completed_numbers = set()
        for s in existing_sprints:
            if s.status == "completed":
                rec = self.recover_completed_response(cycle_id, sprint_id=s.sprint_id)
                if rec is not None:
                    completed_numbers.add(s.sprint_number)

        # Next sprint in sequence
        next_num = 1
        while next_num in completed_numbers:
            next_num += 1

        # Fixed 168-hour schedule from initial anchor_dt:
        # Period N boundary = anchor_dt + N * 168 hours
        target_boundary_dt = anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS * next_num)
        has_boundary_elapsed = (now_dt >= target_boundary_dt)
        target_next_sprint_id = f"sprint_{cycle_id}_w{next_num}"[:64]

        active_sprint = self.sprint_repo.get_active_for_cycle(cycle_id)

        # Determine effective next sprint ID: if an active sprint for next_num exists, use it
        if active_sprint is not None and active_sprint.sprint_number == next_num:
            effective_next_sprint_id = active_sprint.sprint_id
        else:
            effective_next_sprint_id = target_next_sprint_id

        # Case 1: No completed sprints yet (Week 1)
        if not completed_numbers:
            return WeeklySprintLifecycleState(
                current_weekly_sprint_id=active_sprint.sprint_id if active_sprint else None,
                weekly_sprint_number=active_sprint.sprint_number if active_sprint else None,
                is_weekly_consilium_completed=False,
                can_start_next_sprint=has_boundary_elapsed,
                next_sprint_id=effective_next_sprint_id if has_boundary_elapsed else None,
                current_calendar_week=cal_week,
                current_calendar_day=cal_day,
            )

        # Case 2: One or more sprints have completed (Week 2+)
        if active_sprint is not None and active_sprint.sprint_number == next_num:
            return WeeklySprintLifecycleState(
                current_weekly_sprint_id=active_sprint.sprint_id,
                weekly_sprint_number=active_sprint.sprint_number,
                is_weekly_consilium_completed=False,
                can_start_next_sprint=has_boundary_elapsed,
                next_sprint_id=active_sprint.sprint_id if has_boundary_elapsed else None,
                current_calendar_week=cal_week,
                current_calendar_day=cal_day,
            )

        latest_completed_num = max(completed_numbers)
        latest_completed_id = f"sprint_{cycle_id}_w{latest_completed_num}"[:64]
        for s in existing_sprints:
            if s.sprint_number == latest_completed_num:
                latest_completed_id = s.sprint_id
                break

        return WeeklySprintLifecycleState(
            current_weekly_sprint_id=latest_completed_id,
            weekly_sprint_number=latest_completed_num,
            is_weekly_consilium_completed=True,
            can_start_next_sprint=has_boundary_elapsed,
            next_sprint_id=effective_next_sprint_id if has_boundary_elapsed else None,
            current_calendar_week=cal_week,
            current_calendar_day=cal_day,
        )

    # ==========================================================================
    # STAGE 8A.1 / 8A.2 — REFERRAL LIFECYCLE STATE MANAGEMENT (SERVER-ONLY)
    # ==========================================================================

    def _get_latest_referral_lifecycle_report(self, cycle_id: str) -> Optional[ModelReport]:
        """
        Deterministically returns the highest-version SERVER_ONLY referral_lifecycle_state
        row for cycle_id, regardless of repository list ordering.
        """
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
        )
        if not reports:
            return None
        return max(reports, key=lambda r: (int(r.version or 0), r.created_at or datetime.min.replace(tzinfo=timezone.utc)))

    def get_referral_lifecycle_state(self, cycle_id: str) -> Optional[Dict[str, Any]]:
        """
        Retrieves the latest referral lifecycle state for cycle_id if one exists,
        or None if no referral has been recorded for this cycle.
        """
        latest = self._get_latest_referral_lifecycle_report(cycle_id)
        if latest is None or not latest.content:
            return None
        return dict(latest.content)

    def needs_referral_document_generation(self, cycle_id: str) -> bool:
        """
        Returns True when the cycle has an active referral that requires server-side
        Flash -> Pro document generation (either initial document missing/unverified,
        or a concrete updated sprint decision pending a new document version).
        """
        state = self.get_referral_lifecycle_state(cycle_id)
        if not state:
            return False
        status_val = state.get("status")
        if status_val not in ("generating_document", "document_ready"):
            return False

        doc_id = state.get("document_report_id")
        doc_exists = bool(
            doc_id
            and (doc_row := self.report_repo.get(str(doc_id))) is not None
            and doc_row.cycle_id == cycle_id
            and doc_row.privacy_level == PrivacyLevel.CLIENT_FACING.value
        )
        if not doc_exists:
            return True

        pending_sprint = state.get("pending_document_sprint_id")
        generated_sprint = state.get("generated_for_sprint_id")
        if pending_sprint and pending_sprint != generated_sprint:
            return True
        return False

    def get_referral_state_for_athena(self, cycle_id: str) -> Dict[str, Any]:
        """
        Stage 8A.2 (Athena Compatibility Preparation for Stage 8A.4):
        Computes authoritative server-side referral & document readiness state so Athena
        can unambiguously distinguish:
        - 'none': no referral recorded
        - 'referral_accepted_generating_document': referral accepted, document is being created
        - 'document_ready': verified client-facing referral_doctor_document is ready in Vault
        - 'generation_temporarily_failed': referral accepted, latest document generation failed / retrying
        - 'visit_confirmed': patient confirmed completed clinician visit
        """
        state = self.get_referral_lifecycle_state(cycle_id)
        if not state:
            return {
                "has_active_referral": False,
                "lifecycle_status": "none",
                "athena_document_state": "none",
                "document_generation_state": "none",
                "document_report_id": None,
                "referral_id": None,
                "urgency": None,
                "target_specialties": [],
            }

        status_val = str(state.get("status") or "none")
        gen_state = str(state.get("document_generation_state") or "")
        raw_doc_id = state.get("document_report_id")
        verified_doc_id: Optional[str] = None
        if raw_doc_id:
            doc_row = self.report_repo.get(str(raw_doc_id))
            if (
                doc_row is not None
                and doc_row.cycle_id == cycle_id
                and doc_row.privacy_level == PrivacyLevel.CLIENT_FACING.value
            ):
                verified_doc_id = doc_row.report_id

        if status_val == "visit_confirmed":
            return {
                "has_active_referral": False,
                "lifecycle_status": "visit_confirmed",
                "athena_document_state": "visit_confirmed",
                "document_generation_state": "ready" if verified_doc_id else "none",
                "document_report_id": verified_doc_id,
                "referral_id": state.get("referral_id"),
                "urgency": state.get("urgency"),
                "target_specialties": list(state.get("target_specialties") or []),
                "clinical_reason_for_referral": state.get("clinical_reason_for_referral"),
                "observed_syndromes_or_trends": list(state.get("observed_syndromes_or_trends") or []),
                "recommended_workup_for_doctor_discussion": list(
                    state.get("recommended_workup_for_doctor_discussion") or []
                ),
                "sprint_id": state.get("sprint_id"),
                "sprint_number": state.get("sprint_number"),
                "origin_sprint_number": state.get("origin_sprint_number") or state.get("sprint_number"),
                "created_at_utc": state.get("created_at_utc"),
                "decision_date_utc": state.get("decision_date_utc"),
                "last_reminder_at_utc": state.get("last_reminder_at_utc"),
                "reminder_count": int(state.get("reminder_count") or 0),
                "covered_up_to_interval": int(state.get("covered_up_to_interval") or 0),
                "visit_confirmed_at_utc": state.get("visit_confirmed_at_utc"),
                "visit_confirmation_turn_id": state.get("visit_confirmation_turn_id"),
                "visit_confirmation_note": state.get("visit_confirmation_note"),
            }

        is_failed = gen_state in ("retryable_failure", "terminal_failure")
        effective_lifecycle_status = (
            "document_ready"
            if (status_val == "document_ready" and verified_doc_id is not None)
            else "generating_document"
        )

        if is_failed:
            athena_doc_state = "generation_temporarily_failed"
            client_gen_state = "temporarily_failed"
        elif verified_doc_id is not None and not state.get("pending_document_sprint_id"):
            athena_doc_state = "document_ready"
            client_gen_state = "ready"
        elif verified_doc_id is not None and state.get("pending_document_sprint_id"):
            # Previously ready document remains accessible while a newer version is generating
            athena_doc_state = "document_ready"
            client_gen_state = "generating"
        else:
            athena_doc_state = "referral_accepted_generating_document"
            client_gen_state = "generating"

        return {
            "has_active_referral": status_val in ("generating_document", "document_ready"),
            "lifecycle_status": effective_lifecycle_status,
            "athena_document_state": athena_doc_state,
            "document_generation_state": client_gen_state,
            "document_report_id": verified_doc_id,
            "referral_id": state.get("referral_id"),
            "urgency": state.get("urgency"),
            "target_specialties": list(state.get("target_specialties") or []),
            "clinical_reason_for_referral": state.get("clinical_reason_for_referral"),
            "observed_syndromes_or_trends": list(state.get("observed_syndromes_or_trends") or []),
            "recommended_workup_for_doctor_discussion": list(
                state.get("recommended_workup_for_doctor_discussion") or []
            ),
            "sprint_id": state.get("sprint_id"),
            "sprint_number": state.get("sprint_number"),
            "origin_sprint_number": state.get("origin_sprint_number") or state.get("sprint_number"),
            "created_at_utc": state.get("created_at_utc"),
            "decision_date_utc": state.get("decision_date_utc"),
            "last_reminder_at_utc": state.get("last_reminder_at_utc"),
            "reminder_count": int(state.get("reminder_count") or 0),
            "covered_up_to_interval": int(state.get("covered_up_to_interval") or 0),
            "initial_wrapup_notified_at_utc": state.get("initial_wrapup_notified_at_utc"),
            "last_weekly_wrapup_referral_at_utc": state.get("last_weekly_wrapup_referral_at_utc"),
            "last_weekly_wrapup_sprint_number": state.get("last_weekly_wrapup_sprint_number"),
            "last_generation_error_type": state.get("last_generation_error_type"),
            "last_generation_failed_at_utc": state.get("last_generation_failed_at_utc"),
        }

    def should_include_referral_in_weekly_wrapup(
        self,
        cycle_id: str,
        sprint_number: int,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Stage 8A.4: Determines whether Athena's Weekly Summary (Step C) should include
        the active Referral announcement/follow-up and which 168-hour interval (if any)
        it covers so Weekly Summary and standalone 168-hour reminders never duplicate
        each other in the same period.
        """
        cycle = self.cycle_repo.get(cycle_id)
        ref_state = self.get_referral_state_for_athena(cycle_id)
        if cycle is None or cycle.status != "active" or not ref_state.get("has_active_referral"):
            return {
                "include_referral": False,
                "reason": "no_active_referral",
                "covers_interval": None,
                "referral_state": ref_state,
            }

        now_dt = as_of or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)

        anchor_dt = self._parse_iso_datetime_utc(ref_state.get("created_at_utc")) or now_dt
        elapsed_hours = max(0.0, (now_dt - anchor_dt).total_seconds() / 3600.0)
        completed_intervals = int(elapsed_hours // REFERRAL_REMINDER_INTERVAL_HOURS)
        covered_up_to = int(ref_state.get("covered_up_to_interval") or 0)
        initial_notified = ref_state.get("initial_wrapup_notified_at_utc")

        # Initial announcement in the Weekly Summary for a newly issued referral
        if not initial_notified and int(ref_state.get("reminder_count") or 0) == 0:
            return {
                "include_referral": True,
                "mode": "initial_announcement",
                "covers_interval": completed_intervals if completed_intervals >= 1 else None,
                "referral_state": ref_state,
            }

        # Subsequent Weekly Summary while referral remains active:
        # Check if a standalone reminder or prior wrap-up was sent very recently
        last_rem_dt = self._parse_iso_datetime_utc(ref_state.get("last_reminder_at_utc"))
        last_wrap_dt = self._parse_iso_datetime_utc(ref_state.get("last_weekly_wrapup_referral_at_utc"))
        latest_notif_dt: Optional[datetime] = None
        for dt_cand in (last_rem_dt, last_wrap_dt):
            if dt_cand is not None and (latest_notif_dt is None or dt_cand > latest_notif_dt):
                latest_notif_dt = dt_cand

        if latest_notif_dt is not None:
            hours_since_last = (now_dt - latest_notif_dt).total_seconds() / 3600.0
            if hours_since_last < REFERRAL_WRAPUP_DEDUP_WINDOW_HOURS:
                return {
                    "include_referral": False,
                    "reason": "recent_referral_notification_already_sent",
                    "covers_interval": None,
                    "referral_state": ref_state,
                }

        if completed_intervals >= 1:
            candidate_interval = completed_intervals
        elif elapsed_hours >= REFERRAL_WRAPUP_DEDUP_WINDOW_HOURS:
            candidate_interval = 1
        else:
            return {
                "include_referral": False,
                "reason": "within_initial_interval_before_168h",
                "covers_interval": None,
                "referral_state": ref_state,
            }

        if candidate_interval <= covered_up_to:
            return {
                "include_referral": False,
                "reason": "interval_already_covered",
                "covers_interval": None,
                "referral_state": ref_state,
            }

        return {
            "include_referral": True,
            "mode": "periodic_followup",
            "covers_interval": candidate_interval,
            "referral_state": ref_state,
        }

    def record_weekly_wrapup_referral_delivery(
        self,
        *,
        cycle_id: str,
        referral_id: str,
        sprint_number: int,
        message_id: str,
        covers_interval: Optional[int],
        sent_at_utc: Optional[str] = None,
        commit: bool = True,
    ) -> Optional[ModelReport]:
        """
        Records on the latest `referral_lifecycle_state` version that Athena's Weekly
        Summary communicated the active referral, advancing `covered_up_to_interval`
        when covering a completed 168-hour period WITHOUT resetting `created_at_utc`.
        """
        latest = self._get_latest_referral_lifecycle_report(cycle_id)
        if latest is None or not latest.content:
            return None
        prior = dict(latest.content)
        if prior.get("referral_id") != referral_id:
            return None
        if prior.get("status") not in ("generating_document", "document_ready"):
            return None

        eff_iso = sent_at_utc or self._now_utc().isoformat()
        updated = dict(prior)
        if not updated.get("initial_wrapup_notified_at_utc"):
            updated["initial_wrapup_notified_at_utc"] = eff_iso
        updated["last_weekly_wrapup_referral_at_utc"] = eff_iso
        updated["last_weekly_wrapup_sprint_number"] = sprint_number
        updated["last_weekly_wrapup_message_id"] = message_id
        if covers_interval is not None and covers_interval >= 1:
            prior_cov = int(updated.get("covered_up_to_interval") or 0)
            updated["covered_up_to_interval"] = max(prior_cov, int(covers_interval))
        updated["updated_at_utc"] = eff_iso

        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=latest.sprint_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.PRO,
                GeminiClinicalTask.WEEKLY_CHIEF,
            ),
            report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=updated,
            commit=commit,
        )

    def get_referral_followup_reminder_schedule(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Stage 8A.4: Deterministically computes from server state whether a 168-hour
        referral follow-up reminder is eligible and currently due for `cycle_id`.
        Enforces:
        - Cycle must exist and have status == 'active';
        - Latest referral_lifecycle_state must be active ('generating_document' or 'document_ready');
        - Never due before 168 hours from `created_at_utc`;
        - At most one reminder per completed 168-hour interval;
        - Never duplicates a period already covered by Athena's Weekly Summary;
        - Never fires sooner than 168 hours after a prior periodic reminder/wrap-up follow-up.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if cycle is None or cycle.status != "active":
            return {
                "eligible": False,
                "is_due": False,
                "reason": "cycle_not_active",
            }

        state = self.get_referral_lifecycle_state(cycle_id)
        if not state:
            return {
                "eligible": False,
                "is_due": False,
                "reason": "no_referral",
            }

        status_val = str(state.get("status") or "none")
        if status_val not in ("generating_document", "document_ready"):
            return {
                "eligible": False,
                "is_due": False,
                "reason": f"referral_status_{status_val}",
                "referral_id": state.get("referral_id"),
            }

        now_dt = as_of or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)

        anchor_dt = self._parse_iso_datetime_utc(state.get("created_at_utc"))
        if anchor_dt is None:
            return {
                "eligible": False,
                "is_due": False,
                "reason": "missing_created_at_anchor",
            }

        covered_up_to = int(state.get("covered_up_to_interval") or 0)
        reminder_count = int(state.get("reminder_count") or 0)
        next_interval_floor = covered_up_to + 1

        due_dt = anchor_dt + timedelta(hours=REFERRAL_REMINDER_INTERVAL_HOURS * next_interval_floor)

        last_rem_dt = self._parse_iso_datetime_utc(state.get("last_reminder_at_utc"))
        if last_rem_dt is not None:
            cand_dt = last_rem_dt + timedelta(hours=REFERRAL_REMINDER_INTERVAL_HOURS)
            if cand_dt > due_dt:
                due_dt = cand_dt

        # If a periodic Weekly Summary covered an interval >= 1, also respect 168h spacing from it
        if covered_up_to >= 1:
            last_wrap_dt = self._parse_iso_datetime_utc(state.get("last_weekly_wrapup_referral_at_utc"))
            if last_wrap_dt is not None:
                cand_wrap_dt = last_wrap_dt + timedelta(hours=REFERRAL_REMINDER_INTERVAL_HOURS)
                if cand_wrap_dt > due_dt:
                    due_dt = cand_wrap_dt

        is_due = now_dt >= due_dt
        elapsed_hours = max(0.0, (now_dt - anchor_dt).total_seconds() / 3600.0)
        completed_intervals = int(elapsed_hours // REFERRAL_REMINDER_INTERVAL_HOURS)
        target_interval = max(next_interval_floor, completed_intervals) if is_due else next_interval_floor

        return {
            "eligible": True,
            "is_due": is_due,
            "referral_id": state.get("referral_id"),
            "cycle_id": cycle_id,
            "patient_id": cycle.patient_id,
            "target_interval": target_interval,
            "covered_up_to_interval": covered_up_to,
            "reminder_count": reminder_count,
            "due_at_utc": due_dt.isoformat(),
            "created_at_utc": anchor_dt.isoformat(),
        }

    def record_referral_reminder_sent(
        self,
        *,
        cycle_id: str,
        referral_id: str,
        target_interval: int,
        message_id: str,
        sent_at_utc: Optional[str] = None,
        commit: bool = True,
    ) -> Optional[ModelReport]:
        """
        Stage 8A.4: Atomically updates the latest `referral_lifecycle_state` after a
        168-hour follow-up reminder chat message has been persisted.
        Idempotent against duplicate retries or multi-interval catch-up after downtime.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if cycle is None or cycle.status != "active":
            return None

        latest = self._get_latest_referral_lifecycle_report(cycle_id)
        if latest is None or not latest.content:
            return None
        prior = dict(latest.content)
        if prior.get("referral_id") != referral_id:
            return None
        if prior.get("status") not in ("generating_document", "document_ready"):
            return None

        prior_covered = int(prior.get("covered_up_to_interval") or 0)
        if prior_covered >= target_interval or prior.get("last_reminder_message_id") == message_id:
            return latest

        eff_dt = self._parse_iso_datetime_utc(sent_at_utc) or self._now_utc()
        eff_iso = eff_dt.isoformat()
        anchor_dt = self._parse_iso_datetime_utc(prior.get("created_at_utc")) or eff_dt
        completed_now = int(max(0.0, (eff_dt - anchor_dt).total_seconds() / 3600.0) // REFERRAL_REMINDER_INTERVAL_HOURS)

        updated = dict(prior)
        updated["reminder_count"] = int(prior.get("reminder_count") or 0) + 1
        updated["last_reminder_at_utc"] = eff_iso
        updated["last_reminder_message_id"] = message_id
        updated["covered_up_to_interval"] = max(prior_covered, int(target_interval), completed_now)
        updated["updated_at_utc"] = eff_iso

        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=latest.sprint_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.PRO,
                GeminiClinicalTask.WEEKLY_CHIEF,
            ),
            report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=updated,
            commit=commit,
        )

    def confirm_referral_visit(
        self,
        *,
        cycle_id: str,
        turn_id: str,
        confirmed_at_utc: Optional[str] = None,
        context_note: Optional[str] = None,
        commit: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Stage 8A.4: Transitions the latest active `referral_lifecycle_state` to
        `status = 'visit_confirmed'` upon verified structured `COMPLETED_VISIT` event.
        Preserves `document_report_id` and `document_history_report_ids` so Safe history
        remains intact. Never starts Neo or closes the medical cycle.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if cycle is None or cycle.status != "active":
            return None

        latest = self._get_latest_referral_lifecycle_report(cycle_id)
        if latest is None or not latest.content:
            return None
        prior = dict(latest.content)
        current_status = str(prior.get("status") or "none")

        if current_status == "visit_confirmed":
            return prior
        if current_status not in ("generating_document", "document_ready"):
            return None

        eff_iso = confirmed_at_utc or self._now_utc().isoformat()
        history_ids: List[str] = list(prior.get("document_history_report_ids") or [])
        doc_id = prior.get("document_report_id")
        if doc_id and str(doc_id) not in history_ids:
            history_ids.append(str(doc_id))

        updated = dict(prior)
        updated["status"] = "visit_confirmed"
        updated["document_history_report_ids"] = history_ids
        updated["visit_confirmed_at_utc"] = eff_iso
        updated["visit_confirmation_turn_id"] = turn_id
        updated["visit_confirmation_source"] = "patient_self_report_structured_event"
        updated["visit_confirmation_note"] = (
            context_note.strip()
            if (isinstance(context_note, str) and context_note.strip())
            else "Patient self-reported completed in-person clinician visit in Athena chat (not independent clinical verification)."
        )
        updated["updated_at_utc"] = eff_iso

        self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=latest.sprint_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.PRO,
                GeminiClinicalTask.WEEKLY_CHIEF,
            ),
            report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=updated,
            commit=commit,
        )
        return updated

    def record_referral_document_generation_status(
        self,
        cycle_id: str,
        generation_state: str,
        error_type: Optional[str] = None,
        commit: bool = True,
    ) -> Optional[ModelReport]:
        """
        Records non-sensitive document generation progress or transient/terminal error
        metadata in referral_lifecycle_state without corrupting any previously ready
        document link or marking an ungenerated document as ready.
        """
        latest = self._get_latest_referral_lifecycle_report(cycle_id)
        if latest is None or not latest.content:
            return None
        prior = dict(latest.content)
        if prior.get("status") not in ("generating_document", "document_ready"):
            return None

        now_iso = self._now_utc().isoformat()
        updated = dict(prior)
        updated["document_generation_state"] = generation_state
        if generation_state in ("retryable_failure", "terminal_failure"):
            updated["last_generation_error_type"] = error_type or "GenerationError"
            updated["last_generation_failed_at_utc"] = now_iso
        elif generation_state in ("pending", "generating", "ready"):
            updated["last_generation_error_type"] = None
            updated["last_generation_failed_at_utc"] = None
        updated["updated_at_utc"] = now_iso

        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=latest.sprint_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.PRO,
                GeminiClinicalTask.WEEKLY_CHIEF,
            ),
            report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=updated,
            commit=commit,
        )

    def save_referral_lifecycle_state(
        self,
        cycle_id: str,
        patient_id: str,
        sprint_id: str,
        sprint_number: int,
        decision: ProReferralDecision,
        commit: bool = True,
    ) -> Optional[ModelReport]:
        """
        Public persistence helper for referral lifecycle state.
        Executes within existing transaction or commits independently if requested.
        """
        rep = self._persist_referral_decision_uncommitted(
            cycle_id=cycle_id,
            patient_id=patient_id,
            sprint_id=sprint_id,
            sprint_number=sprint_number,
            decision=decision,
        )
        if commit and rep is not None:
            self.db.commit()
        return rep

    def _persist_referral_decision_uncommitted(
        self,
        cycle_id: str,
        patient_id: str,
        sprint_id: str,
        sprint_number: int,
        decision: ProReferralDecision,
    ) -> Optional[ModelReport]:
        """
        Persists or updates the SERVER_ONLY referral_lifecycle_state for cycle_id.
        Rules:
        - If decision.recommended is False: does not alter active referral, returns None.
        - If this exact sprint_id already recorded this referral version: skips duplicate.
        - Inspects the single latest referral_lifecycle_state version:
          * If latest status is active ('generating_document' or 'document_ready'):
            updates it by creating the next version, preserving referral_id, created_at_utc,
            existing document_report_id, and document_history_report_ids. Only schedules a
            new document version (pending_document_sprint_id) if no ready document exists yet
            or if the new decision introduces substantive clinical updates.
          * If no referral exists or latest status is 'visit_confirmed':
            provisions a new referral with a fresh UUID, status='generating_document'.
        """
        if not decision.recommended:
            return None

        # Ensure sprint row exists to satisfy foreign key constraint on model_reports.sprint_id
        if sprint_id and self.sprint_repo.get(sprint_id) is None:
            self.sprint_repo.create(
                sprint_id=sprint_id,
                cycle_id=cycle_id,
                sprint_number=sprint_number,
                status="active",
                commit=False,
            )

        now_iso = self._now_utc().isoformat()
        latest_report = self._get_latest_referral_lifecycle_report(cycle_id)

        active_report: Optional[ModelReport] = None
        if latest_report is not None:
            latest_content = latest_report.content or {}
            if latest_content.get("status") in ("generating_document", "document_ready"):
                active_report = latest_report

        if active_report is not None:
            prior_content = dict(active_report.content or {})
            # Avoid duplicate version if already recorded for this exact sprint
            if prior_content.get("sprint_id") == sprint_id:
                return active_report

            referral_id = prior_content.get("referral_id") or str(uuid.uuid4())
            created_at_utc = prior_content.get("created_at_utc") or now_iso
            existing_doc_id = prior_content.get("document_report_id")
            existing_raw_doc_id = prior_content.get("raw_document_report_id")
            existing_doc_ready_at = prior_content.get("document_ready_at_utc")
            existing_generated_sprint = prior_content.get("generated_for_sprint_id")
            existing_history_ids = list(prior_content.get("document_history_report_ids") or [])
            if existing_doc_id and existing_doc_id not in existing_history_ids:
                existing_history_ids.append(existing_doc_id)

            # Verify whether existing_doc_id actually points to a persisted CLIENT_FACING document
            doc_verified = bool(
                existing_doc_id
                and (doc_row := self.report_repo.get(str(existing_doc_id))) is not None
                and doc_row.cycle_id == cycle_id
                and doc_row.privacy_level == PrivacyLevel.CLIENT_FACING.value
            )
            if not doc_verified:
                existing_doc_id = None
                existing_doc_ready_at = None

            current_status = "document_ready" if doc_verified else "generating_document"
            last_reminder_at = prior_content.get("last_reminder_at_utc")
            reminder_count = int(prior_content.get("reminder_count", 0))

            # Merge target specialties preserving order and uniqueness
            prior_specs = list(prior_content.get("target_specialties") or [])
            merged_specs: List[str] = list(prior_specs)
            for s in decision.target_specialties:
                if s not in merged_specs:
                    merged_specs.append(s)

            # Combine or upgrade urgency
            prior_urgency = prior_content.get("urgency", "routine")
            effective_urgency = "priority" if ("priority" in (prior_urgency, decision.urgency)) else decision.urgency

            # Merge observed syndromes and workup recommendations
            prior_trends = list(prior_content.get("observed_syndromes_or_trends") or [])
            merged_trends: List[str] = list(prior_trends)
            for t in decision.observed_syndromes_or_trends:
                if t not in merged_trends:
                    merged_trends.append(t)

            prior_workup = list(prior_content.get("recommended_workup_for_doctor_discussion") or [])
            merged_workup: List[str] = list(prior_workup)
            for w in decision.recommended_workup_for_doctor_discussion:
                if w not in merged_workup:
                    merged_workup.append(w)

            prior_reason = str(prior_content.get("clinical_reason_for_referral") or "").strip()
            new_reason = str(decision.clinical_reason_for_referral or "").strip()
            effective_reason = new_reason or prior_reason

            has_substantive_update = (
                merged_specs != prior_specs
                or effective_urgency != prior_urgency
                or merged_trends != prior_trends
                or merged_workup != prior_workup
                or (bool(new_reason) and new_reason != prior_reason)
            )

            if not doc_verified or has_substantive_update:
                pending_doc_sprint: Optional[str] = sprint_id
                doc_gen_state = "pending"
            else:
                pending_doc_sprint = prior_content.get("pending_document_sprint_id")
                doc_gen_state = "ready" if not pending_doc_sprint else "pending"

            updated_content: Dict[str, Any] = {
                "referral_id": referral_id,
                "cycle_id": cycle_id,
                "patient_id": patient_id,
                "sprint_id": sprint_id,
                "sprint_number": sprint_number,
                "origin_sprint_id": prior_content.get("origin_sprint_id") or prior_content.get("sprint_id") or sprint_id,
                "origin_sprint_number": prior_content.get("origin_sprint_number") or prior_content.get("sprint_number") or sprint_number,
                "referral_source": prior_content.get("referral_source") or "weekly_consilium_pro",
                "status": current_status,
                "urgency": effective_urgency,
                "target_specialties": merged_specs,
                "clinical_reason_for_referral": effective_reason,
                "observed_syndromes_or_trends": merged_trends,
                "recommended_workup_for_doctor_discussion": merged_workup,
                "document_report_id": existing_doc_id,
                "raw_document_report_id": existing_raw_doc_id,
                "document_ready_at_utc": existing_doc_ready_at,
                "generated_for_sprint_id": existing_generated_sprint,
                "pending_document_sprint_id": pending_doc_sprint,
                "document_history_report_ids": existing_history_ids,
                "document_generation_state": doc_gen_state,
                "last_generation_error_type": None,
                "last_generation_failed_at_utc": None,
                "last_reminder_at_utc": last_reminder_at,
                "last_reminder_message_id": prior_content.get("last_reminder_message_id"),
                "reminder_count": reminder_count,
                "covered_up_to_interval": int(prior_content.get("covered_up_to_interval") or 0),
                "initial_wrapup_notified_at_utc": prior_content.get("initial_wrapup_notified_at_utc"),
                "last_weekly_wrapup_referral_at_utc": prior_content.get("last_weekly_wrapup_referral_at_utc"),
                "last_weekly_wrapup_sprint_number": prior_content.get("last_weekly_wrapup_sprint_number"),
                "last_weekly_wrapup_message_id": prior_content.get("last_weekly_wrapup_message_id"),
                "visit_confirmed_at_utc": None,
                "visit_confirmation_turn_id": None,
                "created_at_utc": created_at_utc,
                "decision_date_utc": now_iso,
                "updated_at_utc": now_iso,
            }
            return self.report_repo.create_next_version(
                cycle_id=cycle_id,
                sprint_id=sprint_id,
                model=resolve_gateway_report_model(
                    self.gateway,
                    GeminiModelRole.PRO,
                    GeminiClinicalTask.WEEKLY_CHIEF,
                ),
                report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=updated_content,
                commit=False,
            )

        # New referral (either first referral in cycle or previous was 'visit_confirmed')
        prior_history_ids: List[str] = []
        if latest_report is not None and latest_report.content:
            for hid in list(latest_report.content.get("document_history_report_ids") or []):
                if hid and hid not in prior_history_ids:
                    prior_history_ids.append(str(hid))
            prev_doc = latest_report.content.get("document_report_id")
            if prev_doc and str(prev_doc) not in prior_history_ids:
                prior_history_ids.append(str(prev_doc))

        new_referral_id = str(uuid.uuid4())
        new_content: Dict[str, Any] = {
            "referral_id": new_referral_id,
            "cycle_id": cycle_id,
            "patient_id": patient_id,
            "sprint_id": sprint_id,
            "sprint_number": sprint_number,
            "origin_sprint_id": sprint_id,
            "origin_sprint_number": sprint_number,
            "referral_source": "weekly_consilium_pro",
            "status": "generating_document",
            "urgency": decision.urgency,
            "target_specialties": list(decision.target_specialties),
            "clinical_reason_for_referral": decision.clinical_reason_for_referral,
            "observed_syndromes_or_trends": list(decision.observed_syndromes_or_trends),
            "recommended_workup_for_doctor_discussion": list(decision.recommended_workup_for_doctor_discussion),
            "document_report_id": None,
            "raw_document_report_id": None,
            "document_ready_at_utc": None,
            "generated_for_sprint_id": None,
            "pending_document_sprint_id": sprint_id,
            "document_history_report_ids": prior_history_ids,
            "document_generation_state": "pending",
            "last_generation_error_type": None,
            "last_generation_failed_at_utc": None,
            "last_reminder_at_utc": None,
            "last_reminder_message_id": None,
            "reminder_count": 0,
            "covered_up_to_interval": 0,
            "initial_wrapup_notified_at_utc": None,
            "last_weekly_wrapup_referral_at_utc": None,
            "last_weekly_wrapup_sprint_number": None,
            "last_weekly_wrapup_message_id": None,
            "visit_confirmed_at_utc": None,
            "visit_confirmation_turn_id": None,
            "created_at_utc": now_iso,
            "decision_date_utc": now_iso,
            "updated_at_utc": now_iso,
        }
        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.PRO,
                GeminiClinicalTask.WEEKLY_CHIEF,
            ),
            report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=new_content,
            commit=False,
        )

    # ==========================================================================
    # 1. ATHENA 7-DAY CLINICAL DIARY & CHAT HISTORY (SERVER-ONLY)
    # ==========================================================================

    def resolve_active_sprint_id(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
        commit: bool = True,
        create_if_missing: bool = True,
    ) -> str:
        """
        Calculates and returns the authoritative active weekly sprint ID for cycle_id.
        - Uses confirmed Athena schedule anchor (T0) if present:
          N = max(1, int((as_of - anchor_dt).total_seconds() / 3600.0 // 168) + 1)
          sprint_id = f"sprint_{cycle_id}_w{N}"[:64]
        - If anchor not present:
          Falls back to active sprint in sprint_repo or f"sprint_{cycle_id}_w1"[:64]
        - Guarantees sprint row exists in MedicalSprintRepository with status='active'
          when create_if_missing=True.
        """
        if not self.cycle_repo.get(cycle_id):
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        anchor_dt = self.find_schedule_anchor_timestamp(cycle_id)
        effective_dt = as_of or self._now_utc()
        if effective_dt.tzinfo is None:
            effective_dt = effective_dt.replace(tzinfo=timezone.utc)
        else:
            effective_dt = effective_dt.astimezone(timezone.utc)

        if anchor_dt is not None:
            if effective_dt < anchor_dt:
                sprint_number = 1
            else:
                hours_elapsed = (effective_dt - anchor_dt).total_seconds() / 3600.0
                sprint_number = max(1, int(hours_elapsed // WEEKLY_SPRINT_HOURS) + 1)
            target_sprint_id = f"sprint_{cycle_id}_w{sprint_number}"[:64]
        else:
            active_sprint = self.sprint_repo.get_active_for_cycle(cycle_id)
            if active_sprint is not None:
                return active_sprint.sprint_id
            sprint_number = 1
            target_sprint_id = f"sprint_{cycle_id}_w1"[:64]

        existing = self.sprint_repo.get(target_sprint_id)
        if existing is None:
            if create_if_missing:
                self.sprint_repo.create(
                    sprint_id=target_sprint_id,
                    cycle_id=cycle_id,
                    sprint_number=sprint_number,
                    status="active",
                    commit=commit,
                )
        elif existing.cycle_id != cycle_id:
            raise ConsiliumSprintConflictError(
                f"Sprint '{target_sprint_id}' belongs to cycle '{existing.cycle_id}', not '{cycle_id}'."
            )
        return target_sprint_id

    def _resolve_or_create_sprint_id(
        self,
        cycle_id: str,
        sprint_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Optional[str]:
        if sprint_id is not None and sprint_id.strip():
            clean_sprint = sprint_id.strip()
            existing_sprint = self.sprint_repo.get(clean_sprint)
            if existing_sprint is None:
                next_num = len(self.sprint_repo.list_by_cycle(cycle_id)) + 1
                self.sprint_repo.create(
                    sprint_id=clean_sprint,
                    cycle_id=cycle_id,
                    sprint_number=next_num,
                    status="active",
                    commit=commit,
                )
            elif existing_sprint.cycle_id != cycle_id:
                raise ConsiliumSprintConflictError(
                    f"Sprint '{clean_sprint}' belongs to cycle '{existing_sprint.cycle_id}', not '{cycle_id}'."
                )
            return clean_sprint

        return self.resolve_active_sprint_id(cycle_id, as_of=as_of, commit=commit)

    def save_athena_clinical_log(
        self,
        cycle_id: str,
        log_entry: AthenaClinicalLogEntry | Dict[str, Any],
        sprint_id: Optional[str] = None,
        event_type: Optional[str] = None,
        as_of: Optional[datetime] = None,
        model_id: Optional[str] = None,
        user_message_id: Optional[str] = None,
        curator_message_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        chat_type: Optional[str] = None,
        week_number: Optional[int] = None,
        calendar_day: Optional[int] = None,
        goal_id: Optional[str] = None,
        question_id: Optional[str] = None,
        episode_id: Optional[str] = None,
        audit_call_id: Optional[str] = None,
        commit: bool = True,
    ) -> ModelReport:
        """
        Stores a hidden [CLINICAL_REPORT] entry from Athena as a server_only report
        tagged with logical role AegisAgentRole.ATHENA_CURATOR and linked to cycle_id and sprint_id.
        """
        if not self.cycle_repo.get(cycle_id):
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        validated = (
            log_entry
            if isinstance(log_entry, AthenaClinicalLogEntry)
            else AthenaClinicalLogEntry.model_validate(log_entry)
        )

        log_ts = self._parse_iso_datetime_utc(validated.timestamp) or as_of
        resolved_sprint_id = self._resolve_or_create_sprint_id(
            cycle_id, sprint_id, as_of=log_ts, commit=commit
        )

        payload = validated.model_dump()
        if not payload.get("timestamp"):
            payload["timestamp"] = (log_ts or self._now_utc()).isoformat()
        payload["agent_role"] = AegisAgentRole.ATHENA_CURATOR.value
        payload["sprint_id"] = resolved_sprint_id
        if event_type:
            payload["event_type"] = event_type
        if user_message_id:
            payload["user_message_id"] = user_message_id
        if curator_message_id:
            payload["curator_message_id"] = curator_message_id
        if chat_id:
            payload["chat_id"] = chat_id
        if chat_type:
            payload["chat_type"] = chat_type
        if week_number is not None:
            payload["week_number"] = int(week_number)
        if calendar_day is not None:
            payload["calendar_day"] = int(calendar_day)
            if not payload.get("sprint_day"):
                payload["sprint_day"] = int(calendar_day)
        if goal_id:
            payload["goal_id"] = goal_id
        if question_id:
            payload["question_id"] = question_id
        if episode_id:
            payload["episode_id"] = episode_id
        if audit_call_id:
            payload["audit_call_id"] = audit_call_id

        expected_ver: Optional[int] = None
        if not commit:
            latest_ver = self.report_repo.get_latest_version_number(
                cycle_id=cycle_id,
                report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
            )
            expected_ver = latest_ver + 1

        eff_log_model = model_id or resolve_gateway_report_model(
            self.gateway,
            GeminiModelRole.FLASH,
            GeminiClinicalTask.ATHENA_CHAT_TURN,
        )
        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=resolved_sprint_id,
            model=eff_log_model,
            report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=payload,
            expected_version=expected_ver,
            commit=commit,
        )

    @staticmethod
    def _parse_iso_datetime_utc(raw_value: Optional[str | datetime]) -> Optional[datetime]:
        if raw_value is None:
            return None
        if isinstance(raw_value, datetime):
            if raw_value.tzinfo is None:
                return raw_value.replace(tzinfo=timezone.utc)
            return raw_value.astimezone(timezone.utc)
        if not isinstance(raw_value, str):
            return None
        text = raw_value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            if len(text) == 10 and text[4] == "-" and text[7] == "-":
                parsed_date = datetime.strptime(text, "%Y-%m-%d").date()
                return datetime(
                    parsed_date.year,
                    parsed_date.month,
                    parsed_date.day,
                    0,
                    0,
                    0,
                    tzinfo=timezone.utc,
                )
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None

    def _resolve_seven_day_window(
        self, reference_date: Optional[str | datetime] = None
    ) -> tuple[datetime, datetime]:
        if isinstance(reference_date, str) and len(reference_date.strip()) == 10:
            parsed_ref = self._parse_iso_datetime_utc(reference_date.strip())
            if parsed_ref is not None:
                window_end = parsed_ref.replace(
                    hour=23, minute=59, second=59, microsecond=999999
                )
                start_date = (parsed_ref - timedelta(days=7)).date()
                window_start = datetime(
                    start_date.year,
                    start_date.month,
                    start_date.day,
                    0,
                    0,
                    0,
                    tzinfo=timezone.utc,
                )
                return window_start, window_end

        ref_dt = self._parse_iso_datetime_utc(reference_date) or self._now_utc()
        window_end = ref_dt
        start_date = (ref_dt - timedelta(days=7)).date()
        window_start = datetime(
            start_date.year,
            start_date.month,
            start_date.day,
            0,
            0,
            0,
            tzinfo=timezone.utc,
        )
        return window_start, window_end

    def resolve_sprint_observation_window(
        self,
        cycle_id: str,
        sprint_number: Optional[int] = None,
        sprint_id: Optional[str] = None,
        reference_date: Optional[str | datetime] = None,
    ) -> Tuple[datetime, datetime]:
        """
        Calculates the authoritative observation time window [window_start, window_end) for a weekly sprint:
        - When athena_schedule_anchor (T0) exists:
            Sprint 1: [T0 - 10 min, T0 + 168 hours)
            Sprint N (N > 1): [T0 + 168 * (N - 1) hours, T0 + 168 * N hours)
          Guarantees fixed 168-hour observation periods derived from T0, completely decoupled from
          the execution timestamp (distinction between execution date and observation period).
        - When anchor does not exist: falls back to 7-day window ending at reference_date or self._now_utc().
        """
        anchor_dt = self.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is not None:
            target_n: Optional[int] = sprint_number
            if target_n is None and sprint_id is not None:
                sprint_row = self.sprint_repo.get(sprint_id)
                if sprint_row is not None and sprint_row.sprint_number:
                    target_n = sprint_row.sprint_number
                else:
                    m = re.search(r'[_-]w(\d+)$', sprint_id)
                    if m:
                        target_n = int(m.group(1))

            if target_n is None:
                if reference_date is not None:
                    ref_dt = self._parse_iso_datetime_utc(reference_date)
                    if ref_dt is not None:
                        h = (ref_dt - anchor_dt).total_seconds() / 3600.0
                        target_n = max(1, int(h // WEEKLY_SPRINT_HOURS) + 1)
                if target_n is None:
                    now_dt = self._now_utc()
                    h = (now_dt - anchor_dt).total_seconds() / 3600.0
                    target_n = max(1, int(h // WEEKLY_SPRINT_HOURS) + 1)

            if target_n == 1:
                window_start = anchor_dt - timedelta(minutes=10)
                window_end = anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS)
            else:
                window_start = anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS * (target_n - 1))
                window_end = anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS * target_n)

            return window_start, window_end

        return self._resolve_seven_day_window(reference_date)

    def get_seven_day_athena_logs(
        self,
        cycle_id: str,
        sprint_id: Optional[str] = None,
        reference_date: Optional[str | datetime] = None,
        sprint_number: Optional[int] = None,
    ) -> List[AthenaClinicalLogEntry]:
        """
        Returns Athena's 7-day clinical diary entries for the given cycle and sprint
        in chronological order (up to the 7 daily logs of the current 7-day window):
        - When athena_schedule_anchor exists, calculates exact fixed 168-hour window
          from anchor_dt (T0), ensuring late execution does not mix adjacent weeks.
        - Strictly filters by cycle_id, never mixing other patients or cycles.
        - Fallback to _resolve_seven_day_window if anchor_dt is not present.
        """
        anchor_dt = self.find_schedule_anchor_timestamp(cycle_id)
        versions = self.report_repo.list_versions(
            cycle_id=cycle_id,
            report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
        )

        if anchor_dt is not None:
            # 1. Authoritative 168-hour fixed grid schedule based on anchor_dt (T0)
            target_n: Optional[int] = sprint_number
            if target_n is None and sprint_id is not None:
                sprint_row = self.sprint_repo.get(sprint_id)
                if sprint_row is not None and sprint_row.sprint_number:
                    target_n = sprint_row.sprint_number
                else:
                    m = re.search(r'[_-]w(\d+)$', sprint_id)
                    if m:
                        target_n = int(m.group(1))

            if target_n is None:
                if reference_date is not None:
                    ref_dt = self._parse_iso_datetime_utc(reference_date)
                    if ref_dt is not None:
                        h = (ref_dt - anchor_dt).total_seconds() / 3600.0
                        target_n = max(1, int(h // WEEKLY_SPRINT_HOURS) + 1)
                if target_n is None:
                    now_dt = self._now_utc()
                    h = (now_dt - anchor_dt).total_seconds() / 3600.0
                    target_n = max(1, int(h // WEEKLY_SPRINT_HOURS) + 1)

            # Fixed period boundaries:
            # Sprint 1: [anchor_dt - 10 min, anchor_dt + 168 hours)
            # Sprint N (N > 1): [anchor_dt + 168 * (N - 1) hours, anchor_dt + 168 * N hours)
            if target_n == 1:
                window_start = anchor_dt - timedelta(minutes=10)
                window_end = anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS)
            else:
                window_start = anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS * (target_n - 1))
                window_end = anchor_dt + timedelta(hours=WEEKLY_SPRINT_HOURS * target_n)

            filtered: List[AthenaClinicalLogEntry] = []
            for r in versions:
                # Cycle isolation guard
                if r.cycle_id != cycle_id:
                    continue

                content = dict(r.content or {})
                content.pop("agent_role", None)
                content.pop("sprint_id", None)
                entry = AthenaClinicalLogEntry.model_validate(content)

                log_dt = self._parse_iso_datetime_utc(entry.timestamp) or self._parse_iso_datetime_utc(
                    r.created_at
                )
                if log_dt is None:
                    continue

                # Strict fixed time window check: prevents mixing adjacent weeks even on late execution
                if log_dt < window_start or log_dt >= window_end:
                    continue

                # Sprint identity check:
                # Disallow logs explicitly bound to a DIFFERENT cycle
                if r.sprint_id is not None:
                    sprint_meta = self.sprint_repo.get(r.sprint_id)
                    if sprint_meta is not None and sprint_meta.cycle_id != cycle_id:
                        continue

                # Acceptable sprint_id matching for target week target_n:
                # - None (unattributed Week 1 logs)
                # - canonical "sprint_{cycle_id}_w{target_n}"
                # - legacy strategy sprint attribution "sprint_{cycle_id}_w{target_n - 1}"
                # - sprint_id if explicitly specified
                expected_ids = {
                    None,
                    f"sprint_{cycle_id}_w{target_n}",
                    f"sprint_{cycle_id}_w{target_n - 1}",
                }
                if sprint_id is not None:
                    expected_ids.add(sprint_id)

                if r.sprint_id not in expected_ids:
                    continue

                filtered.append(entry)

            filtered.sort(
                key=lambda item: self._parse_iso_datetime_utc(item.timestamp)
                or datetime.min.replace(tzinfo=timezone.utc)
            )
            return filtered[-7:]

        else:
            # Fallback path when schedule anchor is not yet recorded (e.g. legacy tests)
            window_start, window_end = self._resolve_seven_day_window(reference_date)
            filtered = []
            for r in versions:
                if r.cycle_id != cycle_id:
                    continue
                if sprint_id is not None and r.sprint_id is not None and r.sprint_id != sprint_id:
                    continue
                content = dict(r.content or {})
                content.pop("agent_role", None)
                content.pop("sprint_id", None)
                entry = AthenaClinicalLogEntry.model_validate(content)

                log_dt = self._parse_iso_datetime_utc(entry.timestamp) or self._parse_iso_datetime_utc(
                    r.created_at
                )
                if log_dt is None:
                    continue
                if log_dt > window_end or log_dt < window_start:
                    continue

                filtered.append(entry)

            filtered.sort(
                key=lambda item: self._parse_iso_datetime_utc(item.timestamp)
                or datetime.min.replace(tzinfo=timezone.utc)
            )
            return filtered[-7:]

    @staticmethod
    def format_athena_diary_for_consilium(logs: List[AthenaClinicalLogEntry]) -> str:
        """
        Formats Athena's 7-day clinical diary using the exact format from
        VaultService.getAthenaLogsSummaryForPro() in lib/services/vault_service.dart.
        """
        if not logs:
            return "Athena's hidden clinical logs are missing."

        lines = ["=== CURATOR CLINICAL OBSERVATION DIARY (ATHENA LOGS) ==="]
        for log in logs:
            symptoms_str = ", ".join(log.symptoms_mentioned) if log.symptoms_mentioned else "None"
            lines.append(f"⏱ Timestamp: {log.timestamp or 'Unknown'}")
            lines.append(f"📊 Status: {log.status}")
            lines.append(f"🚩 Symptoms: {symptoms_str}")
            lines.append(f"⚠️ Red Flags: {str(log.red_flags).lower()}")
            lines.append(f"📝 Summary for Chief Physician: {log.summary_for_master}")
            if log.referral_visit_event == "COMPLETED_VISIT":
                lines.append(
                    "📋 Patient Self-Reported Doctor Visit: COMPLETED_VISIT "
                    "(patient self-report; requires independent clinical verification)"
                )
            lines.append("--------------------------------------------------")
        return "\n".join(lines)

    @staticmethod
    def _derive_legacy_chat_message_id(
        *,
        cycle_id: str,
        anchor_report_id: str,
        message_index: int,
        sender: str,
    ) -> str:
        """
        Deterministically derives a stable, PHI-free message_id for legacy chat
        history entries that were stored before explicit per-message IDs.
        Uses immutable cycle identity, earliest history record report_id,
        0-based message position, and normalized sender role.
        Never hashes message text or mutates the database on read.
        """
        seed = (
            f"aegis_legacy_chat_msg:{cycle_id.strip()}:"
            f"{anchor_report_id.strip()}:{int(message_index)}:{sender.strip().lower()}"
        )
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]
        return f"msg_leg_{digest}"

    @staticmethod
    def build_weekly_chat_id(cycle_id: str, week_number: int = 1) -> str:
        clean_cycle = cycle_id.strip()
        eff_week = max(1, int(week_number or 1))
        return f"chat_{clean_cycle}_w{eff_week}"[:128]

    @staticmethod
    def build_emergency_chat_id(cycle_id: str, episode_id: str) -> str:
        clean_cycle = cycle_id.strip()
        clean_ep = episode_id.strip()
        return f"chat_{clean_cycle}_emg_{clean_ep}"[:128]

    def _load_persisted_threads_map(self, cycle_id: str) -> Dict[str, AthenaChatThreadRecord]:
        clean_cycle = cycle_id.strip()
        reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_CHAT_THREADS_REPORT_TYPE,
        )
        threads_map: Dict[str, AthenaChatThreadRecord] = {}
        if reports:
            latest_content = reports[0].content or {}
            raw_threads = latest_content.get("threads") or {}
            if isinstance(raw_threads, dict):
                for cid, t_dict in raw_threads.items():
                    if isinstance(t_dict, dict):
                        try:
                            threads_map[str(cid)] = AthenaChatThreadRecord.model_validate(t_dict)
                        except Exception:
                            continue
            elif isinstance(raw_threads, list):
                for t_dict in raw_threads:
                    if isinstance(t_dict, dict) and t_dict.get("chat_id"):
                        try:
                            rec = AthenaChatThreadRecord.model_validate(t_dict)
                            threads_map[rec.chat_id] = rec
                        except Exception:
                            continue
        return threads_map

    def _save_persisted_threads_map(
        self,
        cycle_id: str,
        threads_map: Dict[str, AthenaChatThreadRecord],
        commit: bool = True,
    ) -> ModelReport:
        clean_cycle = cycle_id.strip()
        serialized = {
            cid: rec.model_dump() for cid, rec in sorted(threads_map.items())
        }
        return self.report_repo.create_next_version(
            cycle_id=clean_cycle,
            model="aegis-athena-thread-registry",
            report_type=ATHENA_CHAT_THREADS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": AegisAgentRole.ATHENA_CURATOR.value,
                "cycle_id": clean_cycle,
                "threads": serialized,
            },
            commit=commit,
        )

    def ensure_weekly_chat_thread(
        self,
        cycle_id: str,
        week_number: int = 1,
        patient_id: Optional[str] = None,
        title: Optional[str] = None,
        created_at_utc: Optional[str] = None,
        archive: bool = False,
        archived_at_utc: Optional[str] = None,
        commit: bool = True,
    ) -> AthenaChatThreadRecord:
        clean_cycle = cycle_id.strip()
        cycle = self.cycle_repo.get(clean_cycle)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{clean_cycle}' not found.")
        eff_week = max(1, int(week_number or 1))
        chat_id = self.build_weekly_chat_id(clean_cycle, eff_week)
        now_iso = created_at_utc or self._now_utc().isoformat()
        threads_map = self._load_persisted_threads_map(clean_cycle)
        existing = threads_map.get(chat_id)
        if existing is not None:
            if archive and existing.status != AthenaChatThreadStatus.ARCHIVED_READ_ONLY:
                updated = existing.model_copy(
                    update={
                        "status": AthenaChatThreadStatus.ARCHIVED_READ_ONLY,
                        "archived_at_utc": archived_at_utc or self._now_utc().isoformat(),
                    }
                )
                threads_map[chat_id] = updated
                self._save_persisted_threads_map(clean_cycle, threads_map, commit=commit)
                return updated
            return existing

        record = AthenaChatThreadRecord(
            chat_id=chat_id,
            chat_type=AthenaChatThreadType.WEEKLY,
            title=title or f"Week {eff_week}",
            cycle_id=clean_cycle,
            patient_id=patient_id or cycle.patient_id,
            week_number=eff_week,
            episode_id=None,
            status=(
                AthenaChatThreadStatus.ARCHIVED_READ_ONLY
                if archive
                else AthenaChatThreadStatus.ACTIVE
            ),
            created_at_utc=now_iso,
            archived_at_utc=(archived_at_utc or now_iso) if archive else None,
        )
        threads_map[chat_id] = record
        self._save_persisted_threads_map(clean_cycle, threads_map, commit=commit)
        return record

    def ensure_emergency_chat_thread(
        self,
        cycle_id: str,
        episode_id: str,
        patient_id: Optional[str] = None,
        week_number: int = 1,
        title: Optional[str] = None,
        created_at_utc: Optional[str] = None,
        archive: bool = False,
        archived_at_utc: Optional[str] = None,
        commit: bool = True,
    ) -> AthenaChatThreadRecord:
        clean_cycle = cycle_id.strip()
        clean_ep = episode_id.strip()
        cycle = self.cycle_repo.get(clean_cycle)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{clean_cycle}' not found.")
        eff_week = max(1, int(week_number or 1))
        chat_id = self.build_emergency_chat_id(clean_cycle, clean_ep)
        now_iso = created_at_utc or self._now_utc().isoformat()
        threads_map = self._load_persisted_threads_map(clean_cycle)
        existing = threads_map.get(chat_id)
        if existing is not None:
            if archive and existing.status != AthenaChatThreadStatus.ARCHIVED_READ_ONLY:
                updated = existing.model_copy(
                    update={
                        "status": AthenaChatThreadStatus.ARCHIVED_READ_ONLY,
                        "archived_at_utc": archived_at_utc or self._now_utc().isoformat(),
                    }
                )
                threads_map[chat_id] = updated
                self._save_persisted_threads_map(clean_cycle, threads_map, commit=commit)
                return updated
            return existing

        record = AthenaChatThreadRecord(
            chat_id=chat_id,
            chat_type=AthenaChatThreadType.EMERGENCY,
            title=title or f"Emergency ({clean_ep})",
            cycle_id=clean_cycle,
            patient_id=patient_id or cycle.patient_id,
            week_number=eff_week,
            episode_id=clean_ep,
            status=(
                AthenaChatThreadStatus.ARCHIVED_READ_ONLY
                if archive
                else AthenaChatThreadStatus.ACTIVE
            ),
            created_at_utc=now_iso,
            archived_at_utc=(archived_at_utc or now_iso) if archive else None,
        )
        threads_map[chat_id] = record
        self._save_persisted_threads_map(clean_cycle, threads_map, commit=commit)
        return record

    def archive_chat_thread(
        self,
        cycle_id: str,
        chat_id: str,
        archived_at_utc: Optional[str] = None,
        commit: bool = True,
    ) -> AthenaChatThreadRecord:
        clean_cycle = cycle_id.strip()
        clean_chat_id = chat_id.strip()
        cycle = self.cycle_repo.get(clean_cycle)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{clean_cycle}' not found.")

        now_iso = archived_at_utc or self._now_utc().isoformat()
        threads_map = self._load_persisted_threads_map(clean_cycle)
        existing = threads_map.get(clean_chat_id)
        if existing is None:
            # Resolve from canonical chat_id format if not yet explicitly persisted
            emg_prefix = f"chat_{clean_cycle}_emg_"
            wk_prefix = f"chat_{clean_cycle}_w"
            if clean_chat_id.startswith(emg_prefix):
                ep_id = clean_chat_id[len(emg_prefix):]
                existing = AthenaChatThreadRecord(
                    chat_id=clean_chat_id,
                    chat_type=AthenaChatThreadType.EMERGENCY,
                    title=f"Emergency ({ep_id})",
                    cycle_id=clean_cycle,
                    patient_id=cycle.patient_id,
                    week_number=1,
                    episode_id=ep_id,
                    status=AthenaChatThreadStatus.ARCHIVED_READ_ONLY,
                    created_at_utc=now_iso,
                    archived_at_utc=now_iso,
                )
            elif clean_chat_id.startswith(wk_prefix) and clean_chat_id[len(wk_prefix):].isdigit():
                wk_num = int(clean_chat_id[len(wk_prefix):])
                existing = AthenaChatThreadRecord(
                    chat_id=clean_chat_id,
                    chat_type=AthenaChatThreadType.WEEKLY,
                    title=f"Week {wk_num}",
                    cycle_id=clean_cycle,
                    patient_id=cycle.patient_id,
                    week_number=wk_num,
                    episode_id=None,
                    status=AthenaChatThreadStatus.ARCHIVED_READ_ONLY,
                    created_at_utc=now_iso,
                    archived_at_utc=now_iso,
                )
            else:
                raise ValueError(f"Unknown or non-server Athena chat thread '{clean_chat_id}'.")
        else:
            existing = existing.model_copy(
                update={
                    "status": AthenaChatThreadStatus.ARCHIVED_READ_ONLY,
                    "archived_at_utc": existing.archived_at_utc or now_iso,
                }
            )
        threads_map[clean_chat_id] = existing
        self._save_persisted_threads_map(clean_cycle, threads_map, commit=commit)
        return existing

    def get_chat_threads(self, cycle_id: str) -> List[AthenaChatThreadRecord]:
        clean_cycle = cycle_id.strip()
        cycle = self.cycle_repo.get(clean_cycle)
        pat_id = cycle.patient_id if cycle else None
        threads_map = self._load_persisted_threads_map(clean_cycle)
        messages, _ = self._get_athena_chat_history_with_version(clean_cycle)

        for m in messages:
            cid = str(m.get("chat_id") or self.build_weekly_chat_id(clean_cycle, 1))
            ts = str(m.get("timestamp") or self._now_utc().isoformat())
            wk = int(m.get("week_number") or 1)
            ctype_str = str(m.get("chat_type") or ("emergency" if "_emg_" in cid else "weekly"))
            ep_id = m.get("episode_id")
            if cid not in threads_map:
                threads_map[cid] = AthenaChatThreadRecord(
                    chat_id=cid,
                    chat_type=(
                        AthenaChatThreadType.EMERGENCY
                        if ctype_str == "emergency"
                        else AthenaChatThreadType.WEEKLY
                    ),
                    title=f"Emergency ({ep_id})" if ctype_str == "emergency" and ep_id else f"Week {wk}",
                    cycle_id=clean_cycle,
                    patient_id=pat_id,
                    week_number=wk,
                    episode_id=str(ep_id) if ep_id else None,
                    status=AthenaChatThreadStatus.ACTIVE,
                    created_at_utc=ts,
                    last_message_at_utc=ts,
                )
            else:
                threads_map[cid] = threads_map[cid].model_copy(
                    update={"last_message_at_utc": ts}
                )

        if not any(t.chat_type == AthenaChatThreadType.WEEKLY for t in threads_map.values()):
            default_cid = self.build_weekly_chat_id(clean_cycle, 1)
            now_iso = (
                cycle.created_at.replace(tzinfo=timezone.utc).isoformat()
                if (cycle and cycle.created_at)
                else self._now_utc().isoformat()
            )
            threads_map[default_cid] = AthenaChatThreadRecord(
                chat_id=default_cid,
                chat_type=AthenaChatThreadType.WEEKLY,
                title="Week 1",
                cycle_id=clean_cycle,
                patient_id=pat_id,
                week_number=1,
                episode_id=None,
                status=AthenaChatThreadStatus.ACTIVE,
                created_at_utc=now_iso,
            )

        return sorted(
            threads_map.values(),
            key=lambda t: (
                int(t.week_number or 1),
                0 if t.chat_type == AthenaChatThreadType.WEEKLY else 1,
                t.created_at_utc,
                t.chat_id,
            ),
        )

    def has_weekly_wrapup_message(self, cycle_id: str, week_number: int) -> bool:
        """
        Verifies whether Daily Athena's weekly wrap-up message for `week_number` has been
        persisted into `chat_{cycle_id}_w{week_number}` in `athena_chat_history`.
        Week N can ONLY be archived to ARCHIVED_READ_ONLY after this returns True.
        """
        clean_cycle = cycle_id.strip()
        eff_week = max(1, int(week_number or 1))
        expected_chat_id = self.build_weekly_chat_id(clean_cycle, eff_week)
        messages, _ = self._get_athena_chat_history_with_version(clean_cycle)
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if (
                msg.get("event_type") == "weekly_wrapup"
                and int(msg.get("week_number") or 0) == eff_week
                and str(msg.get("chat_id") or "") == expected_chat_id
            ):
                return True
        return False

    def is_weekly_chat_rollover_completed(self, cycle_id: str, completed_week_number: int) -> bool:
        """
        Returns True if and only if for `completed_week_number` (Week N):
        1. The weekly wrap-up message is persisted in `chat_{cycle_id}_w{N}`,
        2. `chat_{cycle_id}_w{N}` is persisted in `athena_chat_threads` with status ARCHIVED_READ_ONLY,
        3. `chat_{cycle_id}_w{N+1}` is persisted in `athena_chat_threads` (ACTIVE, or ARCHIVED_READ_ONLY if N+1 also completed).
        """
        clean_cycle = cycle_id.strip()
        eff_week = max(1, int(completed_week_number or 1))
        if not self.has_weekly_wrapup_message(clean_cycle, eff_week):
            return False
        threads_map = self._load_persisted_threads_map(clean_cycle)
        old_cid = self.build_weekly_chat_id(clean_cycle, eff_week)
        next_cid = self.build_weekly_chat_id(clean_cycle, eff_week + 1)
        old_thread = threads_map.get(old_cid)
        next_thread = threads_map.get(next_cid)
        if old_thread is None or old_thread.status != AthenaChatThreadStatus.ARCHIVED_READ_ONLY:
            return False
        if next_thread is None:
            return False
        return True

    def complete_weekly_chat_rollover(
        self,
        cycle_id: str,
        completed_week_number: int,
        archived_at_utc: Optional[str] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Idempotently completes the weekly chat rollover from Week N (`completed_week_number`) to Week N+1:
        1. Strictly verifies that the weekly wrap-up message for Week N is already persisted in `chat_{cycle_id}_w{N}`.
        2. Transitions `chat_{cycle_id}_w{N}` to `ARCHIVED_READ_ONLY`.
        3. Creates or confirms `chat_{cycle_id}_w{N+1}` as `ACTIVE` (unless Week N+1 has also already wrapped up).
        4. Never closes or archives an active Emergency Chat (`chat_{cycle_id}_emg_{episode_id}`); if an active
           Mode 2 episode spans the boundary, records `N+1` in its `touched_weeks` while preserving its single
           `episode_id` and `emergency_chat_id`.
        """
        clean_cycle = cycle_id.strip()
        cycle = self.cycle_repo.get(clean_cycle)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{clean_cycle}' not found.")
        eff_week = max(1, int(completed_week_number or 1))
        next_week = eff_week + 1

        if not self.has_weekly_wrapup_message(clean_cycle, eff_week):
            raise ConsiliumContextMissingError(
                f"Cannot archive Week {eff_week} chat thread for cycle '{clean_cycle}' before "
                f"the weekly wrap-up message is persisted in chat_{clean_cycle}_w{eff_week}."
            )

        now_iso = archived_at_utc or self._now_utc().isoformat()
        threads_map = self._load_persisted_threads_map(clean_cycle)
        prior_serialized = {cid: rec.model_dump() for cid, rec in sorted(threads_map.items())}
        messages, _ = self._get_athena_chat_history_with_version(clean_cycle)

        old_cid = self.build_weekly_chat_id(clean_cycle, eff_week)
        next_cid = self.build_weekly_chat_id(clean_cycle, next_week)

        old_msgs = [m for m in messages if m.get("chat_id") == old_cid]
        old_first_ts = str(old_msgs[0].get("timestamp") or now_iso) if old_msgs else now_iso
        old_last_ts = str(old_msgs[-1].get("timestamp") or now_iso) if old_msgs else now_iso

        existing_old = threads_map.get(old_cid)
        if existing_old is None:
            archived_record = AthenaChatThreadRecord(
                chat_id=old_cid,
                chat_type=AthenaChatThreadType.WEEKLY,
                title=f"Week {eff_week}",
                cycle_id=clean_cycle,
                patient_id=cycle.patient_id,
                week_number=eff_week,
                episode_id=None,
                status=AthenaChatThreadStatus.ARCHIVED_READ_ONLY,
                created_at_utc=old_first_ts,
                archived_at_utc=now_iso,
                last_message_at_utc=old_last_ts,
            )
        else:
            archived_record = existing_old.model_copy(
                update={
                    "status": AthenaChatThreadStatus.ARCHIVED_READ_ONLY,
                    "archived_at_utc": existing_old.archived_at_utc or now_iso,
                    "last_message_at_utc": old_last_ts or existing_old.last_message_at_utc,
                }
            )
        threads_map[old_cid] = archived_record

        existing_next = threads_map.get(next_cid)
        next_already_wrapped = self.has_weekly_wrapup_message(clean_cycle, next_week)
        if existing_next is None:
            next_msgs = [m for m in messages if m.get("chat_id") == next_cid]
            next_last_ts = str(next_msgs[-1].get("timestamp")) if next_msgs else None
            next_record = AthenaChatThreadRecord(
                chat_id=next_cid,
                chat_type=AthenaChatThreadType.WEEKLY,
                title=f"Week {next_week}",
                cycle_id=clean_cycle,
                patient_id=cycle.patient_id,
                week_number=next_week,
                episode_id=None,
                status=(
                    AthenaChatThreadStatus.ARCHIVED_READ_ONLY
                    if next_already_wrapped
                    else AthenaChatThreadStatus.ACTIVE
                ),
                created_at_utc=now_iso,
                archived_at_utc=now_iso if next_already_wrapped else None,
                last_message_at_utc=next_last_ts,
            )
        else:
            next_record = existing_next
        threads_map[next_cid] = next_record

        # Ensure any active Mode 2 emergency thread remains ACTIVE across weekly boundaries
        # and spans both Week N and Week N+1 in touched_weeks.
        mode2_reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type="athena_mode2_episode",
        )
        seen_ep_ids: set[str] = set()
        for r in mode2_reports:
            c = r.content or {}
            ep_id = str(c.get("episode_id") or "").strip()
            if not ep_id or ep_id in seen_ep_ids:
                continue
            seen_ep_ids.add(ep_id)
            if c.get("status") == "active":
                emg_cid = str(c.get("emergency_chat_id") or self.build_emergency_chat_id(clean_cycle, ep_id))
                existing_emg = threads_map.get(emg_cid)
                origin_wk = int(c.get("calendar_week") or eff_week)
                if existing_emg is None:
                    threads_map[emg_cid] = AthenaChatThreadRecord(
                        chat_id=emg_cid,
                        chat_type=AthenaChatThreadType.EMERGENCY,
                        title=f"Emergency ({ep_id})",
                        cycle_id=clean_cycle,
                        patient_id=cycle.patient_id,
                        week_number=origin_wk,
                        episode_id=ep_id,
                        status=AthenaChatThreadStatus.ACTIVE,
                        created_at_utc=str(c.get("started_at_utc") or now_iso),
                    )
                elif existing_emg.status != AthenaChatThreadStatus.ACTIVE:
                    threads_map[emg_cid] = existing_emg.model_copy(
                        update={
                            "status": AthenaChatThreadStatus.ACTIVE,
                            "archived_at_utc": None,
                        }
                    )
                raw_touched = list(c.get("touched_weeks") or [origin_wk])
                if origin_wk <= eff_week and next_week not in raw_touched:
                    updated_ep = dict(c)
                    updated_ep["touched_weeks"] = sorted(
                        list({int(w) for w in raw_touched if isinstance(w, int)} | {origin_wk, eff_week, next_week})
                    )
                    self.report_repo.create_next_version(
                        cycle_id=clean_cycle,
                        sprint_id=r.sprint_id,
                        session_id=r.session_id,
                        model=r.model,
                        report_type="athena_mode2_episode",
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                        content=updated_ep,
                        commit=commit,
                    )

        # Ensure sprint records reflect completed Week N and active Week N+1
        old_sprint_id = f"sprint_{clean_cycle}_w{eff_week}"[:64]
        next_sprint_id = f"sprint_{clean_cycle}_w{next_week}"[:64]
        old_sprint = self.sprint_repo.get(old_sprint_id)
        if old_sprint is not None and old_sprint.status != "completed":
            old_sprint.status = "completed"
            if commit:
                self.db.commit()
        if self.sprint_repo.get(next_sprint_id) is None:
            self.sprint_repo.create(
                sprint_id=next_sprint_id,
                cycle_id=clean_cycle,
                sprint_number=next_week,
                status="completed" if next_already_wrapped else "active",
                commit=commit,
            )

        new_serialized = {cid: rec.model_dump() for cid, rec in sorted(threads_map.items())}
        if new_serialized != prior_serialized:
            self._save_persisted_threads_map(clean_cycle, threads_map, commit=commit)

        return {
            "completed_week_number": eff_week,
            "archived_chat_id": old_cid,
            "archived_chat_status": archived_record.status.value,
            "archived_at_utc": archived_record.archived_at_utc,
            "next_active_week_number": next_week,
            "next_active_chat_id": next_cid,
            "next_active_chat_status": next_record.status.value,
        }

    def reconcile_weekly_chat_rollover(self, cycle_id: str, commit: bool = True) -> List[int]:
        """
        Recovers from any partial failure or interruption during weekly rollover:
        - Case 1: Weekly wrap-up message for Week N was persisted in `chat_{cycle_id}_w{N}`,
          but archival of `chat_{cycle_id}_w{N}` did not complete.
        - Case 2: `chat_{cycle_id}_w{N}` was archived (after wrap-up),
          but creation of `chat_{cycle_id}_w{N+1}` did not complete.
        Idempotently completes archival and next-thread creation with 0 duplicate messages or threads.
        """
        clean_cycle = cycle_id.strip()
        if not self.cycle_repo.get(clean_cycle):
            return []

        messages, _ = self._get_athena_chat_history_with_version(clean_cycle)
        wrapup_weeks: set[int] = set()
        for msg in messages:
            if isinstance(msg, dict) and msg.get("event_type") == "weekly_wrapup":
                wk = int(msg.get("week_number") or 1)
                expected_cid = self.build_weekly_chat_id(clean_cycle, wk)
                if str(msg.get("chat_id") or "") == expected_cid:
                    wrapup_weeks.add(wk)

        reconciled: List[int] = []
        for wk in sorted(wrapup_weeks):
            if not self.is_weekly_chat_rollover_completed(clean_cycle, wk):
                self.complete_weekly_chat_rollover(
                    clean_cycle,
                    completed_week_number=wk,
                    commit=commit,
                )
                reconciled.append(wk)
        return reconciled

    def get_weekly_rollover_state(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Computes the authoritative weekly chat thread & transition state for `cycle_id`:
        - `active_weekly_chat_id` & `active_weekly_week_number`
        - `active_emergency_chat_id`
        - `weekly_rollover_pending`: True when a weekly boundary transition is in progress or interrupted
        - `weekly_rollover_status`:
            * 'idle'
            * 'weekly_consilium_in_progress'
            * 'awaiting_weekly_plan'
            * 'awaiting_weekly_wrapup'
            * 'awaiting_thread_archival'
            * 'awaiting_next_thread_creation'
        - `rollover_from_week` & `rollover_to_week`
        """
        clean_cycle = cycle_id.strip()
        eff_now = as_of or self._now_utc()
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=timezone.utc)
        else:
            eff_now = eff_now.astimezone(timezone.utc)

        persisted_threads = self._load_persisted_threads_map(clean_cycle)
        all_threads = self.get_chat_threads(clean_cycle)
        weekly_threads = [t for t in all_threads if t.chat_type == AthenaChatThreadType.WEEKLY]
        active_weekly_threads = [
            t for t in weekly_threads if t.status == AthenaChatThreadStatus.ACTIVE
        ]

        # Active Mode 2 emergency chat
        active_emergency_chat_id: Optional[str] = None
        mode2_reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type="athena_mode2_episode",
        )
        seen_eps: set[str] = set()
        for r in mode2_reports:
            c = r.content or {}
            ep_id = str(c.get("episode_id") or "").strip()
            if not ep_id or ep_id in seen_eps:
                continue
            seen_eps.add(ep_id)
            if c.get("status") == "active":
                active_emergency_chat_id = str(
                    c.get("emergency_chat_id") or self.build_emergency_chat_id(clean_cycle, ep_id)
                )
                break

        # 1. Check interrupted post-wrapup states (wrap-up saved, archival or next thread missing)
        messages, _ = self._get_athena_chat_history_with_version(clean_cycle)
        wrapup_weeks = sorted(
            {
                int(m.get("week_number") or 1)
                for m in messages
                if isinstance(m, dict)
                and m.get("event_type") == "weekly_wrapup"
                and str(m.get("chat_id") or "") == self.build_weekly_chat_id(clean_cycle, int(m.get("week_number") or 1))
            }
        )
        for wk in wrapup_weeks:
            old_cid = self.build_weekly_chat_id(clean_cycle, wk)
            next_cid = self.build_weekly_chat_id(clean_cycle, wk + 1)
            old_t = persisted_threads.get(old_cid)
            next_t = persisted_threads.get(next_cid)
            if old_t is None or old_t.status != AthenaChatThreadStatus.ARCHIVED_READ_ONLY:
                return {
                    "active_weekly_chat_id": None,
                    "active_weekly_week_number": None,
                    "active_emergency_chat_id": active_emergency_chat_id,
                    "weekly_rollover_pending": True,
                    "weekly_rollover_status": "awaiting_thread_archival",
                    "rollover_from_week": wk,
                    "rollover_to_week": wk + 1,
                }
            if next_t is None:
                return {
                    "active_weekly_chat_id": None,
                    "active_weekly_week_number": None,
                    "active_emergency_chat_id": active_emergency_chat_id,
                    "weekly_rollover_pending": True,
                    "weekly_rollover_status": "awaiting_next_thread_creation",
                    "rollover_from_week": wk,
                    "rollover_to_week": wk + 1,
                }

        # 2. Check if highest persisted weekly thread was archived without next weekly thread created
        persisted_weekly = sorted(
            [t for t in persisted_threads.values() if t.chat_type == AthenaChatThreadType.WEEKLY],
            key=lambda t: int(t.week_number or 1),
        )
        if persisted_weekly and persisted_weekly[-1].status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY:
            last_wk = int(persisted_weekly[-1].week_number or 1)
            next_cid = self.build_weekly_chat_id(clean_cycle, last_wk + 1)
            if next_cid not in persisted_threads:
                status_str = (
                    "awaiting_next_thread_creation"
                    if self.has_weekly_wrapup_message(clean_cycle, last_wk)
                    else "awaiting_weekly_wrapup"
                )
                return {
                    "active_weekly_chat_id": None,
                    "active_weekly_week_number": None,
                    "active_emergency_chat_id": active_emergency_chat_id,
                    "weekly_rollover_pending": True,
                    "weekly_rollover_status": status_str,
                    "rollover_from_week": last_wk,
                    "rollover_to_week": last_wk + 1,
                }

        auth_week, _, _ = self.get_authoritative_calendar_schedule(clean_cycle, as_of=eff_now)

        # 3. Check if Weekly Consilium cross-process execution lease is actively held
        active_lock = self._get_active_in_flight_lock(clean_cycle)
        if active_lock is not None and (active_lock.content or {}).get("consilium_type", "weekly") == "weekly":
            from_wk = max(1, (int(auth_week) - 1) if (auth_week and auth_week > 1) else 1)
            while self.is_weekly_chat_rollover_completed(clean_cycle, from_wk):
                from_wk += 1
            return {
                "active_weekly_chat_id": None,
                "active_weekly_week_number": None,
                "active_emergency_chat_id": active_emergency_chat_id,
                "weekly_rollover_pending": True,
                "weekly_rollover_status": "weekly_consilium_in_progress",
                "rollover_from_week": from_wk,
                "rollover_to_week": from_wk + 1,
            }

        # 4. Inspect weekly automation jobs & weekly plans when T0 boundary has elapsed (or job is running)
        job_rows = (
            self.db.query(ModelReport)
            .filter(ModelReport.cycle_id == clean_cycle)
            .filter(ModelReport.model == "aegis-automation-scheduler")
            .filter(ModelReport.report_type.like("auto_job_weekly_consilium_step_%"))
            .populate_existing()
            .all()
        )
        jobs_by_week: Dict[int, Dict[str, Dict[str, Any]]] = {}
        for row in job_rows:
            c = row.content or {}
            jtype = str(c.get("job_type") or "")
            idem = str(c.get("idempotency_key") or "")
            m_wk = re.search(r"_w(\d+)$", idem)
            if not m_wk:
                continue
            wk = int(m_wk.group(1))
            jobs_by_week.setdefault(wk, {})[jtype] = c

        for wk in sorted(jobs_by_week.keys()):
            if self.is_weekly_chat_rollover_completed(clean_cycle, wk):
                continue
            w_jobs = jobs_by_week[wk]
            for jtype, st_label in (
                ("weekly_consilium_step_a", "weekly_consilium_in_progress"),
                ("weekly_consilium_step_b", "awaiting_weekly_plan"),
                ("weekly_consilium_step_c", "awaiting_weekly_wrapup"),
            ):
                jc = w_jobs.get(jtype)
                if jc and jc.get("status") == "running":
                    return {
                        "active_weekly_chat_id": None,
                        "active_weekly_week_number": None,
                        "active_emergency_chat_id": active_emergency_chat_id,
                        "weekly_rollover_pending": True,
                        "weekly_rollover_status": st_label,
                        "rollover_from_week": wk,
                        "rollover_to_week": wk + 1,
                    }

        if auth_week is not None and auth_week > 1:
            plan_rows = self.report_repo.list_server_only(
                cycle_id=clean_cycle,
                report_type="athena_weekly_plan",
            )
            plan_weeks = {
                int((r.content or {}).get("week_number") or 0)
                for r in plan_rows
                if (r.content or {}).get("status", "active") == "active"
            }

            wk = int(auth_week) - 1
            next_cid = self.build_weekly_chat_id(clean_cycle, wk + 1)
            has_next_week_messages = any(
                isinstance(m, dict) and str(m.get("chat_id") or "") == next_cid
                for m in messages
            )
            if (
                not self.is_weekly_chat_rollover_completed(clean_cycle, wk)
                and next_cid not in persisted_threads
                and not has_next_week_messages
            ):
                w_jobs = jobs_by_week.get(wk, {})
                has_any_weekly_job = bool(w_jobs)
                step_a_done = self.is_weekly_consilium_completed(clean_cycle, wk) or (
                    w_jobs.get("weekly_consilium_step_a", {}).get("status") == "completed"
                )
                step_b_done = ((wk + 1) in plan_weeks) or (
                    w_jobs.get("weekly_consilium_step_b", {}).get("status") == "completed"
                )
                is_managed_rollover = (
                    has_any_weekly_job
                    or (wk in plan_weeks and (wk + 1) not in plan_weeks)
                    or (step_a_done and (wk in plan_weeks or (wk + 1) in plan_weeks))
                )
                if is_managed_rollover:
                    if not step_a_done:
                        rollover_status = "weekly_consilium_in_progress"
                    elif not step_b_done:
                        rollover_status = "awaiting_weekly_plan"
                    else:
                        rollover_status = "awaiting_weekly_wrapup"
                    return {
                        "active_weekly_chat_id": None,
                        "active_weekly_week_number": None,
                        "active_emergency_chat_id": active_emergency_chat_id,
                        "weekly_rollover_pending": True,
                        "weekly_rollover_status": rollover_status,
                        "rollover_from_week": wk,
                        "rollover_to_week": wk + 1,
                    }

        # No pending rollover: resolve the current active weekly chat thread
        if active_weekly_threads:
            # Prefer lowest-numbered active weekly thread after all archived weeks
            archived_weeks = {
                int(t.week_number or 1)
                for t in weekly_threads
                if t.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
            }
            max_archived = max(archived_weeks) if archived_weeks else 0
            candidates_after_archived = [
                t for t in active_weekly_threads if int(t.week_number or 1) > max_archived
            ]
            chosen = (
                min(candidates_after_archived, key=lambda t: int(t.week_number or 1))
                if candidates_after_archived
                else active_weekly_threads[-1]
            )
            active_wk_num = int(chosen.week_number or 1)
            active_wk_cid = chosen.chat_id
        else:
            active_wk_num = max(1, int(auth_week or 1))
            active_wk_cid = self.build_weekly_chat_id(clean_cycle, active_wk_num)

        return {
            "active_weekly_chat_id": active_wk_cid,
            "active_weekly_week_number": active_wk_num,
            "active_emergency_chat_id": active_emergency_chat_id,
            "weekly_rollover_pending": False,
            "weekly_rollover_status": "idle",
            "rollover_from_week": None,
            "rollover_to_week": None,
        }

    def get_chat_thread(
        self, cycle_id: str, chat_id: str
    ) -> Optional[AthenaChatThreadRecord]:
        clean_cid = chat_id.strip()
        for t in self.get_chat_threads(cycle_id):
            if t.chat_id == clean_cid:
                return t
        return None

    def _get_athena_chat_history_with_version(
        self, cycle_id: str
    ) -> Tuple[List[Dict[str, Any]], int]:
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
        )
        if not reports:
            return [], 0
        latest_report = reports[0]
        anchor_report = reports[-1]
        anchor_report_id = str(anchor_report.report_id or cycle_id).strip()
        latest_version = int(latest_report.version or 0)

        # Reconstruct full chronological message sequence in O(N) without O(N^2) copying:
        # - Legacy rows (without storage_format == "delta_v2") stored full snapshots up to that row.
        # - New rows (storage_format == "delta_v2") store only the delta message(s) appended in that version.
        raw_messages: List[Dict[str, Any]] = []
        for rep in reversed(reports):
            rep_content = rep.content or {}
            rep_msgs = rep_content.get("messages")
            if not isinstance(rep_msgs, list):
                continue
            if rep_content.get("storage_format") == "delta_v2":
                raw_messages.extend(rep_msgs)
            else:
                raw_messages = list(rep_msgs)

        anchor_dt = self.find_schedule_anchor_timestamp(cycle_id)
        default_weekly_chat_id = self.build_weekly_chat_id(cycle_id, 1)
        sanitized: List[Dict[str, Any]] = []
        for m in raw_messages:
            if not isinstance(m, dict) or not str(m.get("text", "")).strip():
                continue
            msg_idx = len(sanitized)
            sender_str = str(m.get("sender", "curator"))
            raw_msg_id = m.get("message_id")
            clean_msg_id = str(raw_msg_id).strip() if raw_msg_id is not None else ""
            if not clean_msg_id:
                clean_msg_id = self._derive_legacy_chat_message_id(
                    cycle_id=cycle_id,
                    anchor_report_id=anchor_report_id,
                    message_index=msg_idx,
                    sender=sender_str,
                )
            raw_week = m.get("week_number")
            raw_chat_id = m.get("chat_id")
            inferred_day: Optional[int] = None
            if raw_week is not None and str(raw_week).isdigit():
                eff_week = max(1, int(raw_week))
                week_attribution_source = "explicit"
            elif raw_chat_id is not None and str(raw_chat_id).strip():
                m_wk_chat = re.search(r"_w(\d+)$", str(raw_chat_id).strip())
                if m_wk_chat:
                    eff_week = max(1, int(m_wk_chat.group(1)))
                    week_attribution_source = "explicit"
                else:
                    eff_week = 1
                    week_attribution_source = "undetermined_legacy"
            else:
                msg_dt = self._parse_iso_datetime_utc(m.get("timestamp"))
                if anchor_dt is not None and msg_dt is not None:
                    if msg_dt < anchor_dt:
                        eff_week = 1
                        inferred_day = 1
                    else:
                        hours_elapsed = (msg_dt - anchor_dt).total_seconds() / 3600.0
                        eff_week = max(1, int(hours_elapsed // WEEKLY_SPRINT_HOURS) + 1)
                        inferred_day = min(
                            7, max(1, int((hours_elapsed % WEEKLY_SPRINT_HOURS) // 24) + 1)
                        )
                    week_attribution_source = "inferred_from_t0_timestamp"
                else:
                    eff_week = 1
                    week_attribution_source = "undetermined_legacy"
            clean_chat_id = (
                str(raw_chat_id).strip()
                if (raw_chat_id is not None and str(raw_chat_id).strip())
                else (
                    self.build_weekly_chat_id(cycle_id, eff_week)
                    if eff_week > 1
                    else default_weekly_chat_id
                )
            )
            raw_chat_type = m.get("chat_type")
            clean_chat_type = (
                str(raw_chat_type).strip()
                if (raw_chat_type is not None and str(raw_chat_type).strip())
                else ("emergency" if "_emg_" in clean_chat_id else "weekly")
            )
            item_dict: Dict[str, Any] = {
                "message_id": clean_msg_id,
                "sender": sender_str,
                "text": str(m.get("text", "")),
                "timestamp": str(m.get("timestamp", "")),
                "chat_id": clean_chat_id,
                "chat_type": clean_chat_type,
                "week_number": eff_week,
                "week_attribution_source": week_attribution_source,
            }
            if m.get("calendar_day") is None and inferred_day is not None:
                item_dict["calendar_day"] = inferred_day
            for opt_key in (
                "calendar_day",
                "goal_id",
                "question_id",
                "episode_id",
                "clinical_log_report_id",
                "event_type",
            ):
                if m.get(opt_key) is not None:
                    item_dict[opt_key] = m.get(opt_key)
            sanitized.append(item_dict)
        return sanitized, latest_version

    def save_athena_chat_message(
        self,
        cycle_id: str,
        sender: str,
        text: str,
        sprint_id: Optional[str] = None,
        timestamp: Optional[str] = None,
        message_id: Optional[str] = None,
        model_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        chat_type: Optional[str] = None,
        week_number: Optional[int] = None,
        calendar_day: Optional[int] = None,
        goal_id: Optional[str] = None,
        question_id: Optional[str] = None,
        episode_id: Optional[str] = None,
        clinical_log_report_id: Optional[str] = None,
        event_type: Optional[str] = None,
        commit: bool = True,
        max_retries: int = 8,
    ) -> ModelReport:
        """
        Appends a chat turn ('user' or 'curator') to the server-side chat history for cycle_id
        using delta_v2 storage (O(1) storage per append, eliminating O(N^2) history duplication).
        Prevents lost updates under cross-process concurrency by binding each append to
        expected_version = latest_version + 1 and re-reading the latest version on retry.
        Rejects new messages targeting an ARCHIVED_READ_ONLY thread with AthenaChatArchivedError.
        """
        if not self.cycle_repo.get(cycle_id):
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        sender_norm = sender.strip().lower()
        if sender_norm not in ("user", "curator", "model"):
            raise ValueError("sender must be 'user', 'curator', or 'model'.")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Chat message text cannot be empty.")

        msg_ts = self._parse_iso_datetime_utc(timestamp)
        effective_timestamp = timestamp or self._now_utc().isoformat()
        clean_text = text.strip()
        effective_sender = "user" if sender_norm == "user" else "curator"
        clean_message_id = (
            str(message_id).strip()
            if (message_id is not None and str(message_id).strip())
            else (
                f"msg_u_{uuid.uuid4().hex[:16]}"
                if effective_sender == "user"
                else f"msg_{uuid.uuid4().hex[:16]}"
            )
        )

        effective_retries = max(0, int(max_retries)) if commit else 0

        for attempt in range(effective_retries + 1):
            if attempt > 0:
                self.db.rollback()
                self.db.expire_all()
                time.sleep(0.015 * attempt)
                bind = self.db.get_bind()
                if bind is not None and bind.dialect.name == "sqlite":
                    self.db.execute(sql_text("BEGIN IMMEDIATE"))
            elif commit and not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.expire_all()

            try:
                resolved_sprint_id = self._resolve_or_create_sprint_id(
                    cycle_id, sprint_id, as_of=msg_ts, commit=commit
                )
                eff_week = week_number
                if eff_week is None and resolved_sprint_id:
                    m_wk = re.search(r"[_-]w(\d+)$", str(resolved_sprint_id))
                    if m_wk:
                        eff_week = int(m_wk.group(1))
                if eff_week is None:
                    auth_wk, auth_dy, _ = self.get_authoritative_calendar_schedule(
                        cycle_id, as_of=msg_ts or self._now_utc()
                    )
                    eff_week = int(auth_wk or 1)
                    if calendar_day is None and auth_dy is not None:
                        calendar_day = int(auth_dy)
                eff_week = max(1, int(eff_week or 1))

                persisted_threads = self._load_persisted_threads_map(cycle_id)
                explicit_chat_id = str(chat_id).strip() if (chat_id and str(chat_id).strip()) else None
                if explicit_chat_id:
                    resolved_chat_id = explicit_chat_id
                elif episode_id and str(episode_id).strip():
                    resolved_chat_id = self.build_emergency_chat_id(cycle_id, str(episode_id).strip())
                else:
                    candidate_cid = self.build_weekly_chat_id(cycle_id, eff_week)
                    cand_thread = persisted_threads.get(candidate_cid)
                    if (
                        cand_thread is not None
                        and cand_thread.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
                    ):
                        active_wk_threads = sorted(
                            [
                                t
                                for t in persisted_threads.values()
                                if t.chat_type == AthenaChatThreadType.WEEKLY
                                and t.status == AthenaChatThreadStatus.ACTIVE
                            ],
                            key=lambda t: int(t.week_number or 1),
                        )
                        if active_wk_threads:
                            chosen_t = active_wk_threads[-1]
                            resolved_chat_id = chosen_t.chat_id
                            eff_week = int(chosen_t.week_number or eff_week)
                        else:
                            resolved_chat_id = candidate_cid
                    else:
                        resolved_chat_id = candidate_cid

                resolved_chat_type = (
                    str(chat_type).strip()
                    if (chat_type and str(chat_type).strip())
                    else ("emergency" if "_emg_" in resolved_chat_id else "weekly")
                )

                # Enforce read-only protection on ARCHIVED_READ_ONLY threads
                target_thread = persisted_threads.get(resolved_chat_id)
                if (
                    target_thread is not None
                    and target_thread.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
                ):
                    raise AthenaChatArchivedError(
                        f"Athena chat thread '{resolved_chat_id}' is archived (read-only) and cannot accept new messages.",
                        cycle_id=cycle_id,
                        chat_id=resolved_chat_id,
                    )

                existing_messages, latest_version = self._get_athena_chat_history_with_version(
                    cycle_id
                )
                expected_version = latest_version + 1
                msg_entry: Dict[str, Any] = {
                    "message_id": clean_message_id,
                    "sender": effective_sender,
                    "text": clean_text,
                    "timestamp": effective_timestamp,
                    "chat_id": resolved_chat_id,
                    "chat_type": resolved_chat_type,
                    "week_number": eff_week,
                }
                if calendar_day is not None:
                    msg_entry["calendar_day"] = int(calendar_day)
                if goal_id:
                    msg_entry["goal_id"] = str(goal_id)
                if question_id:
                    msg_entry["question_id"] = str(question_id)
                if episode_id:
                    msg_entry["episode_id"] = str(episode_id)
                if clinical_log_report_id:
                    msg_entry["clinical_log_report_id"] = str(clinical_log_report_id)
                if event_type:
                    msg_entry["event_type"] = str(event_type)

                eff_hist_model = model_id or resolve_gateway_report_model(
                    self.gateway,
                    GeminiModelRole.FLASH,
                    GeminiClinicalTask.ATHENA_CHAT_TURN,
                )
                return self.report_repo.create_next_version(
                    cycle_id=cycle_id,
                    sprint_id=resolved_sprint_id,
                    model=eff_hist_model,
                    report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                    content={
                        "agent_role": AegisAgentRole.ATHENA_CURATOR.value,
                        "storage_format": "delta_v2",
                        "chat_id": resolved_chat_id,
                        "chat_type": resolved_chat_type,
                        "week_number": eff_week,
                        "sequence_index": len(existing_messages) + 1,
                        "messages": [msg_entry],
                    },
                    expected_version=expected_version,
                    max_retries=0,
                    commit=commit,
                )
            except AthenaChatArchivedError:
                if commit:
                    self.db.rollback()
                raise
            except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                if commit:
                    self.db.rollback()
                if attempt < effective_retries:
                    continue
                if isinstance(exc, ReportVersionConflictError):
                    raise
                raise ReportVersionConflictError(
                    f"Concurrent modification conflict while appending Athena chat message for cycle '{cycle_id}': {exc}"
                ) from exc
            except BaseException:
                if commit:
                    self.db.rollback()
                raise

        raise ReportVersionConflictError(
            f"Exhausted retries ({effective_retries}) appending Athena chat message for cycle '{cycle_id}'."
        )

    def get_athena_chat_history(
        self, cycle_id: str, chat_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        messages, _ = self._get_athena_chat_history_with_version(cycle_id)
        if chat_id is not None and str(chat_id).strip():
            target_cid = str(chat_id).strip()
            return [m for m in messages if m.get("chat_id") == target_cid]
        return messages

    def get_latest_curator_message_id(self, cycle_id: str) -> Optional[str]:
        """
        Returns the stable `message_id` of the latest committed, patient-visible
        Athena ('curator') message for `cycle_id` in authoritative server append order.
        Strictly excludes user messages, server_only clinical reports, and uncommitted turns.
        """
        messages, _ = self._get_athena_chat_history_with_version(cycle_id)
        for msg in reversed(messages):
            if not isinstance(msg, dict):
                continue
            if str(msg.get("sender", "")).strip().lower() != "curator":
                continue
            msg_id = str(msg.get("message_id") or "").strip()
            if msg_id:
                return msg_id
        return None

    # ==========================================================================
    # 2. SERVER-SIDE ACTIVE STRATEGY & SESSION REFRESH FOR ATHENA
    # ==========================================================================

    def get_active_athena_context(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
        *,
        include_chat_history: bool = True,
    ) -> ActiveAthenaStrategyContext:
        """
        Returns the authoritative, latest active strategy and system prompt for Athena.
        - Checks versioned 'athena_active_strategy' reports first (created by Weekly Consilium).
        - Falls back to the Primary Consilium 'chief_physician_internal' report (v1) if no weekly
          sprint has completed yet.
        - Always embeds the latest strategy into Athena's system prompt while preserving chat_history.
        """
        if not self.cycle_repo.get(cycle_id):
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        strategy_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
        )

        if strategy_reports:
            latest = strategy_reports[0]
            c = latest.content or {}
            active_strategy_text = str(c.get("active_strategy_text", "")).strip()
            clinical_background_text = str(
                c.get("clinical_background_text", "Deep correction of the Chief Physician's strategy based on weekly dynamics")
            ).strip()
            deputy_synthesis_text = str(c.get("deputy_synthesis_text", "")).strip()
            source_consilium = str(c.get("source_consilium", "weekly_consilium"))
            strategy_status = str(c.get("strategy_status", "updated"))
            strategy_version = int(c.get("strategy_version", latest.version))
            sprint_id = latest.sprint_id
        else:
            # Fallback to Primary Consilium (Stage 3.2) baseline strategy (v1)
            pro_primary = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type="chief_physician_internal",
            )
            flash_primary = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type="deputy_chief_physician_internal",
            )
            if not pro_primary or not flash_primary:
                raise ConsiliumContextMissingError(
                    f"No active strategy found for cycle '{cycle_id}': Primary Consilium has not been executed yet."
                )
            pro_c = pro_primary[0].content or {}
            flash_c = flash_primary[0].content or {}
            active_strategy_text = str(pro_c.get("pro_general_shelf", "")).strip()
            clinical_background_text = str(pro_c.get("pro_training_shelf", "")).strip()
            deputy_synthesis_text = str(flash_c.get("flash_general_shelf", "")).strip()
            source_consilium = "primary_consilium"
            strategy_status = "initial"
            strategy_version = 1
            sprint_id = pro_primary[0].sprint_id

        effective_dt = as_of or self._now_utc()
        if self.find_schedule_anchor_timestamp(cycle_id) is not None:
            active_sprint = self.resolve_active_sprint_id(
                cycle_id, as_of=effective_dt, create_if_missing=False
            )
            logs = self.get_seven_day_athena_logs(
                cycle_id=cycle_id, sprint_id=active_sprint, reference_date=effective_dt
            )
        else:
            logs = self.get_seven_day_athena_logs(
                cycle_id=cycle_id, sprint_id=sprint_id, reference_date=effective_dt
            )
        athena_logs_summary = self.format_athena_diary_for_consilium(logs)

        full_curator_context = "\n".join(
            [
                "=== GUIDELINES AND CLINICAL ROUTE FROM CHIEF PHYSICIAN (PRO) ===",
                active_strategy_text,
                "",
                "=== DEEP CLINICAL ANALYSIS AND SYNDROMES (PRO TRAINING) ===",
                clinical_background_text,
                "",
                "=== PRIMARY SYNTHESIS (FLASH) ===",
                deputy_synthesis_text,
                athena_logs_summary,
            ]
        )

        ref_state = self.get_referral_state_for_athena(cycle_id)
        referral_ctx_block = build_athena_referral_context_block(ref_state)
        system_prompt = build_athena_system_prompt(
            full_curator_context,
            referral_context_block=referral_ctx_block,
        )
        chat_history = self.get_athena_chat_history(cycle_id) if include_chat_history else []

        return ActiveAthenaStrategyContext(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            strategy_version=strategy_version,
            source_consilium=source_consilium,
            strategy_status=strategy_status,
            active_strategy_text=active_strategy_text,
            clinical_background_text=clinical_background_text,
            deputy_synthesis_text=deputy_synthesis_text,
            athena_logs_summary=athena_logs_summary,
            daily_question_limit=3,
            system_prompt=system_prompt,
            chat_history=chat_history,
        )

    def sync_athena_session(
        self,
        cycle_id: str,
        cached_session: Optional[AthenaSessionState] = None,
    ) -> AthenaSessionState:
        """
        Ensures that any subsequent Athena turn uses the latest server-side strategy.
        Eliminates the CuratorAgent.initializeSession() stale-instruction defect by
        automatically forcing a system_prompt refresh whenever `strategy_version` changes
        (e.g. v1 -> v2 after Weekly Consilium), while preserving 100% of `chat_history`.
        """
        latest_ctx = self.get_active_athena_context(cycle_id)

        needs_reinit = (
            cached_session is None
            or cached_session.cycle_id != cycle_id
            or cached_session.applied_strategy_version != latest_ctx.strategy_version
            or cached_session.system_prompt != latest_ctx.system_prompt
        )

        # Merge/preserve any in-memory chat history with server-persisted chat history
        preserved_history = list(latest_ctx.chat_history)
        if cached_session is not None and len(cached_session.chat_history) > len(preserved_history):
            preserved_history = list(cached_session.chat_history)

        return AthenaSessionState(
            cycle_id=cycle_id,
            sprint_id=latest_ctx.sprint_id,
            applied_strategy_version=latest_ctx.strategy_version,
            system_prompt=latest_ctx.system_prompt,
            chat_history=preserved_history,
            was_reinitialized=needs_reinit,
        )

    # ==========================================================================
    # 3. INTERNAL CONTEXT LOADERS FOR WEEKLY CONSILIUM
    # ==========================================================================

    @staticmethod
    def _extract_ledger_recorded_dt(lr: ModelReport) -> Optional[datetime]:
        lr_c = lr.content or {}
        lr_iso = lr_c.get("recorded_at") or lr_c.get("created_at_utc")
        if not lr_iso:
            for h in (lr_c.get("observations_history") or []):
                if isinstance(h, dict) and h.get("recorded_at"):
                    lr_iso = h.get("recorded_at")
                    break
        if not lr_iso:
            for m in (lr_c.get("active_markers") or {}).values():
                if isinstance(m, dict) and m.get("recorded_at"):
                    lr_iso = m.get("recorded_at")
                    break
        if lr_iso and isinstance(lr_iso, str):
            try:
                dt = datetime.fromisoformat(lr_iso)
                return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
            except Exception:
                pass
        if lr.created_at is not None:
            dt = lr.created_at
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt
        return None

    def _load_lab_revision_context_for_weekly(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Gathers completed background Lab Revision results, current laboratory ledger state,
        cooldown / pending status, and OCR audit limitations as of the sprint cutoff `as_of`.
        Does NOT launch the 10-model cascade or reset cooldowns.
        """
        eff_as_of = (
            as_of.replace(tzinfo=timezone.utc)
            if (as_of is not None and as_of.tzinfo is None)
            else as_of
        )

        from app.services.lab_revision_consilium_service import BACKGROUND_LAB_REVISION_REPORT_TYPE
        from app.services.lab_scheduling_service import LabSchedulingService
        from app.schemas.lab_scheduling import LabDocumentStatus

        # 1. Query all completed background Lab Revision reports up to as_of
        all_rev_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=BACKGROUND_LAB_REVISION_REPORT_TYPE,
        )
        completed_revisions: List[ModelReport] = []
        for r in all_rev_reports:
            r_c = r.content or {}
            r_iso = r_c.get("completed_at_utc") or r_c.get("created_at_utc")
            r_dt = None
            if r_iso and isinstance(r_iso, str):
                try:
                    r_dt = datetime.fromisoformat(r_iso)
                except Exception:
                    pass
            if r_dt is None:
                r_dt = r.created_at
            if r_dt is not None:
                eff_r_dt = r_dt.replace(tzinfo=timezone.utc) if r_dt.tzinfo is None else r_dt
                if eff_as_of is not None and eff_r_dt > eff_as_of:
                    continue
            completed_revisions.append(r)

        # Sort ascending by evaluated_ledger_version, then version
        completed_revisions.sort(
            key=lambda rep: (
                int((rep.content or {}).get("evaluated_ledger_version", 0)),
                rep.version,
            )
        )

        latest_rev = completed_revisions[-1] if completed_revisions else None
        latest_eval_ver = (
            int((latest_rev.content or {}).get("evaluated_ledger_version", 0))
            if latest_rev
            else 0
        )
        latest_report_id = latest_rev.report_id if latest_rev else None
        prior_revisions = completed_revisions[:-1] if len(completed_revisions) > 1 else []

        # 2. Query laboratory ledger state as of as_of
        ledger_rows = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="laboratory_ledger",
        )
        valid_ledgers: List[ModelReport] = []
        for lr in ledger_rows:
            eff_lr_dt = self._extract_ledger_recorded_dt(lr)
            if eff_as_of is not None and eff_lr_dt is not None and eff_lr_dt > eff_as_of:
                continue
            valid_ledgers.append(lr)

        valid_ledgers.sort(key=lambda l: int((l.content or {}).get("ledger_version", l.version)))
        latest_ledger_row = valid_ledgers[-1] if valid_ledgers else None
        current_ledger_version = (
            int((latest_ledger_row.content or {}).get("ledger_version", latest_ledger_row.version))
            if latest_ledger_row
            else 0
        )
        active_markers = (
            (latest_ledger_row.content or {}).get("active_markers", {})
            if latest_ledger_row
            else {}
        )
        observations_history = (
            (latest_ledger_row.content or {}).get("observations_history", [])
            if latest_ledger_row
            else []
        )

        # 3. Query scheduling service for pending tasks and cooldown
        sched_svc = LabSchedulingService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        pending_task = sched_svc.get_pending_task(cycle_id)
        sched_status = sched_svc.get_scheduling_status(cycle_id)

        from app.services.lab_context_service import get_last_evaluated_ledger_version
        last_eval_from_consilium = get_last_evaluated_ledger_version(self.db, cycle_id, as_of=as_of)
        effective_eval_ver = max(latest_eval_ver, last_eval_from_consilium)

        has_newer_labs = current_ledger_version > effective_eval_ver
        unreviewed_markers: List[Dict[str, Any]] = []

        if has_newer_labs:
            eval_ledger_row = None
            for lr in valid_ledgers:
                ver_val = int((lr.content or {}).get("ledger_version", lr.version))
                if ver_val == effective_eval_ver:
                    eval_ledger_row = lr
                    break
            eval_active = (eval_ledger_row.content or {}).get("active_markers", {}) if eval_ledger_row else {}
            eval_history_ids = {
                obs.get("observation_id")
                for obs in (eval_ledger_row.content or {}).get("observations_history", [])
                if isinstance(obs, dict) and obs.get("observation_id")
            } if eval_ledger_row else set()

            for k, obs_dict in active_markers.items():
                if (
                    k not in eval_active
                    or eval_active[k] != obs_dict
                    or obs_dict.get("observation_id") not in eval_history_ids
                ):
                    unreviewed_markers.append(obs_dict)

            for h_obs in observations_history:
                if isinstance(h_obs, dict) and h_obs.get("observation_id") not in eval_history_ids:
                    if not any(u.get("observation_id") == h_obs.get("observation_id") for u in unreviewed_markers):
                        unreviewed_markers.append(h_obs)

        # 4. Status determination
        if has_newer_labs:
            is_in_cooldown = bool(
                sched_status.cooldown_until_utc or sched_status.debounce_until_utc or pending_task
            )
            if is_in_cooldown:
                status_code = "pending_revision_in_cooldown"
                status_text = "NEW LABORATORY MARKERS PENDING REVISION IN 72-HOUR COOLDOWN"
                instruction_text = (
                    f"Current laboratory ledger is at v{current_ledger_version}, whereas the latest completed "
                    f"background Lab Revision evaluated only up to v{latest_eval_ver}. "
                    f"New or modified laboratory markers ({len(unreviewed_markers)} item(s)) have arrived but the "
                    f"10-model Lab Revision is currently pending in its 72-hour cooldown / 15-minute debounce window. "
                    f"MANDATORY CLINICAL DIRECTIVE: This Weekly Consilium MUST evaluate all current laboratory markers directly "
                    f"from the ledger. Prior Lab Revision conclusions evaluated ONLY up to ledger v{latest_eval_ver} and must NOT "
                    f"be cited as evaluating the new markers. Do NOT reset the 72-hour cooldown or force-run Lab Revision out of order."
                )
            else:
                status_code = "pending_revision"
                status_text = "NEW LABORATORY MARKERS PENDING BACKGROUND REVISION"
                instruction_text = (
                    f"Current ledger is at v{current_ledger_version}, while latest Lab Revision evaluated up to v{latest_eval_ver}. "
                    f"Evaluate the new markers directly in this Weekly Consilium."
                )
        elif latest_rev is not None or effective_eval_ver >= current_ledger_version:
            status_code = "up_to_date"
            status_text = "LAB REVISION UP TO DATE"
            instruction_text = (
                f"Current laboratory ledger v{current_ledger_version} is fully evaluated by previous consilium "
                f"(report {latest_report_id or 'primary'})."
            )
        elif current_ledger_version > 0:
            status_code = "no_prior_lab_revision"
            status_text = "NO PRIOR LAB REVISION PERFORMED"
            instruction_text = (
                f"All laboratory markers in ledger v{current_ledger_version} must be evaluated directly "
                f"by this Weekly Consilium."
            )
        else:
            status_code = "no_labs"
            status_text = "NO LABORATORY DATA"
            instruction_text = "No laboratory data has been registered for this cycle."

        # 5. Data limitations & OCR errors
        all_docs = sched_svc.get_document_records(cycle_id)
        ocr_limitations: List[str] = []
        for doc in all_docs:
            if doc.status == LabDocumentStatus.ERROR or doc.status == "error":
                ocr_limitations.append(
                    f"Document '{doc.filename}' uploaded {doc.created_at_utc}: OCR failed ({doc.error_message or 'Unreadable'}). "
                    "Original file preserved securely in Safe; data not parsed into active ledger."
                )

        # 6. Build structured markdown text
        lines = [
            "=== BACKGROUND 10-MODEL LAB REVISION CONTEXT ===",
            f"Status: {status_text} (code: {status_code})",
            f"Directive: {instruction_text}",
            f"Current Ledger Version: v{current_ledger_version}",
            f"Evaluated Ledger Version by Lab Revision: v{latest_eval_ver}",
        ]
        if unreviewed_markers:
            lines.append("")
            lines.append("UNREVIEWED NEW LABORATORY MARKERS (Awaiting scheduled revision; evaluate directly now):")
            for m in unreviewed_markers:
                m_name = m.get("display_name") or m.get("marker_key", "unknown")
                m_val = m.get("value")
                m_unit = m.get("unit") or ""
                m_date = m.get("sample_date") or "N/A"
                m_ref = m.get("reference_range")
                ref_str = f", ref: {m_ref}" if m_ref else ""
                lines.append(f"- {m_name}: {m_val} {m_unit} (sample_date: {m_date}{ref_str})")

        if latest_rev:
            c = latest_rev.content or {}
            chief = c.get("chief_report") or {}
            deputy = c.get("deputy_report") or {}
            lines.append("")
            lines.append(f"LATEST COMPLETED LAB REVISION REPORT (ID: {latest_report_id}, evaluated v{latest_eval_ver}):")
            lines.append(f"- Chief Analytical Summary: {chief.get('analytical_summary', c.get('summary', 'N/A'))}")
            if chief.get("observed_facts"):
                lines.append(f"- Observed Facts & Trends: {json.dumps(chief['observed_facts'], ensure_ascii=False)}")
            if chief.get("clinical_hypotheses"):
                lines.append(f"- Clinical Hypotheses: {json.dumps(chief['clinical_hypotheses'], ensure_ascii=False)}")
            if chief.get("uncertainties_and_data_deficits"):
                lines.append(f"- Data Uncertainties & Deficits: {json.dumps(chief['uncertainties_and_data_deficits'], ensure_ascii=False)}")
            if chief.get("questions_for_weekly_consilium"):
                lines.append(f"- Questions for Weekly Consilium: {json.dumps(chief['questions_for_weekly_consilium'], ensure_ascii=False)}")
            if deputy.get("deputy_synthesis"):
                lines.append(f"- Deputy Flash Synthesis: {deputy['deputy_synthesis']}")
            if deputy.get("specialist_discrepancies"):
                lines.append(f"- Specialist Discrepancies: {json.dumps(deputy['specialist_discrepancies'], ensure_ascii=False)}")
            if deputy.get("clinical_correlations"):
                lines.append(f"- Clinical Correlations: {json.dumps(deputy['clinical_correlations'], ensure_ascii=False)}")

        if prior_revisions:
            lines.append("")
            lines.append("PREVIOUS COMPLETED LAB REVISIONS HISTORY:")
            for pr in prior_revisions:
                pr_c = pr.content or {}
                pr_eval = pr_c.get("evaluated_ledger_version", 0)
                pr_sum = (pr_c.get("chief_report") or {}).get("analytical_summary") or pr_c.get("summary") or "N/A"
                lines.append(f"- Report {pr.report_id} (evaluated v{pr_eval}, completed {pr_c.get('completed_at_utc', 'N/A')}): {pr_sum}")

        if ocr_limitations:
            lines.append("")
            lines.append("DATA LIMITATIONS & OCR AUDIT:")
            for ocr_lim in ocr_limitations:
                lines.append(f"- {ocr_lim}")

        lines.append("")
        lines.append("CRITICAL CONSILIUM POLICY:")
        lines.append("1. Parallel Lab Revision reports are advisory analytical inputs and DO NOT replace the authoritative judgment of this Weekly Consilium.")
        lines.append("2. Only the Chief Physician of the Weekly Consilium has the authority to update or continue the active patient strategy.")
        lines.append("3. If new markers arrived during cooldown, evaluate them directly from the ledger without relying on outdated revision conclusions.")

        formatted_text = "\n".join(lines)

        return {
            "status_code": status_code,
            "status_text": status_text,
            "current_ledger_version": current_ledger_version,
            "latest_eval_ver": latest_eval_ver,
            "latest_report_id": latest_report_id,
            "has_newer_labs": has_newer_labs,
            "unreviewed_markers": unreviewed_markers,
            "completed_revisions_count": len(completed_revisions),
            "ocr_limitations": ocr_limitations,
            "formatted_text": formatted_text,
        }

    def _load_previous_consilium_context(
        self, cycle_id: str, as_of: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """
        Loads the baseline Primary Consilium outputs and any prior Weekly Consilium
        outputs from server_only storage without re-running M1, Vision, or 8 Flash-Lite.
        Respects observation cutoff `as_of` for lab records and measurements.
        """
        pro_primary_list = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="chief_physician_internal",
        )
        flash_primary_list = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="deputy_chief_physician_internal",
        )
        primary_overall_list = self.report_repo.list_client_facing(
            cycle_id=cycle_id,
            report_type="user_overall_report",
        )
        if not pro_primary_list or not flash_primary_list or not primary_overall_list:
            raise ConsiliumContextMissingError(
                f"Cannot run Weekly Consilium for cycle '{cycle_id}': Primary Consilium "
                "('user_overall_report', 'deputy_chief_physician_internal' and 'chief_physician_internal') "
                "has not been completed yet."
            )

        pro_latest = pro_primary_list[0].content or {}
        flash_latest = flash_primary_list[0].content or {}
        pro_initial = pro_primary_list[-1].content or {}
        flash_initial = flash_primary_list[-1].content or {}

        # Check if prior weekly sprints or active strategy versions exist
        strategy_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
        )
        prior_weekly_flash = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
        )
        prior_weekly_pro = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=WEEKLY_CHIEF_INTERNAL_REPORT_TYPE,
        )

        if strategy_reports:
            latest_strat_c = strategy_reports[0].content or {}
            latest_pro_strategy = str(
                latest_strat_c.get("active_strategy_text")
                or pro_latest.get("pro_general_shelf", "")
            )
            latest_flash_general = str(
                latest_strat_c.get("deputy_synthesis_text")
                or flash_latest.get("flash_general_shelf", "")
            )
        else:
            latest_flash_general = (
                str(prior_weekly_flash[0].content.get("weekly_deputy_analysis", ""))
                if prior_weekly_flash
                else str(flash_latest.get("flash_general_shelf", ""))
            )
            latest_pro_strategy = (
                str(prior_weekly_pro[0].content.get("updated_weekly_strategy", ""))
                if prior_weekly_pro
                else str(pro_latest.get("pro_general_shelf", ""))
            )
        latest_flash_training = str(flash_latest.get("flash_training_shelf", ""))
        latest_pro_training = str(pro_latest.get("pro_training_shelf", ""))

        # Load stored 8 organ specialist conclusions from latest full consilium (Primary or Lab-Revision; read-only)
        organ_summaries: List[str] = []
        for system_key in SYSTEM_KEYS:
            role_val = AegisAgentRole.for_system_key(system_key).value
            sys_reports = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=role_val,
            )
            if sys_reports:
                sys_c = sys_reports[0].content or {}
                gen_shelf = (sys_c.get("system_logic") or {}).get("system_general_shelf", "No data")
                train_shelf = (sys_c.get("training_sandbox") or {}).get("system_training_shelf", "No data")
                organ_summaries.append(
                    f"--- BLOCK: {system_key.upper()} ---\n"
                    f"Main conclusion: {gen_shelf}\n"
                    f"Training log: {train_shelf}\n"
                )

        # Load latest vitals measurements via O(1)-RAM targeted lookup (HR-05 Phase 4A),
        # preventing operational watch HR bursts from shadowing BP/SpO2 and avoiding loading 2,000 ORM rows.
        latest_vitals = self.measurement_repo.get_latest_vital_metrics(
            cycle_id=cycle_id,
            is_historical=False,
            is_simulated=False,
            measured_at_lt=as_of,
        )
        systolic = latest_vitals.get("systolic")
        diastolic = latest_vitals.get("diastolic")
        pulse = latest_vitals.get("pulse")
        spo2 = latest_vitals.get("spo2")

        from app.services.ecg_context_service import assemble_consilium_ecg_context

        ecg_ctx = assemble_consilium_ecg_context(self.db, cycle_id)
        ecg_summary = ecg_ctx.ecg_summary

        anamnesis_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        )
        anamnesis_summary = (
            (anamnesis_reports[0].content or {}).get("user_view", {})
            if anamnesis_reports
            else {}
        )

        # Determine the latest laboratory state as of cutoff and distinguish data evaluated by the
        # last Full Consilium (Primary or Lab-Revision) from new unreviewed lab changes.
        from app.services.lab_context_service import assemble_consilium_laboratory_context, LaboratoryConsiliumContext
        from app.services.lab_context_service import get_last_evaluated_ledger_version

        target_as_of_ledger_ver = None
        has_ledger_records = bool(
            self.report_repo.list_server_only(cycle_id=cycle_id, report_type="laboratory_ledger")
        )
        if as_of is not None and has_ledger_records:
            eff_as_of = as_of.replace(tzinfo=timezone.utc) if as_of.tzinfo is None else as_of
            ledger_rows = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type="laboratory_ledger",
            )
            valid_ledgers: List[Any] = []
            for lr in ledger_rows:
                eff_lr_dt = self._extract_ledger_recorded_dt(lr)
                if eff_lr_dt is not None and eff_lr_dt <= eff_as_of:
                    valid_ledgers.append(lr)
            if valid_ledgers:
                valid_ledgers.sort(key=lambda l: int((l.content or {}).get("ledger_version", l.version)))
                target_as_of_ledger_ver = int(
                    (valid_ledgers[-1].content or {}).get("ledger_version", valid_ledgers[-1].version)
                )
            else:
                # No ledger existed as of this cutoff date
                target_as_of_ledger_ver = 0

        if target_as_of_ledger_ver == 0:
            latest_lab_ctx = LaboratoryConsiliumContext(
                ledger_version=0,
                shared_labs_table={},
                laboratory_history=[],
                source="empty",
            )
        else:
            latest_lab_ctx = assemble_consilium_laboratory_context(
                self.db, cycle_id, ledger_version=target_as_of_ledger_ver
            )

        last_evaluated_ver = get_last_evaluated_ledger_version(self.db, cycle_id, as_of=as_of)

        unreviewed_pending_labs: Dict[str, Any] = {}
        pending_removed_marker_keys: List[str] = []

        if latest_lab_ctx.ledger_version > last_evaluated_ver and last_evaluated_ver > 0:
            from app.services.lab_context_service import LaboratoryLedgerVersionNotFoundError

            eval_lab_ctx = None
            try:
                eval_lab_ctx = assemble_consilium_laboratory_context(
                    self.db, cycle_id, ledger_version=last_evaluated_ver
                )
            except LaboratoryLedgerVersionNotFoundError:
                eval_lab_ctx = None

            if eval_lab_ctx is not None:
                shared_labs_shelf = eval_lab_ctx.shared_labs_table

                # 1. Detect removed or invalidated markers (previously active in evaluated shelf, now missing)
                pending_removed_marker_keys = [
                    k for k in shared_labs_shelf if k not in latest_lab_ctx.shared_labs_table
                ]

                # 2. Collect signatures of all observations evaluated by previous consilium
                evaluated_obs_keys = {
                    obs.get("observation_id")
                    or (
                        obs.get("marker_key"),
                        str(obs.get("value")),
                        str(obs.get("sample_date")),
                        str(obs.get("recorded_at")),
                    )
                    for obs in eval_lab_ctx.laboratory_history
                }

                # 3. Detect new observations in history (new dated studies, corrections, etc.)
                new_observations = [
                    obs
                    for obs in latest_lab_ctx.laboratory_history
                    if (
                        obs.get("observation_id")
                        or (
                            obs.get("marker_key"),
                            str(obs.get("value")),
                            str(obs.get("sample_date")),
                            str(obs.get("recorded_at")),
                        )
                    )
                    not in evaluated_obs_keys
                ]
                new_obs_marker_keys = {
                    obs.get("marker_key") for obs in new_observations if obs.get("marker_key")
                }

                # 4. Form unreviewed_pending_labs:
                # - newly added active markers
                # - mutated active markers (value, unit, date, ref range, etc.)
                # - active markers that received new dated observations in history (even if active value is identical)
                for k, marker_val in latest_lab_ctx.shared_labs_table.items():
                    if (
                        k not in shared_labs_shelf
                        or shared_labs_shelf[k] != marker_val
                        or k in new_obs_marker_keys
                    ):
                        unreviewed_pending_labs[k] = marker_val

                # Since ledger_version > last_evaluated_ver, new lab data was committed to ledger
                has_unreviewed_lab_changes = True
            else:
                # Safe indeterminate fallback if requested evaluated ledger version is missing from database
                shared_labs_shelf = {}
                unreviewed_pending_labs = dict(latest_lab_ctx.shared_labs_table)
                pending_removed_marker_keys = []
                has_unreviewed_lab_changes = bool(
                    latest_lab_ctx.shared_labs_table or latest_lab_ctx.laboratory_history
                )
        elif last_evaluated_ver == 0 and latest_lab_ctx.ledger_version > 0:
            # Audit Remediation C-4:
            # Ledger exists, but has NEVER been evaluated by a full consilium (or Primary ran on fallback).
            # Safe indeterminate state: do not invent evaluated markers.
            shared_labs_shelf = {}
            unreviewed_pending_labs = dict(latest_lab_ctx.shared_labs_table)
            pending_removed_marker_keys = []
            has_unreviewed_lab_changes = bool(latest_lab_ctx.shared_labs_table or latest_lab_ctx.laboratory_history)
        else:
            shared_labs_shelf = latest_lab_ctx.shared_labs_table
            has_unreviewed_lab_changes = False

        # Full chronological observations history is always provided so no dated studies are lost
        laboratory_history = latest_lab_ctx.laboratory_history

        initial_context_payload: Dict[str, Any] = {
            "cycle_id": cycle_id,
            "anamnesis_user_view": anamnesis_summary,
            "shared_labs_shelf": shared_labs_shelf,
            "evaluated_ledger_version": last_evaluated_ver,
            "latest_ledger_version": latest_lab_ctx.ledger_version,
            "has_unreviewed_lab_changes": has_unreviewed_lab_changes,
            "unreviewed_pending_labs": unreviewed_pending_labs,
            "pending_removed_marker_keys": pending_removed_marker_keys,
            "laboratory_history": laboratory_history,
            "ecg_context": ecg_ctx.to_dict(),
        }
        if as_of is not None:
            eff_window_end = as_of.replace(tzinfo=timezone.utc) if as_of.tzinfo is None else as_of.astimezone(timezone.utc)
            initial_context_payload["observation_window_end_date"] = eff_window_end.strftime("%Y-%m-%d")
            initial_context_payload["observation_window_end_utc"] = eff_window_end.isoformat()

        initial_context_lines = [
            "=== ANAMNESIS AND INPUT DATA ===",
            json.dumps(
                initial_context_payload,
                ensure_ascii=False,
            ),
            "",
            "=== VITAL MARKERS (SMART WATCH / LIVE) ===",
            f"Blood pressure: {systolic if systolic is not None else '--'}/{diastolic if diastolic is not None else '--'} mmHg",
            f"Heart rate (Pulse): {pulse if pulse is not None else '--'} bpm",
            f"Oxygen saturation (SpO2): {spo2 if spo2 is not None else '--'}%",
            f"ECG status: {ecg_summary}",
            "",
            "=== CONCLUSIONS OF 8 ORGAN SYSTEM AGENTS ===",
            "\n".join(organ_summaries),
            "=== SYNTHESIS (GEMINI FLASH) ===",
            "Main conclusion:",
            latest_flash_general,
            "",
            "Training output:",
            latest_flash_training,
            "",
            "=== ACTIVE CHIEF PHYSICIAN STRATEGY (GEMINI PRO) ===",
            latest_pro_strategy,
            "",
            "=== CHIEF PHYSICIAN CLINICAL TRAINING SANDBOX ===",
            latest_pro_training,
        ]

        # Load background lab revision context respecting observation cutoff `as_of`
        lab_rev_ctx = self._load_lab_revision_context_for_weekly(cycle_id, as_of=as_of)
        if lab_rev_ctx.get("formatted_text"):
            initial_context_lines.extend([
                "",
                lab_rev_ctx["formatted_text"],
            ])

        return {
            "initial_context": "\n".join(initial_context_lines),
            "latest_pro_strategy": latest_pro_strategy,
            "latest_pro_training": latest_pro_training,
            "primary_flash_general": str(flash_initial.get("flash_general_shelf", "")),
            "primary_pro_general": str(pro_initial.get("pro_general_shelf", "")),
            "primary_pro_training": str(pro_initial.get("pro_training_shelf", "")),
            "shared_labs_shelf": shared_labs_shelf,
            "unreviewed_pending_labs": unreviewed_pending_labs,
            "pending_removed_marker_keys": pending_removed_marker_keys,
            "has_unreviewed_lab_changes": has_unreviewed_lab_changes,
            "laboratory_history": laboratory_history,
            "evaluated_ledger_version": last_evaluated_ver,
            "latest_ledger_version": latest_lab_ctx.ledger_version,
            "lab_revision_context": lab_rev_ctx,
        }

    # ==========================================================================
    # 4. WEEKLY CONSILIUM EXECUTION (STRICTLY FLASH -> PRO)
    # ==========================================================================

    async def run_weekly_consilium(
        self,
        cycle_id: str,
        sprint_id: Optional[str] = None,
        report_date: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> WeeklyConsiliumClientResponse:
        """
        Executes the server-side Weekly Consilium for `cycle_id`:
        1. Strictly calls ONLY Gemini Flash (Deputy Chief Physician) -> Gemini Pro (Chief Physician).
           Never calls the 8 Flash-Lite models, Anamnesis M1, or Vision OCR/ECG.
        2. Passes previous conclusions, active strategy, and the 7-day Athena diary to Flash and Pro.
        3. Validates and quality-checks Flash's 8 dated system updates and Pro's weekly overall report.
        4. Persists all server_only and client_facing reports, active Athena strategy version,
           execution log, and sprint completion inside a single atomic database transaction without closing the cycle.
        5. Protected by distributed cross-process SQLite lease, background heartbeat renewal, and fencing.
        6. Idempotent: retrying a completed operation or key immediately recovers results with zero AI calls.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")
        if cycle.status != "active":
            raise ConsiliumCycleInactiveError(
                f"Cannot run Weekly Consilium on non-active cycle '{cycle_id}' (status='{cycle.status}')."
            )

        # 1. Fast idempotency check (pre-lock)
        if idempotency_key and idempotency_key.strip():
            clean_idemp = idempotency_key.strip()
            existing_logs = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=WEEKLY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
            )
            for log in existing_logs:
                if (log.content or {}).get("idempotency_key") == clean_idemp:
                    recovered = self.recover_completed_response(
                        cycle_id, sprint_id=log.sprint_id
                    )
                    if recovered is not None:
                        return recovered

        # 2. Check if requested sprint_id is foreign or already completed,
        # or if retrying without sprint_id when the current week is already completed
        if sprint_id is not None and sprint_id.strip():
            existing_sprint = self.sprint_repo.get(sprint_id.strip())
            if existing_sprint is not None:
                if existing_sprint.cycle_id != cycle_id:
                    raise ConsiliumSprintConflictError(
                        f"Sprint '{sprint_id.strip()}' belongs to cycle '{existing_sprint.cycle_id}', not '{cycle_id}'."
                    )
                if existing_sprint.status == "completed":
                    recovered = self.recover_completed_response(
                        cycle_id, sprint_id=sprint_id.strip()
                    )
                    if recovered is not None:
                        return recovered
        else:
            active_sprint = self.sprint_repo.get_active_for_cycle(cycle_id)
            if active_sprint is None:
                existing_sprints = self.sprint_repo.list_by_cycle(cycle_id)
                if existing_sprints:
                    latest_sprint = existing_sprints[-1]
                    if latest_sprint.status == "completed":
                        recovered = self.recover_completed_response(
                            cycle_id, sprint_id=latest_sprint.sprint_id
                        )
                        if recovered is not None:
                            return recovered

        resolved_date = (
            report_date.strip()
            if isinstance(report_date, str) and report_date.strip()
            else self._now_utc().strftime("%Y-%m-%d")
        )

        async with self._get_weekly_lock(cycle_id):
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.expire_all()

            # 3. Double-checked locking idempotency
            if idempotency_key and idempotency_key.strip():
                clean_idemp = idempotency_key.strip()
                existing_logs = self.report_repo.list_server_only(
                    cycle_id=cycle_id,
                    report_type=WEEKLY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
                )
                for log in existing_logs:
                    if (log.content or {}).get("idempotency_key") == clean_idemp:
                        recovered = self.recover_completed_response(
                            cycle_id, sprint_id=log.sprint_id
                        )
                        if recovered is not None:
                            return recovered

            if sprint_id is not None and sprint_id.strip():
                clean_target_sprint = sprint_id.strip()
                existing_sprint = self.sprint_repo.get(clean_target_sprint)
                if existing_sprint is not None:
                    if existing_sprint.cycle_id != cycle_id:
                        raise ConsiliumSprintConflictError(
                            f"Sprint '{clean_target_sprint}' belongs to cycle '{existing_sprint.cycle_id}', not '{cycle_id}'."
                        )
                    if existing_sprint.status == "completed":
                        recovered = self.recover_completed_response(
                            cycle_id, sprint_id=clean_target_sprint
                        )
                        if recovered is not None:
                            return recovered
                recovered_direct = self.recover_completed_response(
                    cycle_id, sprint_id=clean_target_sprint
                )
                if recovered_direct is not None:
                    return recovered_direct
            else:
                active_sprint = self.sprint_repo.get_active_for_cycle(cycle_id)
                if active_sprint is None:
                    existing_sprints = self.sprint_repo.list_by_cycle(cycle_id)
                    if existing_sprints:
                        latest_sprint = existing_sprints[-1]
                        if latest_sprint.status == "completed":
                            recovered = self.recover_completed_response(
                                cycle_id, sprint_id=latest_sprint.sprint_id
                            )
                            if recovered is not None:
                                return recovered

            # 4. Acquire cross-process SQLite lease with fencing token
            lease_owner_id = self._acquire_cross_process_lease(
                cycle_id, idempotency_key=idempotency_key
            )

            weekly_audit_ctx = AuditContext(
                patient_id=cycle.patient_id,
                cycle_id=cycle_id,
                sprint_id=sprint_id,
                stage="weekly_consilium",
                audit_service=getattr(self.gateway, "audit_service", None),
            )
            audit_token = set_current_audit_context(weekly_audit_ctx)

            try:
                # Resolve target sprint metadata before DB writes
                existing_sprints = self.sprint_repo.list_by_cycle(cycle_id)
                if sprint_id is not None:
                    target_sprint = self.sprint_repo.get(sprint_id)
                    if target_sprint is not None and target_sprint.cycle_id != cycle_id:
                        raise ConsiliumSprintConflictError(
                            f"Sprint '{sprint_id}' belongs to cycle '{target_sprint.cycle_id}', not '{cycle_id}'."
                        )
                    resolved_sprint_id = sprint_id
                    if target_sprint is not None and target_sprint.sprint_number is not None:
                        resolved_sprint_number = target_sprint.sprint_number
                    else:
                        m = re.search(r'[_-]w(\d+)$', sprint_id)
                        if m:
                            resolved_sprint_number = int(m.group(1))
                        else:
                            resolved_sprint_number = len(existing_sprints) + 1
                else:
                    anchor_dt = self.find_schedule_anchor_timestamp(cycle_id)
                    if anchor_dt is not None:
                        completed_numbers = {
                            s.sprint_number for s in existing_sprints
                            if s.status == "completed" and self.recover_completed_response(cycle_id, sprint_id=s.sprint_id) is not None
                        }
                        next_num = 1
                        while next_num in completed_numbers:
                            next_num += 1
                        resolved_sprint_number = next_num
                        resolved_sprint_id = f"sprint_{cycle_id}_w{resolved_sprint_number}"[:64]
                    else:
                        active_sprint = self.sprint_repo.get_active_for_cycle(cycle_id)
                        if active_sprint is not None:
                            resolved_sprint_id = active_sprint.sprint_id
                            resolved_sprint_number = active_sprint.sprint_number
                        else:
                            resolved_sprint_number = len(existing_sprints) + 1
                            resolved_sprint_id = f"sprint_{cycle_id}_w{resolved_sprint_number}"[:64]

                # 5. Determine observation window and load previous conclusions, active strategy, and 7-day Athena diary
                window_start, window_end = self.resolve_sprint_observation_window(
                    cycle_id=cycle_id,
                    sprint_number=resolved_sprint_number,
                    sprint_id=resolved_sprint_id,
                    reference_date=resolved_date,
                )
                prev_ctx = self._load_previous_consilium_context(cycle_id, as_of=window_end)
                from app.services.athena_daily_journal_service import AthenaDailyJournalService
                journal_service = AthenaDailyJournalService(
                    db=self.db, now_provider=self.now_provider
                )
                journals_diary = journal_service.format_seven_day_journals_for_consilium(
                    cycle_id=cycle_id,
                    sprint_number=resolved_sprint_number,
                    sprint_end_dt=window_end,
                )
                if journals_diary:
                    athena_diary_str = journals_diary
                else:
                    seven_day_logs = self.get_seven_day_athena_logs(
                        cycle_id=cycle_id,
                        sprint_id=resolved_sprint_id,
                        reference_date=resolved_date,
                        sprint_number=resolved_sprint_number,
                    )
                    athena_diary_str = self.format_athena_diary_for_consilium(seven_day_logs)

                lab_rev_data = prev_ctx.get("lab_revision_context") or {}
                lab_rev_formatted = str(lab_rev_data.get("formatted_text") or "")

                # 6. STAGE 1: Execute Weekly Deputy Chief Physician (Gemini Flash) with lease renewal
                weekly_audit_ctx.sprint_id = resolved_sprint_id
                wk_src_reports: List[str] = []
                for wk_rt in (
                    "chief_physician_internal",
                    "weekly_chief_physician_internal",
                    "athena_active_strategy",
                    "background_lab_revision_report",
                ):
                    latest_wk_r = self.report_repo.get_latest_by_type(
                        cycle_id=cycle_id,
                        report_type=wk_rt,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                    )
                    if latest_wk_r is not None and latest_wk_r.report_id not in wk_src_reports:
                        wk_src_reports.append(latest_wk_r.report_id)
                weekly_audit_ctx.source_report_ids = wk_src_reports
                weekly_audit_ctx.stage = "weekly_consilium_deputy"
                weekly_audit_ctx.prompt_builder = "consilium_prompts.build_weekly_flash_prompt"

                flash_prompt = build_weekly_flash_prompt(
                    initial_context=prev_ctx["initial_context"],
                    athena_diary=athena_diary_str,
                    lab_revision_context=lab_rev_formatted,
                )
                flash_output: WeeklyFlashMasterOutput = await self._execute_with_lease_renewal(
                    cycle_id,
                    lease_owner_id,
                    lambda: self.gateway.generate_structured(
                        prompt=flash_prompt,
                        response_schema=WeeklyFlashMasterOutput,
                        model=GeminiModelRole.FLASH,
                        max_output_tokens=WEEKLY_DEPUTY_MAX_OUTPUT_TOKENS,
                    ),
                )
                weekly_deputy_call_id = getattr(self.gateway, "last_call_id", None)

                # 7. STAGE 2: Execute Weekly Chief Physician (Gemini Pro) with lease renewal
                weekly_audit_ctx.stage = "weekly_consilium_chief"
                weekly_audit_ctx.prompt_builder = "consilium_prompts.build_weekly_pro_prompt"
                weekly_audit_ctx.source_call_ids = (
                    [weekly_deputy_call_id] if weekly_deputy_call_id else []
                )
                previous_strategy_context = (
                    f"Current Active Strategy:\n{prev_ctx['latest_pro_strategy']}\n\n"
                    f"Clinical Background:\n{prev_ctx['latest_pro_training']}\n\n"
                    f"Baseline & Current Input Context:\n{prev_ctx['initial_context']}"
                )
                draft_weekly_reports_dict = flash_output.user_system_reports.to_dict()
                pro_prompt = build_weekly_pro_prompt(
                    flash_analysis=flash_output.weekly_deputy_analysis,
                    athena_diary=athena_diary_str,
                    previous_strategy_context=previous_strategy_context,
                    draft_weekly_system_reports_json=json.dumps(
                        draft_weekly_reports_dict, ensure_ascii=False
                    ),
                    lab_revision_context=lab_rev_formatted,
                )
                pro_output: WeeklyProMasterOutput = await self._execute_with_lease_renewal(
                    cycle_id,
                    lease_owner_id,
                    lambda: self.gateway.generate_structured(
                        prompt=pro_prompt,
                        response_schema=WeeklyProMasterOutput,
                        model=GeminiModelRole.PRO,
                        max_output_tokens=WEEKLY_CHIEF_MAX_OUTPUT_TOKENS,
                    ),
                )
                weekly_chief_call_id = getattr(self.gateway, "last_call_id", None)

                # 8. Chief Physician Quality Gate (BEFORE any database writes)
                if not pro_output.flash_quality_review.approved_for_publication:
                    reason = (
                        pro_output.flash_quality_review.rejection_reason
                        or "Chief Physician (Pro) rejected publication of weekly user-facing reports."
                    )
                    raise ConsiliumQualityRejectionError(reason)

                # Apply Pro's deterministic corrections over Flash's 8 weekly system updates
                final_system_updates: Dict[str, Dict[str, Any]] = {
                    k: dict(v) for k, v in draft_weekly_reports_dict.items()
                }
                for corrected_key, corrected_text in (
                    pro_output.flash_quality_review.corrected_user_system_reports.items()
                ):
                    if corrected_key not in SYSTEM_KEYS:
                        raise ConsiliumQualityRejectionError(
                            f"Invalid system key '{corrected_key}' in Pro weekly quality review."
                        )
                    validated_text = validate_no_guaranteed_unchanged_claim(
                        corrected_text,
                        f"Corrected weekly summary for '{corrected_key}'",
                    )
                    final_system_updates[corrected_key]["summary"] = validated_text

                # Ensure all 8 systems are present and non-empty
                if set(final_system_updates.keys()) != set(SYSTEM_KEYS) or any(
                    not isinstance(final_system_updates.get(k, {}).get("summary"), str)
                    or not final_system_updates[k]["summary"].strip()
                    for k in SYSTEM_KEYS
                ):
                    raise ConsiliumQualityRejectionError(
                        "Incomplete 8-system weekly updates after quality review; aborting publication."
                    )

                # 9. Atomic single-transaction persistence under fencing check
                try:
                    # Fencing check & atomic removal of execution lease in uncommitted transaction
                    self._verify_and_delete_cross_process_lease_uncommitted(
                        cycle_id, lease_owner_id
                    )

                    # Ensure sprint row exists and mark it completed without closing the parent cycle
                    if self.sprint_repo.get(resolved_sprint_id) is None:
                        self.sprint_repo.create(
                            sprint_id=resolved_sprint_id,
                            cycle_id=cycle_id,
                            sprint_number=resolved_sprint_number,
                            status="active",
                            commit=False,
                        )
                    self.sprint_repo.complete_sprint(
                        sprint_id=resolved_sprint_id,
                        commit=False,
                    )

                    weekly_deputy_model_id = resolve_gateway_report_model(
                        self.gateway,
                        GeminiModelRole.FLASH,
                        GeminiClinicalTask.WEEKLY_DEPUTY,
                    )
                    weekly_chief_model_id = resolve_gateway_report_model(
                        self.gateway,
                        GeminiModelRole.PRO,
                        GeminiClinicalTask.WEEKLY_CHIEF,
                    )
                    primary_chief_model_id = resolve_gateway_report_model(
                        self.gateway,
                        GeminiModelRole.PRO,
                        GeminiClinicalTask.PRIMARY_CHIEF,
                    )

                    # Seed v1 of athena_active_strategy from Primary Consilium if not yet seeded
                    if (
                        self.report_repo.get_latest_version_number(
                            cycle_id=cycle_id,
                            report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
                            privacy_level=PrivacyLevel.SERVER_ONLY,
                        )
                        == 0
                    ):
                        self.report_repo.create_next_version(
                            cycle_id=cycle_id,
                            sprint_id=None,
                            model=primary_chief_model_id,
                            report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
                            privacy_level=PrivacyLevel.SERVER_ONLY,
                            content={
                                "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
                                "source_consilium": "primary_consilium",
                                "strategy_status": "initial",
                                "strategy_version": 1,
                                "active_strategy_text": prev_ctx["primary_pro_general"],
                                "clinical_background_text": prev_ctx["primary_pro_training"],
                                "deputy_synthesis_text": prev_ctx["primary_flash_general"],
                                "daily_question_limit": 3,
                            },
                            commit=False,
                        )

                    corrected_keys_set = set(
                        pro_output.flash_quality_review.corrected_user_system_reports.keys()
                    )

                    # Save server_only Weekly Deputy Flash report
                    deputy_internal_content: Dict[str, Any] = {
                        "agent_role": AegisAgentRole.DEPUTY_CHIEF_PHYSICIAN.value,
                        "consilium_stage": "weekly_consilium",
                        "clinical_task": GeminiClinicalTask.WEEKLY_DEPUTY.value,
                        "author_model": weekly_deputy_model_id,
                        "sprint_id": resolved_sprint_id,
                        "sprint_number": resolved_sprint_number,
                        "weekly_deputy_analysis": flash_output.weekly_deputy_analysis,
                        "draft_user_system_reports": draft_weekly_reports_dict,
                    }
                    if weekly_deputy_call_id:
                        deputy_internal_content["audit_call_id"] = weekly_deputy_call_id
                    self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        sprint_id=resolved_sprint_id,
                        model=weekly_deputy_model_id,
                        report_type=WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                        content=deputy_internal_content,
                        commit=False,
                    )

                    # Save server_only Weekly Chief Physician Pro report
                    chief_internal_content: Dict[str, Any] = {
                        "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
                        "consilium_stage": "weekly_consilium",
                        "clinical_task": GeminiClinicalTask.WEEKLY_CHIEF.value,
                        "author_model": weekly_chief_model_id,
                        "reviewed_deputy_model": weekly_deputy_model_id,
                        "corrected_system_keys": sorted(list(corrected_keys_set)),
                        "sprint_id": resolved_sprint_id,
                        "sprint_number": resolved_sprint_number,
                        "updated_weekly_strategy": pro_output.updated_weekly_strategy,
                        "strategy_status": pro_output.strategy_status,
                        "flash_quality_review": pro_output.flash_quality_review.model_dump(),
                        "referral_decision": (
                            pro_output.referral_decision.model_dump()
                            if pro_output.referral_decision is not None
                            else None
                        ),
                    }
                    if weekly_chief_call_id:
                        chief_internal_content["audit_call_id"] = weekly_chief_call_id
                    self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        sprint_id=resolved_sprint_id,
                        model=weekly_chief_model_id,
                        report_type=WEEKLY_CHIEF_INTERNAL_REPORT_TYPE,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                        content=chief_internal_content,
                        commit=False,
                    )

                    # Stage 8A.1: Manage server_only referral lifecycle state if recommended by Chief Physician Pro
                    if pro_output.referral_decision and pro_output.referral_decision.recommended:
                        self._persist_referral_decision_uncommitted(
                            cycle_id=cycle_id,
                            patient_id=cycle.patient_id,
                            sprint_id=resolved_sprint_id,
                            sprint_number=resolved_sprint_number,
                            decision=pro_output.referral_decision,
                        )

                    # Save new active Athena strategy version linked to cycle_id, sprint_id, and version
                    next_strategy_ver = (
                        self.report_repo.get_latest_version_number(
                            cycle_id=cycle_id,
                            report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
                            privacy_level=PrivacyLevel.SERVER_ONLY,
                        )
                        + 1
                    )
                    self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        sprint_id=resolved_sprint_id,
                        model=weekly_chief_model_id,
                        report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                        content={
                            "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
                            "source_consilium": "weekly_consilium",
                            "strategy_status": pro_output.strategy_status,
                            "strategy_version": next_strategy_ver,
                            "sprint_id": resolved_sprint_id,
                            "sprint_number": resolved_sprint_number,
                            "active_strategy_text": pro_output.updated_weekly_strategy,
                            "clinical_background_text": (
                                "Deep correction of the Chief Physician's strategy based on weekly dynamics\n\n"
                                + prev_ctx["latest_pro_training"]
                            ),
                            "deputy_synthesis_text": flash_output.weekly_deputy_analysis,
                            "daily_question_limit": 3,
                        },
                        commit=False,
                    )

                    # Save 8 client_facing dated system reports for Atlas (preserving historical entries)
                    client_system_reports: Dict[str, ClientModelReportResponse] = {}
                    for system_key in SYSTEM_KEYS:
                        sys_report_type = f"system_user_report_{system_key}"
                        prior_versions = self.report_repo.list_versions(
                            cycle_id=cycle_id,
                            report_type=sys_report_type,
                            privacy_level=PrivacyLevel.CLIENT_FACING,
                        )
                        historical_entries: List[Dict[str, Any]] = []
                        if prior_versions:
                            latest_prior_entries = (prior_versions[-1].content or {}).get("entries", [])
                            if isinstance(latest_prior_entries, list):
                                historical_entries = [dict(e) for e in latest_prior_entries if isinstance(e, dict)]

                        verified_summary = final_system_updates[system_key]["summary"]
                        has_changes = bool(final_system_updates[system_key]["has_changes"])
                        was_corrected = system_key in corrected_keys_set
                        new_dated_entry = {
                            "date": resolved_date,
                            "summary": verified_summary,
                            "has_changes": has_changes,
                        }
                        combined_entries = historical_entries + [new_dated_entry]

                        saved_sys_report = self.report_repo.create_next_version(
                            cycle_id=cycle_id,
                            sprint_id=resolved_sprint_id,
                            model=weekly_deputy_model_id,
                            report_type=sys_report_type,
                            privacy_level=PrivacyLevel.CLIENT_FACING,
                            content={
                                "title": f"{SYSTEM_TITLES[system_key]} Overview",
                                "summary": verified_summary,
                                "report_date": resolved_date,
                                "system_key": system_key,
                                "has_changes": has_changes,
                                "metrics": {
                                    "sprint_number": resolved_sprint_number,
                                    "author_model": weekly_deputy_model_id,
                                    "reviewed_by_model": weekly_chief_model_id,
                                    "was_corrected_by_chief": bool(was_corrected),
                                    "final_author_model": (
                                        weekly_chief_model_id if was_corrected else weekly_deputy_model_id
                                    ),
                                    "consilium_stage": "weekly_consilium",
                                },
                                "entries": combined_entries,
                            },
                            commit=False,
                        )
                        client_system_reports[system_key] = ClientModelReportResponse.model_validate(
                            saved_sys_report
                        )

                    # Save client_facing weekly overall report for the Client Vault
                    saved_overall_report = self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        sprint_id=resolved_sprint_id,
                        model=weekly_chief_model_id,
                        report_type=WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
                        privacy_level=PrivacyLevel.CLIENT_FACING,
                        content={
                            "title": pro_output.weekly_overall_report.title,
                            "summary": pro_output.weekly_overall_report.summary,
                            "report_date": resolved_date,
                            "highlights": list(pro_output.weekly_overall_report.highlights),
                            "metrics": {
                                "sprint_number": resolved_sprint_number,
                                "author_model": weekly_chief_model_id,
                                "consilium_stage": "weekly_consilium",
                            },
                        },
                        commit=False,
                    )
                    validated_overall = ClientModelReportResponse.model_validate(saved_overall_report)

                    # Save weekly consilium execution log for audit and idempotency
                    self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        sprint_id=resolved_sprint_id,
                        model="aegis-weekly-consilium-pipeline",
                        report_type=WEEKLY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                        content={
                            "lease_owner_id": lease_owner_id,
                            "idempotency_key": idempotency_key,
                            "sprint_id": resolved_sprint_id,
                            "sprint_number": resolved_sprint_number,
                            "report_date": resolved_date,
                            "execution_date_utc": self._now_utc().isoformat(),
                            "observation_period_start_utc": window_start.isoformat(),
                            "observation_period_end_utc": window_end.isoformat(),
                            "completed_at_utc": self._now_utc().isoformat(),
                            "system_count": len(final_system_updates),
                            "lab_ledger_version": lab_rev_data.get("current_ledger_version"),
                            "evaluated_lab_revision_version": lab_rev_data.get("latest_eval_ver"),
                            "lab_revision_report_id": lab_rev_data.get("latest_report_id"),
                            "lab_revision_status": lab_rev_data.get("status_code"),
                            "referral_recommended": bool(
                                pro_output.referral_decision and pro_output.referral_decision.recommended
                            ),
                        },
                        commit=False,
                    )

                    # Stage 8B.1: Multi-layer fencing against in-flight execution races
                    fresh_cycle = self.cycle_repo.get_fresh(cycle_id)
                    if fresh_cycle is None or fresh_cycle.status != "active":
                        self.db.rollback()
                        raise ConsiliumCycleInactiveError(
                            f"Weekly Consilium aborting commit for cycle '{cycle_id}': "
                            f"cycle is no longer active (status='{getattr(fresh_cycle, 'status', None)}')."
                        )

                    self.db.commit()
                except Exception:
                    self.db.rollback()
                    raise

                # NOTIF-01: Emit one consolidated Weekly Medical Update notification strictly
                # after committing all updated CLIENT_FACING medical system & overall reports.
                if fresh_cycle is not None and fresh_cycle.patient_id:
                    from app.services.user_notification_service import UserNotificationService

                    UserNotificationService(
                        db=self.db,
                        now_provider=self.now_provider,
                    ).emit_weekly_medical_update(
                        patient_id=fresh_cycle.patient_id,
                        cycle_id=cycle_id,
                        sprint_id=resolved_sprint_id,
                        sprint_number=resolved_sprint_number,
                    )

                return WeeklyConsiliumClientResponse(
                    cycle_id=cycle_id,
                    sprint_id=resolved_sprint_id,
                    sprint_number=resolved_sprint_number,
                    report_date=resolved_date,
                    overall_report=validated_overall,
                    system_reports=client_system_reports,
                )
            finally:
                reset_current_audit_context(audit_token)
                self._release_cross_process_lease_safe(cycle_id, lease_owner_id)

    # ==========================================================================
    # 5. C5.4-C2-A: HIERARCHICAL ATHENA STORAGE PROJECTION
    # Patient -> Clinical Cycle -> Athena -> Week N -> Category -> Records
    # ==========================================================================

    @staticmethod
    def _extract_week_from_sprint_id(sprint_id: Optional[str], default_week: int = 1) -> int:
        if sprint_id and isinstance(sprint_id, str):
            m = re.search(r"[_-]w(\d+)$", sprint_id.strip())
            if m:
                return max(1, int(m.group(1)))
        return max(1, int(default_week or 1))

    def build_athena_hierarchy_tree(self, cycle_id: str) -> AthenaHierarchyTreeResponse:
        """
        Builds the authoritative server-side logical hierarchy of all Athena records for a cycle:
        Patient -> Clinical Cycle -> Athena -> Week N -> Category -> Records.

        Each Week N contains 5 canonical subsections:
        1. Regular Chat (`regular_chat`)
        2. Emergency (`emergency`) — including boundary-crossing episode references (`is_cross_week_reference=True`)
           without duplicating the underlying medical report in SQLite.
        3. Weekly Plan & Goals (`weekly_plan_and_goals`)
        4. Daily Journals (`daily_journals`) — Day 1..Day 7 journals and linked daily Wellness reports.
        5. Weekly Summary (`weekly_summary`) — Weekly Consilium results, approved client report references,
           active strategy update, and Daily Athena's weekly summary message.
        """
        clean_cycle = cycle_id.strip()
        cycle = self.cycle_repo.get(clean_cycle)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{clean_cycle}' not found.")

        patient_id = cycle.patient_id
        anchor_dt = self.find_schedule_anchor_timestamp(clean_cycle)
        all_reports = self.db.scalars(
            select(ModelReport)
            .where(ModelReport.cycle_id == clean_cycle)
            .order_by(ModelReport.created_at.asc(), ModelReport.version.asc())
        ).all()

        threads_list = self.get_chat_threads(clean_cycle)
        threads_by_id = {t.chat_id: t for t in threads_list}
        chat_messages = self.get_athena_chat_history(clean_cycle)

        # Discover all week numbers present in the cycle
        discovered_weeks: set[int] = {1}
        for s in self.sprint_repo.list_by_cycle(clean_cycle):
            if s.sprint_number and s.sprint_number >= 1:
                discovered_weeks.add(int(s.sprint_number))
        for t in threads_list:
            if t.week_number and t.week_number >= 1:
                discovered_weeks.add(int(t.week_number))
        for m in chat_messages:
            wk = m.get("week_number")
            if wk and int(wk) >= 1:
                discovered_weeks.add(int(wk))
        for r in all_reports:
            c = r.content or {}
            for wk_key in ("week_number", "calendar_week", "sprint_number"):
                val = c.get(wk_key)
                if isinstance(val, int) and val >= 1:
                    discovered_weeks.add(val)
            metrics = c.get("metrics") if isinstance(c.get("metrics"), dict) else {}
            if isinstance(metrics.get("sprint_number"), int) and metrics["sprint_number"] >= 1:
                discovered_weeks.add(int(metrics["sprint_number"]))
            if r.sprint_id:
                discovered_weeks.add(self._extract_week_from_sprint_id(r.sprint_id, 1))
            touched = c.get("touched_weeks")
            if isinstance(touched, list):
                for tw in touched:
                    if isinstance(tw, int) and tw >= 1:
                        discovered_weeks.add(tw)

        max_week = max(discovered_weeks) if discovered_weeks else 1
        week_numbers = list(range(1, max_week + 1))

        # Initialize week nodes and their 5 categories
        category_titles = {
            AthenaHierarchyCategory.REGULAR_CHAT: "Regular Chat",
            AthenaHierarchyCategory.EMERGENCY: "Emergency",
            AthenaHierarchyCategory.WEEKLY_PLAN_AND_GOALS: "Weekly Plan & Goals",
            AthenaHierarchyCategory.DAILY_JOURNALS: "Daily Journals",
            AthenaHierarchyCategory.WEEKLY_SUMMARY: "Weekly Summary",
        }
        weeks_map: Dict[int, AthenaHierarchyWeekNode] = {}
        for wk in week_numbers:
            reg_cid = self.build_weekly_chat_id(clean_cycle, wk)
            reg_thread = threads_by_id.get(reg_cid)
            reg_status = (
                reg_thread.status.value
                if reg_thread is not None
                else AthenaChatThreadStatus.ACTIVE.value
            )
            cats: Dict[str, AthenaHierarchyCategoryNode] = {}
            for cat_enum in AthenaHierarchyCategory:
                cats[cat_enum.value] = AthenaHierarchyCategoryNode(
                    category=cat_enum,
                    title=category_titles[cat_enum],
                    week_number=wk,
                    record_count=0,
                    records=[],
                    metadata={},
                )
            weeks_map[wk] = AthenaHierarchyWeekNode(
                week_number=wk,
                sprint_id=f"sprint_{clean_cycle}_w{wk}"[:64],
                regular_chat_id=reg_cid,
                regular_chat_status=reg_status,
                categories=cats,
            )

        primary_report_assignments: List[str] = []
        unique_report_ids: set[str] = set()

        def _add_record(wk_num: int, cat: AthenaHierarchyCategory, ref: AthenaHierarchyRecordRef) -> None:
            target_wk = wk_num if wk_num in weeks_map else 1
            node = weeks_map[target_wk].categories[cat.value]
            node.records.append(ref)
            node.record_count = len(node.records)
            if ref.report_id:
                unique_report_ids.add(ref.report_id)
                if not ref.is_cross_week_reference and ref.record_kind != "chat_message":
                    primary_report_assignments.append(ref.report_id)

        # 1. Place chat messages into Regular Chat, Emergency, or Weekly Summary
        for msg in chat_messages:
            msg_id = str(msg.get("message_id") or "")
            cid = str(msg.get("chat_id") or self.build_weekly_chat_id(clean_cycle, 1))
            ctype = str(msg.get("chat_type") or ("emergency" if "_emg_" in cid else "weekly"))
            wk = int(msg.get("week_number") or 1)
            c_day = msg.get("calendar_day")
            ev_type = str(msg.get("event_type") or "")
            ep_id = msg.get("episode_id")
            sender = str(msg.get("sender") or "curator")
            text_preview = str(msg.get("text") or "")[:200]

            if ev_type == "weekly_wrapup":
                target_cat = AthenaHierarchyCategory.WEEKLY_SUMMARY
                rec_kind = "weekly_wrapup_message"
            elif ctype == "emergency" or "_emg_" in cid or ep_id:
                target_cat = AthenaHierarchyCategory.EMERGENCY
                rec_kind = "emergency_chat_message"
            else:
                target_cat = AthenaHierarchyCategory.REGULAR_CHAT
                rec_kind = "chat_message"

            _add_record(
                wk,
                target_cat,
                AthenaHierarchyRecordRef(
                    record_id=msg_id,
                    record_kind=rec_kind,
                    report_id=None,
                    report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
                    privacy_level=PrivacyLevel.CLIENT_FACING.value,
                    patient_id=patient_id,
                    cycle_id=clean_cycle,
                    week_number=wk,
                    calendar_day=int(c_day) if isinstance(c_day, int) and 1 <= c_day <= 7 else None,
                    category=target_cat,
                    chat_id=cid,
                    episode_id=str(ep_id) if ep_id else None,
                    goal_id=str(msg["goal_id"]) if msg.get("goal_id") else None,
                    question_id=str(msg["question_id"]) if msg.get("question_id") else None,
                    clinical_log_report_id=(
                        str(msg["clinical_log_report_id"])
                        if msg.get("clinical_log_report_id")
                        else None
                    ),
                    status=ev_type or sender,
                    week_attribution_source=str(msg.get("week_attribution_source") or "explicit"),
                    created_at_utc=str(msg.get("timestamp") or ""),
                    title_or_summary=f"[{sender}] {text_preview}",
                ),
            )

        # 2. Group latest versions of stateful entities so superseded versions don't pollute primary counts
        latest_mode2_by_episode: Dict[str, ModelReport] = {}
        latest_weekly_plan_by_week: Dict[int, ModelReport] = {}
        latest_routine_q_by_id: Dict[str, ModelReport] = {}

        for r in all_reports:
            c = r.content or {}
            if r.report_type == "athena_mode2_episode" and c.get("episode_id"):
                latest_mode2_by_episode[str(c["episode_id"])] = r
            elif r.report_type == "athena_weekly_plan":
                wk = int(c.get("week_number") or self._extract_week_from_sprint_id(r.sprint_id, 1))
                latest_weekly_plan_by_week[wk] = r
            elif r.report_type == "athena_routine_question" and c.get("question_id"):
                latest_routine_q_by_id[str(c["question_id"])] = r

        # 2a. Mode 2 / Emergency Episodes (including cross-week references without duplication)
        for ep_id, r in latest_mode2_by_episode.items():
            c = r.content or {}
            origin_wk = int(
                c.get("calendar_week")
                or self._extract_week_from_sprint_id(r.sprint_id, 1)
            )
            c_day = c.get("calendar_day")
            emg_cid = str(
                c.get("emergency_chat_id")
                or self.build_emergency_chat_id(clean_cycle, ep_id)
            )
            raw_touched = c.get("touched_weeks")
            touched_weeks = (
                sorted(list({int(w) for w in raw_touched if isinstance(w, int) and w >= 1}))
                if isinstance(raw_touched, list) and raw_touched
                else [origin_wk]
            )
            if origin_wk not in touched_weeks:
                touched_weeks = sorted([origin_wk] + touched_weeks)

            for wk in touched_weeks:
                is_ref = (wk != origin_wk)
                _add_record(
                    wk,
                    AthenaHierarchyCategory.EMERGENCY,
                    AthenaHierarchyRecordRef(
                        record_id=ep_id if not is_ref else f"{ep_id}_ref_w{wk}",
                        record_kind="mode2_episode" if not is_ref else "mode2_episode_cross_week_ref",
                        report_id=r.report_id,
                        report_type=r.report_type,
                        version=r.version,
                        privacy_level=r.privacy_level,
                        patient_id=patient_id,
                        cycle_id=clean_cycle,
                        week_number=wk,
                        calendar_day=(
                            int(c_day)
                            if (not is_ref and isinstance(c_day, int) and 1 <= c_day <= 7)
                            else None
                        ),
                        category=AthenaHierarchyCategory.EMERGENCY,
                        chat_id=emg_cid,
                        episode_id=ep_id,
                        model=r.model,
                        created_at_utc=str(c.get("started_at_utc") or r.created_at.isoformat()),
                        title_or_summary=str(c.get("trigger_reason") or f"Mode 2 Episode {ep_id}")[:300],
                        is_cross_week_reference=is_ref,
                        origin_week_number=origin_wk,
                        touched_weeks=touched_weeks,
                    ),
                )

        # 2b. Weekly Plans
        for wk, r in sorted(latest_weekly_plan_by_week.items()):
            c = r.content or {}
            _add_record(
                wk,
                AthenaHierarchyCategory.WEEKLY_PLAN_AND_GOALS,
                AthenaHierarchyRecordRef(
                    record_id=r.report_id,
                    record_kind="weekly_plan",
                    report_id=r.report_id,
                    report_type=r.report_type,
                    version=r.version,
                    privacy_level=r.privacy_level,
                    patient_id=patient_id,
                    cycle_id=clean_cycle,
                    week_number=wk,
                    category=AthenaHierarchyCategory.WEEKLY_PLAN_AND_GOALS,
                    chat_id=self.build_weekly_chat_id(clean_cycle, wk),
                    model=r.model,
                    created_at_utc=str(c.get("created_at_utc") or r.created_at.isoformat()),
                    title_or_summary=str(c.get("summary_for_curator") or f"Week {wk} Plan")[:300],
                ),
            )

        # 2c. Routine Questions (latest state per question_id)
        for qid, r in latest_routine_q_by_id.items():
            c = r.content or {}
            wk = int(c.get("sprint_number") or self._extract_week_from_sprint_id(r.sprint_id, 1))
            c_day = c.get("sprint_day")
            _add_record(
                wk,
                AthenaHierarchyCategory.WEEKLY_PLAN_AND_GOALS,
                AthenaHierarchyRecordRef(
                    record_id=qid,
                    record_kind="routine_question",
                    report_id=r.report_id,
                    report_type=r.report_type,
                    version=r.version,
                    privacy_level=r.privacy_level,
                    patient_id=patient_id,
                    cycle_id=clean_cycle,
                    week_number=wk,
                    calendar_day=int(c_day) if isinstance(c_day, int) and 1 <= c_day <= 7 else None,
                    category=AthenaHierarchyCategory.WEEKLY_PLAN_AND_GOALS,
                    chat_id=str(c.get("chat_id") or self.build_weekly_chat_id(clean_cycle, wk)),
                    goal_id=str(c["goal_id"]) if c.get("goal_id") else None,
                    question_id=qid,
                    model=r.model,
                    created_at_utc=str(c.get("asked_at_utc") or r.created_at.isoformat()),
                    title_or_summary=str(c.get("question_text") or f"Routine Question {qid}")[:300],
                ),
            )

        # 2d. Remaining Athena & Weekly Consilium reports
        for r in all_reports:
            c = r.content or {}
            rtype = r.report_type

            if rtype == ATHENA_CLINICAL_LOG_REPORT_TYPE:
                c_day = c.get("calendar_day") or c.get("sprint_day")
                if c.get("week_number") is not None:
                    wk = max(1, int(c["week_number"]))
                    log_attr_src = "explicit"
                elif r.sprint_id:
                    wk = self._extract_week_from_sprint_id(r.sprint_id, 1)
                    log_attr_src = "explicit"
                else:
                    log_dt = self._parse_iso_datetime_utc(c.get("timestamp")) or self._parse_iso_datetime_utc(r.created_at)
                    if anchor_dt is not None and log_dt is not None:
                        if log_dt < anchor_dt:
                            wk = 1
                            if c_day is None:
                                c_day = 1
                        else:
                            h_el = (log_dt - anchor_dt).total_seconds() / 3600.0
                            wk = max(1, int(h_el // WEEKLY_SPRINT_HOURS) + 1)
                            if c_day is None:
                                c_day = min(7, max(1, int((h_el % WEEKLY_SPRINT_HOURS) // 24) + 1))
                        log_attr_src = "inferred_from_t0_timestamp"
                    else:
                        wk = 1
                        log_attr_src = "undetermined_legacy"
                if wk not in weeks_map:
                    wk = max_week
                ep_id = c.get("episode_id")
                cid = str(
                    c.get("chat_id")
                    or (
                        self.build_emergency_chat_id(clean_cycle, str(ep_id))
                        if ep_id
                        else self.build_weekly_chat_id(clean_cycle, wk)
                    )
                )
                is_emg = bool(
                    ep_id
                    or c.get("chat_type") == "emergency"
                    or "_emg_" in cid
                    or c.get("event_type") in ("vitals_alert", "mode2_update", "wearable_event")
                    or str(c.get("status", "")).upper() == "CRITICAL"
                    or bool(c.get("red_flags"))
                )
                target_cat = (
                    AthenaHierarchyCategory.EMERGENCY
                    if is_emg
                    else AthenaHierarchyCategory.REGULAR_CHAT
                )
                _add_record(
                    wk,
                    target_cat,
                    AthenaHierarchyRecordRef(
                        record_id=r.report_id,
                        record_kind="clinical_log",
                        report_id=r.report_id,
                        report_type=rtype,
                        version=r.version,
                        privacy_level=r.privacy_level,
                        patient_id=patient_id,
                        cycle_id=clean_cycle,
                        week_number=wk,
                        calendar_day=int(c_day) if isinstance(c_day, int) and 1 <= c_day <= 7 else None,
                        category=target_cat,
                        chat_id=cid,
                        episode_id=str(ep_id) if ep_id else None,
                        goal_id=str(c["goal_id"]) if c.get("goal_id") else None,
                        question_id=str(c["question_id"]) if c.get("question_id") else None,
                        clinical_log_report_id=r.report_id,
                        model=r.model,
                        status=str(c.get("status") or "NORMAL"),
                        week_attribution_source=log_attr_src,
                        created_at_utc=str(c.get("timestamp") or r.created_at.isoformat()),
                        title_or_summary=str(c.get("summary_for_master") or "Athena Clinical Log")[:300],
                    ),
                )

            elif rtype == "athena_plan_execution_log":
                wk = int(c.get("sprint_number") or self._extract_week_from_sprint_id(r.sprint_id, 1))
                c_day = c.get("sprint_day")
                _add_record(
                    wk,
                    AthenaHierarchyCategory.WEEKLY_PLAN_AND_GOALS,
                    AthenaHierarchyRecordRef(
                        record_id=str(c.get("log_id") or r.report_id),
                        record_kind="plan_execution_log",
                        report_id=r.report_id,
                        report_type=rtype,
                        version=r.version,
                        privacy_level=r.privacy_level,
                        patient_id=patient_id,
                        cycle_id=clean_cycle,
                        week_number=wk,
                        calendar_day=int(c_day) if isinstance(c_day, int) and 1 <= c_day <= 7 else None,
                        category=AthenaHierarchyCategory.WEEKLY_PLAN_AND_GOALS,
                        chat_id=str(c.get("chat_id") or self.build_weekly_chat_id(clean_cycle, wk)),
                        goal_id=str(c["goal_id"]) if c.get("goal_id") else None,
                        question_id=str(c["question_id"]) if c.get("question_id") else None,
                        clinical_log_report_id=(
                            str(c["clinical_log_report_id"])
                            if c.get("clinical_log_report_id")
                            else None
                        ),
                        model=r.model,
                        created_at_utc=str(c.get("timestamp_utc") or r.created_at.isoformat()),
                        title_or_summary=f"Goal {c.get('goal_id')} -> {c.get('goal_status')}: {c.get('transition_reason', '')}"[:300],
                    ),
                )

            elif rtype.startswith("athena_daily_journal"):
                wk = int(c.get("calendar_week") or self._extract_week_from_sprint_id(r.sprint_id, 1))
                c_day = c.get("calendar_day")
                assessment = c.get("athena_clinical_assessment") or {}
                interp = assessment.get("interpretation") or assessment.get("absence_reason") or f"Day {c_day} Daily Journal"
                _add_record(
                    wk,
                    AthenaHierarchyCategory.DAILY_JOURNALS,
                    AthenaHierarchyRecordRef(
                        record_id=str(c.get("journal_id") or r.report_id),
                        record_kind="daily_journal",
                        report_id=r.report_id,
                        report_type=rtype,
                        version=r.version,
                        privacy_level=r.privacy_level,
                        patient_id=patient_id,
                        cycle_id=clean_cycle,
                        week_number=wk,
                        calendar_day=int(c_day) if isinstance(c_day, int) and 1 <= c_day <= 7 else None,
                        category=AthenaHierarchyCategory.DAILY_JOURNALS,
                        chat_id=self.build_weekly_chat_id(clean_cycle, wk),
                        model=r.model,
                        created_at_utc=str(c.get("closure_timestamp_utc") or r.created_at.isoformat()),
                        title_or_summary=str(interp)[:300],
                    ),
                )

            elif rtype == "wellness_daily_report":
                wk = int(c.get("calendar_week") or self._extract_week_from_sprint_id(r.sprint_id, 1))
                c_day = c.get("calendar_day")
                _add_record(
                    wk,
                    AthenaHierarchyCategory.DAILY_JOURNALS,
                    AthenaHierarchyRecordRef(
                        record_id=r.report_id,
                        record_kind="wellness_daily_report",
                        report_id=r.report_id,
                        report_type=rtype,
                        version=r.version,
                        privacy_level=r.privacy_level,
                        patient_id=patient_id,
                        cycle_id=clean_cycle,
                        week_number=wk,
                        calendar_day=int(c_day) if isinstance(c_day, int) and 1 <= c_day <= 7 else None,
                        category=AthenaHierarchyCategory.DAILY_JOURNALS,
                        model=r.model,
                        created_at_utc=str(c.get("created_at_utc") or r.created_at.isoformat()),
                        title_or_summary=str(c.get("summary") or f"Wellness Daily Report W{wk}D{c_day}")[:300],
                    ),
                )

            elif rtype in (
                WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
                WEEKLY_CHIEF_INTERNAL_REPORT_TYPE,
                WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
                WEEKLY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
            ) or (
                rtype == ATHENA_ACTIVE_STRATEGY_REPORT_TYPE
                and c.get("source_consilium") == "weekly_consilium"
            ) or (
                rtype.startswith("system_user_report_")
                and r.sprint_id is not None
            ):
                metrics = c.get("metrics") if isinstance(c.get("metrics"), dict) else {}
                wk = int(
                    c.get("sprint_number")
                    or metrics.get("sprint_number")
                    or self._extract_week_from_sprint_id(r.sprint_id, 1)
                )
                summary_txt = (
                    c.get("summary")
                    or c.get("updated_weekly_strategy")
                    or c.get("weekly_deputy_analysis")
                    or c.get("active_strategy_text")
                    or rtype
                )
                _add_record(
                    wk,
                    AthenaHierarchyCategory.WEEKLY_SUMMARY,
                    AthenaHierarchyRecordRef(
                        record_id=r.report_id,
                        record_kind=rtype,
                        report_id=r.report_id,
                        report_type=rtype,
                        version=r.version,
                        privacy_level=r.privacy_level,
                        patient_id=patient_id,
                        cycle_id=clean_cycle,
                        week_number=wk,
                        category=AthenaHierarchyCategory.WEEKLY_SUMMARY,
                        chat_id=self.build_weekly_chat_id(clean_cycle, wk),
                        model=r.model,
                        created_at_utc=r.created_at.isoformat() if r.created_at else None,
                        title_or_summary=str(summary_txt)[:300],
                    ),
                )

        # Populate Day 1..Day 7 sub-structure inside each week's Daily Journals category metadata
        for wk_num, wk_node in weeks_map.items():
            dj_cat = wk_node.categories.get(AthenaHierarchyCategory.DAILY_JOURNALS.value)
            if dj_cat is not None:
                days_breakdown: List[Dict[str, Any]] = []
                for d_idx in range(1, 8):
                    day_recs = [
                        rec.model_dump()
                        for rec in dj_cat.records
                        if rec.calendar_day == d_idx
                    ]
                    days_breakdown.append(
                        {
                            "day_number": d_idx,
                            "title": f"Day {d_idx}",
                            "record_count": len(day_recs),
                            "has_daily_journal": any(
                                r.get("record_kind") == "daily_journal" for r in day_recs
                            ),
                            "has_wellness_report": any(
                                r.get("record_kind") == "wellness_daily_report" for r in day_recs
                            ),
                            "records": day_recs,
                        }
                    )
                dj_cat.metadata["days"] = days_breakdown

        dup_count = len(primary_report_assignments) - len(set(primary_report_assignments))
        ordered_weeks = [weeks_map[w] for w in sorted(weeks_map.keys())]

        return AthenaHierarchyTreeResponse(
            patient_id=patient_id,
            cycle_id=clean_cycle,
            cycle_status=cycle.status,
            total_weeks=len(ordered_weeks),
            total_unique_report_ids=len(unique_report_ids),
            duplicate_primary_report_instances=max(0, dup_count),
            weeks=ordered_weeks,
        )
