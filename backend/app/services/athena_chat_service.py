from datetime import datetime, timedelta, timezone
import asyncio
import hashlib
import threading
import time
import json
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid
import weakref
from fastapi import HTTPException, status
from sqlalchemy import delete, text as sql_text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import (
    ModelReportRepository,
    ReportVersionConflictError,
)
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaChatResponse,
    AthenaChatMessageItem,
    AthenaChatHistoryResponse,
    AthenaReferralReminderOutput,
    AthenaVitalsAlertContext,
    AthenaWeeklyWrapupOutput,
)
from app.schemas.consilium import (
    AegisAgentRole,
    AthenaClinicalLogEntry,
)
from app.schemas.privacy import PrivacyLevel
from app.services.audit_trail_service import (
    AuditContext,
    audit_scope,
    set_current_audit_context,
    reset_current_audit_context,
)
from app.services.consilium_prompts import (
    build_athena_referral_context_block,
    build_athena_referral_followup_reminder_prompt,
    build_athena_system_prompt,
    build_athena_turn_referral_addendum,
    build_athena_weekly_wrapup_prompt,
)
from app.services.gemini_gateway import GeminiGateway, GeminiModelRole
from app.services.primary_consilium_service import (
    ConsiliumContextMissingError,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    RAW_USER_ANAMNESIS_REPORT_TYPE,
)
from app.services.weekly_consilium_service import (
    ConsiliumCycleInactiveError,
    WeeklyConsiliumService,
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
)

logger = logging.getLogger("aegis.athena_chat")

ATHENA_CHAT_TURN_REPORT_TYPE = "athena_chat_turn"
ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE = "athena_chat_in_flight_lock"
ATHENA_ROUTINE_QUESTION_REPORT_TYPE = "athena_routine_question"
POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX = "athena_init_greeting_"
DEFAULT_MAX_ROUTINE_REMINDERS = 2
DEFAULT_REMINDER_COOLDOWN_SECONDS = 0
DEFAULT_ATHENA_CHAT_LEASE_TTL_SECONDS: float = 45.0
DEFAULT_ATHENA_CHAT_LEASE_HEARTBEAT_SECONDS: float = 5.0
DEFAULT_ATHENA_CHAT_LEASE_WAIT_TIMEOUT_SECONDS: float = 15.0


class AthenaChatInFlightError(Exception):
    """
    Raised when an Athena Chat turn for the cycle is actively in flight in another
    worker/process and the configured wait budget expired before completion.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        in_flight_idempotency_key: Optional[str] = None,
        same_key: bool = False,
        expires_at_utc: Optional[str] = None,
        retry_after_seconds: int = 2,
    ) -> None:
        super().__init__(message)
        self.cycle_id = cycle_id
        self.patient_id = patient_id
        self.idempotency_key = idempotency_key
        self.in_flight_idempotency_key = in_flight_idempotency_key
        self.same_key = same_key
        self.expires_at_utc = expires_at_utc
        self.retry_after_seconds = max(1, int(retry_after_seconds))


class AthenaChatIdempotencyConflictError(Exception):
    """Raised when an idempotency_key conflict cannot be resolved safely."""

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        idempotency_key: str,
    ) -> None:
        super().__init__(message)
        self.cycle_id = cycle_id
        self.idempotency_key = idempotency_key


class AthenaChatLeaseLostError(Exception):
    """
    Raised when a worker's cross-process execution lease expired and was lost or
    superseded by a newer owner before final turn persistence.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        lease_owner_id: str,
    ) -> None:
        super().__init__(message)
        self.cycle_id = cycle_id
        self.lease_owner_id = lease_owner_id

# Regex for stripping [CLINICAL_REPORT] JSON block
CLINICAL_REPORT_REGEX = re.compile(r"\[CLINICAL_REPORT\]([\s\S]*?)\[/CLINICAL_REPORT\]", re.IGNORECASE)
GOAL_PROGRESSION_REGEX = re.compile(r"\[GOAL_PROGRESSION\]([\s\S]*?)\[/GOAL_PROGRESSION\]", re.IGNORECASE)
EMERGENCY_TRIGGER_REGEX = re.compile(r"\[EMERGENCY_TRIGGER\]", re.IGNORECASE)

# Keywords indicating acute emergency triggers in user messages
ACUTE_EMERGENCY_KEYWORDS = (
    "боль в груди",
    "давит в груди",
    "жжение в груди",
    "задыхаюсь",
    "не могу дышать",
    "нехватка воздуха",
    "потерял сознание",
    "падаю в обморок",
    "сильное кровотечение",
    "вызовите скорую",
    "нужна скорая",
    "chest pain",
    "cannot breathe",
    "loss of consciousness",
    "fainting",
    "call ambulance",
)


class AthenaChatService:
    """
    Server-side AI Gateway service managing conversational interactions with Athena (CuratorAgent).
    Invariants:
    1. Server strictly resolves `patient_id` from verified DeviceSession and active MedicalCycle.
       Client cannot forge or override patient or cycle identifiers.
    2. Re-uses the clinical rules, legal restrictions, and prompt templates of CuratorAgent.
    3. Strictly partitions dialogue history from hidden [CLINICAL_REPORT] entries.
    4. Never echoes internal system prompts, clinical scores, or server_only reports to the client.
    5. Evaluates EMERGENCY_TRIGGER as a structured signal, with fail-safe protocol independent
       of Gemini API uptime.
    6. Guarantees idempotent message submission with zero duplicate AI calls or messages on retry.
    """
    _cycle_locks: Dict[str, asyncio.Lock] = {}
    _loop_cycle_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
        weakref.WeakKeyDictionary()
    )
    _locks_guard: threading.Lock = threading.Lock()

    def _get_cycle_lock(self, cycle_id: str) -> asyncio.Lock:
        with self._locks_guard:
            if self._lock_registry is not None:
                if cycle_id not in self._lock_registry:
                    self._lock_registry[cycle_id] = asyncio.Lock()
                return self._lock_registry[cycle_id]
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                if cycle_id not in self._cycle_locks:
                    self._cycle_locks[cycle_id] = asyncio.Lock()
                return self._cycle_locks[cycle_id]
            loop_locks = self._loop_cycle_locks.get(loop)
            if loop_locks is None:
                loop_locks = {}
                self._loop_cycle_locks[loop] = loop_locks
            if cycle_id not in loop_locks:
                loop_locks[cycle_id] = asyncio.Lock()
            return loop_locks[cycle_id]

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        lock_registry: Optional[Dict[str, asyncio.Lock]] = None,
        reminder_cooldown_seconds: int = DEFAULT_REMINDER_COOLDOWN_SECONDS,
        lease_ttl_seconds: float = DEFAULT_ATHENA_CHAT_LEASE_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = DEFAULT_ATHENA_CHAT_LEASE_HEARTBEAT_SECONDS,
        lease_wait_timeout_seconds: float = DEFAULT_ATHENA_CHAT_LEASE_WAIT_TIMEOUT_SECONDS,
        enable_weekly_plan: Optional[bool] = None,
        enable_server_daily_questions: Optional[bool] = None,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider
        self._lock_registry = lock_registry
        self.reminder_cooldown_seconds = reminder_cooldown_seconds
        self.lease_ttl_seconds = max(0.02, float(lease_ttl_seconds))
        self.lease_heartbeat_interval_seconds = max(0.01, float(lease_heartbeat_interval_seconds))
        self.lease_wait_timeout_seconds = max(0.0, float(lease_wait_timeout_seconds))
        self.enable_weekly_plan = enable_weekly_plan
        self.enable_server_daily_questions = enable_server_daily_questions
        self.cycle_repo = MedicalCycleRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.weekly_service = WeeklyConsiliumService(
            db, gateway=self.gateway, now_provider=now_provider
        )

    @staticmethod
    def _lock_report_id(cycle_id: str) -> str:
        return f"lock_athena_chat_{cycle_id}"[:64]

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
    def _compute_turn_payload_hash(request: AthenaChatRequest) -> str:
        """
        Computes a deterministic SHA-256 digest of the canonical turn payload.
        Used strictly as non-medical operational metadata in the SQLite lease row
        so that zero plaintext patient message content is stored in lock records.
        """
        canonical = {
            "event_type": str(request.event_type or "").strip(),
            "message": (request.message or "").strip(),
            "sprint_day": request.sprint_day,
            "sprint_number": request.sprint_number,
            "vitals_alert": (
                request.vitals_alert.model_dump(mode="json")
                if request.vitals_alert is not None
                else None
            ),
        }
        encoded = json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _try_acquire_cross_process_lease_once(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        operation: str,
        idempotency_key: Optional[str],
        payload_hash: str,
        event_type: Optional[str],
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """
        Attempts to atomically acquire a short-lived cross-process SQLite execution lease
        (`report_id = lock_athena_chat_{cycle_id}`).
        Returns `(lease_owner_id, None)` if acquired, or `(None, active_lock_content)`
        if currently held by another active worker.
        Never holds an open SQLite transaction across async awaits and never stores
        plaintext medical message content in the lock row.
        """
        lock_id = self._lock_report_id(cycle_id)
        now_dt = self._now_utc()
        now_wall = time.time()
        expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        expires_wall = now_wall + self.lease_ttl_seconds
        lease_owner_id = f"lease_athena_{uuid.uuid4().hex}"

        try:
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.rollback()

            with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as lock_db:
                existing = (
                    lock_db.query(ModelReport)
                    .filter(ModelReport.report_id == lock_id)
                    .populate_existing()
                    .first()
                )
                if existing is not None:
                    content = dict(existing.content or {})
                    stale_owner = content.get("lease_owner_id")
                    exp_wall = content.get("expires_at_wall_ts")
                    exp_utc = self._parse_iso_utc(content.get("expires_at_utc"))
                    is_expired = False
                    if isinstance(exp_wall, (int, float)) and now_wall >= float(exp_wall):
                        is_expired = True
                    elif exp_utc is not None and now_dt >= exp_utc and exp_wall is None:
                        is_expired = True

                    if not is_expired:
                        lock_db.rollback()
                        return None, content

                    if stale_owner:
                        del_stmt = (
                            delete(ModelReport)
                            .where(ModelReport.report_id == lock_id)
                            .where(ModelReport.content["lease_owner_id"].as_string() == str(stale_owner))
                        )
                        del_res = lock_db.execute(del_stmt)
                        lock_db.commit()
                        if del_res.rowcount != 1:
                            return None, content
                    else:
                        lock_db.rollback()
                        return None, content

                lock_content: Dict[str, Any] = {
                    "lease_owner_id": lease_owner_id,
                    "operation": operation,
                    "patient_id": patient_id,
                    "cycle_id": cycle_id,
                    "idempotency_key": idempotency_key,
                    "payload_hash": payload_hash,
                    "event_type": event_type,
                    "acquired_at_utc": now_dt.isoformat(),
                    "renewed_at_utc": now_dt.isoformat(),
                    "expires_at_utc": expires_dt.isoformat(),
                    "expires_at_wall_ts": expires_wall,
                    "renewal_count": 0,
                }
                lock_report = ModelReport(
                    report_id=lock_id,
                    cycle_id=cycle_id,
                    sprint_id=None,
                    session_id=None,
                    model="system_lock",
                    report_type=ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    version=1,
                    content=lock_content,
                    created_at=now_dt,
                )
                lock_db.add(lock_report)
                lock_db.commit()
                return lease_owner_id, None
        except (IntegrityError, OperationalError):
            try:
                if not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.rollback()
            except Exception:
                pass
            return None, None

    def _check_existing_completed_turn_fresh(
        self,
        *,
        cycle_id: str,
        idempotency_key: Optional[str],
        event_type: Optional[str],
    ) -> Optional[AthenaChatResponse]:
        if not self.db.new and not self.db.dirty and not self.db.deleted:
            self.db.rollback()
            self.db.expire_all()
        if idempotency_key:
            existing_turn = self._find_idempotent_turn(cycle_id, idempotency_key)
            if existing_turn is not None:
                return existing_turn
        if event_type == "initial_greeting":
            existing_greeting = self.find_existing_post_primary_initial_greeting(cycle_id)
            if existing_greeting is not None:
                return existing_greeting
        return None

    async def _acquire_cross_process_lease_with_wait(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        operation: str,
        idempotency_key: Optional[str],
        payload_hash: str,
        event_type: Optional[str],
    ) -> Tuple[Optional[str], Optional[AthenaChatResponse]]:
        """
        Acquires the cross-process SQLite execution lease for `cycle_id`, waiting
        asynchronously without holding any SQLite transaction if another worker is
        currently processing an Athena turn for this cycle.
        If the target idempotent turn completes while waiting, returns `(None, completed_response)`
        immediately without launching a duplicate Gemini call.
        If the wait timeout expires while another worker is still in flight, raises
        `AthenaChatInFlightError` (mapped to HTTP 409 `athena_chat_in_flight`).
        """
        deadline = time.monotonic() + self.lease_wait_timeout_seconds
        attempt = 0
        last_lock_content: Optional[Dict[str, Any]] = None

        while True:
            existing_turn = self._check_existing_completed_turn_fresh(
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                event_type=event_type,
            )
            if existing_turn is not None:
                return None, existing_turn

            owner_id, active_content = self._try_acquire_cross_process_lease_once(
                cycle_id=cycle_id,
                patient_id=patient_id,
                operation=operation,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
                event_type=event_type,
            )
            if owner_id is not None:
                return owner_id, None

            if active_content is not None:
                last_lock_content = active_content

            if time.monotonic() >= deadline:
                existing_turn = self._check_existing_completed_turn_fresh(
                    cycle_id=cycle_id,
                    idempotency_key=idempotency_key,
                    event_type=event_type,
                )
                if existing_turn is not None:
                    return None, existing_turn

                in_flight_idem = (
                    str(last_lock_content.get("idempotency_key"))
                    if (last_lock_content and last_lock_content.get("idempotency_key"))
                    else None
                )
                expires_iso = (
                    str(last_lock_content.get("expires_at_utc"))
                    if (last_lock_content and last_lock_content.get("expires_at_utc"))
                    else None
                )
                same_key = bool(idempotency_key and in_flight_idem == idempotency_key)
                retry_after = 2
                if last_lock_content and isinstance(last_lock_content.get("expires_at_wall_ts"), (int, float)):
                    rem = float(last_lock_content["expires_at_wall_ts"]) - time.time()
                    if rem > 0:
                        retry_after = max(1, min(int(rem) + 1, 5))

                logger.info(
                    "Athena chat turn in flight for cycle_id=%s same_key=%s",
                    cycle_id,
                    same_key,
                )
                raise AthenaChatInFlightError(
                    f"Athena chat turn for cycle '{cycle_id}' is currently in progress (athena_chat_in_flight).",
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    idempotency_key=idempotency_key,
                    in_flight_idempotency_key=in_flight_idem,
                    same_key=same_key,
                    expires_at_utc=expires_iso,
                    retry_after_seconds=retry_after,
                )

            attempt += 1
            await asyncio.sleep(min(0.015 * max(1, min(attempt, 4)), 0.05))

    def _renew_cross_process_lease(self, cycle_id: str, lease_owner_id: str) -> None:
        lock_id = self._lock_report_id(cycle_id)
        now_dt = self._now_utc()
        now_wall = time.time()
        new_expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        new_expires_wall = now_wall + self.lease_ttl_seconds

        for attempt in range(4):
            try:
                if not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.rollback()
                with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as hb_db:
                    row = (
                        hb_db.query(ModelReport)
                        .filter(ModelReport.report_id == lock_id)
                        .populate_existing()
                        .first()
                    )
                    if row is None or (row.content or {}).get("lease_owner_id") != lease_owner_id:
                        return
                    updated_content = dict(row.content or {})
                    updated_content["renewed_at_utc"] = now_dt.isoformat()
                    updated_content["expires_at_utc"] = new_expires_dt.isoformat()
                    updated_content["expires_at_wall_ts"] = new_expires_wall
                    updated_content["renewal_count"] = int(updated_content.get("renewal_count", 0)) + 1

                    stmt = (
                        update(ModelReport)
                        .where(ModelReport.report_id == lock_id)
                        .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
                        .values(content=updated_content, version=ModelReport.version + 1)
                    )
                    hb_db.execute(stmt)
                    hb_db.commit()
                    return
            except OperationalError:
                time.sleep(0.01 * (attempt + 1))
            except Exception:
                return

    async def _execute_with_lease_renewal(
        self,
        cycle_id: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        async def _heartbeat() -> None:
            while True:
                await asyncio.sleep(self.lease_heartbeat_interval_seconds)
                self._renew_cross_process_lease(cycle_id, lease_owner_id)

        hb_task = asyncio.create_task(_heartbeat())
        try:
            return await coro_factory()
        finally:
            hb_task.cancel()

    def _verify_cross_process_lease_owned(self, cycle_id: str, lease_owner_id: str) -> None:
        """
        Verifies that `lock_athena_chat_{cycle_id}` is still owned by `lease_owner_id`.
        Raises `AthenaChatLeaseLostError` if the lease expired and was lost or stolen.
        """
        lock_id = self._lock_report_id(cycle_id)
        row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        if row is None or (row.content or {}).get("lease_owner_id") != lease_owner_id:
            raise AthenaChatLeaseLostError(
                f"Cannot persist Athena turn for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner.",
                cycle_id=cycle_id,
                lease_owner_id=lease_owner_id,
            )

    def _verify_and_delete_cross_process_lease_uncommitted(
        self, cycle_id: str, lease_owner_id: str
    ) -> None:
        """
        Atomic fencing check before `self.db.commit()`:
        Deletes `lock_athena_chat_{cycle_id}` matching `lease_owner_id` inside the
        active persistence transaction. If `rowcount != 1`, the lease was lost or
        superseded; raises `AthenaChatLeaseLostError` to prevent a stale worker from
        overwriting a newer owner's committed result.
        """
        lock_id = self._lock_report_id(cycle_id)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
        )
        res = self.db.execute(stmt)
        if res.rowcount != 1:
            raise AthenaChatLeaseLostError(
                f"Cannot commit Athena turn for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner.",
                cycle_id=cycle_id,
                lease_owner_id=lease_owner_id,
            )

    def _release_cross_process_lease_safe(
        self, cycle_id: str, Optional_lease_owner_id: Optional[str]
    ) -> None:
        if not Optional_lease_owner_id:
            return
        lock_id = self._lock_report_id(cycle_id)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == Optional_lease_owner_id)
        )
        for attempt in range(5):
            try:
                if not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.rollback()
                with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as safe_db:
                    safe_db.execute(stmt)
                    safe_db.commit()
                return
            except OperationalError:
                time.sleep(0.01 * (attempt + 1))
            except Exception:
                return

    def _is_mode2_active_for_cycle(self, cycle_id: str) -> bool:
        """Checks if a Mode 2 pulse episode is currently active for this cycle."""
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="athena_mode2_episode",
        )
        seen_episodes = set()
        for r in reports:
            if not r.content or "episode_id" not in r.content:
                continue
            ep_id = r.content["episode_id"]
            if ep_id in seen_episodes:
                continue
            seen_episodes.add(ep_id)
            if r.content.get("status") == "active":
                return True
        return False

    def _record_mode2_user_statement_sync(self, cycle_id: str, text: str, as_of: Optional[datetime] = None) -> None:
        """Records user statement verbatim into active Mode 2 episode."""
        try:
            from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
            service = Mode2VitalsMonitoringService(db=self.db, gateway=self.gateway, now_provider=self.now_provider)
            service.record_user_statement_sync(cycle_id=cycle_id, user_text=text, as_of=as_of)
        except Exception:
            pass

    def get_latest_routine_question_record(self, cycle_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves the latest version of the routine question record for the cycle."""
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
        )
        if not reports:
            return None
        return reports[0].content or {}

    def get_active_routine_question(self, cycle_id: str) -> Optional[Dict[str, Any]]:
        """
        Returns the active routine question dict if there is currently an unanswered
        routine question awaiting patient response; otherwise None.
        """
        rec = self.get_latest_routine_question_record(cycle_id)
        if rec and rec.get("status") == "unanswered":
            return rec
        return None

    def has_unanswered_routine_question(self, cycle_id: str) -> bool:
        """Returns True if there is an outstanding unanswered routine question for cycle_id."""
        return self.get_active_routine_question(cycle_id) is not None

    async def handle_turn(
        self,
        *,
        patient_id: str,
        request: AthenaChatRequest,
        cycle_id: Optional[str] = None,
    ) -> AthenaChatResponse:
        clean_patient_id = patient_id.strip()
        initial_lock_key = (
            cycle_id.strip()
            if (cycle_id is not None and cycle_id.strip())
            else f"patient_turn_{clean_patient_id}"
        )

        async def _execute_shielded_turn() -> AthenaChatResponse:
            async with self._get_cycle_lock(initial_lock_key):
                # 1. Resolve patient's active medical cycle atomically
                if cycle_id is not None and cycle_id.strip():
                    clean_cycle_id = cycle_id.strip()
                    cycle = self.cycle_repo.get(clean_cycle_id)
                    if cycle is None or cycle.patient_id != clean_patient_id:
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Medical cycle '{clean_cycle_id}' not found for active patient.",
                        )
                else:
                    cycle, _ = self.cycle_repo.get_or_create_active_for_patient(clean_patient_id)
                resolved_cycle_id = cycle.cycle_id

                if resolved_cycle_id != initial_lock_key:
                    async with self._get_cycle_lock(resolved_cycle_id):
                        return await self._handle_turn_for_resolved_cycle(
                            clean_patient_id=clean_patient_id,
                            resolved_cycle_id=resolved_cycle_id,
                            request=request,
                        )
                return await self._handle_turn_for_resolved_cycle(
                    clean_patient_id=clean_patient_id,
                    resolved_cycle_id=resolved_cycle_id,
                    request=request,
                )

        task = asyncio.create_task(_execute_shielded_turn())
        return await asyncio.shield(task)

    async def _handle_turn_for_resolved_cycle(
        self,
        *,
        clean_patient_id: str,
        resolved_cycle_id: str,
        request: AthenaChatRequest,
    ) -> AthenaChatResponse:
        # 2. Fast-path Idempotency Check before acquiring cross-process SQLite lease
        clean_idem: Optional[str] = (
            request.idempotency_key.strip()
            if (request.idempotency_key and request.idempotency_key.strip())
            else None
        )
        fast_replay = self._check_existing_completed_turn_fresh(
            cycle_id=resolved_cycle_id,
            idempotency_key=clean_idem,
            event_type=request.event_type,
        )
        if fast_replay is not None:
            return fast_replay

        payload_hash = self._compute_turn_payload_hash(request)
        lease_owner_id, waited_replay = await self._acquire_cross_process_lease_with_wait(
            cycle_id=resolved_cycle_id,
            patient_id=clean_patient_id,
            operation="handle_turn",
            idempotency_key=clean_idem,
            payload_hash=payload_hash,
            event_type=request.event_type,
        )
        if waited_replay is not None:
            return waited_replay
        assert lease_owner_id is not None

        try:
            post_lease_replay = self._check_existing_completed_turn_fresh(
                cycle_id=resolved_cycle_id,
                idempotency_key=clean_idem,
                event_type=request.event_type,
            )
            if post_lease_replay is not None:
                return post_lease_replay

            turn_dt = self.weekly_service._now_utc()
            turn_now_iso = turn_dt.isoformat()

            # Handle routine question reminder (Zero Gemini API calls, non-spam bounded)
            if request.event_type in ("routine_reminder", "reminder"):
                active_q = self.get_active_routine_question(resolved_cycle_id)
                if active_q is None:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="No unanswered routine question pending reminder.",
                    )
                reminders_cnt = int(active_q.get("reminders_count", 0))
                max_reminders = int(active_q.get("max_reminders", DEFAULT_MAX_ROUTINE_REMINDERS))
                if reminders_cnt >= max_reminders:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Maximum routine question reminders ({max_reminders}) already reached.",
                    )
                if self.reminder_cooldown_seconds > 0 and active_q.get("last_reminded_at_utc"):
                    try:
                        last_dt = datetime.fromisoformat(str(active_q["last_reminded_at_utc"]))
                        if (turn_dt - last_dt).total_seconds() < self.reminder_cooldown_seconds:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="Routine reminder cooldown in effect. Please try again later.",
                            )
                    except (ValueError, TypeError):
                        pass

                q_text = str(active_q.get("question_text", "")).strip()
                preview = q_text
                if len(preview) > 120:
                    preview = preview[:117] + "..."
                reminder_reply = (
                    f"Напоминание от Афины: когда у вас появится свободная минута, пожалуйста, ответьте на предыдущий вопрос"
                    + (f": «{preview}»" if preview else "")
                    + ". Это важно для непрерывного медицинского сопровождения и корректировки программы."
                )

                message_id = f"msg_{uuid.uuid4().hex[:16]}"
                max_persist_retries = 8
                new_reminders_count = reminders_cnt + 1

                for persist_attempt in range(max_persist_retries + 1):
                    if persist_attempt > 0:
                        self.db.rollback()
                        self.db.expire_all()
                        time.sleep(0.015 * persist_attempt)
                        bind = self.db.get_bind()
                        if bind is not None and bind.dialect.name == "sqlite":
                            self.db.execute(sql_text("BEGIN IMMEDIATE"))
                    elif not self.db.new and not self.db.dirty and not self.db.deleted:
                        self.db.expire_all()

                    try:
                        self._verify_cross_process_lease_owned(resolved_cycle_id, lease_owner_id)

                        if clean_idem:
                            existing_turn = self._find_idempotent_turn(resolved_cycle_id, clean_idem)
                            if existing_turn is not None:
                                self.db.rollback()
                                return existing_turn

                        active_sprint_id = self.weekly_service.resolve_active_sprint_id(
                            resolved_cycle_id,
                            as_of=turn_dt,
                            commit=False,
                        )

                        # Re-verify latest active routine question inside transaction attempt
                        curr_active_q = self.get_active_routine_question(resolved_cycle_id)
                        if curr_active_q is None:
                            self.db.rollback()
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="No unanswered routine question pending reminder.",
                            )
                        curr_cnt = int(curr_active_q.get("reminders_count", 0))
                        if curr_cnt >= max_reminders:
                            self.db.rollback()
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=f"Maximum routine question reminders ({max_reminders}) already reached.",
                            )

                        new_reminders_count = curr_cnt + 1
                        updated_q = dict(curr_active_q)
                        updated_q["reminders_count"] = new_reminders_count
                        updated_q["last_reminded_at_utc"] = turn_now_iso

                        self.report_repo.create_next_version(
                            cycle_id=resolved_cycle_id,
                            sprint_id=active_sprint_id,
                            model=self.gateway.flash_model,
                            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                            privacy_level=PrivacyLevel.SERVER_ONLY,
                            content=updated_q,
                            commit=False,
                        )

                        self.weekly_service.save_athena_chat_message(
                            cycle_id=resolved_cycle_id,
                            sender="curator",
                            text=reminder_reply,
                            sprint_id=active_sprint_id,
                            timestamp=turn_now_iso,
                            message_id=message_id,
                            commit=False,
                        )

                        base_turn_ver = self.report_repo.get_latest_version_number(
                            cycle_id=resolved_cycle_id,
                            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                            privacy_level=PrivacyLevel.SERVER_ONLY,
                        )

                        if clean_idem:
                            self._save_idempotency_turn(
                                cycle_id=resolved_cycle_id,
                                sprint_id=active_sprint_id,
                                idempotency_key=clean_idem,
                                message_id=message_id,
                                reply=reminder_reply,
                                emergency_trigger=False,
                                emergency_notice=None,
                                created_at=turn_now_iso,
                                sprint_day=curr_active_q.get("sprint_day"),
                                sprint_number=curr_active_q.get("sprint_number"),
                                event_type=request.event_type,
                                question_id=curr_active_q.get("question_id"),
                                routine_question_status="unanswered",
                                reminders_count=new_reminders_count,
                                expected_version=base_turn_ver + 1,
                                commit=False,
                            )

                        self._verify_and_delete_cross_process_lease_uncommitted(
                            resolved_cycle_id, lease_owner_id
                        )
                        self.db.commit()
                        break
                    except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                        self.db.rollback()
                        if persist_attempt < max_persist_retries:
                            continue
                        raise ReportVersionConflictError(
                            f"Concurrent persistence conflict during Athena reminder for cycle '{resolved_cycle_id}': {exc}"
                        ) from exc
                    except BaseException:
                        self.db.rollback()
                        raise

                return AthenaChatResponse(
                    reply=reminder_reply,
                    emergency_trigger=False,
                    emergency_notice=None,
                    cycle_id=resolved_cycle_id,
                    sprint_day=active_q.get("sprint_day"),
                    sprint_number=active_q.get("sprint_number"),
                    message_id=message_id,
                    created_at=turn_now_iso,
                    question_id=active_q.get("question_id"),
                    routine_question_status="unanswered",
                    reminders_count=new_reminders_count,
                )

            # Enforce One Outstanding Routine Question:
            # Cannot trigger a new daily_pulse without a patient reply while previous routine question is unanswered
            if request.event_type == "daily_pulse":
                has_patient_reply = bool(request.message and request.message.strip())
                active_q = self.get_active_routine_question(resolved_cycle_id)
                if active_q is not None and active_q.get("status") == "unanswered":
                    if not has_patient_reply:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Cannot generate new routine question: outstanding routine question "
                                f"'{active_q.get('question_id')}' for sprint {active_q.get('sprint_number')} "
                                f"day {active_q.get('sprint_day')} is unanswered."
                            ),
                        )

            # Server-authoritative calendar schedule resolution & validation
            auth_week, auth_day, _ = self.weekly_service.get_authoritative_calendar_schedule(
                resolved_cycle_id, as_of=turn_dt
            )

            effective_sprint_number = request.sprint_number
            effective_sprint_day = request.sprint_day

            if request.event_type == "daily_pulse":
                if auth_week is not None and auth_day is not None:
                    if request.sprint_number is not None and request.sprint_number > auth_week:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Cannot execute Daily Pulse for sprint {request.sprint_number}: "
                                f"current authoritative calendar week is {auth_week}."
                            ),
                        )
                    if (
                        request.sprint_number is not None
                        and request.sprint_number == auth_week
                        and request.sprint_day is not None
                        and request.sprint_day > auth_day
                    ):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Cannot execute Daily Pulse for day {request.sprint_day}: "
                                f"current authoritative calendar day is {auth_day}."
                            ),
                        )
                    if effective_sprint_number is None:
                        effective_sprint_number = auth_week
                    if effective_sprint_day is None:
                        effective_sprint_day = auth_day
                else:
                    if effective_sprint_number is None:
                        effective_sprint_number = 1
                    if effective_sprint_day is None:
                        effective_sprint_day = 1

                if not has_patient_reply:
                    existing_daily_session = self._find_existing_daily_session_turn(
                        cycle_id=resolved_cycle_id,
                        sprint_number=effective_sprint_number,
                        sprint_day=effective_sprint_day,
                        auth_week=auth_week,
                        auth_day=auth_day,
                        as_of=turn_dt,
                    )
                    if existing_daily_session is not None:
                        return existing_daily_session

                    self._enforce_server_daily_session_cooldown_if_active(
                        cycle_id=resolved_cycle_id,
                        as_of=turn_dt,
                    )
            else:
                if effective_sprint_number is None and auth_week is not None:
                    effective_sprint_number = auth_week
                if effective_sprint_day is None and auth_day is not None:
                    effective_sprint_day = auth_day

            # 3. Rule-based pre-emergency evaluation (vital signs thresholds & acute keywords)
            pre_emergency, pre_emergency_notice = self._evaluate_pre_emergency(request)

            # 4. Strategy & System Instruction Resolution (strictly inside cycle lease so
            #    sequential dialogue turns observe the latest committed chat_history)
            system_prompt, chat_history, _ = self._resolve_strategy_context(
                resolved_cycle_id, as_of=turn_dt
            )

            # 5. Formulate Prompt & Clean Record Text based on event_type
            prompt_text, user_record_text = self._build_turn_prompt_and_record(
                request,
                resolved_cycle_id,
                effective_sprint_day=effective_sprint_day,
                chat_history=chat_history,
            )

            # 6. Build Multi-Turn Conversation Contents for Gemini
            contents = self._build_gemini_contents(chat_history, prompt_text)

            # 7. Execute AI Generation with Emergency Fail-Safe Fallback & Lease Heartbeat
            with audit_scope(
                patient_id=clean_patient_id,
                cycle_id=resolved_cycle_id,
                stage="athena_chat",
            ):
                raw_response, used_emergency_fallback = await self._execute_with_lease_renewal(
                    resolved_cycle_id,
                    lease_owner_id,
                    lambda: self._execute_generation_with_fallback(
                        contents=contents,
                        system_instruction=system_prompt,
                        pre_emergency=pre_emergency,
                    ),
                )

            # 8-10. Atomic Turn Persistence with Cross-Process Optimistic Retry & Lease Fencing
            user_message_id = f"msg_u_{uuid.uuid4().hex[:16]}"
            message_id = f"msg_{uuid.uuid4().hex[:16]}"
            max_persist_retries = 8
            clean_reply: str = ""
            emergency_triggered: bool = False
            emergency_notice: Optional[str] = None
            final_question_id: Optional[str] = None
            final_routine_status: Optional[str] = None
            final_reminders_count: Optional[int] = None

            for persist_attempt in range(max_persist_retries + 1):
                if persist_attempt > 0:
                    self.db.rollback()
                    self.db.expire_all()
                    time.sleep(0.015 * persist_attempt)
                    bind = self.db.get_bind()
                    if bind is not None and bind.dialect.name == "sqlite":
                        self.db.execute(sql_text("BEGIN IMMEDIATE"))
                elif not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.expire_all()

                try:
                    self._verify_cross_process_lease_owned(resolved_cycle_id, lease_owner_id)

                    fresh_cycle = self.cycle_repo.get_fresh(resolved_cycle_id)
                    if fresh_cycle is None or fresh_cycle.status != "active":
                        self.db.rollback()
                        raise ConsiliumCycleInactiveError(
                            f"Cannot persist Athena turn for inactive cycle '{resolved_cycle_id}' "
                            f"(status='{getattr(fresh_cycle, 'status', None)}')."
                        )

                    base_turn_ver = self.report_repo.get_latest_version_number(
                        cycle_id=resolved_cycle_id,
                        report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                    )

                    # Re-check idempotency inside transaction attempt in case a concurrent
                    # worker with the same idempotency_key committed while Gemini was running.
                    if clean_idem:
                        existing_turn = self._find_idempotent_turn(resolved_cycle_id, clean_idem)
                        if existing_turn is not None:
                            self.db.rollback()
                            return existing_turn

                    if request.event_type == "initial_greeting":
                        existing_greeting = self.find_existing_post_primary_initial_greeting(resolved_cycle_id)
                        if existing_greeting is not None:
                            self.db.rollback()
                            return existing_greeting

                    if request.event_type == "daily_pulse" and not bool(request.message and request.message.strip()):
                        existing_daily_session = self._find_existing_daily_session_turn(
                            cycle_id=resolved_cycle_id,
                            sprint_number=effective_sprint_number,
                            sprint_day=effective_sprint_day,
                            auth_week=auth_week,
                            auth_day=auth_day,
                            as_of=turn_dt,
                        )
                        if existing_daily_session is not None:
                            self.db.rollback()
                            return existing_daily_session

                    active_sprint_id = self.weekly_service.resolve_active_sprint_id(
                        resolved_cycle_id,
                        as_of=turn_dt,
                        commit=False,
                    )

                    # 8. Post-Processing: Extract Structured Signals, Sanitize Reply & Flush Clinical Log
                    (
                        clean_reply,
                        emergency_triggered,
                        emergency_notice,
                        parsed_prog,
                        parsed_clinical_entry,
                        clinical_report_parsed_ok,
                    ) = self._process_and_persist_reports(
                        cycle_id=resolved_cycle_id,
                        sprint_id=active_sprint_id,
                        raw_response=raw_response,
                        pre_emergency=pre_emergency,
                        pre_emergency_notice=pre_emergency_notice,
                        used_emergency_fallback=used_emergency_fallback,
                        event_type=request.event_type,
                        as_of=turn_dt,
                        commit=False,
                    )

                    # 9. Flush Dialogue Turn to Server Chat History on top of latest messages
                    self.weekly_service.save_athena_chat_message(
                        cycle_id=resolved_cycle_id,
                        sender="user",
                        text=user_record_text,
                        sprint_id=active_sprint_id,
                        timestamp=turn_now_iso,
                        message_id=user_message_id,
                        commit=False,
                    )
                    self.weekly_service.save_athena_chat_message(
                        cycle_id=resolved_cycle_id,
                        sender="curator",
                        text=clean_reply,
                        sprint_id=active_sprint_id,
                        timestamp=turn_now_iso,
                        message_id=message_id,
                        commit=False,
                    )

                    # 9b. Stage 8A.4: Contextual Doctor Visit Confirmation (strictly via structured COMPLETED_VISIT event)
                    has_patient_reply = bool(request.message and request.message.strip())
                    cycle_row = self.cycle_repo.get(resolved_cycle_id)
                    if (
                        cycle_row is not None
                        and cycle_row.status == "active"
                        and not used_emergency_fallback
                        and clinical_report_parsed_ok
                        and parsed_clinical_entry is not None
                        and parsed_clinical_entry.referral_visit_event == "COMPLETED_VISIT"
                        and has_patient_reply
                        and request.event_type in ("user_message", "routine_answer", "out_of_turn_message", "daily_pulse")
                    ):
                        confirmed_ref = self.weekly_service.confirm_referral_visit(
                            cycle_id=resolved_cycle_id,
                            turn_id=message_id,
                            confirmed_at_utc=turn_now_iso,
                            context_note=parsed_clinical_entry.referral_visit_context_note,
                            commit=False,
                        )
                        if confirmed_ref is not None:
                            from app.services.clinical_automation_service import ClinicalAutomationService

                            auto_svc = ClinicalAutomationService(
                                db=self.db,
                                gateway=self.gateway,
                                now_provider=self.now_provider,
                            )
                            auto_svc.cancel_pending_referral_reminders(
                                resolved_cycle_id,
                                referral_id=str(confirmed_ref.get("referral_id")) if confirmed_ref.get("referral_id") else None,
                                reason="visit_confirmed",
                                commit=False,
                            )

                    # 10. Update / Record routine question state & Goal Progression (Stage 2)
                    turn_question_id: Optional[str] = None
                    turn_routine_status: Optional[str] = None
                    turn_reminders_count: Optional[int] = None

                    from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
                    from app.schemas.chat import AthenaGoalStatus

                    plan_svc = AthenaWeeklyPlanService(
                        db=self.db, gateway=self.gateway, now_provider=self.now_provider
                    )
                    active_plan = plan_svc.get_active_weekly_plan(resolved_cycle_id)

                    is_mode2_active = self._is_mode2_active_for_cycle(resolved_cycle_id)

                    # If Mode 2 is active, user messages are part of operational accompaniment, not routine daily check-in
                    if is_mode2_active and request.message:
                        self._record_mode2_user_statement_sync(resolved_cycle_id, request.message, as_of=turn_dt)

                    # If this turn contains a patient reply, mark previous outstanding question as answered (ONLY outside Mode 2)
                    prev_active_q = None
                    if not is_mode2_active and (
                        request.event_type in ("routine_answer", "user_message") or (
                            request.event_type == "daily_pulse" and has_patient_reply
                        )
                    ):
                        prev_active_q = self.get_active_routine_question(resolved_cycle_id)
                        if prev_active_q is not None and prev_active_q.get("status") == "unanswered":
                            turn_question_id = prev_active_q.get("question_id")
                            turn_routine_status = "answered"
                            turn_reminders_count = prev_active_q.get("reminders_count", 0)
                            updated_q = dict(prev_active_q)
                            updated_q["status"] = "answered"
                            updated_q["answered_at_utc"] = turn_now_iso
                            updated_q["answer_text"] = user_record_text
                            updated_q["answer_message_id"] = message_id
                            self.report_repo.create_next_version(
                                cycle_id=resolved_cycle_id,
                                sprint_id=active_sprint_id,
                                model=self.gateway.flash_model,
                                report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                                privacy_level=PrivacyLevel.SERVER_ONLY,
                                content=updated_q,
                                commit=False,
                            )

                    # Stage 2 Goal Progression: if an active weekly plan exists and patient answered a routine question (strictly outside Mode 2)
                    if not is_mode2_active and active_plan is not None and (
                        request.event_type == "routine_answer"
                        or (request.event_type == "user_message" and prev_active_q is not None)
                    ):
                        prev_goal_id = prev_active_q.get("goal_id") if prev_active_q else None
                        eval_goal_id = (parsed_prog.get("goal_id") if parsed_prog else None) or prev_goal_id
                        target_goal = None
                        if eval_goal_id:
                            target_goal = next((g for g in active_plan.goals if g.goal_id == eval_goal_id), None)
                        if target_goal is None:
                            target_goal = plan_svc.get_current_active_goal(resolved_cycle_id)

                        if target_goal is not None:
                            raw_decision = (parsed_prog.get("decision") if parsed_prog else "completed") or "completed"
                            is_sufficient = bool(parsed_prog.get("is_sufficient", True)) if parsed_prog else True
                            reasoning = str((parsed_prog.get("reasoning") if parsed_prog else "") or "Response evaluated against sufficiency criteria.")
                            unresolved_pts = list((parsed_prog.get("unresolved_points") if parsed_prog else []) or [])
                            next_act = str((parsed_prog.get("next_action") if parsed_prog else "conclude_day") or "conclude_day")

                            daily_questions_count = plan_svc.get_daily_planned_questions_count(
                                resolved_cycle_id, as_of=turn_dt
                            )
                            budget_remaining = max(0, 3 - daily_questions_count)

                            if raw_decision == "completed" or (is_sufficient and raw_decision not in ("deferred", "unresolved")):
                                plan_svc.mark_goal_completed(
                                    resolved_cycle_id, target_goal.goal_id, notes=reasoning, commit=False
                                )
                                if next_act == "ask_next_goal" and budget_remaining > 0:
                                    next_g = plan_svc.get_next_active_goal(resolved_cycle_id, current_goal_id=target_goal.goal_id)
                                    if next_g is not None:
                                        turn_question_id = f"rq_{resolved_cycle_id}_s{effective_sprint_number or 1}_d{effective_sprint_day or 1}_{uuid.uuid4().hex[:8]}"
                                        turn_routine_status = "unanswered"
                                        turn_reminders_count = 0
                                        new_routine_q = {
                                            "question_id": turn_question_id,
                                            "goal_id": next_g.goal_id,
                                            "cycle_id": resolved_cycle_id,
                                            "patient_id": clean_patient_id,
                                            "sprint_number": effective_sprint_number or 1,
                                            "sprint_day": effective_sprint_day or 1,
                                            "status": "unanswered",
                                            "question_text": clean_reply,
                                            "message_id": message_id,
                                            "asked_at_utc": turn_now_iso,
                                            "is_session_first_question": False,
                                            "source_event_type": request.event_type,
                                            "reminders_count": 0,
                                            "max_reminders": DEFAULT_MAX_ROUTINE_REMINDERS,
                                            "last_reminded_at_utc": None,
                                            "answered_at_utc": None,
                                            "answer_text": None,
                                            "answer_message_id": None,
                                        }
                                        self.report_repo.create_next_version(
                                            cycle_id=resolved_cycle_id,
                                            sprint_id=active_sprint_id,
                                            model=self.gateway.flash_model,
                                            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                                            privacy_level=PrivacyLevel.SERVER_ONLY,
                                            content=new_routine_q,
                                            commit=False,
                                        )
                                        plan_svc.record_goal_question_asked(resolved_cycle_id, next_g.goal_id, commit=False)
                                        plan_svc.record_plan_execution_log(
                                            cycle_id=resolved_cycle_id,
                                            goal_id=target_goal.goal_id,
                                            goal_title=target_goal.title,
                                            goal_status=AthenaGoalStatus.COMPLETED,
                                            questions_asked_count=target_goal.questions_asked_count,
                                            transition_reason=reasoning,
                                            unresolved_points=unresolved_pts,
                                            next_action="ask_next_goal",
                                            sprint_number=effective_sprint_number or 1,
                                            sprint_day=effective_sprint_day or 1,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                    else:
                                        plan_svc.record_plan_execution_log(
                                            cycle_id=resolved_cycle_id,
                                            goal_id=target_goal.goal_id,
                                            goal_title=target_goal.title,
                                            goal_status=AthenaGoalStatus.COMPLETED,
                                            questions_asked_count=target_goal.questions_asked_count,
                                            transition_reason=reasoning,
                                            unresolved_points=unresolved_pts,
                                            next_action="no_active_goals",
                                            sprint_number=effective_sprint_number or 1,
                                            sprint_day=effective_sprint_day or 1,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                else:
                                    plan_svc.record_plan_execution_log(
                                        cycle_id=resolved_cycle_id,
                                        goal_id=target_goal.goal_id,
                                        goal_title=target_goal.title,
                                        goal_status=AthenaGoalStatus.COMPLETED,
                                        questions_asked_count=target_goal.questions_asked_count,
                                        transition_reason=reasoning,
                                        unresolved_points=unresolved_pts,
                                        next_action="conclude_day",
                                        sprint_number=effective_sprint_number or 1,
                                        sprint_day=effective_sprint_day or 1,
                                        as_of=turn_dt,
                                        commit=False,
                                    )

                            elif raw_decision == "clarify":
                                # Enforce invariants: max 1 clarification (<2 questions asked) and daily budget (>0 remaining)
                                if target_goal.questions_asked_count < 2 and budget_remaining > 0:
                                    turn_question_id = f"rq_{resolved_cycle_id}_s{effective_sprint_number or 1}_d{effective_sprint_day or 1}_{uuid.uuid4().hex[:8]}"
                                    turn_routine_status = "unanswered"
                                    turn_reminders_count = 0
                                    new_routine_q = {
                                        "question_id": turn_question_id,
                                        "goal_id": target_goal.goal_id,
                                        "cycle_id": resolved_cycle_id,
                                        "patient_id": clean_patient_id,
                                        "sprint_number": effective_sprint_number or 1,
                                        "sprint_day": effective_sprint_day or 1,
                                        "status": "unanswered",
                                        "question_text": clean_reply,
                                        "message_id": message_id,
                                        "asked_at_utc": turn_now_iso,
                                        "is_session_first_question": False,
                                        "source_event_type": request.event_type,
                                        "reminders_count": 0,
                                        "max_reminders": DEFAULT_MAX_ROUTINE_REMINDERS,
                                        "last_reminded_at_utc": None,
                                        "answered_at_utc": None,
                                        "answer_text": None,
                                        "answer_message_id": None,
                                    }
                                    self.report_repo.create_next_version(
                                        cycle_id=resolved_cycle_id,
                                        sprint_id=active_sprint_id,
                                        model=self.gateway.flash_model,
                                        report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                                        privacy_level=PrivacyLevel.SERVER_ONLY,
                                        content=new_routine_q,
                                        commit=False,
                                    )
                                    up_g = plan_svc.record_goal_question_asked(
                                        resolved_cycle_id, target_goal.goal_id, commit=False
                                    )
                                    plan_svc.record_plan_execution_log(
                                        cycle_id=resolved_cycle_id,
                                        goal_id=target_goal.goal_id,
                                        goal_title=target_goal.title,
                                        goal_status=AthenaGoalStatus.ACTIVE,
                                        questions_asked_count=up_g.questions_asked_count if up_g else target_goal.questions_asked_count + 1,
                                        transition_reason=reasoning or "Clarification requested for active goal.",
                                        unresolved_points=unresolved_pts,
                                        next_action="ask_clarification",
                                        sprint_number=effective_sprint_number or 1,
                                        sprint_day=effective_sprint_day or 1,
                                        as_of=turn_dt,
                                        commit=False,
                                    )
                                elif budget_remaining <= 0:
                                    plan_svc.defer_goal(
                                        resolved_cycle_id,
                                        target_goal.goal_id,
                                        reason="Daily planned question limit (3) reached; deferred to next observation day.",
                                        commit=False,
                                    )
                                    plan_svc.record_plan_execution_log(
                                        cycle_id=resolved_cycle_id,
                                        goal_id=target_goal.goal_id,
                                        goal_title=target_goal.title,
                                        goal_status=AthenaGoalStatus.DEFERRED,
                                        questions_asked_count=target_goal.questions_asked_count,
                                        transition_reason="Daily planned question limit (3) reached; deferred to next observation day.",
                                        unresolved_points=unresolved_pts,
                                        next_action="conclude_day",
                                        sprint_number=effective_sprint_number or 1,
                                        sprint_day=effective_sprint_day or 1,
                                        as_of=turn_dt,
                                        commit=False,
                                    )
                                else:
                                    plan_svc.mark_goal_unresolved(
                                        resolved_cycle_id,
                                        target_goal.goal_id,
                                        reason="Maximum clarification attempts reached without meeting sufficiency criteria.",
                                        commit=False,
                                    )
                                    plan_svc.record_plan_execution_log(
                                        cycle_id=resolved_cycle_id,
                                        goal_id=target_goal.goal_id,
                                        goal_title=target_goal.title,
                                        goal_status=AthenaGoalStatus.UNRESOLVED,
                                        questions_asked_count=target_goal.questions_asked_count,
                                        transition_reason="Maximum clarification attempts reached without meeting sufficiency criteria.",
                                        unresolved_points=unresolved_pts,
                                        next_action="conclude_day",
                                        sprint_number=effective_sprint_number or 1,
                                        sprint_day=effective_sprint_day or 1,
                                        as_of=turn_dt,
                                        commit=False,
                                    )

                            elif raw_decision == "deferred":
                                plan_svc.defer_goal(resolved_cycle_id, target_goal.goal_id, reason=reasoning, commit=False)
                                plan_svc.record_plan_execution_log(
                                    cycle_id=resolved_cycle_id,
                                    goal_id=target_goal.goal_id,
                                    goal_title=target_goal.title,
                                    goal_status=AthenaGoalStatus.DEFERRED,
                                    questions_asked_count=target_goal.questions_asked_count,
                                    transition_reason=reasoning or "Goal deferred to next day.",
                                    unresolved_points=unresolved_pts,
                                    next_action="conclude_day",
                                    sprint_number=effective_sprint_number or 1,
                                    sprint_day=effective_sprint_day or 1,
                                    as_of=turn_dt,
                                    commit=False,
                                )

                            elif raw_decision == "unresolved":
                                plan_svc.mark_goal_unresolved(resolved_cycle_id, target_goal.goal_id, reason=reasoning, commit=False)
                                plan_svc.record_plan_execution_log(
                                    cycle_id=resolved_cycle_id,
                                    goal_id=target_goal.goal_id,
                                    goal_title=target_goal.title,
                                    goal_status=AthenaGoalStatus.UNRESOLVED,
                                    questions_asked_count=target_goal.questions_asked_count,
                                    transition_reason=reasoning or "Goal marked unresolved.",
                                    unresolved_points=unresolved_pts,
                                    next_action="conclude_day",
                                    sprint_number=effective_sprint_number or 1,
                                    sprint_day=effective_sprint_day or 1,
                                    as_of=turn_dt,
                                    commit=False,
                                )

                    # If this turn formulates a new routine question, record it as unanswered
                    if request.event_type in ("first_planned_question", "daily_pulse"):
                        all_goals_done = (
                            active_plan is not None
                            and plan_svc.are_all_goals_completed(resolved_cycle_id)
                        )
                        if request.event_type == "daily_pulse" and all_goals_done:
                            turn_question_id = None
                            turn_routine_status = None
                            turn_reminders_count = 0
                        else:
                            cur_g = plan_svc.get_current_active_goal(resolved_cycle_id) if active_plan else None
                            turn_question_id = f"rq_{resolved_cycle_id}_s{effective_sprint_number or 1}_d{effective_sprint_day or 1}_{uuid.uuid4().hex[:8]}"
                            turn_routine_status = "unanswered"
                            turn_reminders_count = 0
                            new_routine_q = {
                                "question_id": turn_question_id,
                                "goal_id": cur_g.goal_id if cur_g else None,
                                "cycle_id": resolved_cycle_id,
                                "patient_id": clean_patient_id,
                                "sprint_number": effective_sprint_number or 1,
                                "sprint_day": effective_sprint_day or 1,
                                "status": "unanswered",
                                "question_text": clean_reply,
                                "message_id": message_id,
                                "asked_at_utc": turn_now_iso,
                                "is_session_first_question": True,
                                "source_event_type": request.event_type,
                                "reminders_count": 0,
                                "max_reminders": DEFAULT_MAX_ROUTINE_REMINDERS,
                                "last_reminded_at_utc": None,
                                "answered_at_utc": None,
                                "answer_text": None,
                                "answer_message_id": None,
                            }
                            self.report_repo.create_next_version(
                                cycle_id=resolved_cycle_id,
                                sprint_id=active_sprint_id,
                                model=self.gateway.flash_model,
                                report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                                privacy_level=PrivacyLevel.SERVER_ONLY,
                                content=new_routine_q,
                                commit=False,
                            )
                            if cur_g is not None:
                                plan_svc.record_goal_question_asked(
                                    resolved_cycle_id, cur_g.goal_id, commit=False
                                )
                    elif request.event_type not in ("routine_answer", "user_message"):
                        # vitals_alert, wearable_event, out_of_turn_message
                        active_q = self.get_active_routine_question(resolved_cycle_id)
                        if active_q is not None and active_q.get("status") == "unanswered":
                            turn_question_id = active_q.get("question_id")
                            turn_routine_status = "unanswered"
                            turn_reminders_count = active_q.get("reminders_count", 0)

                    # Record schedule anchor if this turn is the first confirmed clinical message/question AFTER Primary Consilium
                    from app.services.primary_consilium_service import PrimaryConsiliumService

                    primary_service = PrimaryConsiliumService(
                        db=self.db, gateway=self.gateway, now_provider=self.now_provider
                    )
                    if (
                        request.event_type in ("initial_greeting", "daily_pulse")
                        and primary_service.is_primary_consilium_completed(resolved_cycle_id)
                    ):
                        if self.weekly_service.find_schedule_anchor_timestamp(resolved_cycle_id) is None:
                            self.weekly_service.record_schedule_anchor(
                                cycle_id=resolved_cycle_id,
                                anchor_dt=turn_dt,
                                source=f"{request.event_type}_turn",
                                sprint_id=active_sprint_id,
                                commit=False,
                            )

                    # 11. Flush Idempotency Turn Record
                    effective_idem = clean_idem
                    if (
                        effective_idem is None
                        and request.event_type == "initial_greeting"
                        and primary_service.is_primary_consilium_completed(resolved_cycle_id)
                    ):
                        effective_idem = f"{POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX}{resolved_cycle_id}"
                    elif (
                        effective_idem is None
                        and request.event_type == "daily_pulse"
                        and not has_patient_reply
                    ):
                        effective_idem = (
                            f"athena_daily_pulse_{resolved_cycle_id}"
                            f"_w{effective_sprint_number or 1}_d{effective_sprint_day or 1}"
                        )

                    if effective_idem:
                        self._save_idempotency_turn(
                            cycle_id=resolved_cycle_id,
                            sprint_id=active_sprint_id,
                            idempotency_key=effective_idem,
                            message_id=message_id,
                            reply=clean_reply,
                            emergency_trigger=emergency_triggered,
                            emergency_notice=emergency_notice,
                            created_at=turn_now_iso,
                            sprint_day=effective_sprint_day,
                            sprint_number=effective_sprint_number,
                            event_type=request.event_type,
                            question_id=turn_question_id,
                            routine_question_status=turn_routine_status,
                            reminders_count=turn_reminders_count,
                            expected_version=base_turn_ver + 1,
                            commit=False,
                        )

                    final_question_id = turn_question_id
                    final_routine_status = turn_routine_status
                    final_reminders_count = turn_reminders_count

                    # Re-verify cycle active status right before DB commit
                    fresh_cycle = self.cycle_repo.get_fresh(resolved_cycle_id)
                    if fresh_cycle is None or fresh_cycle.status != "active":
                        self.db.rollback()
                        raise ConsiliumCycleInactiveError(
                            f"Cannot commit Athena turn for inactive cycle '{resolved_cycle_id}' (status='{getattr(fresh_cycle, 'status', None)}')."
                        )

                    self._verify_and_delete_cross_process_lease_uncommitted(
                        resolved_cycle_id, lease_owner_id
                    )
                    self.db.commit()
                    break
                except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                    self.db.rollback()
                    if persist_attempt < max_persist_retries:
                        continue
                    if isinstance(exc, ReportVersionConflictError):
                        raise
                    raise ReportVersionConflictError(
                        f"Concurrent persistence conflict during Athena turn for cycle '{resolved_cycle_id}': {exc}"
                    ) from exc
                except BaseException:
                    self.db.rollback()
                    raise

            return AthenaChatResponse(
                reply=clean_reply,
                emergency_trigger=emergency_triggered,
                emergency_notice=emergency_notice,
                cycle_id=resolved_cycle_id,
                sprint_day=effective_sprint_day,
                sprint_number=effective_sprint_number,
                message_id=message_id,
                created_at=turn_now_iso,
                question_id=final_question_id,
                routine_question_status=final_routine_status,
                reminders_count=final_reminders_count,
            )
        finally:
            self._release_cross_process_lease_safe(resolved_cycle_id, lease_owner_id)


    def _now_utc(self) -> datetime:
        if self.now_provider:
            dt = self.now_provider()
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        return datetime.now(timezone.utc)

    async def send_weekly_wrapup_message(
        self,
        *,
        cycle_id: str,
        sprint_number: int,
        idempotency_key: Optional[str] = None,
    ) -> AthenaChatResponse:
        """
        Stage 4 Step C: Sends Athena's weekly summary wrap-up message to the patient chat.
        Invariants:
        1. Sourced strictly from the published user-facing weekly overall report (CLIENT_FACING).
           NEVER uses Pro internal conclusions, strategies, or SERVER_ONLY reports.
        2. Friendly Athena persona inviting the user to view detailed reports by tapping
           the human silhouette / medical vault.
        3. Informational only: does NOT ask a routine question, does NOT decrement daily question limits,
           does NOT create a daily journal, does NOT modify T0.
        4. Fully idempotent: retrying with the same idempotency_key returns the saved message without Gemini calls.
        """
        clean_cycle_id = cycle_id.strip()
        cycle = self.cycle_repo.get(clean_cycle_id)
        if cycle is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Medical cycle '{clean_cycle_id}' not found.",
            )
        if cycle.status != "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot send weekly wrapup for inactive cycle '{clean_cycle_id}' (status='{cycle.status}').",
            )

        clean_idem = (
            idempotency_key.strip()
            if (idempotency_key and idempotency_key.strip())
            else f"athena_weekly_wrapup_{clean_cycle_id}_w{sprint_number}"
        )
        patient_id = cycle.patient_id
        payload_hash = hashlib.sha256(
            f"weekly_wrapup:{clean_cycle_id}:w{sprint_number}:{clean_idem}".encode("utf-8")
        ).hexdigest()

        async def _execute_shielded_wrapup() -> AthenaChatResponse:
            async with self._get_cycle_lock(clean_cycle_id):
                fresh_cycle = self.cycle_repo.get_fresh(clean_cycle_id)
                if fresh_cycle is None or fresh_cycle.status != "active":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Cannot send weekly wrapup for inactive cycle '{clean_cycle_id}'.",
                    )

                fast_replay = self._check_existing_completed_turn_fresh(
                    cycle_id=clean_cycle_id,
                    idempotency_key=clean_idem,
                    event_type="weekly_wrapup",
                )
                if fast_replay is not None:
                    return fast_replay

                lease_owner_id, waited_replay = await self._acquire_cross_process_lease_with_wait(
                    cycle_id=clean_cycle_id,
                    patient_id=patient_id,
                    operation="send_weekly_wrapup_message",
                    idempotency_key=clean_idem,
                    payload_hash=payload_hash,
                    event_type="weekly_wrapup",
                )
                if waited_replay is not None:
                    return waited_replay
                assert lease_owner_id is not None

                try:
                    post_lease_replay = self._check_existing_completed_turn_fresh(
                        cycle_id=clean_cycle_id,
                        idempotency_key=clean_idem,
                        event_type="weekly_wrapup",
                    )
                    if post_lease_replay is not None:
                        return post_lease_replay

                    turn_dt = self._now_utc()
                    turn_now_iso = turn_dt.isoformat()

                    # 1. Fetch published client-facing weekly overall report
                    overall_reports = self.report_repo.list_client_facing(
                        cycle_id=clean_cycle_id,
                        report_type=WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
                    )
                    target_report = None
                    for r in overall_reports:
                        c = r.content or {}
                        metrics = c.get("metrics") or {}
                        if metrics.get("sprint_number") == sprint_number:
                            target_report = r
                            break
                    if target_report is None and overall_reports:
                        target_report = overall_reports[-1]

                    if target_report is not None and target_report.content:
                        user_summary = (
                            target_report.content.get("summary")
                            or target_report.content.get("title")
                            or "Weekly health summary completed."
                        )
                        highlights = target_report.content.get("highlights") or []
                    else:
                        user_summary = (
                            f"Week {sprint_number} of health accompaniment has concluded. "
                            "Available objective indicators have been processed and recorded in the medical vault (Safe)."
                        )
                        highlights = []

                    # 1b. Stage 8A.4: Determine whether an active referral should be announced/followed up in this Weekly Summary
                    wrapup_ref_plan = self.weekly_service.should_include_referral_in_weekly_wrapup(
                        clean_cycle_id,
                        sprint_number=sprint_number,
                        as_of=turn_dt,
                    )
                    include_referral = bool(wrapup_ref_plan.get("include_referral"))
                    ref_state_for_wrapup = wrapup_ref_plan.get("referral_state")

                    # 2. Build prompt for Gemini Flash
                    prompt = build_athena_weekly_wrapup_prompt(
                        user_overall_summary=user_summary,
                        highlights=highlights,
                        week_number=sprint_number,
                        referral_state=ref_state_for_wrapup,
                        include_referral_followup=include_referral,
                    )

                    # 3. Call Gemini Flash with lease renewal
                    wrapup_output: AthenaWeeklyWrapupOutput = await self._execute_with_lease_renewal(
                        clean_cycle_id,
                        lease_owner_id,
                        lambda: self.gateway.generate_structured(
                            prompt=prompt,
                            response_schema=AthenaWeeklyWrapupOutput,
                            model=GeminiModelRole.FLASH,
                        ),
                    )
                    clean_reply = wrapup_output.message.strip()

                    message_id = f"msg_{uuid.uuid4().hex[:16]}"
                    target_sprint_id = f"sprint_{clean_cycle_id}_w{sprint_number}"
                    max_persist_retries = 8

                    for persist_attempt in range(max_persist_retries + 1):
                        if persist_attempt > 0:
                            self.db.rollback()
                            self.db.expire_all()
                            time.sleep(0.015 * persist_attempt)
                            bind = self.db.get_bind()
                            if bind is not None and bind.dialect.name == "sqlite":
                                self.db.execute(sql_text("BEGIN IMMEDIATE"))
                        elif not self.db.new and not self.db.dirty and not self.db.deleted:
                            self.db.expire_all()

                        try:
                            self._verify_cross_process_lease_owned(clean_cycle_id, lease_owner_id)

                            existing_turn = self._find_idempotent_turn(clean_cycle_id, clean_idem)
                            if existing_turn is not None:
                                self.db.rollback()
                                return existing_turn

                            # Fencing check after Gemini Flash generation against concurrent Neo cycle closure
                            fresh_cycle = self.cycle_repo.get_fresh(clean_cycle_id)
                            if fresh_cycle is None or fresh_cycle.status != "active":
                                self.db.rollback()
                                raise ConsiliumCycleInactiveError(
                                    f"Cannot send weekly wrapup for inactive cycle '{clean_cycle_id}' (status='{getattr(fresh_cycle, 'status', None)}')."
                                )

                            eff_sprint_id = (
                                target_sprint_id
                                if self.weekly_service.sprint_repo.get(target_sprint_id) is not None
                                else None
                            )
                            base_turn_ver = self.report_repo.get_latest_version_number(
                                cycle_id=clean_cycle_id,
                                report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                                privacy_level=PrivacyLevel.SERVER_ONLY,
                            )

                            # 4. Save dialogue turn to Server Chat History
                            self.weekly_service.save_athena_chat_message(
                                cycle_id=clean_cycle_id,
                                sender="curator",
                                text=clean_reply,
                                sprint_id=eff_sprint_id,
                                timestamp=turn_now_iso,
                                message_id=message_id,
                                commit=False,
                            )

                            # 5. Flush Idempotency Turn Record
                            self._save_idempotency_turn(
                                cycle_id=clean_cycle_id,
                                sprint_id=eff_sprint_id,
                                idempotency_key=clean_idem,
                                message_id=message_id,
                                reply=clean_reply,
                                emergency_trigger=False,
                                emergency_notice=None,
                                created_at=turn_now_iso,
                                sprint_day=7,
                                sprint_number=sprint_number,
                                event_type="weekly_wrapup",
                                question_id=None,
                                routine_question_status=None,
                                reminders_count=0,
                                expected_version=base_turn_ver + 1,
                                commit=False,
                            )

                            # 5b. Stage 8A.4: Record Weekly Summary referral delivery & cancel any newly-covered pending standalone reminder
                            if include_referral and isinstance(ref_state_for_wrapup, dict) and ref_state_for_wrapup.get("referral_id"):
                                ref_id_str = str(ref_state_for_wrapup["referral_id"])
                                covers_int = wrapup_ref_plan.get("covers_interval")
                                self.weekly_service.record_weekly_wrapup_referral_delivery(
                                    cycle_id=clean_cycle_id,
                                    referral_id=ref_id_str,
                                    sprint_number=sprint_number,
                                    message_id=message_id,
                                    covers_interval=covers_int,
                                    sent_at_utc=turn_now_iso,
                                    commit=False,
                                )
                                if covers_int is not None and int(covers_int) >= 1:
                                    from app.services.clinical_automation_service import ClinicalAutomationService

                                    auto_svc = ClinicalAutomationService(
                                        db=self.db,
                                        gateway=self.gateway,
                                        now_provider=self.now_provider,
                                    )
                                    auto_svc.cancel_pending_referral_reminders(
                                        clean_cycle_id,
                                        referral_id=ref_id_str,
                                        reason="covered_by_weekly_wrapup",
                                        commit=False,
                                    )

                            # Re-verify cycle active status right before DB commit
                            fresh_cycle = self.cycle_repo.get_fresh(clean_cycle_id)
                            if fresh_cycle is None or fresh_cycle.status != "active":
                                self.db.rollback()
                                raise ConsiliumCycleInactiveError(
                                    f"Cannot commit weekly wrapup for inactive cycle '{clean_cycle_id}' (status='{getattr(fresh_cycle, 'status', None)}')."
                                )

                            self._verify_and_delete_cross_process_lease_uncommitted(
                                clean_cycle_id, lease_owner_id
                            )
                            self.db.commit()
                            break
                        except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                            self.db.rollback()
                            if persist_attempt < max_persist_retries:
                                continue
                            raise ReportVersionConflictError(
                                f"Concurrent persistence conflict during weekly wrapup for cycle '{clean_cycle_id}': {exc}"
                            ) from exc
                        except BaseException:
                            self.db.rollback()
                            raise

                    return AthenaChatResponse(
                        reply=clean_reply,
                        emergency_trigger=False,
                        emergency_notice=None,
                        cycle_id=clean_cycle_id,
                        sprint_day=7,
                        sprint_number=sprint_number,
                        message_id=message_id,
                        created_at=turn_now_iso,
                        question_id=None,
                        routine_question_status=None,
                        reminders_count=0,
                    )
                finally:
                    self._release_cross_process_lease_safe(clean_cycle_id, lease_owner_id)

        task = asyncio.create_task(_execute_shielded_wrapup())
        return await asyncio.shield(task)

    async def send_referral_followup_reminder(
        self,
        *,
        cycle_id: str,
        referral_id: str,
        target_interval: int = 1,
        idempotency_key: Optional[str] = None,
    ) -> Optional[AthenaChatResponse]:
        """
        Stage 8A.4: Sends Athena's server-scheduled 168-hour follow-up reminder message
        for an active, unconfirmed in-person medical referral.
        Invariants:
        1. Strictly server-scheduled; never invoked before 168 hours from `created_at_utc`.
        2. Skips with ZERO Gemini calls if the cycle is closed, the visit is already
           confirmed, or the target 168-hour interval was already covered.
        3. If Gemini fails, raises without incrementing `reminder_count` or persisting partial state.
        4. Fully idempotent across retries and concurrent workers.
        """
        clean_cycle_id = cycle_id.strip()
        clean_ref_id = referral_id.strip()
        eff_interval = max(1, int(target_interval))

        cycle = self.cycle_repo.get(clean_cycle_id)
        if cycle is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Medical cycle '{clean_cycle_id}' not found.",
            )
        if cycle.status != "active":
            return None

        clean_idem = (
            idempotency_key.strip()
            if (idempotency_key and idempotency_key.strip())
            else f"referral_reminder_{clean_cycle_id}_{clean_ref_id}_i{eff_interval}"
        )
        patient_id = cycle.patient_id
        payload_hash = hashlib.sha256(
            f"referral_reminder:{clean_cycle_id}:{clean_ref_id}:i{eff_interval}:{clean_idem}".encode("utf-8")
        ).hexdigest()

        async def _execute_shielded_referral_reminder() -> Optional[AthenaChatResponse]:
            async with self._get_cycle_lock(clean_cycle_id):
                fast_replay = self._check_existing_completed_turn_fresh(
                    cycle_id=clean_cycle_id,
                    idempotency_key=clean_idem,
                    event_type="referral_followup_reminder",
                )
                if fast_replay is not None:
                    return fast_replay

                lease_owner_id, waited_replay = await self._acquire_cross_process_lease_with_wait(
                    cycle_id=clean_cycle_id,
                    patient_id=patient_id,
                    operation="send_referral_followup_reminder",
                    idempotency_key=clean_idem,
                    payload_hash=payload_hash,
                    event_type="referral_followup_reminder",
                )
                if waited_replay is not None:
                    return waited_replay
                assert lease_owner_id is not None

                try:
                    post_lease_replay = self._check_existing_completed_turn_fresh(
                        cycle_id=clean_cycle_id,
                        idempotency_key=clean_idem,
                        event_type="referral_followup_reminder",
                    )
                    if post_lease_replay is not None:
                        return post_lease_replay

                    turn_dt = self._now_utc()
                    turn_now_iso = turn_dt.isoformat()

                    sched = self.weekly_service.get_referral_followup_reminder_schedule(
                        clean_cycle_id, as_of=turn_dt
                    )
                    if (
                        not sched.get("eligible")
                        or str(sched.get("referral_id") or "") != clean_ref_id
                        or not sched.get("is_due")
                        or int(sched.get("covered_up_to_interval") or 0) >= eff_interval
                    ):
                        return None

                    ref_state = self.weekly_service.get_referral_state_for_athena(clean_cycle_id)
                    if not ref_state.get("has_active_referral"):
                        return None

                    reminder_number = int(ref_state.get("reminder_count") or 0) + 1
                    prompt = build_athena_referral_followup_reminder_prompt(
                        referral_state=ref_state,
                        reminder_number=reminder_number,
                    )

                    reminder_output: AthenaReferralReminderOutput = await self._execute_with_lease_renewal(
                        clean_cycle_id,
                        lease_owner_id,
                        lambda: self.gateway.generate_structured(
                            prompt=prompt,
                            response_schema=AthenaReferralReminderOutput,
                            model=GeminiModelRole.FLASH,
                        ),
                    )
                    clean_reply = reminder_output.message.strip()
                    if not clean_reply:
                        from app.services.gemini_gateway import GeminiGatewayError

                        raise GeminiGatewayError("Empty referral follow-up reminder message returned by Gemini Flash.")

                    message_id = f"msg_{uuid.uuid4().hex[:16]}"
                    auth_week, auth_day, _ = self.weekly_service.get_authoritative_calendar_schedule(
                        clean_cycle_id, as_of=turn_dt
                    )
                    max_persist_retries = 8
                    new_rem_count = reminder_number

                    for persist_attempt in range(max_persist_retries + 1):
                        if persist_attempt > 0:
                            self.db.rollback()
                            self.db.expire_all()
                            time.sleep(0.015 * persist_attempt)
                            bind = self.db.get_bind()
                            if bind is not None and bind.dialect.name == "sqlite":
                                self.db.execute(sql_text("BEGIN IMMEDIATE"))
                        elif not self.db.new and not self.db.dirty and not self.db.deleted:
                            self.db.expire_all()

                        try:
                            self._verify_cross_process_lease_owned(clean_cycle_id, lease_owner_id)

                            existing_turn = self._find_idempotent_turn(clean_cycle_id, clean_idem)
                            if existing_turn is not None:
                                self.db.rollback()
                                return existing_turn

                            curr_cycle = self.cycle_repo.get(clean_cycle_id)
                            if curr_cycle is None or curr_cycle.status != "active":
                                self.db.rollback()
                                return None

                            curr_sched = self.weekly_service.get_referral_followup_reminder_schedule(
                                clean_cycle_id, as_of=turn_dt
                            )
                            if (
                                not curr_sched.get("eligible")
                                or str(curr_sched.get("referral_id") or "") != clean_ref_id
                                or not curr_sched.get("is_due")
                                or int(curr_sched.get("covered_up_to_interval") or 0) >= eff_interval
                            ):
                                self.db.rollback()
                                return None

                            eff_sprint_id = self.weekly_service.resolve_active_sprint_id(
                                clean_cycle_id,
                                as_of=turn_dt,
                                commit=False,
                            )
                            base_turn_ver = self.report_repo.get_latest_version_number(
                                cycle_id=clean_cycle_id,
                                report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                                privacy_level=PrivacyLevel.SERVER_ONLY,
                            )
                            new_rem_count = int(curr_sched.get("reminder_count") or 0) + 1

                            self.weekly_service.save_athena_chat_message(
                                cycle_id=clean_cycle_id,
                                sender="curator",
                                text=clean_reply,
                                sprint_id=eff_sprint_id,
                                timestamp=turn_now_iso,
                                message_id=message_id,
                                commit=False,
                            )

                            self._save_idempotency_turn(
                                cycle_id=clean_cycle_id,
                                sprint_id=eff_sprint_id,
                                idempotency_key=clean_idem,
                                message_id=message_id,
                                reply=clean_reply,
                                emergency_trigger=False,
                                emergency_notice=None,
                                created_at=turn_now_iso,
                                sprint_day=auth_day,
                                sprint_number=auth_week,
                                event_type="referral_followup_reminder",
                                question_id=None,
                                routine_question_status=None,
                                reminders_count=new_rem_count,
                                expected_version=base_turn_ver + 1,
                                commit=False,
                            )

                            self.weekly_service.record_referral_reminder_sent(
                                cycle_id=clean_cycle_id,
                                referral_id=clean_ref_id,
                                target_interval=eff_interval,
                                message_id=message_id,
                                sent_at_utc=turn_now_iso,
                                commit=False,
                            )

                            # Re-verify cycle active status right before DB commit
                            fresh_cycle = self.cycle_repo.get_fresh(clean_cycle_id)
                            if fresh_cycle is None or fresh_cycle.status != "active":
                                self.db.rollback()
                                return None

                            self._verify_and_delete_cross_process_lease_uncommitted(
                                clean_cycle_id, lease_owner_id
                            )
                            self.db.commit()
                            break
                        except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                            self.db.rollback()
                            if persist_attempt < max_persist_retries:
                                continue
                            raise ReportVersionConflictError(
                                f"Concurrent persistence conflict during referral follow-up reminder for cycle '{clean_cycle_id}': {exc}"
                            ) from exc
                        except BaseException:
                            self.db.rollback()
                            raise

                    return AthenaChatResponse(
                        reply=clean_reply,
                        emergency_trigger=False,
                        emergency_notice=None,
                        cycle_id=clean_cycle_id,
                        sprint_day=auth_day,
                        sprint_number=auth_week,
                        message_id=message_id,
                        created_at=turn_now_iso,
                        question_id=None,
                        routine_question_status=None,
                        reminders_count=new_rem_count,
                    )
                finally:
                    self._release_cross_process_lease_safe(clean_cycle_id, lease_owner_id)

        task = asyncio.create_task(_execute_shielded_referral_reminder())
        return await asyncio.shield(task)

    def get_sanitized_history(
        self,
        *,
        patient_id: str,
        cycle_id: Optional[str] = None,
    ) -> AthenaChatHistoryResponse:
        """
        Retrieves sanitized chat history for the patient's active cycle.
        Contains strictly user and curator messages, never exposing internal clinical logs.
        """
        clean_patient_id = patient_id.strip()
        if cycle_id is not None and cycle_id.strip():
            clean_cycle_id = cycle_id.strip()
            cycle = self.cycle_repo.get(clean_cycle_id)
            if cycle is None or cycle.patient_id != clean_patient_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Medical cycle '{clean_cycle_id}' not found for active patient.",
                )
        else:
            cycle, _ = self.cycle_repo.get_or_create_active_for_patient(clean_patient_id)
        raw_messages = self.weekly_service.get_athena_chat_history(cycle.cycle_id)

        sanitized_items = [
            AthenaChatMessageItem(
                message_id=(
                    str(m.get("message_id")).strip()
                    if (m.get("message_id") is not None and str(m.get("message_id")).strip())
                    else None
                ),
                sender=str(m.get("sender", "curator")),
                text=str(m.get("text", "")),
                timestamp=str(m.get("timestamp", "")),
            )
            for m in raw_messages
            if isinstance(m, dict) and str(m.get("text", "")).strip()
        ]
        return AthenaChatHistoryResponse(
            cycle_id=cycle.cycle_id,
            messages=sanitized_items,
        )

    def get_latest_curator_message_id(self, cycle_id: str) -> Optional[str]:
        """
        Returns the stable `message_id` of the latest committed, patient-visible
        Athena ('curator') message for `cycle_id` in authoritative server history order.
        """
        return self.weekly_service.get_latest_curator_message_id(cycle_id)

    # ==========================================================================
    # INTERNAL HELPERS
    # ==========================================================================

    def find_existing_post_primary_initial_greeting(
        self, cycle_id: str
    ) -> Optional[AthenaChatResponse]:
        """
        Checks if a valid post-Primary Consilium `initial_greeting` turn and schedule
        anchor T0 already exist for `cycle_id`. If so, returns the existing response
        so neither the automation worker nor client retries ever duplicate the initial
        greeting or shift T0.
        """
        from app.services.primary_consilium_service import PrimaryConsiliumService

        primary_service = PrimaryConsiliumService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        if not primary_service.is_primary_consilium_completed(cycle_id):
            return None

        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            return None

        anchor_iso = anchor_dt.isoformat()
        turn_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )
        for r in reversed(turn_reports):
            content = r.content or {}
            ev_type = content.get("event_type")
            idem_key = str(content.get("idempotency_key") or "")
            created_at_str = str(content.get("created_at") or "")
            if (
                ev_type == "initial_greeting"
                or idem_key.startswith(POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX)
                or created_at_str == anchor_iso
            ):
                return AthenaChatResponse(
                    reply=str(content.get("reply", "")),
                    emergency_trigger=bool(content.get("emergency_trigger", False)),
                    emergency_notice=content.get("emergency_notice"),
                    cycle_id=cycle_id,
                    sprint_day=content.get("sprint_day"),
                    sprint_number=content.get("sprint_number"),
                    message_id=str(content.get("message_id", r.report_id)),
                    created_at=created_at_str or r.created_at.isoformat(),
                    question_id=content.get("question_id"),
                    routine_question_status=content.get("routine_question_status", "unanswered"),
                    reminders_count=content.get("reminders_count", 0),
                )

        # Fallback if an initial_greeting after Primary was saved in chat history without a turn report
        history = self.weekly_service.get_athena_chat_history(cycle_id)
        for idx, msg in enumerate(history):
            if (
                isinstance(msg, dict)
                and msg.get("sender") == "user"
                and msg.get("text") in (
                    "[Initialization]: First introduction",
                    "[Initialization]: Neo reassessment introduction",
                )
                and idx + 1 < len(history)
            ):
                reply_msg = history[idx + 1]
                if isinstance(reply_msg, dict) and reply_msg.get("sender") == "curator":
                    ts = str(reply_msg.get("timestamp") or anchor_iso)
                    return AthenaChatResponse(
                        reply=str(reply_msg.get("text", "")),
                        emergency_trigger=False,
                        emergency_notice=None,
                        cycle_id=cycle_id,
                        sprint_day=1,
                        sprint_number=1,
                        message_id=str(
                            reply_msg.get("message_id") or f"msg_reused_{cycle_id[:16]}"
                        ),
                        created_at=ts,
                    )
        return None

    def _is_neo_cycle(self, cycle_id: str) -> bool:
        """
        Determines whether `cycle_id` is a Neo reassessment cycle.
        Checks for `neo_cycle_lineage` or `neo_consilium_execution_log` server-only reports.
        """
        lineage = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="neo_cycle_lineage",
        )
        if lineage:
            return True
        neo_logs = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="neo_consilium_execution_log",
        )
        return len(neo_logs) > 0

    def _is_server_daily_questions_policy_active(self) -> bool:
        """
        Determines whether the C3-C3.B server-owned daily session scheduling policy
        (`AEGIS_ENABLE_SERVER_DAILY_QUESTIONS=True` and `AEGIS_ENABLE_WEEKLY_PLAN=True`)
        is active in the current service, settings, or FastAPI app state.
        """
        from app.config import settings

        eff_server_daily = self.enable_server_daily_questions
        if eff_server_daily is None:
            eff_server_daily = bool(getattr(settings, "enable_server_daily_questions", False))
            if not eff_server_daily:
                try:
                    from app.main import app as fastapi_app

                    worker = getattr(fastapi_app.state, "automation_worker", None)
                    eff_server_daily = bool(
                        getattr(fastapi_app.state, "enable_server_daily_questions", False)
                        or (worker is not None and getattr(worker, "enable_server_daily_questions", False))
                    )
                except Exception:
                    pass

        eff_weekly_plan = self.enable_weekly_plan
        if eff_weekly_plan is None:
            eff_weekly_plan = bool(getattr(settings, "enable_weekly_plan", False))
            if not eff_weekly_plan:
                try:
                    from app.main import app as fastapi_app

                    worker = getattr(fastapi_app.state, "automation_worker", None)
                    eff_weekly_plan = bool(
                        getattr(fastapi_app.state, "enable_weekly_plan", False)
                        or (worker is not None and getattr(worker, "enable_weekly_plan", False))
                    )
                except Exception:
                    pass

        return bool(eff_server_daily and eff_weekly_plan)

    def _enforce_server_daily_session_cooldown_if_active(
        self,
        *,
        cycle_id: str,
        as_of: datetime,
    ) -> None:
        """
        C3-C3.B.1 Cutover Timing Guard:
        When server-owned daily session scheduling is active (`AEGIS_ENABLE_SERVER_DAILY_QUESTIONS=True`
        and `AEGIS_ENABLE_WEEKLY_PLAN=True`), prevents a direct legacy Flutter `daily_pulse`
        (20h + local midnight) from bypassing the authoritative server 24-hour cooldown
        measured from the FIRST question of the previous daily session.
        """
        if not self._is_server_daily_questions_policy_active():
            return

        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            return

        from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService

        plan_svc = AthenaWeeklyPlanService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        if plan_svc.get_active_weekly_plan(cycle_id) is None:
            return
        elapsed_seconds = (as_of - anchor_dt).total_seconds()
        k = int(elapsed_seconds // 86400)
        window_start_utc = anchor_dt + timedelta(days=max(0, k))

        prev_first_q_dt = plan_svc.get_latest_session_first_question_timestamp(
            cycle_id, before_or_at=as_of
        )
        min_next_session_dt = (
            prev_first_q_dt + timedelta(hours=24)
            if prev_first_q_dt is not None
            else anchor_dt + timedelta(hours=24)
        )
        eligible_start_dt = max(window_start_utc, min_next_session_dt)

        if as_of < eligible_start_dt:
            ref_iso = prev_first_q_dt.isoformat() if prev_first_q_dt is not None else anchor_dt.isoformat()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot start new daily session before 24-hour cooldown from previous session's "
                    f"first question ({ref_iso}); eligible_start_utc is {eligible_start_dt.isoformat()} "
                    f"(current time: {as_of.isoformat()})."
                ),
            )

    def _find_existing_daily_session_turn(
        self,
        *,
        cycle_id: str,
        sprint_number: Optional[int],
        sprint_day: Optional[int],
        auth_week: Optional[int],
        auth_day: Optional[int],
        as_of: Optional[datetime] = None,
    ) -> Optional[AthenaChatResponse]:
        """
        Checks if a daily session-opening turn (`daily_pulse` or `first_planned_question`)
        has already completed for `(sprint_number, sprint_day)` / current 24h calendar window.
        Prevents duplicate daily session questions when the server automation worker,
        legacy Flutter AthenaTriggerService, or multiple devices trigger in parallel.
        """
        eff_w = sprint_number or auth_week or 1
        eff_d = sprint_day or auth_day or 1
        canonical_key = f"athena_daily_pulse_{cycle_id}_w{eff_w}_d{eff_d}"

        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )
        if not reports:
            return None

        # 1. Check canonical daily pulse idempotency key (only matching daily_pulse/first_planned_question)
        for r in reports:
            c = r.content or {}
            if c.get("idempotency_key") == canonical_key and c.get("event_type") in (
                "daily_pulse",
                "first_planned_question",
            ):
                return AthenaChatResponse(
                    reply=str(c.get("reply", "")),
                    emergency_trigger=bool(c.get("emergency_trigger", False)),
                    emergency_notice=c.get("emergency_notice"),
                    cycle_id=cycle_id,
                    sprint_day=c.get("sprint_day"),
                    sprint_number=c.get("sprint_number"),
                    message_id=str(c.get("message_id", r.report_id)),
                    created_at=str(c.get("created_at", r.created_at.isoformat())),
                    question_id=c.get("question_id"),
                    routine_question_status=c.get("routine_question_status"),
                    reminders_count=c.get("reminders_count"),
                )

        # 2. On Week 1 Day 1, if first_planned_question already executed, reuse it
        if eff_w == 1 and eff_d == 1:
            first_q_key = f"first_planned_q_{cycle_id}"
            for r in reports:
                c = r.content or {}
                if c.get("idempotency_key") == first_q_key and c.get("event_type") == "first_planned_question":
                    return AthenaChatResponse(
                        reply=str(c.get("reply", "")),
                        emergency_trigger=bool(c.get("emergency_trigger", False)),
                        emergency_notice=c.get("emergency_notice"),
                        cycle_id=cycle_id,
                        sprint_day=c.get("sprint_day"),
                        sprint_number=c.get("sprint_number"),
                        message_id=str(c.get("message_id", r.report_id)),
                        created_at=str(c.get("created_at", r.created_at.isoformat())),
                        question_id=c.get("question_id"),
                        routine_question_status=c.get("routine_question_status"),
                        reminders_count=c.get("reminders_count"),
                    )

        # 3. Check if any session-opening turn already ran in the current authoritative 24h window
        if auth_week is not None and auth_day is not None and eff_w == auth_week and eff_d == auth_day:
            anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
            if anchor_dt is not None:
                k = (auth_week - 1) * 7 + (auth_day - 1)
                win_start = anchor_dt + timedelta(days=k)
                win_end = anchor_dt + timedelta(days=k + 1)
                for r in reports:
                    c = r.content or {}
                    ev = c.get("event_type")
                    if ev not in ("daily_pulse", "first_planned_question"):
                        continue
                    # Only match session-opening turns that asked a routine question or matched (eff_w, eff_d)
                    if c.get("sprint_number") != eff_w or c.get("sprint_day") != eff_d:
                        continue
                    ts_str = c.get("created_at")
                    t_dt: Optional[datetime] = None
                    if ts_str:
                        try:
                            t_dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                            if t_dt.tzinfo is None:
                                t_dt = t_dt.replace(tzinfo=timezone.utc)
                        except Exception:
                            t_dt = None
                    if t_dt is None and r.created_at is not None:
                        t_dt = (
                            r.created_at.replace(tzinfo=timezone.utc)
                            if r.created_at.tzinfo is None
                            else r.created_at.astimezone(timezone.utc)
                        )
                    if t_dt is not None and (win_start <= t_dt < win_end):
                        return AthenaChatResponse(
                            reply=str(c.get("reply", "")),
                            emergency_trigger=bool(c.get("emergency_trigger", False)),
                            emergency_notice=c.get("emergency_notice"),
                            cycle_id=cycle_id,
                            sprint_day=c.get("sprint_day"),
                            sprint_number=c.get("sprint_number"),
                            message_id=str(c.get("message_id", r.report_id)),
                            created_at=str(c.get("created_at", r.created_at.isoformat())),
                            question_id=c.get("question_id"),
                            routine_question_status=c.get("routine_question_status"),
                            reminders_count=c.get("reminders_count"),
                        )
        return None

    def _find_idempotent_turn(self, cycle_id: str, idempotency_key: str) -> Optional[AthenaChatResponse]:
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )
        for r in reports:
            content = r.content or {}
            if content.get("idempotency_key") == idempotency_key:
                return AthenaChatResponse(
                    reply=str(content.get("reply", "")),
                    emergency_trigger=bool(content.get("emergency_trigger", False)),
                    emergency_notice=content.get("emergency_notice"),
                    cycle_id=cycle_id,
                    sprint_day=content.get("sprint_day"),
                    sprint_number=content.get("sprint_number"),
                    message_id=str(content.get("message_id", r.report_id)),
                    created_at=str(content.get("created_at", r.created_at.isoformat())),
                    question_id=content.get("question_id"),
                    routine_question_status=content.get("routine_question_status"),
                    reminders_count=content.get("reminders_count"),
                )
        return None

    def _save_idempotency_turn(
        self,
        *,
        cycle_id: str,
        sprint_id: Optional[str],
        idempotency_key: str,
        message_id: str,
        reply: str,
        emergency_trigger: bool,
        emergency_notice: Optional[str],
        created_at: str,
        sprint_day: Optional[int],
        sprint_number: Optional[int] = None,
        event_type: Optional[str] = None,
        question_id: Optional[str] = None,
        routine_question_status: Optional[str] = None,
        reminders_count: Optional[int] = None,
        expected_version: Optional[int] = None,
        commit: bool = True,
    ) -> ModelReport:
        resolved_expected_ver = expected_version
        if resolved_expected_ver is None and not commit:
            latest_ver = self.report_repo.get_latest_version_number(
                cycle_id=cycle_id,
                report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
            )
            resolved_expected_ver = latest_ver + 1

        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            model=self.gateway.flash_model,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": AegisAgentRole.ATHENA_CURATOR.value,
                "idempotency_key": idempotency_key,
                "event_type": event_type,
                "message_id": message_id,
                "reply": reply,
                "emergency_trigger": emergency_trigger,
                "emergency_notice": emergency_notice,
                "created_at": created_at,
                "sprint_day": sprint_day,
                "sprint_number": sprint_number,
                "question_id": question_id,
                "routine_question_status": routine_question_status,
                "reminders_count": reminders_count,
            },
            expected_version=resolved_expected_ver,
            commit=commit,
        )

    @staticmethod
    def _evaluate_pre_emergency(request: AthenaChatRequest) -> Tuple[bool, Optional[str]]:
        """
        Deterministic, rule-based emergency detection before calling Gemini:
        - Critical pulse spike (>= 150 bpm or <= 40 bpm at rest)
        - Explicit acute medical symptoms in message text
        """
        if request.event_type in ("vitals_alert", "wearable_event", "mode2_update") and request.vitals_alert is not None:
            va = request.vitals_alert
            # Heart rate spike >= 150 bpm or severe bradycardia <= 40 bpm
            if va.current_pulse >= 150 or va.current_pulse <= 40:
                return True, f"CRITICAL_VITALS_ALERT: Heart rate {va.current_pulse} bpm exceeds critical safety limits."
            if va.notes:
                lower_notes = va.notes.lower()
                for kw in ACUTE_EMERGENCY_KEYWORDS:
                    if kw in lower_notes:
                        return True, f"CRITICAL_SYMPTOM_ALERT: Detected acute indicator '{kw}' in vitals alert context."

        if request.message:
            lower_msg = request.message.lower()
            for kw in ACUTE_EMERGENCY_KEYWORDS:
                if kw in lower_msg:
                    return True, f"ACUTE_SYMPTOM_ALERT: Detected critical emergency symptom phrase '{kw}'."

        return False, None

    def build_patient_medical_context(self, cycle_id: str) -> str:
        """
        Assembles the authoritative medical context of the active patient cycle:
        1. Anamnesis (M1 validated output or raw questionnaire answers; explicitly noted if missing).
        2. Laboratory findings (active markers from authoritative ledger or OCR fallback; explicitly noted if absent).
        3. ECG examination (structured findings and metrics; explicitly noted if not conducted).
        4. Primary Consilium published client-facing conclusions (overall report + 8 system summaries; explicitly noted if pending).
        Strictly scopes all queries to `cycle_id` to prevent cross-cycle data mixing.
        """
        # 1. Anamnesis
        anamnesis_lines: List[str] = []
        m1_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        )
        if m1_reports:
            m1_content = m1_reports[0].content or {}
            user_view = m1_content.get("user_view") or {}
            summary = user_view.get("summary")
            if summary:
                anamnesis_lines.append(f"- Anamnesis summary: {summary.strip()}")
            system_logic = m1_content.get("system_logic") or {}
            facts: List[str] = []
            for sys_k in sorted(system_logic.keys()):
                organ_val = system_logic[sys_k]
                if isinstance(organ_val, dict):
                    data_str = organ_val.get("data")
                    if data_str and str(data_str).strip():
                        facts.append(f"{sys_k}: {data_str.strip()}")
            if facts:
                anamnesis_lines.append(f"- Clinical facts: {'; '.join(facts)}")
        else:
            raw_reports = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
            )
            if raw_reports:
                raw_answers = (raw_reports[0].content or {}).get("answers") or {}
                raw_summary_parts: List[str] = []
                if raw_answers.get("age"):
                    raw_summary_parts.append(f"Age: {raw_answers.get('age')}")
                if raw_answers.get("gender"):
                    raw_summary_parts.append(f"Gender: {raw_answers.get('gender')}")
                if raw_answers.get("height") and raw_answers.get("weight"):
                    raw_summary_parts.append(
                        f"Height/Weight: {raw_answers.get('height')} cm / {raw_answers.get('weight')} kg"
                    )
                if raw_answers.get("chronic_diseases") and str(raw_answers.get("chronic_diseases")).lower() != "none":
                    raw_summary_parts.append(f"Chronic diseases: {raw_answers.get('chronic_diseases')}")
                if raw_answers.get("medications") and str(raw_answers.get("medications")).lower() != "none":
                    raw_summary_parts.append(f"Medications: {raw_answers.get('medications')}")
                if raw_answers.get("sleep_quality"):
                    raw_summary_parts.append(f"Sleep quality: {raw_answers.get('sleep_quality')}")
                if raw_answers.get("diet_types"):
                    raw_summary_parts.append(f"Diet: {raw_answers.get('diet_types')}")
                if raw_summary_parts:
                    anamnesis_lines.append(f"- Baseline intake answers: {'; '.join(raw_summary_parts)}")
                else:
                    anamnesis_lines.append("- Baseline intake answers recorded.")
            else:
                anamnesis_lines.append("- Status: Not completed (questionnaire pending).")

        # 2. Laboratory Studies
        from app.services.lab_context_service import assemble_consilium_laboratory_context
        lab_ctx = assemble_consilium_laboratory_context(self.db, cycle_id)
        lab_lines: List[str] = []
        if lab_ctx.shared_labs_table:
            for marker_key in sorted(lab_ctx.shared_labs_table.keys()):
                marker = lab_ctx.shared_labs_table[marker_key]
                if isinstance(marker, dict):
                    disp = marker.get("display_name") or marker_key
                    val = marker.get("value")
                    unit = marker.get("unit") or ""
                    ref = marker.get("reference_range")
                    ref_str = ""
                    if isinstance(ref, dict):
                        ref_text = ref.get("text") or (
                            f"{ref.get('low')}-{ref.get('high')}"
                            if ref.get("low") is not None or ref.get("high") is not None
                            else ""
                        )
                        if ref_text:
                            ref_str = f" [Ref: {ref_text}]"
                    date_str = f" ({marker.get('sample_date')})" if marker.get("sample_date") else ""
                    lab_lines.append(f"- {disp}: {val} {unit}{ref_str}{date_str}".strip())
                else:
                    lab_lines.append(f"- {marker_key}: {marker}")
        else:
            lab_lines.append("- Status: No laboratory studies recorded for this cycle.")

        # 3. ECG Examination
        from app.services.ecg_context_service import assemble_consilium_ecg_context
        ecg_ctx = assemble_consilium_ecg_context(self.db, cycle_id)
        ecg_lines: List[str] = []
        if ecg_ctx.is_conducted:
            ecg_lines.append(f"- Summary: {ecg_ctx.ecg_summary}")
            if ecg_ctx.heart_rate_bpm:
                ecg_lines.append(f"- Heart rate: {ecg_ctx.heart_rate_bpm} bpm")
            if ecg_ctx.rhythm_type:
                reg_str = f" ({ecg_ctx.rhythm_regularity})" if ecg_ctx.rhythm_regularity else ""
                ecg_lines.append(f"- Rhythm: {ecg_ctx.rhythm_type}{reg_str}")
            if ecg_ctx.record_date:
                ecg_lines.append(f"- Recording date: {ecg_ctx.record_date}")
        else:
            ecg_lines.append("- Status: Not conducted (no ECG recorded for this cycle).")

        # 4. Primary Consilium Published Conclusions (Client-Facing)
        consilium_lines: List[str] = []
        overall_reports = self.report_repo.list_client_facing(
            cycle_id=cycle_id,
            report_type="user_overall_report",
        )
        if overall_reports:
            overall_content = overall_reports[0].content or {}
            title = overall_content.get("title", "Primary Health Consilium")
            summary = overall_content.get("summary", "")
            highlights = overall_content.get("highlights") or []
            consilium_lines.append(f"- Overall conclusion ({title}): {summary}")
            if highlights:
                consilium_lines.append(f"- Key highlights: {'; '.join(str(h) for h in highlights)}")
            # Personalized vitals thresholds from published overall report
            metrics = overall_content.get("metrics")
            if isinstance(metrics, dict) and metrics:
                metric_parts: List[str] = []
                min_hr = metrics.get("min_pessimum_bpm")
                max_hr = metrics.get("max_pessimum_bpm")
                spike_delta = metrics.get("max_spike_delta_bpm")

                if min_hr is not None:
                    metric_parts.append(f"min {min_hr} bpm")
                if max_hr is not None:
                    metric_parts.append(f"max {max_hr} bpm")
                if spike_delta is not None:
                    metric_parts.append(f"max spike delta {spike_delta} bpm")

                if metric_parts:
                    consilium_lines.append(f"- Monitored thresholds: {', '.join(metric_parts)}.")
                else:
                    consilium_lines.append("- Monitored thresholds: Individual vitals thresholds unavailable.")
            else:
                consilium_lines.append("- Monitored thresholds: Individual vitals thresholds unavailable.")

            client_reports = self.report_repo.list_client_facing(cycle_id=cycle_id)
            for r in client_reports:
                if r.report_type.startswith("system_user_report_"):
                    c = r.content or {}
                    sys_title = c.get("title") or r.report_type
                    sys_summary = c.get("summary") or ""
                    if sys_summary:
                        consilium_lines.append(f"- {sys_title}: {sys_summary}")
        else:
            consilium_lines.append("- Status: Primary Consilium has not been executed yet for this cycle.")

        sections = [
            "=== AUTHORITATIVE PATIENT MEDICAL CONTEXT (ACTIVE CYCLE) ===",
            "1. ANAMNESIS:",
            "\n".join(anamnesis_lines),
            "",
            "2. LABORATORY STUDIES:",
            "\n".join(lab_lines),
            "",
            "3. ELECTROCARDIOGRAM (ECG):",
            "\n".join(ecg_lines),
            "",
            "4. PRIMARY CONSILIUM CONCLUSIONS (PUBLISHED):",
            "\n".join(consilium_lines),
        ]
        return "\n".join(sections)

    def _resolve_strategy_context(
        self, cycle_id: str, as_of: Optional[datetime] = None
    ) -> Tuple[str, List[Dict[str, str]], Optional[str]]:
        medical_context = self.build_patient_medical_context(cycle_id)
        ref_state = self.weekly_service.get_referral_state_for_athena(cycle_id)
        referral_ctx_block = build_athena_referral_context_block(ref_state)

        try:
            ctx = self.weekly_service.get_active_athena_context(cycle_id, as_of=as_of)
            full_curator_context = "\n\n".join(
                [
                    medical_context,
                    "=== GUIDELINES AND CLINICAL ROUTE FROM CHIEF PHYSICIAN (PRO) ===",
                    ctx.active_strategy_text,
                    "=== DEEP CLINICAL ANALYSIS AND SYNDROMES (PRO TRAINING) ===",
                    ctx.clinical_background_text,
                    "=== PRIMARY SYNTHESIS (FLASH) ===",
                    ctx.deputy_synthesis_text,
                    ctx.athena_logs_summary,
                ]
            )
            system_prompt = build_athena_system_prompt(
                full_curator_context,
                referral_context_block=referral_ctx_block,
            )
            return system_prompt, ctx.chat_history, ctx.sprint_id
        except ConsiliumContextMissingError:
            # Fallback for newly paired patient prior to Primary Consilium execution
            onboarding_route = (
                "=== GUIDELINES AND CLINICAL ROUTE ===\n"
                "Patient is in initial onboarding (Primary Consilium not yet executed). "
                "Welcome the user warmly to Aegis Health, encourage them to complete the initial anamnesis questionnaire, "
                "upload laboratory studies or ECG if available, track daily vitals, "
                "and provide empathetic wellness companionship based on the available data."
            )
            full_curator_context = "\n\n".join(
                [
                    medical_context,
                    onboarding_route,
                ]
            )
            system_prompt = build_athena_system_prompt(
                full_curator_context,
                referral_context_block=referral_ctx_block,
            )
            chat_history = self.weekly_service.get_athena_chat_history(cycle_id)
            return system_prompt, chat_history, None

    def _build_turn_prompt_and_record(
        self,
        request: AthenaChatRequest,
        cycle_id: str,
        effective_sprint_day: Optional[int] = None,
        chat_history: Optional[List[Dict[str, str]]] = None,
    ) -> Tuple[str, str]:
        prompt, user_record = self._build_base_turn_prompt_and_record(
            request=request,
            cycle_id=cycle_id,
            effective_sprint_day=effective_sprint_day,
        )
        has_user_text = bool(request.message and request.message.strip())
        if has_user_text and request.event_type in (
            "user_message",
            "routine_answer",
            "out_of_turn_message",
            "daily_pulse",
        ):
            ref_state = self.weekly_service.get_referral_state_for_athena(cycle_id)
            if ref_state.get("has_active_referral"):
                last_curator_msg: Optional[str] = None
                if chat_history:
                    for item in reversed(chat_history):
                        if isinstance(item, dict) and str(item.get("sender", "")).lower() == "curator":
                            candidate = str(item.get("text", "")).strip()
                            if candidate:
                                last_curator_msg = candidate
                                break
                prompt = prompt + build_athena_turn_referral_addendum(
                    ref_state,
                    last_curator_message=last_curator_msg,
                )
        return prompt, user_record

    def _build_base_turn_prompt_and_record(
        self,
        request: AthenaChatRequest,
        cycle_id: str,
        effective_sprint_day: Optional[int] = None,
    ) -> Tuple[str, str]:
        event_type = request.event_type

        if event_type == "vitals_alert":
            if request.vitals_alert is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="vitals_alert context must be provided when event_type is 'vitals_alert'.",
                )
            va = request.vitals_alert
            prompt = f"""Service pulse: Heart rate spike detected (peak up to {va.current_pulse} bpm with a baseline of {va.baseline_pulse} bpm at rest).{f' Additional notes: {va.notes}' if va.notes else ''}

YOUR INSTRUCTION (MODE 2: ATTENTION AND SUPPORT):
1. THE "GOODBYE UNTIL TOMORROW" RULE IS STRICTLY CANCELED!
2. Speak warmly, calmly, and empathetically in Russian.
3. Ask what happened, clarify whether the user is currently working out / exercising or at rest, and inquire about their subjective well-being.
4. Advise them to sit down comfortably, loosen tight clothing, and breathe evenly.
5. Filter out "red flags" (chest pain, shortness of breath, lack of air, darkening in the eyes, dizziness, fainting).
6. If the condition is critical, advise seeking urgent medical care (112 or emergency room). Do NOT give official medical diagnoses or prescribe medications.
7. If an ambulance was mentioned, NEVER claim help has arrived without explicit confirmation from the user (Если упоминалась скорая, ЗАПРЕЩЕНО заявлять о прибытии помощи без подтверждения от пользователя).
8. STRICTLY FORBIDDEN to claim complete medical recovery or that the cardiovascular system is fully restored upon normalization (ЗАПРЕЩЕНО заявлять о полном выздоровлении или восстановлении сердечно-сосудистой системы).
9. Be sure to formulate [CLINICAL_REPORT] with "ALERT" (or "CRITICAL") status, specifying "red_flags" and a summary for the Chief Physician.
10. If the condition is critical, add to the very end of the response (after [CLINICAL_REPORT]): [EMERGENCY_TRIGGER].
"""
            user_record = f"[Vitals Alert]: Heart rate peak {va.current_pulse} bpm (baseline {va.baseline_pulse} bpm)"
            return prompt, user_record

        if event_type == "mode2_update":
            msg = (request.message or "Mode 2 telemetry update").strip()
            prompt = f"""Service pulse: MODE 2 OPERATIONAL VITALS UPDATE:
{msg}

YOUR INSTRUCTION (MODE 2 OPERATIONAL ACCOMPANIMENT):
1. THE "GOODBYE UNTIL TOMORROW" RULE IS STRICTLY CANCELED!
2. Speak warmly, calmly, and empathetically in Russian.
3. If pulse has returned to normal / stabilized:
   - STRICTLY FORBIDDEN to claim complete medical recovery or that the cardiovascular system is fully cured ("сердечно-сосудистая система полностью восстановилась").
   - Acknowledge that the heart rate is back within normal resting boundaries.
   - Gently remind the user to listen to their body and continue observing their state.
4. If pulse is deteriorating, severely elevated (>= 140-160 bpm), bradycardia (<= 40 bpm), SpO2 dropped, or dangerous symptoms are reported:
   - Advise immediately stopping all physical exertion, sitting down, loosening tight clothing, and seeking urgent medical care (112 or emergency room).
   - Filter red flags (chest pain, shortness of breath, lack of air, darkening in the eyes, fainting).
   - If an ambulance was mentioned, NEVER claim help has arrived without explicit confirmation from the user.
   - Do NOT give official medical diagnoses or prescribe medications.
5. If workout was confirmed and vitals are within expected exercise ranges without red flags:
   - Give supportive pacing and hydration advice.
6. Formulate [CLINICAL_REPORT] with "ALERT", "CRITICAL", or "NORMAL" status and summary for the Chief Physician.
7. If the condition is critical, add strictly at the very end on a new line: [EMERGENCY_TRIGGER].
"""
            user_record = f"[Mode 2 Update]: {msg}"
            return prompt, user_record

        if event_type == "wearable_event":
            if request.vitals_alert is not None:
                va = request.vitals_alert
                prompt = f"""Service pulse: Wearable biometric alert (peak pulse {va.current_pulse} bpm, baseline {va.baseline_pulse} bpm).{f' Additional notes: {va.notes}' if va.notes else ''}

YOUR INSTRUCTION (MODE 2: WEARABLE ALERT EVALUATION):
1. THE "GOODBYE UNTIL TOMORROW" RULE IS STRICTLY CANCELED!
2. Speak warmly and calmly. Ask what happened, ask them to sit down, unbutton their collar, and breathe.
3. Filter out "red flags" (chest pain, shortness of breath, lack of air, darkening in the eyes).
4. Formulate [CLINICAL_REPORT] with "ALERT" (or "CRITICAL") status, specifying "red_flags" and a summary for the Chief Physician.
5. If the condition is critical, add strictly at the very end on a new line: [EMERGENCY_TRIGGER].
"""
                user_record = f"[Wearable Event]: Heart rate peak {va.current_pulse} bpm (baseline {va.baseline_pulse} bpm)"
                return prompt, user_record
            else:
                msg = (request.message or "Smartwatch biometric event").strip()
                prompt = f"""Service pulse: Wearable biometric event recorded: "{msg}"

YOUR INSTRUCTION (MODE 2: WEARABLE EVENT EVALUATION):
1. Speak calmly and empathetically.
2. Evaluate reported biometric indicators and ask about current symptoms.
3. Formulate [CLINICAL_REPORT] with "ALERT" or "NORMAL" status.
4. If acute danger or critical symptoms are reported, add strictly at the very end on a new line: [EMERGENCY_TRIGGER].
"""
                user_record = f"[Wearable Event]: {msg}"
                return prompt, user_record

        if event_type == "out_of_turn_message":
            msg = (request.message or "").strip()
            if not msg:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="message must be provided and non-empty when event_type is 'out_of_turn_message'.",
                )
            prompt = f"""User sent an out-of-turn inquiry / note: "{msg}"

YOUR INSTRUCTION:
1. Address the patient's specific question or statement directly, warmly, and empathetically.
2. Note that this is an out-of-turn inquiry, separate from routine daily check-in questions.
3. If the user reported POOR WELL-BEING (pain, weakness, nausea, anxiety):
   - DO NOT SAY GOODBYE! Activate Mode 2 (Force Majeure).
   - Ask about symptoms, reassure, help ground.
   - Fill in [CLINICAL_REPORT] with "ALERT" or "CRITICAL" status and detail "symptoms_mentioned" and "red_flags".
   - In case of a real life-threatening situation, add strictly at the very end on a new line: [EMERGENCY_TRIGGER].
4. Otherwise, fill in [CLINICAL_REPORT] with "NORMAL" status and answer the patient's inquiry supportively.
"""
            user_record = f"[Out-of-turn]: {msg}"
            return prompt, user_record

        if event_type == "routine_answer":
            msg = (request.message or "").strip()
            if not msg:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="message must be provided and non-empty when event_type is 'routine_answer'.",
                )
            s_day = effective_sprint_day or request.sprint_day or 1
            is_sprint_end = (s_day == 7)

            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
            from app.services.consilium_prompts import build_athena_routine_answer_progression_prompt

            plan_service = AthenaWeeklyPlanService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            active_plan = plan_service.get_active_weekly_plan(cycle_id)
            if active_plan is not None:
                active_q = self.get_active_routine_question(cycle_id)
                target_goal = None
                if active_q and active_q.get("goal_id"):
                    target_goal = next((g for g in active_plan.goals if g.goal_id == active_q.get("goal_id")), None)
                if target_goal is None:
                    target_goal = plan_service.get_current_active_goal(cycle_id)

                if target_goal is not None:
                    daily_count = plan_service.get_daily_planned_questions_count(cycle_id)
                    budget_rem = max(0, 3 - daily_count)
                    next_g = plan_service.get_next_active_goal(cycle_id, current_goal_id=target_goal.goal_id)

                    prompt = build_athena_routine_answer_progression_prompt(
                        patient_answer=msg,
                        goal_id=target_goal.goal_id,
                        goal_title=target_goal.title,
                        target_clarification=target_goal.target_clarification,
                        clinical_rationale=target_goal.clinical_rationale,
                        sufficiency_criteria=target_goal.sufficiency_criteria,
                        known_facts=target_goal.known_facts,
                        questions_asked_for_goal=target_goal.questions_asked_count,
                        questions_asked_today=daily_count,
                        daily_budget_remaining=budget_rem,
                        has_next_goal=(next_g is not None),
                        next_goal_title=next_g.title if next_g else None,
                        is_sprint_end=is_sprint_end,
                    )
                    return prompt, msg

            teaser_phrase = (
                '- SINCE TODAY IS DAY 7 OF THE SPRINT: At the very end of the response on a new line, '
                'add a natural teaser phrase: "By the way, wait a minute, let me show you how you spent this week!"\n'
                if is_sprint_end else ''
            )
            prompt = f"""User replied to routine question: "{msg}"

YOUR INSTRUCTION:
1. If the response is ordinary and routine:
   - Briefly comment on the response with empathy.
   - Confirm data recording.
   - If daily check-in is complete, say goodbye until tomorrow; if asking a clarifying question, do not say goodbye.
   {teaser_phrase}   - Fill in [CLINICAL_REPORT] with "NORMAL" or "ALERT" status (depending on plan adherence).

2. If the user reported POOR WELL-BEING (pain, weakness, nausea, anxiety):
   - DO NOT SAY GOODBYE! Activate Mode 2 (Force Majeure).
   - Ask about symptoms, reassure, help ground.
   - Fill in [CLINICAL_REPORT] with "ALERT" or "CRITICAL" status and detail "symptoms_mentioned" and "red_flags".
   - In case of a real life-threatening situation, add strictly at the very end on a new line: [EMERGENCY_TRIGGER].
"""
            return prompt, msg

        if event_type == "daily_pulse":
            s_day = effective_sprint_day or request.sprint_day or 1
            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
            from app.services.consilium_prompts import build_athena_daily_pulse_all_completed_prompt

            plan_service = AthenaWeeklyPlanService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            if plan_service.get_active_weekly_plan(cycle_id) and plan_service.are_all_goals_completed(cycle_id):
                prompt = build_athena_daily_pulse_all_completed_prompt(
                    cycle_id=cycle_id,
                    sprint_day=s_day,
                )
                user_record = f"[Daily Pulse]: Day {s_day} check-in (all goals completed)"
                return prompt, user_record

            prompt = f"""Service pulse: A NEW DAY HAS COME (ROUTINE MODE). Current sprint day: {s_day} of 7.
Study the history of past answers and the current step of the Pro route.
1. Gently greet the user.
2. Formulate 1 NEXT question along the route with 2-3 response options.
3. Generate the current [CLINICAL_REPORT].
"""
            user_record = f"[Daily Pulse]: Day {s_day} check-in"
            return prompt, user_record

        if event_type == "initial_greeting":
            if self._is_neo_cycle(cycle_id):
                from app.services.consilium_prompts import build_athena_neo_greeting_prompt
                prompt = build_athena_neo_greeting_prompt()
                user_record = "[Initialization]: Neo reassessment introduction"
            else:
                from app.services.consilium_prompts import build_athena_initial_greeting_prompt
                prompt = build_athena_initial_greeting_prompt()
                user_record = "[Initialization]: First introduction"
            return prompt, user_record

        if event_type == "first_planned_question":
            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
            from app.services.consilium_prompts import build_athena_first_question_prompt

            plan_service = AthenaWeeklyPlanService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            active_goal = plan_service.get_current_active_goal(cycle_id)
            if active_goal is not None:
                goal_title = active_goal.title
                target_clarification = active_goal.target_clarification
                clinical_rationale = active_goal.clinical_rationale
                known_facts = active_goal.known_facts
                goal_id = active_goal.goal_id
            else:
                goal_title = "Самочувствие и адаптация к режиму"
                target_clarification = "Уточнить общее утреннее самочувствие и уровень энергии"
                clinical_rationale = "Первичное установление базового самочувствия"
                known_facts = []
                goal_id = "goal_1"

            pro_focus = "Адаптация к режиму наблюдения и базовое самочувствие"
            try:
                ctx = self.weekly_service.get_active_athena_context(cycle_id)
                if ctx and ctx.active_strategy_text:
                    pro_focus = ctx.active_strategy_text[:300]
            except Exception:
                pass

            prompt = build_athena_first_question_prompt(
                goal_title=goal_title,
                target_clarification=target_clarification,
                clinical_rationale=clinical_rationale,
                known_facts=known_facts,
                pro_strategy_focus=pro_focus,
            )
            user_record = f"[First Question]: Goal {goal_id}"
            return prompt, user_record

        # Default: user_message
        msg = (request.message or "").strip()
        if not msg:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="message must be provided and non-empty when event_type is 'user_message'.",
            )
        s_day = effective_sprint_day or request.sprint_day or 1
        is_sprint_end = (s_day == 7)

        # If user_message is answering an outstanding routine question and weekly plan is active
        active_q = self.get_active_routine_question(cycle_id)
        if active_q is not None and active_q.get("status") == "unanswered":
            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
            from app.services.consilium_prompts import build_athena_routine_answer_progression_prompt

            plan_service = AthenaWeeklyPlanService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            active_plan = plan_service.get_active_weekly_plan(cycle_id)
            if active_plan is not None:
                target_goal = None
                if active_q.get("goal_id"):
                    target_goal = next((g for g in active_plan.goals if g.goal_id == active_q.get("goal_id")), None)
                if target_goal is None:
                    target_goal = plan_service.get_current_active_goal(cycle_id)

                if target_goal is not None:
                    daily_count = plan_service.get_daily_planned_questions_count(cycle_id)
                    budget_rem = max(0, 3 - daily_count)
                    next_g = plan_service.get_next_active_goal(cycle_id, current_goal_id=target_goal.goal_id)

                    prompt = build_athena_routine_answer_progression_prompt(
                        patient_answer=msg,
                        goal_id=target_goal.goal_id,
                        goal_title=target_goal.title,
                        target_clarification=target_goal.target_clarification,
                        clinical_rationale=target_goal.clinical_rationale,
                        sufficiency_criteria=target_goal.sufficiency_criteria,
                        known_facts=target_goal.known_facts,
                        questions_asked_for_goal=target_goal.questions_asked_count,
                        questions_asked_today=daily_count,
                        daily_budget_remaining=budget_rem,
                        has_next_goal=(next_g is not None),
                        next_goal_title=next_g.title if next_g else None,
                        is_sprint_end=is_sprint_end,
                    )
                    return prompt, msg

        teaser_phrase = (
            '- SINCE TODAY IS DAY 7 OF THE SPRINT: At the very end of the response on a new line, '
            'add a natural teaser phrase: "By the way, wait a minute, let me show you how you spent this week!"\n'
            if is_sprint_end else ''
        )

        prompt = f"""User replied: "{msg}"

YOUR INSTRUCTION:
1. If the response is ordinary and routine:
   - Briefly comment on the response with empathy.
   - Confirm data recording.
   - If daily check-in is complete, say goodbye until tomorrow; if asking a clarifying question, do not say goodbye.
   {teaser_phrase}   - Fill in [CLINICAL_REPORT] with "NORMAL" or "ALERT" status (depending on plan adherence).

2. If the user reported POOR WELL-BEING (pain, weakness, nausea, anxiety):
   - DO NOT SAY GOODBYE! Activate Mode 2 (Force Majeure).
   - Ask about symptoms, reassure, help ground.
   - Fill in [CLINICAL_REPORT] with "ALERT" or "CRITICAL" status and detail "symptoms_mentioned" and "red_flags".
   - In case of a real life-threatening situation, add strictly at the very end on a new line: [EMERGENCY_TRIGGER].
"""
        return prompt, msg

    @staticmethod
    def _build_gemini_contents(
        chat_history: List[Dict[str, str]],
        current_prompt: str,
    ) -> List[Dict[str, Any]]:
        contents: List[Dict[str, Any]] = []

        if chat_history:
            last_role: Optional[str] = None
            for item in chat_history:
                sender = str(item.get("sender", "curator")).lower()
                text = str(item.get("text", "")).strip()
                if not text:
                    continue
                role = "user" if sender == "user" else "model"
                if role != last_role:
                    contents.append({"role": role, "parts": [{"text": text}]})
                    last_role = role
                elif contents:
                    # Preserve consecutive messages of the same role (e.g., curator reply followed
                    # by server-initiated weekly summary or referral follow-up reminder) while
                    # maintaining Gemini's strict alternating user/model turn structure.
                    contents[-1]["parts"][0]["text"] = f"{contents[-1]['parts'][0]['text']}\n\n{text}"

        # Ensure first turn is from user if history starts with model
        if contents and contents[0]["role"] == "model":
            contents.insert(0, {"role": "user", "parts": [{"text": "Athena chat initialization."}]})

        # Append current user prompt as final turn
        contents.append({"role": "user", "parts": [{"text": current_prompt}]})
        return contents

    async def _execute_generation_with_fallback(
        self,
        *,
        contents: List[Dict[str, Any]],
        system_instruction: str,
        pre_emergency: bool,
    ) -> Tuple[str, bool]:
        """
        Executes Gemini call. If Gemini is unavailable / fails AND pre_emergency is True,
        falls back to deterministic emergency safety advice instead of failing with 502.
        """
        try:
            raw_text = await self.gateway.generate_raw_text(
                contents=contents,
                model=GeminiModelRole.FLASH,
                system_instruction=system_instruction,
                response_mime_type="text/plain",
            )
            return raw_text, False
        except Exception as exc:
            if pre_emergency:
                logger.error(
                    f"Gemini API failure during acute emergency: {exc}. "
                    "Engaging deterministic fail-safe emergency response protocol."
                )
                emergency_fallback = (
                    "Система Aegis зафиксировала тревожные показатели самочувствия и пульса. "
                    "Пожалуйста, немедленно присядьте, расстегните воротник и обеспечьте приток свежего воздуха. "
                    "Если вы ощущаете боль за грудиной, одышку, нехватку воздуха или потемнение в глазах — "
                    "незамедлительно вызовите скорую помощь (112).\n\n"
                    "[CLINICAL_REPORT]\n"
                    "{\n"
                    '  "status": "CRITICAL",\n'
                    '  "symptoms_mentioned": ["critical_vitals_or_acute_symptoms"],\n'
                    '  "subjective_wellbeing_score": null,\n'
                    '  "adherence_to_plan": "UNKNOWN",\n'
                    '  "red_flags": true,\n'
                    '  "summary_for_master": "Emergency fail-safe activated: acute vitals/symptoms with AI gateway offline"\n'
                    "}\n"
                    "[/CLINICAL_REPORT]\n"
                    "[EMERGENCY_TRIGGER]"
                )
                return emergency_fallback, True

            logger.error(f"Gemini API error during Athena turn: {exc}")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Athena AI service temporarily unavailable: {exc}",
            ) from exc

    def _process_and_persist_reports(
        self,
        *,
        cycle_id: str,
        sprint_id: Optional[str],
        raw_response: str,
        pre_emergency: bool,
        pre_emergency_notice: Optional[str],
        used_emergency_fallback: bool,
        event_type: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Tuple[str, bool, Optional[str], Optional[Dict[str, Any]], Optional[AthenaClinicalLogEntry], bool]:
        working_text = raw_response

        # 1. Detect and strip [EMERGENCY_TRIGGER]
        emergency_trigger_found = bool(EMERGENCY_TRIGGER_REGEX.search(working_text))
        working_text = EMERGENCY_TRIGGER_REGEX.sub("", working_text).strip()

        # 2. Extract and parse [CLINICAL_REPORT] JSON
        clinical_match = CLINICAL_REPORT_REGEX.search(working_text)
        is_critical_report = False
        parsed_clinical_entry: Optional[AthenaClinicalLogEntry] = None
        clinical_report_parsed_ok = False

        if clinical_match:
            raw_json = clinical_match.group(1).strip()
            # Clean possible markdown fence
            raw_json = re.sub(r"^```json\s*", "", raw_json, flags=re.IGNORECASE)
            raw_json = re.sub(r"^```\s*", "", raw_json)
            raw_json = re.sub(r"\s*```$", "", raw_json)

            try:
                parsed_dict = json.loads(raw_json)
                log_entry = AthenaClinicalLogEntry.model_validate(parsed_dict)
                if not used_emergency_fallback:
                    parsed_clinical_entry = log_entry
                    clinical_report_parsed_ok = True
                if log_entry.status.upper() == "CRITICAL" or log_entry.red_flags:
                    is_critical_report = True
            except Exception as parse_err:
                logger.warning(f"Failed to parse Athena hidden [CLINICAL_REPORT]: {parse_err}")
                # Build fallback clinical report
                log_entry = AthenaClinicalLogEntry(
                    status="ALERT" if not pre_emergency else "CRITICAL",
                    symptoms_mentioned=["parsing_fallback"],
                    red_flags=pre_emergency,
                    summary_for_master="Athena turn recorded (clinical report parsing fallback)",
                )

            self.weekly_service.save_athena_clinical_log(
                cycle_id=cycle_id,
                log_entry=log_entry,
                sprint_id=sprint_id,
                event_type=event_type,
                as_of=as_of,
                commit=commit,
            )

            # Completely strip [CLINICAL_REPORT] from client text
            working_text = CLINICAL_REPORT_REGEX.sub("", working_text).strip()

        # 3. Extract and parse [GOAL_PROGRESSION] JSON
        prog_match = GOAL_PROGRESSION_REGEX.search(working_text)
        parsed_prog: Optional[Dict[str, Any]] = None

        if prog_match:
            raw_prog_json = prog_match.group(1).strip()
            raw_prog_json = re.sub(r"^```json\s*", "", raw_prog_json, flags=re.IGNORECASE)
            raw_prog_json = re.sub(r"^```\s*", "", raw_prog_json)
            raw_prog_json = re.sub(r"\s*```$", "", raw_prog_json)
            try:
                parsed_prog = json.loads(raw_prog_json)
            except Exception as prog_err:
                logger.warning(f"Failed to parse Athena hidden [GOAL_PROGRESSION]: {prog_err}")

            working_text = GOAL_PROGRESSION_REGEX.sub("", working_text).strip()

        # Extra defense-in-depth: strip unclosed clinical report blocks, goal progression blocks, emergency trigger tags, or internal headers
        working_text = re.sub(r"\[CLINICAL_REPORT\][\s\S]*$", "", working_text, flags=re.IGNORECASE).strip()
        working_text = re.sub(r"\[/?CLINICAL_REPORT\]", "", working_text, flags=re.IGNORECASE).strip()
        working_text = re.sub(r"\[GOAL_PROGRESSION\][\s\S]*$", "", working_text, flags=re.IGNORECASE).strip()
        working_text = re.sub(r"\[/?GOAL_PROGRESSION\]", "", working_text, flags=re.IGNORECASE).strip()
        working_text = EMERGENCY_TRIGGER_REGEX.sub("", working_text).strip()
        working_text = re.sub(
            r"=== (?:AUTHORITATIVE PATIENT MEDICAL CONTEXT|GUIDELINES AND CLINICAL ROUTE|DEEP CLINICAL ANALYSIS|PRIMARY SYNTHESIS|INSTRUCTIONS AND ROUTE|ACTIVE IN-PERSON MEDICAL REFERRAL CONTEXT|REFERRAL LIFECYCLE CONTEXT)[\s\S]*?===\n?",
            "",
            working_text,
            flags=re.IGNORECASE,
        ).strip()

        clean_reply = working_text.strip()

        # Final structured emergency determination
        final_emergency = (
            emergency_trigger_found
            or is_critical_report
            or pre_emergency
            or used_emergency_fallback
        )

        final_notice: Optional[str] = None
        if final_emergency:
            final_notice = (
                pre_emergency_notice
                or ("EMERGENCY_TRIGGER: Critical clinical signal detected by Athena." if emergency_trigger_found
                    else "CRITICAL_STATUS: Clinical indicators require immediate medical attention.")
            )

        return (
            clean_reply,
            final_emergency,
            final_notice,
            parsed_prog,
            parsed_clinical_entry,
            clinical_report_parsed_ok,
        )
