import asyncio
from datetime import datetime, timezone, timedelta
import hashlib
import threading
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid
import weakref

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.models.model_report import ModelReport
from app.models.workout_session import WorkoutSession
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.repositories.workout_repository import WorkoutSessionRepository
from app.schemas.privacy import PrivacyLevel
from app.schemas.chat import AthenaChatRequest, AthenaVitalsAlertContext
from app.schemas.mode2 import (
    Mode2AthenaEvent,
    Mode2EpisodeRecord,
    Mode2EpisodeStatus,
    Mode2TelemetryPoint,
    Mode2UserStatement,
    Mode2WorkoutContext,
)
from app.services.athena_chat_service import AthenaChatService
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
    resolve_gateway_report_model,
)

ATHENA_MODE2_EPISODE_REPORT_TYPE = "athena_mode2_episode"
MODE2_VITALS_IN_FLIGHT_LOCK_REPORT_TYPE = "mode2_vitals_in_flight_lock"

SIMULATED_MEASUREMENT_SOURCES = ("test_chip", "simulated")
VALID_MEASUREMENT_SOURCES = (
    "watch_sensor",
    "manual_input",
    "test_chip",
    "simulated",
    "unknown",
)

MODE2_VITALS_LOCK_TTL_SECONDS = 30.0
MODE2_VITALS_LOCK_HEARTBEAT_SECONDS = 0.25
MODE2_VITALS_LOCK_WAIT_TIMEOUT_SECONDS = 30.0

INTERNAL_MODE2_PROMPT_PREFIXES = (
    "Сводка телеметрии через ",
    "Стойкая нормализация показателей:",
    "Значимое изменение телеметрии во время Mode 2:",
    "Ответ пользователя в режиме мониторинга пульса (Mode 2):",
)

# Independent hard safety bounds (never bypassed, regardless of Pro thresholds)
CRITICAL_BRADYCARDIA_BPM = 40
CRITICAL_TACHYCARDIA_BPM = 140
EXTREME_TACHYCARDIA_BPM = 160
CRITICAL_SPO2 = 90
WARNING_SPO2 = 92

# Default fallback bounds when Pro thresholds are absent
FALLBACK_MIN_PESSIMUM_BPM = 45
FALLBACK_MAX_PESSIMUM_BPM = 115
FALLBACK_MAX_SPIKE_DELTA_BPM = 25

# WEAR-UI-01 Final Remediation: Minimum backend-owned interval before a repeat
# non-critical "Exercising?" prompt is permitted during an already-active WorkoutSession.
# Critical vitals, red-flag symptoms, SOS, and emergency escalation are NEVER gated by this.
WORKOUT_RECONFIRMATION_MIN_INTERVAL = timedelta(minutes=90)

# Red flag keywords for dangerous symptoms during Mode 2
RED_FLAG_KEYWORDS = [
    "боль в груди",
    "давит за грудиной",
    "жжение за грудиной",
    "одышка",
    "задыхаюсь",
    "нехватка воздуха",
    "темнеет в глазах",
    "головокружение",
    "потеря сознания",
    "обморок",
    "онемение руки",
    "сильная слабость",
    "холодный пот",
    "аритмия",
    "перебои в сердце",
    # English terms
    "chest pain",
    "pressure behind sternum",
    "burning in chest",
    "shortness of breath",
    "breathless",
    "dizzy",
    "dizziness",
    "fainting",
    "loss of consciousness",
    "syncope",
    "numbness",
    "severe weakness",
    "cold sweat",
    "arrhythmia",
    "palpitations",
]

WORKOUT_AFFIRMATIVE_KEYWORDS = [
    "тренир",
    "бег",
    "кардио",
    "занима",
    "спорт",
    "упражнен",
    "зал",
    "дорожк",
    "workout",
    "exercise",
]

WORKOUT_NEGATIVE_KEYWORDS = [
    "не тренир",
    "не занима",
    "нет",
    "сижу",
    "отдыха",
    "работаю",
    "лежу",
    "поко",
]

WORKOUT_FINISH_KEYWORDS = [
    "тренировка завершена",
    "тренировку завершил",
    "закончил тренировку",
    "закончила тренировку",
    "завершил тренировку",
    "завершила тренировку",
    "тренировка окончена",
    "закончил заниматься",
    "закончила заниматься",
    "отзанимался",
    "отзанималась",
    "завершить тренировку",
    "workout finished",
    "finish workout",
]


class Mode2InFlightError(RuntimeError):
    """Raised when a Mode 2 operation for the cycle is actively in-flight in another worker and wait budget expired."""

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        expires_at_utc: Optional[str] = None,
        retry_after_seconds: int = 2,
    ) -> None:
        super().__init__(message)
        self.code = "mode2_in_flight"
        self.cycle_id = cycle_id
        self.expires_at_utc = expires_at_utc
        self.retry_after_seconds = max(1, int(retry_after_seconds))

    def to_conflict_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
            "in_flight": True,
            "expires_at_utc": self.expires_at_utc,
            "retry_after_seconds": self.retry_after_seconds,
        }


class Mode2IdempotencyConflictError(Exception):
    """Raised when an idempotency_key or session_id is reused with conflicting Mode 2 operation parameters."""

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        idempotency_key: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.code = "mode2_idempotency_conflict"
        self.cycle_id = cycle_id
        self.idempotency_key = idempotency_key

    def to_conflict_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
            "idempotency_key": self.idempotency_key,
        }


class Mode2LeaseLostError(Exception):
    """Raised when a worker's cross-process Mode 2 SQLite lease was lost or superseded before committing."""

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        lease_owner_id: str,
    ) -> None:
        super().__init__(message)
        self.code = "mode2_lease_lost"
        self.cycle_id = cycle_id
        self.lease_owner_id = lease_owner_id

    def to_conflict_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
        }


class Mode2TriggerValidationError(ValueError):
    """Raised when explicit trigger vitals do not satisfy Mode 2 clinical deviation, provenance, or timestamp validation."""

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        code: str = "mode2_trigger_not_deviated",
        extra_detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.cycle_id = cycle_id
        self.extra_detail = dict(extra_detail) if extra_detail else {}

    def to_error_detail(self) -> Dict[str, Any]:
        detail: Dict[str, Any] = {
            "code": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
        }
        detail.update(self.extra_detail)
        return detail


class Mode2VitalsMonitoringService:
    """
    Server-side deterministic operational vitals monitoring service (Mode 2).
    Invariants:
    1. Compares pulse deterministically against Pro thresholds (user_overall_report)
       and independent hard safety bounds (bradycardia <= 40, tachycardia >= 140, SpO2 <= 90).
       Absence of Pro thresholds falls back safely to default medical bounds.
    2. Significant deviation activates a durable Mode 2 episode with unique episode_id,
       persisted in SQLite (model_reports, SERVER_ONLY) resilient across server restarts.
    3. First event is delivered directly to Athena (AthenaChatService). Wellness is NOT an intermediary.
    4. Clarifies workout context and subjective well-being in plain Russian. Answers are stored verbatim.
    5. Confirmed workout does NOT cancel response to dangerous symptoms or alarmingly severe vitals.
    6. Filters subsequent telemetry: delivers 2-minute summary, then ONLY significant changes
       (delta HR >= 15-20 bpm, SpO2 drop <= 92% or >= 3%, red flags, or sustained normalization).
       Minor fluctuations (< 15 bpm) are recorded silently with ZERO Gemini calls.
    7. Sustained normalization closes the episode without false claims of complete cure.
    8. A subsequent spike after closure creates a brand NEW Mode 2 episode with a new episode_id.
    9. Mode 2 questions and interactions DO NOT consume Athena's 3-question daily plan limit.
    10. Enforces strict patient and cycle isolation; zero client leakage of SERVER_ONLY data.
    """

    _cycle_locks: Dict[str, asyncio.Lock] = {}
    _loop_cycle_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
        weakref.WeakKeyDictionary()
    )
    _locks_guard: threading.Lock = threading.Lock()

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        lock_registry: Optional[Dict[str, asyncio.Lock]] = None,
        lease_ttl_seconds: float = MODE2_VITALS_LOCK_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = MODE2_VITALS_LOCK_HEARTBEAT_SECONDS,
        lease_wait_timeout_seconds: float = MODE2_VITALS_LOCK_WAIT_TIMEOUT_SECONDS,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider
        self._lock_registry = lock_registry
        self.lease_ttl_seconds = max(0.05, float(lease_ttl_seconds))
        self.lease_heartbeat_interval_seconds = max(0.01, float(lease_heartbeat_interval_seconds))
        self.lease_wait_timeout_seconds = max(0.2, float(lease_wait_timeout_seconds))
        self.cycle_repo = MedicalCycleRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.meas_repo = HealthMeasurementRepository(db)
        self.workout_repo = WorkoutSessionRepository(db)
        self.athena_chat_service = AthenaChatService(
            db=db, gateway=self.gateway, now_provider=now_provider
        )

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

    @staticmethod
    def _lock_report_id(cycle_id: str) -> str:
        return f"lock_mode2_{cycle_id}"[:64]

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

    def _try_acquire_cross_process_lease_once(self, cycle_id: str) -> Optional[str]:
        """
        Attempts to acquire a short-lived cross-process SQLite execution lease
        (`report_id = lock_mode2_{cycle_id}`).
        Returns `lease_owner_id` if acquired, or `None` if currently held by another active worker.
        Never holds an open SQLite transaction across async awaits.
        """
        lock_id = self._lock_report_id(cycle_id)
        now_dt = self._now_utc()
        now_wall = time.time()
        expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        expires_wall = now_wall + self.lease_ttl_seconds
        lease_owner_id = f"lease_mode2_{uuid.uuid4().hex}"

        try:
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.rollback()

            existing = (
                self.db.query(ModelReport)
                .filter(ModelReport.report_id == lock_id)
                .populate_existing()
                .first()
            )
            if existing is not None:
                content = existing.content or {}
                stale_owner = content.get("lease_owner_id")
                exp_wall = content.get("expires_at_wall_ts")
                exp_utc = self._parse_iso_utc(content.get("expires_at_utc"))
                is_expired = False
                if isinstance(exp_wall, (int, float)) and now_wall >= float(exp_wall):
                    is_expired = True
                elif exp_utc is not None and now_dt >= exp_utc and exp_wall is None:
                    is_expired = True

                if not is_expired:
                    self.db.rollback()
                    return None

                if stale_owner:
                    del_stmt = (
                        delete(ModelReport)
                        .where(ModelReport.report_id == lock_id)
                        .where(ModelReport.content["lease_owner_id"].as_string() == stale_owner)
                    )
                    self.db.execute(del_stmt)
                    self.db.commit()
                else:
                    self.db.rollback()
                    return None

            lock_report = ModelReport(
                report_id=lock_id,
                cycle_id=cycle_id,
                sprint_id=None,
                session_id=None,
                model="aegis-concurrency-guard",
                report_type=MODE2_VITALS_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "lease_owner_id": lease_owner_id,
                    "acquired_at_utc": now_dt.isoformat(),
                    "renewed_at_utc": now_dt.isoformat(),
                    "expires_at_utc": expires_dt.isoformat(),
                    "expires_at_wall_ts": expires_wall,
                    "renewal_count": 0,
                },
                created_at=now_dt,
            )
            self.db.add(lock_report)
            self.db.commit()
            return lease_owner_id
        except (IntegrityError, OperationalError):
            try:
                self.db.rollback()
            except Exception:
                pass
            return None

    async def _acquire_cross_process_lease_with_wait(self, cycle_id: str) -> str:
        """
        Acquires the cross-process SQLite lease for `cycle_id`, waiting asynchronously
        if another worker process is currently processing an event for this cycle.
        """
        deadline = time.monotonic() + self.lease_wait_timeout_seconds
        attempt = 0
        while True:
            owner_id = self._try_acquire_cross_process_lease_once(cycle_id)
            if owner_id is not None:
                return owner_id
            if time.monotonic() >= deadline:
                lock_id = self._lock_report_id(cycle_id)
                exp_utc: Optional[str] = None
                try:
                    existing = (
                        self.db.query(ModelReport)
                        .filter(ModelReport.report_id == lock_id)
                        .populate_existing()
                        .first()
                    )
                    if existing is not None and existing.content:
                        exp_utc = existing.content.get("expires_at_utc")
                except Exception:
                    pass
                raise Mode2InFlightError(
                    f"Timed out waiting for Mode 2 cross-process lease on cycle '{cycle_id}'.",
                    cycle_id=cycle_id,
                    expires_at_utc=exp_utc,
                    retry_after_seconds=2,
                )
            attempt += 1
            await asyncio.sleep(min(0.015 * max(1, min(attempt, 4)), 0.05))

    def _verify_cross_process_lease_owned(
        self,
        cycle_id: str,
        lease_owner_id: Optional[str],
    ) -> None:
        """
        Fencing check ensuring that `lease_owner_id` still owns the active SQLite lease
        `lock_mode2_{cycle_id}` before persisting any Mode 2 episode state.
        Prevents a stale or delayed worker from overwriting newer committed state.
        """
        if not lease_owner_id:
            return
        lock_id = self._lock_report_id(cycle_id)
        row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        content = (row.content or {}) if row is not None else {}
        if row is None or content.get("lease_owner_id") != lease_owner_id:
            try:
                self.db.rollback()
            except Exception:
                pass
            raise Mode2LeaseLostError(
                f"Mode 2 cross-process lease '{lease_owner_id}' for cycle '{cycle_id}' "
                "is no longer owned by this worker; aborting stale commit.",
                cycle_id=cycle_id,
                lease_owner_id=lease_owner_id,
            )

    def _renew_cross_process_lease(self, cycle_id: str, lease_owner_id: str) -> None:
        if self.db.new or self.db.dirty or self.db.deleted:
            return
        lock_id = self._lock_report_id(cycle_id)
        now_dt = self._now_utc()
        now_wall = time.time()
        new_expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        new_expires_wall = now_wall + self.lease_ttl_seconds

        for attempt in range(4):
            try:
                row = (
                    self.db.query(ModelReport)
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
                self.db.execute(stmt)
                self.db.commit()
                return
            except OperationalError:
                try:
                    self.db.rollback()
                except Exception:
                    pass
                time.sleep(0.01 * (attempt + 1))
            except Exception:
                try:
                    self.db.rollback()
                except Exception:
                    pass
                return

    def _release_cross_process_lease_safe(self, cycle_id: str, lease_owner_id: str) -> None:
        lock_id = self._lock_report_id(cycle_id)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
        )
        for attempt in range(5):
            try:
                if not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.rollback()
                self.db.execute(stmt)
                self.db.commit()
                return
            except OperationalError:
                try:
                    self.db.rollback()
                except Exception:
                    pass
                time.sleep(0.01 * (attempt + 1))
            except Exception:
                try:
                    self.db.rollback()
                except Exception:
                    pass
                return

    async def _execute_with_lease_renewal(
        self,
        cycle_id: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        self._renew_cross_process_lease(cycle_id, lease_owner_id)
        stop_event = asyncio.Event()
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
                        self._renew_cross_process_lease(cycle_id, lease_owner_id)

        hb_task = asyncio.create_task(_heartbeat())
        try:
            return await call_task
        finally:
            stop_event.set()
            try:
                await hb_task
            except Exception:
                pass
            self._renew_cross_process_lease(cycle_id, lease_owner_id)

    async def _run_shielded_for_cycle(
        self,
        cycle_id: str,
        operation: Callable[[str], Awaitable[Optional[Mode2EpisodeRecord]]],
    ) -> Optional[Mode2EpisodeRecord]:
        """
        Executes a Mode 2 operation under both the intra-process per-cycle asyncio.Lock
        and the cross-process SQLite execution lease, shielded against outer client
        cancellation/timeout so that an in-flight server execution finishes cleanly
        and a subsequent client retry observes the completed episode state without
        triggering a duplicate AI call.
        """
        async def _locked_runner() -> Optional[Mode2EpisodeRecord]:
            async with self._get_cycle_lock(cycle_id):
                lease_owner_id = await self._acquire_cross_process_lease_with_wait(cycle_id)
                try:
                    if not self.db.new and not self.db.dirty and not self.db.deleted:
                        self.db.expire_all()
                    return await operation(lease_owner_id)
                finally:
                    self._release_cross_process_lease_safe(cycle_id, lease_owner_id)

        task = asyncio.create_task(_locked_runner())
        return await asyncio.shield(task)

    def _now_utc(self) -> datetime:
        if self.now_provider is not None:
            now = self.now_provider()
            if now.tzinfo is None:
                return now.replace(tzinfo=timezone.utc)
            return now.astimezone(timezone.utc)
        return datetime.now(timezone.utc)

    # ==========================================================================
    # WORKOUT SESSION & CONTEXT LIFECYCLE MANAGEMENT
    # ==========================================================================

    WORKOUT_LIFECYCLE_META_REPORT_TYPE = "workout_session_lifecycle_meta"

    def _record_workout_completion_meta(
        self,
        *,
        cycle_id: str,
        session_id: str,
        reason: str,
        completed_at: datetime,
        is_activity_end_time_verified: bool,
        commit: bool = True,
    ) -> None:
        """
        Records workout completion metadata ('manual' | 'timeout' | 'emergency_escalation' | 'neo_cycle_transition')
        in existing server-only `model_reports` without altering SQLite table schemas and
        without misrepresenting automated closure times as verified exercise end times.
        """
        clean_sid = (session_id or "").strip()
        if not clean_sid:
            return
        clean_dt = (
            completed_at.astimezone(timezone.utc)
            if completed_at.tzinfo is not None
            else completed_at.replace(tzinfo=timezone.utc)
        )
        report_id = f"ws_meta_{clean_sid}"[:64]
        payload = {
            "session_id": clean_sid,
            "cycle_id": cycle_id,
            "completion_reason": reason,
            "completed_at_utc": clean_dt.isoformat(),
            "is_activity_end_time_verified": bool(is_activity_end_time_verified),
        }
        existing = self.db.execute(
            select(ModelReport).where(ModelReport.report_id == report_id)
        ).scalar_one_or_none()
        if existing is not None:
            existing.content = payload
            existing.session_id = clean_sid
            if commit:
                self.db.commit()
            else:
                self.db.flush()
            return
        prior_versions = (
            self.db.execute(
                select(ModelReport.version).where(
                    ModelReport.cycle_id == cycle_id,
                    ModelReport.report_type == self.WORKOUT_LIFECYCLE_META_REPORT_TYPE,
                    ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
                )
            )
            .scalars()
            .all()
        )
        next_version = (max(prior_versions) + 1) if prior_versions else 1
        meta_report = ModelReport(
            report_id=report_id,
            cycle_id=cycle_id,
            session_id=clean_sid,
            model="aegis_workout_lifecycle",
            report_type=self.WORKOUT_LIFECYCLE_META_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=next_version,
            content=payload,
            created_at=clean_dt,
        )
        self.db.add(meta_report)
        if commit:
            self.db.commit()
        else:
            self.db.flush()

    def _get_workout_completion_meta(self, session_id: Optional[str]) -> Optional[Dict[str, Any]]:
        clean_sid = (session_id or "").strip()
        if not clean_sid:
            return None
        report_id = f"ws_meta_{clean_sid}"[:64]
        existing = self.db.execute(
            select(ModelReport).where(ModelReport.report_id == report_id)
        ).scalar_one_or_none()
        if existing is None or not isinstance(existing.content, dict):
            return None
        return dict(existing.content)

    def get_active_workout_session(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> Optional[WorkoutSession]:
        """
        Retrieves the currently active workout session for the medical cycle.
        A session is active if its status is 'active' and it has not timed out (> 3 hours).
        Timed out sessions perform the functional equivalent of Finish Workout:
        transitioning to 'recovering' (without fabricating physiological_end_time),
        recording completion_reason='timeout', and auto-completing if recovery (50+ min)
        has also already elapsed.
        """
        now_dt = as_of or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)
        sessions = self.workout_repo.list_by_cycle(cycle_id)
        for s in sessions:
            if s.status == "active":
                ref_time = s.activity_confirmed_at or s.anomaly_detected_at or s.created_at
                if ref_time.tzinfo is None:
                    ref_time = ref_time.replace(tzinfo=timezone.utc)
                else:
                    ref_time = ref_time.astimezone(timezone.utc)
                if (now_dt - ref_time) > timedelta(hours=3):
                    timeout_at = ref_time + timedelta(hours=3)
                    self.workout_repo.complete_workout(
                        session_id=s.session_id,
                        workout_completed_at=timeout_at,
                        physiological_end_time=None,
                    )
                    self._record_workout_completion_meta(
                        cycle_id=cycle_id,
                        session_id=s.session_id,
                        reason="timeout",
                        completed_at=timeout_at,
                        is_activity_end_time_verified=False,
                    )
                    if (now_dt - timeout_at) >= timedelta(minutes=50):
                        self.workout_repo.finish_data_collection(s.session_id)
                    continue
                return s
        return None

    def _ensure_active_workout_session(
        self,
        cycle_id: str,
        confirmed_at: datetime,
        session_id: Optional[str] = None,
        anomaly_detected_at: Optional[datetime] = None,
    ) -> WorkoutSession:
        clean_sid = session_id.strip() if (session_id and session_id.strip()) else None
        if clean_sid:
            existing_by_id = self.workout_repo.get(clean_sid)
            if existing_by_id is not None:
                if existing_by_id.cycle_id != cycle_id:
                    raise Mode2IdempotencyConflictError(
                        f"Workout session '{clean_sid}' belongs to a different medical cycle.",
                        cycle_id=cycle_id,
                        idempotency_key=clean_sid,
                    )
                return existing_by_id

        act = self.get_active_workout_session(cycle_id, as_of=confirmed_at)
        if act is not None:
            return act

        clean_dt = confirmed_at if confirmed_at.tzinfo is not None else confirmed_at.replace(tzinfo=timezone.utc)
        detected_dt = anomaly_detected_at or clean_dt
        if detected_dt.tzinfo is None:
            detected_dt = detected_dt.replace(tzinfo=timezone.utc)

        sid = clean_sid or f"ws_{cycle_id}_{uuid.uuid4().hex[:10]}"
        return self.workout_repo.create(
            session_id=sid,
            cycle_id=cycle_id,
            anomaly_detected_at=detected_dt,
            activity_confirmed_at=clean_dt,
            status="active",
        )

    def complete_workout_session(
        self,
        cycle_id: str,
        session_id: Optional[str] = None,
        completed_at: Optional[datetime] = None,
        physiological_end_time: Optional[datetime] = None,
        completion_reason: str = "manual",
    ) -> Optional[WorkoutSession]:
        """
        Transitions active workout session to 'recovering'.
        Matches client finishWorkout flow.
        Idempotent: if session is already recovering or completed, returns it safely.
        """
        now_dt = completed_at or self._now_utc()
        clean_sid = session_id.strip() if (session_id and session_id.strip()) else None
        if clean_sid:
            existing_by_id = self.workout_repo.get(clean_sid)
            if existing_by_id is not None and existing_by_id.cycle_id != cycle_id:
                raise Mode2IdempotencyConflictError(
                    f"Workout session '{clean_sid}' belongs to a different medical cycle.",
                    cycle_id=cycle_id,
                    idempotency_key=clean_sid,
                )
            was_active = existing_by_id is not None and existing_by_id.status == "active"
            ws = self.workout_repo.complete_workout(
                session_id=clean_sid,
                workout_completed_at=now_dt,
                physiological_end_time=physiological_end_time,
            )
            if ws:
                if was_active or self._get_workout_completion_meta(ws.session_id) is None:
                    self._record_workout_completion_meta(
                        cycle_id=cycle_id,
                        session_id=ws.session_id,
                        reason=completion_reason,
                        completed_at=ws.workout_completed_at or now_dt,
                        is_activity_end_time_verified=(completion_reason == "manual"),
                    )
                return ws
        act = self.get_active_workout_session(cycle_id, as_of=now_dt)
        if act:
            ws = self.workout_repo.complete_workout(
                session_id=act.session_id,
                workout_completed_at=now_dt,
                physiological_end_time=physiological_end_time,
            )
            if ws:
                self._record_workout_completion_meta(
                    cycle_id=cycle_id,
                    session_id=ws.session_id,
                    reason=completion_reason,
                    completed_at=ws.workout_completed_at or now_dt,
                    is_activity_end_time_verified=(completion_reason == "manual"),
                )
            return ws
        # Idempotent fallback: find most recent recovering/completed session for cycle
        recent_sessions = self.workout_repo.list_by_cycle(cycle_id)
        for s in recent_sessions:
            if s.status in ("recovering", "completed"):
                return s
        return None

    def finish_workout(
        self,
        cycle_id: str,
        session_id: Optional[str] = None,
        completed_at: Optional[datetime] = None,
    ) -> Optional[WorkoutSession]:
        """Convenience alias matching client-side finishWorkout."""
        return self.complete_workout_session(
            cycle_id=cycle_id,
            session_id=session_id,
            completed_at=completed_at,
        )

    def finish_workout_recovery(
        self,
        cycle_id: str,
        session_id: Optional[str] = None,
    ) -> Optional[WorkoutSession]:
        """
        Transitions a recovering workout session to 'completed'.
        """
        if session_id:
            return self.workout_repo.finish_data_collection(session_id)
        sessions = self.workout_repo.list_by_cycle(cycle_id)
        for s in sessions:
            if s.status == "recovering":
                return self.workout_repo.finish_data_collection(s.session_id)
        return None

    def _finish_workout_for_emergency_escalation(
        self,
        *,
        cycle_id: str,
        active_workout: WorkoutSession,
        completed_at: datetime,
    ) -> None:
        """
        Completes an active WorkoutSession due to confirmed emergency escalation
        (direct critical trigger, repeated spike NO, or pending timeout/critical),
        strictly preserving all collected measurements and marking physiological_end_time
        as unverified/None.
        """
        self.workout_repo.complete_workout(
            session_id=active_workout.session_id,
            workout_completed_at=completed_at,
            physiological_end_time=None,
        )
        self.workout_repo.finish_data_collection(active_workout.session_id)
        self._record_workout_completion_meta(
            cycle_id=cycle_id,
            session_id=active_workout.session_id,
            reason="emergency_escalation",
            completed_at=completed_at,
            is_activity_end_time_verified=False,
        )

    def _has_workout_normalized_since_last_confirmation(
        self,
        *,
        cycle_id: str,
        active_workout: WorkoutSession,
        thresholds: Dict[str, Any],
        now_dt: datetime,
    ) -> Tuple[bool, Optional[int]]:
        """
        Part 2 + WEAR-UI-01 Final Remediation — Production rule for permitting a repeat
        non-critical "Exercising?" prompt during an already-active WorkoutSession:
        1. Persisted backend-owned 90-minute minimum interval since workout start or last
           confirmation (`max(active_workout.activity_confirmed_at, latest
           confirmed_workout_transition closed_at)`). Survives Backend restart via SQLite.
           Never auto-creates a prompt at 90 minutes; only permits evaluation on the next
           qualifying non-critical HR deviation. Never gates critical vitals, dangerous
           symptoms, SOS, or emergency escalation.
        2. Reuses the existing personalized Mode 2 normalization rule
           (`min_pessimum_bpm <= pulse <= max_pessimum_bpm` and safe SpO2 for >= 2 consecutive
           valid non-simulated measurements) strictly AFTER `last_confirmed_dt`.

        Returns `(True, authoritative_baseline_bpm)` if both the 90-minute interval and
        sustained normalization occurred after the last confirmation; otherwise `(False, None)`.
        """
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)

        last_confirmed_dt = (
            active_workout.activity_confirmed_at
            or active_workout.anomaly_detected_at
            or active_workout.created_at
        )
        if last_confirmed_dt is None:
            return False, None
        if last_confirmed_dt.tzinfo is None:
            last_confirmed_dt = last_confirmed_dt.replace(tzinfo=timezone.utc)
        else:
            last_confirmed_dt = last_confirmed_dt.astimezone(timezone.utc)

        for ep in self.get_episode_history(cycle_id):
            if (
                ep.session_id == active_workout.session_id
                and ep.status == Mode2EpisodeStatus.CLOSED
                and ep.closure_reason == "confirmed_workout_transition"
                and ep.closed_at_utc
            ):
                ep_closed_dt = self._parse_iso_utc(ep.closed_at_utc)
                if ep_closed_dt is not None and ep_closed_dt > last_confirmed_dt:
                    last_confirmed_dt = ep_closed_dt

        if now_dt <= last_confirmed_dt:
            return False, None
        if (now_dt - last_confirmed_dt) < WORKOUT_RECONFIRMATION_MIN_INTERVAL:
            return False, None

        prior_records = self.meas_repo.list_by_cycle(
            cycle_id=cycle_id,
            is_historical=False,
            is_simulated=False,
            limit=500,
            measured_at_gte=last_confirmed_dt + timedelta(microseconds=1),
            measured_at_lt=now_dt,
        )
        if not prior_records:
            return False, None

        auth_baseline_info = self.resolve_authoritative_baseline(cycle_id)
        auth_baseline_bpm: Optional[int] = auth_baseline_info["baseline_bpm"]

        consecutive_normal: List[int] = []
        last_normalized_run: Optional[List[int]] = None

        for rec in prior_records:
            if not getattr(rec, "is_medically_admissible", True):
                continue
            p = rec.pulse
            if p is None or p < 20 or p > 300:
                continue
            s = rec.spo2
            if self.is_normal_reading(
                pulse=int(p),
                spo2=s,
                baseline_pulse=auth_baseline_bpm,
                thresholds=thresholds,
            ):
                consecutive_normal.append(int(p))
                if len(consecutive_normal) >= 2:
                    last_normalized_run = list(consecutive_normal)
            else:
                consecutive_normal = []

        if not last_normalized_run:
            return False, None

        # HR-02: Strictly use authoritative clinical baseline when available;
        # NEVER introduce a hidden local median fallback baseline calculator.
        if auth_baseline_bpm is not None:
            return True, auth_baseline_bpm
        return True, None

    def resolve_thresholds(self, cycle_id: str) -> Dict[str, Any]:
        """
        Extracts personal vitals thresholds established by Pro.
        Authoritative medical source: chief_physician_internal (SERVER_ONLY).
        Secondary presentation fallback: user_overall_report (CLIENT_FACING).
        If absent, applies safe fallback bounds. Always includes hard invariant safety bounds.
        """
        # 1. Authoritative internal source: chief_physician_internal
        chief_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="chief_physician_internal",
        )
        if chief_reports and chief_reports[0].content:
            vt = chief_reports[0].content.get("vitals_thresholds") or {}
            min_bpm = vt.get("min_pessimum_bpm")
            max_bpm = vt.get("max_pessimum_bpm")
            spike_bpm = vt.get("max_spike_delta_bpm")
            if min_bpm is not None and max_bpm is not None:
                try:
                    return {
                        "source": "pro",
                        "source_report_type": "chief_physician_internal",
                        "min_pessimum_bpm": int(min_bpm),
                        "max_pessimum_bpm": int(max_bpm),
                        "max_spike_delta_bpm": int(spike_bpm if spike_bpm is not None else FALLBACK_MAX_SPIKE_DELTA_BPM),
                        "critical_bradycardia_bpm": CRITICAL_BRADYCARDIA_BPM,
                        "critical_tachycardia_bpm": CRITICAL_TACHYCARDIA_BPM,
                        "extreme_tachycardia_bpm": EXTREME_TACHYCARDIA_BPM,
                        "critical_spo2": CRITICAL_SPO2,
                        "warning_spo2": WARNING_SPO2,
                    }
                except (ValueError, TypeError):
                    pass

        # 2. Secondary fallback: user_overall_report
        overall_reports = self.report_repo.list_client_facing(
            cycle_id=cycle_id,
            report_type="user_overall_report",
        )
        if overall_reports and overall_reports[0].content:
            metrics = overall_reports[0].content.get("metrics") or {}
            if "min_pessimum_bpm" in metrics and "max_pessimum_bpm" in metrics:
                try:
                    return {
                        "source": "pro",
                        "source_report_type": "user_overall_report",
                        "min_pessimum_bpm": int(metrics.get("min_pessimum_bpm", FALLBACK_MIN_PESSIMUM_BPM)),
                        "max_pessimum_bpm": int(metrics.get("max_pessimum_bpm", FALLBACK_MAX_PESSIMUM_BPM)),
                        "max_spike_delta_bpm": int(metrics.get("max_spike_delta_bpm", FALLBACK_MAX_SPIKE_DELTA_BPM)),
                        "critical_bradycardia_bpm": CRITICAL_BRADYCARDIA_BPM,
                        "critical_tachycardia_bpm": CRITICAL_TACHYCARDIA_BPM,
                        "extreme_tachycardia_bpm": EXTREME_TACHYCARDIA_BPM,
                        "critical_spo2": CRITICAL_SPO2,
                        "warning_spo2": WARNING_SPO2,
                    }
                except (ValueError, TypeError):
                    pass

        return {
            "source": "fallback",
            "source_report_type": "default_bounds",
            "min_pessimum_bpm": FALLBACK_MIN_PESSIMUM_BPM,
            "max_pessimum_bpm": FALLBACK_MAX_PESSIMUM_BPM,
            "max_spike_delta_bpm": FALLBACK_MAX_SPIKE_DELTA_BPM,
            "critical_bradycardia_bpm": CRITICAL_BRADYCARDIA_BPM,
            "critical_tachycardia_bpm": CRITICAL_TACHYCARDIA_BPM,
            "extreme_tachycardia_bpm": EXTREME_TACHYCARDIA_BPM,
            "critical_spo2": CRITICAL_SPO2,
            "warning_spo2": WARNING_SPO2,
        }

    def evaluate_monitoring_activation_gate(
        self,
        cycle_id: str,
    ) -> Tuple[bool, str]:
        """
        HR-03A Authoritative Server-Side Monitoring Activation Gate.

        Active background smartwatch monitoring (and automatic Mode 2 / Workout / Recovery /
        daily automation) is permitted for `cycle_id` IF AND ONLY IF all four conditions
        hold strictly within `cycle_id`:
        1. `cycle.status == "active"` (blocks pending_reassessment, completed, archived).
        2. Primary / NEO Consilium is completed/activated for `cycle_id`.
        3. Stage 1 (`initial_greeting`) is actually generated & persisted in `cycle_id`
           (never satisfied by `athena_schedule_anchor` alone).
        4. Stage 2 (`first_planned_question`) is actually generated & persisted in `cycle_id`
           in valid chronological order after Stage 1 (no user reply required; survives
           user reply `status == "answered"`; rejects skipped/failed/pending/retry jobs,
           unverified `daily_pulse` rows, and previous-cycle messages).
        """
        clean_cycle_id = (cycle_id or "").strip()
        if not clean_cycle_id:
            return False, "cycle_not_found"

        cycle = self.cycle_repo.get(clean_cycle_id)
        if cycle is None:
            return False, "cycle_not_found"
        if cycle.status != "active":
            return False, "cycle_not_active"

        from app.services.primary_consilium_service import PrimaryConsiliumService
        from app.services.weekly_consilium_service import WeeklyConsiliumService
        from app.services.athena_chat_service import (
            ATHENA_CHAT_TURN_REPORT_TYPE,
            ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
            POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX,
        )

        primary_service = PrimaryConsiliumService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        if not primary_service.is_primary_consilium_completed(clean_cycle_id):
            return False, "consilium_not_completed"

        turn_reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )

        # Stage 1: Verify persisted `initial_greeting` in CURRENT `cycle_id`
        stage1_found = False
        stage1_dt: Optional[datetime] = None
        expected_s1_idem = f"{POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX}{clean_cycle_id}"

        for row in turn_reports:
            content = row.content if isinstance(row.content, dict) else {}
            ev_type = str(content.get("event_type") or "").strip()
            idem_key = str(content.get("idempotency_key") or "").strip()
            msg_id = str(content.get("message_id") or "").strip()
            reply_text = str(content.get("reply") or "").strip()
            if (
                (ev_type == "initial_greeting" or idem_key == expected_s1_idem)
                and msg_id
                and reply_text
            ):
                stage1_found = True
                parsed_dt = (
                    self._parse_iso_utc(content.get("created_at"))
                    or self._parse_iso_utc(
                        row.created_at.isoformat() if row.created_at is not None else None
                    )
                )
                if parsed_dt is not None and (stage1_dt is None or parsed_dt < stage1_dt):
                    stage1_dt = parsed_dt

        if not stage1_found:
            weekly_service = WeeklyConsiliumService(
                db=self.db,
                gateway=self.gateway,
                now_provider=self.now_provider,
            )
            history = weekly_service.get_athena_chat_history(clean_cycle_id)
            for idx, msg in enumerate(history):
                if (
                    isinstance(msg, dict)
                    and msg.get("sender") == "user"
                    and msg.get("text")
                    in (
                        "[Initialization]: First introduction",
                        "[Initialization]: Neo reassessment introduction",
                    )
                    and idx + 1 < len(history)
                ):
                    reply_msg = history[idx + 1]
                    if (
                        isinstance(reply_msg, dict)
                        and reply_msg.get("sender") == "curator"
                        and str(reply_msg.get("text") or "").strip()
                    ):
                        stage1_found = True
                        stage1_dt = self._parse_iso_utc(reply_msg.get("timestamp"))
                        break
                elif (
                    isinstance(msg, dict)
                    and msg.get("sender") == "curator"
                    and msg.get("event_type") == "initial_greeting"
                    and str(msg.get("text") or "").strip()
                ):
                    stage1_found = True
                    stage1_dt = self._parse_iso_utc(msg.get("timestamp"))
                    break

        if not stage1_found:
            return False, "awaiting_athena_stage1"

        # Stage 2: Verify persisted `first_planned_question` in CURRENT `cycle_id`
        # strictly ordered at/after Stage 1 (1s clock tolerance for same-second writes).
        stage2_found = False
        expected_s2_idem = f"first_planned_q_{clean_cycle_id}"

        def _is_valid_stage2_order(candidate_dt: Optional[datetime]) -> bool:
            if stage1_dt is None or candidate_dt is None:
                return True
            return candidate_dt >= (stage1_dt - timedelta(seconds=1))

        # Path A: Direct persisted `first_planned_question` turn (covers normal Stage 2 + no_available_goals)
        for row in turn_reports:
            content = row.content if isinstance(row.content, dict) else {}
            ev_type = str(content.get("event_type") or "").strip()
            idem_key = str(content.get("idempotency_key") or "").strip()
            msg_id = str(content.get("message_id") or "").strip()
            reply_text = str(content.get("reply") or "").strip()
            if (
                (ev_type == "first_planned_question" or idem_key == expected_s2_idem)
                and msg_id
                and reply_text
            ):
                s2_dt = (
                    self._parse_iso_utc(content.get("created_at"))
                    or self._parse_iso_utc(
                        row.created_at.isoformat() if row.created_at is not None else None
                    )
                )
                if _is_valid_stage2_order(s2_dt):
                    stage2_found = True
                    break

        # Path B: Persisted `athena_routine_question` (survives post-reply `status="answered"` AND
        # verifies ownership for the `reused_existing` branch without accepting spoofed `daily_pulse`).
        if not stage2_found:
            routine_rows = self.report_repo.list_server_only(
                cycle_id=clean_cycle_id,
                report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
            )
            reused_q_id: Optional[str] = None
            if routine_rows:
                # Inspect `first_planned_question` automation job ONLY to verify legitimate reuse
                from app.services.clinical_automation_service import (
                    AutomationJobStatus,
                    AutomationJobType,
                    ClinicalAutomationService,
                )

                job_id, _ = ClinicalAutomationService.compute_job_identifiers(
                    clean_cycle_id,
                    AutomationJobType.FIRST_PLANNED_QUESTION,
                    expected_s2_idem,
                )
                job_row = self.db.execute(
                    select(ModelReport).where(
                        ModelReport.report_id == job_id,
                        ModelReport.cycle_id == clean_cycle_id,
                        ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
                    )
                ).scalar_one_or_none()
                if job_row is not None and isinstance(job_row.content, dict):
                    j_status = str(job_row.content.get("status") or "").strip()
                    j_meta = job_row.content.get("result_metadata")
                    if (
                        j_status == AutomationJobStatus.COMPLETED.value
                        and isinstance(j_meta, dict)
                        and j_meta.get("reused_existing") is True
                        and not j_meta.get("skipped")
                    ):
                        candidate_qid = str(j_meta.get("question_id") or "").strip()
                        if candidate_qid:
                            reused_q_id = candidate_qid

            for r_row in routine_rows:
                r_content = r_row.content if isinstance(r_row.content, dict) else {}
                q_id = str(r_content.get("question_id") or "").strip()
                q_msg_id = str(r_content.get("message_id") or "").strip()
                if not q_id or not q_msg_id:
                    continue
                src_ev = str(r_content.get("source_event_type") or "").strip()
                asked_dt = self._parse_iso_utc(r_content.get("asked_at_utc"))
                if src_ev == "first_planned_question" and _is_valid_stage2_order(asked_dt):
                    stage2_found = True
                    break
                if (
                    reused_q_id is not None
                    and q_id == reused_q_id
                    and r_content.get("is_session_first_question") is True
                    and _is_valid_stage2_order(asked_dt)
                ):
                    stage2_found = True
                    break

        if not stage2_found:
            return False, "awaiting_athena_stage2"

        return True, "active"

    def is_monitoring_activation_permitted(self, cycle_id: str) -> bool:
        allowed, _ = self.evaluate_monitoring_activation_gate(cycle_id)
        return allowed

    def build_watch_monitoring_directive(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Derives the authoritative smartwatch monitoring directive strictly from existing
        Backend clinical state (Mode 2 episode, WorkoutSession, Argon thresholds, and
        HR-01 authoritative_clinical_baseline).
        Does NOT create a parallel state machine and does NOT mutate clinical thresholds.

        HR-03A Gate: Returns `hr_observation_enabled = False` until Primary/NEO Consilium
        AND ATHENA two-stage initialization (`initial_greeting` + `first_planned_question`)
        are durably persisted in the current `cycle_id`.

        HR-02 target batch delivery schedule:
        - Normal monitoring: 300s (5 min)
        - Workout active: 60s (1 min)
        - Post-workout recovery: 0-10m -> 120s (2 min), 10-50m -> 300s (5 min), 50m+ -> 300s (normal)
        - Mode 2 active: 30s elevated telemetry frequency + idempotent spot SpO2 request if missing
        """
        now_dt = as_of or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)

        thresholds = self.resolve_thresholds(cycle_id)
        auth_baseline_info = self.resolve_authoritative_baseline(cycle_id)
        authoritative_params_available = bool(
            thresholds.get("source") == "pro" and auth_baseline_info["available"]
        )

        gate_allowed, gate_status = self.evaluate_monitoring_activation_gate(cycle_id)
        if not gate_allowed:
            return {
                "cycle_id": cycle_id,
                "mode": "normal",
                "hr_upload_cadence_seconds": 300,
                "hr_observation_enabled": False,
                "activation_gate_status": gate_status,
                "observation_thresholds": {
                    "min_bpm": int(thresholds["min_pessimum_bpm"]),
                    "max_bpm": int(thresholds["max_pessimum_bpm"]),
                    "spike_delta_bpm": int(thresholds["max_spike_delta_bpm"]),
                    "critical_low_bpm": int(thresholds["critical_bradycardia_bpm"]),
                    "critical_high_bpm": int(thresholds["critical_tachycardia_bpm"]),
                    "source": str(thresholds.get("source") or "fallback"),
                    "reference_baseline_bpm": auth_baseline_info["baseline_bpm"],
                    "reference_baseline_source": auth_baseline_info["source"],
                    "reference_baseline_origin": auth_baseline_info["origin"],
                    "authoritative_parameters_available": authoritative_params_available,
                },
                "authoritative_baseline_bpm": auth_baseline_info["baseline_bpm"],
                "authoritative_baseline_source": auth_baseline_info["source"],
                "authoritative_parameters_available": authoritative_params_available,
                "request_spo2": False,
                "spo2_request_id": None,
                "active_episode_id": None,
                "active_session_id": None,
                "workout_session_active": False,
                "active_emergency_chat_id": None,
                "emergency_trigger": False,
                "workout_completion_reason": None,
                "workout_completed_at_utc": None,
                "workout_confirmation": None,
                "generated_at_utc": now_dt.isoformat(),
            }

        active_ep = self.get_active_episode(cycle_id)
        active_workout = self.get_active_workout_session(cycle_id, as_of=now_dt)

        # Inspect latest WorkoutSession for active post-workout recovery cadence
        recovering_session = None
        recovery_cadence_sec: Optional[int] = None
        latest_ended_session = None
        if active_workout is None:
            for ws in self.workout_repo.list_by_cycle(cycle_id):
                if ws.status == "recovering" and ws.workout_completed_at is not None:
                    comp_dt = ws.workout_completed_at
                    if comp_dt.tzinfo is None:
                        comp_dt = comp_dt.replace(tzinfo=timezone.utc)
                    else:
                        comp_dt = comp_dt.astimezone(timezone.utc)
                    elapsed_min = max(0.0, (now_dt - comp_dt).total_seconds() / 60.0)
                    if elapsed_min < 10.0:
                        recovering_session = ws
                        recovery_cadence_sec = 120
                        latest_ended_session = ws
                    elif elapsed_min < 50.0:
                        recovering_session = ws
                        recovery_cadence_sec = 300
                        latest_ended_session = ws
                    else:
                        # Recovery period (50+ min) elapsed -> finalize cleanly back to normal monitoring
                        self.workout_repo.finish_data_collection(ws.session_id)
                        latest_ended_session = ws
                    break
                elif ws.status == "completed" and latest_ended_session is None:
                    latest_ended_session = ws

        mode = "normal"
        cadence_sec = 300
        request_spo2 = False
        spo2_request_id: Optional[str] = None
        active_session_id: Optional[str] = (
            active_workout.session_id
            if active_workout is not None
            else (recovering_session.session_id if recovering_session is not None else None)
        )

        if active_ep is not None:
            is_pending_confirmation = (
                active_ep.status == Mode2EpisodeStatus.PENDING_CONFIRMATION
            )
            is_critical = (
                active_ep.latest_pulse <= thresholds["critical_bradycardia_bpm"]
                or active_ep.latest_pulse >= thresholds["critical_tachycardia_bpm"]
                or (
                    active_ep.latest_spo2 is not None
                    and active_ep.latest_spo2 <= thresholds["critical_spo2"]
                )
            )
            is_confirmed_workout_ep = (
                active_ep.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT
            )
            ep_session_meta = (
                self._get_workout_completion_meta(active_ep.session_id)
                if active_ep.session_id
                else None
            )
            was_escalated_during_workout = (
                ep_session_meta is not None
                and ep_session_meta.get("completion_reason") == "emergency_escalation"
            )
            if is_confirmed_workout_ep and not is_critical:
                if active_workout is not None:
                    mode = "workout"
                    cadence_sec = 60
                    active_session_id = active_workout.session_id
                elif recovering_session is not None and recovery_cadence_sec is not None:
                    mode = "recovery"
                    cadence_sec = recovery_cadence_sec
                    active_session_id = recovering_session.session_id
                elif (
                    was_escalated_during_workout
                    and active_ep.status == Mode2EpisodeStatus.ACTIVE
                    and active_ep.emergency_chat_id
                ):
                    # Workout was automatically closed by emergency_escalation; Mode 2 retains
                    # priority (30s) until the emergency episode itself closes cleanly.
                    mode = "mode2"
                    cadence_sec = 30
                else:
                    # HR-02: Once workout-finish recovery passes 50+ min (or no active workout exists),
                    # return cleanly to normal monitoring (300s) instead of reverting to 60s workout!
                    mode = "normal"
                    cadence_sec = 300
            else:
                mode = "mode2"
                cadence_sec = 30
                if (
                    not is_pending_confirmation
                    and active_ep.trigger_kind == "biometric_mode2"
                    and active_ep.latest_spo2 is None
                ):
                    request_spo2 = True
                    spo2_request_id = f"spo2_{active_ep.episode_id}"
        elif active_workout is not None:
            mode = "workout"
            cadence_sec = 60
        elif recovering_session is not None and recovery_cadence_sec is not None:
            mode = "recovery"
            cadence_sec = recovery_cadence_sec

        workout_confirmation: Optional[Dict[str, Any]] = None
        if active_ep is not None and active_ep.trigger_kind == "biometric_mode2":
            started_dt = self._parse_iso_utc(active_ep.started_at_utc) or now_dt
            expires_dt = started_dt + timedelta(minutes=10)
            req_id = f"wc_{active_ep.episode_id}"
            if active_ep.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT:
                wc_status = "answered"
                answered_is_workout: Optional[bool] = True
            elif active_ep.workout_context == Mode2WorkoutContext.NOT_WORKING_OUT:
                wc_status = "answered"
                answered_is_workout = False
            elif now_dt >= expires_dt:
                wc_status = "expired"
                answered_is_workout = None
            else:
                wc_status = "pending"
                answered_is_workout = None

            workout_confirmation = {
                "request_id": req_id,
                "episode_id": active_ep.episode_id,
                "cycle_id": active_ep.cycle_id,
                "status": wc_status,
                "trigger_pulse": int(active_ep.trigger_pulse),
                "baseline_pulse": int(active_ep.baseline_pulse),
                "measured_at_utc": active_ep.started_at_utc,
                "expires_at_utc": expires_dt.isoformat(),
                "emergency_chat_id": active_ep.emergency_chat_id,
                "answered_is_workout": answered_is_workout,
                "session_id": active_ep.session_id,
            }

        active_emergency_chat_id: Optional[str] = None
        emergency_trigger_flag = False
        if active_ep is not None and active_ep.status == Mode2EpisodeStatus.ACTIVE and mode == "mode2":
            active_emergency_chat_id = active_ep.emergency_chat_id
            emergency_trigger_flag = any(
                bool(ev.emergency_trigger) for ev in (active_ep.athena_events or [])
            )

        workout_completion_reason: Optional[str] = None
        workout_completed_at_utc: Optional[str] = None
        meta_session = (
            recovering_session
            or latest_ended_session
            or (
                self.workout_repo.get(active_ep.session_id)
                if (active_ep is not None and active_ep.session_id)
                else None
            )
        )
        if active_workout is None and meta_session is not None:
            meta = self._get_workout_completion_meta(meta_session.session_id)
            if meta is not None:
                workout_completion_reason = meta.get("completion_reason")
                workout_completed_at_utc = meta.get("completed_at_utc")
            elif meta_session.workout_completed_at is not None:
                comp_dt = meta_session.workout_completed_at
                if comp_dt.tzinfo is None:
                    comp_dt = comp_dt.replace(tzinfo=timezone.utc)
                else:
                    comp_dt = comp_dt.astimezone(timezone.utc)
                workout_completed_at_utc = comp_dt.isoformat()

        return {
            "cycle_id": cycle_id,
            "mode": mode,
            "hr_upload_cadence_seconds": cadence_sec,
            "hr_observation_enabled": True,
            "activation_gate_status": "active",
            "observation_thresholds": {
                "min_bpm": int(thresholds["min_pessimum_bpm"]),
                "max_bpm": int(thresholds["max_pessimum_bpm"]),
                "spike_delta_bpm": int(thresholds["max_spike_delta_bpm"]),
                "critical_low_bpm": int(thresholds["critical_bradycardia_bpm"]),
                "critical_high_bpm": int(thresholds["critical_tachycardia_bpm"]),
                "source": str(thresholds.get("source") or "fallback"),
                "reference_baseline_bpm": auth_baseline_info["baseline_bpm"],
                "reference_baseline_source": auth_baseline_info["source"],
                "reference_baseline_origin": auth_baseline_info["origin"],
                "authoritative_parameters_available": authoritative_params_available,
            },
            "authoritative_baseline_bpm": auth_baseline_info["baseline_bpm"],
            "authoritative_baseline_source": auth_baseline_info["source"],
            "authoritative_parameters_available": authoritative_params_available,
            "request_spo2": request_spo2,
            "spo2_request_id": spo2_request_id,
            "active_episode_id": active_ep.episode_id if active_ep is not None else None,
            "active_session_id": active_session_id,
            "workout_session_active": active_workout is not None,
            "active_emergency_chat_id": active_emergency_chat_id,
            "emergency_trigger": emergency_trigger_flag,
            "workout_completion_reason": workout_completion_reason,
            "workout_completed_at_utc": workout_completed_at_utc,
            "workout_confirmation": workout_confirmation,
            "generated_at_utc": now_dt.isoformat(),
        }

    def get_active_episode(self, cycle_id: str) -> Optional[Mode2EpisodeRecord]:
        """
        Retrieves the current open Mode 2 episode (ACTIVE or PENDING_CONFIRMATION) for the cycle,
        or None if no open episode exists.
        If an independent ACTIVE Emergency Episode coexists with a PENDING_CONFIRMATION record,
        strictly prioritizes the ACTIVE Emergency Episode.
        Survives server restart by querying SQLite model_reports directly.
        """
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_MODE2_EPISODE_REPORT_TYPE,
        )
        seen_episodes = set()
        pending_candidate: Optional[Mode2EpisodeRecord] = None
        for r in reports:
            if not r.content or "episode_id" not in r.content:
                continue
            ep_id = r.content["episode_id"]
            if ep_id in seen_episodes:
                continue
            seen_episodes.add(ep_id)
            ep_status = r.content.get("status")
            if ep_status == Mode2EpisodeStatus.ACTIVE.value:
                try:
                    return Mode2EpisodeRecord.model_validate(r.content)
                except Exception:
                    continue
            elif ep_status == Mode2EpisodeStatus.PENDING_CONFIRMATION.value and pending_candidate is None:
                try:
                    pending_candidate = Mode2EpisodeRecord.model_validate(r.content)
                except Exception:
                    continue
        return pending_candidate

    def get_episode_history(self, cycle_id: str) -> List[Mode2EpisodeRecord]:
        """
        Retrieves all Mode 2 episodes (active and closed) for the cycle in chronological order.
        Takes the latest version of each distinct episode_id.
        """
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_MODE2_EPISODE_REPORT_TYPE,
        )
        latest_per_episode: Dict[str, Mode2EpisodeRecord] = {}
        for r in reports:
            if not r.content or "episode_id" not in r.content:
                continue
            ep_id = r.content["episode_id"]
            if ep_id in latest_per_episode:
                continue
            try:
                latest_per_episode[ep_id] = Mode2EpisodeRecord.model_validate(r.content)
            except Exception:
                continue
        episodes = list(latest_per_episode.values())
        episodes.sort(key=lambda ep: ep.started_at_utc)
        return episodes

    @staticmethod
    def _has_prior_normalization_evaluation(ep: Mode2EpisodeRecord) -> bool:
        """
        EMERGENCY-CLOSURE-01: Returns True if this episode already underwent a biometric
        normalization evaluation (`sustained_normalization` or `completed_critical_episode_assessment`)
        whose automatic closure was deferred due to active danger. Prevents repeated P-18 calls
        and duplicate events on subsequent normal HR readings.
        """
        return any(
            ev.event_type in ("sustained_normalization", "completed_critical_episode_assessment")
            for ev in (ep.athena_events or [])
        )

    def _athena_evaluation_confirms_active_danger(
        self,
        *,
        cycle_id: str,
        episode_id: str,
        athena_resp: Any,
    ) -> bool:
        """
        EMERGENCY-CLOSURE-01: Evaluates whether Emergency Athena's CURRENT turn response confirms
        ongoing medical danger (strictly distinct from historical earlier turns in the episode).
        Checks `athena_resp.emergency_trigger` (covering [EMERGENCY_TRIGGER] and server fail-safe)
        AND the structured `athena_clinical_log` persisted for this specific curator message
        (`status == 'CRITICAL'`, `red_flags`, `immediate_life_threat`, `danger_signs_persist`).
        """
        if bool(getattr(athena_resp, "emergency_trigger", False)):
            return True

        msg_id = str(getattr(athena_resp, "message_id", "") or "").strip()
        log_content: Optional[Dict[str, Any]] = None

        last_log_obj = getattr(self.athena_chat_service, "_last_clinical_log_report_obj", None)
        if last_log_obj is not None and isinstance(getattr(last_log_obj, "content", None), dict):
            cand = last_log_obj.content
            cand_msg_id = str(cand.get("curator_message_id") or "").strip()
            cand_ep_id = str(cand.get("episode_id") or "").strip()
            if (not msg_id or cand_msg_id == msg_id) and (not cand_ep_id or cand_ep_id == episode_id):
                log_content = cand

        if log_content is None and msg_id:
            logs = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type="athena_clinical_log",
            )
            for rep in logs:
                if not isinstance(rep.content, dict):
                    continue
                if str(rep.content.get("curator_message_id") or "").strip() == msg_id:
                    log_content = rep.content
                    break

        if not log_content:
            return False

        status_val = str(log_content.get("status") or "").strip().upper()
        if status_val == "CRITICAL":
            return True
        if bool(log_content.get("red_flags")):
            return True
        if bool(log_content.get("immediate_life_threat")):
            return True
        if log_content.get("danger_signs_persist") is True:
            return True
        return False

    def save_episode(
        self,
        episode: Mode2EpisodeRecord,
        commit: bool = True,
        lease_owner_id: Optional[str] = None,
    ) -> ModelReport:
        """
        Persists or updates the Mode 2 episode record in model_reports (SERVER_ONLY).
        Uses create_next_version to maintain versioned auditability.
        Populates deterministic emergency_chat_id, calendar_week, calendar_day,
        touched_weeks (for boundary-crossing episodes), sprint_id, and registers/updates
        the emergency chat thread lifecycle.
        If `lease_owner_id` is supplied, verifies lease ownership fencing before committing.
        """
        if lease_owner_id is not None:
            self._verify_cross_process_lease_owned(episode.cycle_id, lease_owner_id)

        # S4-C Step 1: Never assign an Emergency Chat ID or register an Emergency Chat thread for
        # non-critical PENDING_CONFIRMATION records, confirmed-workout-only transitions, or silent
        # workout_continuation episodes. Only ACTIVE escalated/emergency episodes (or episodes that
        # already own an emergency_chat_id) touch the Emergency Chat thread lifecycle.
        is_silent_workout_only = (
            episode.trigger_kind == "biometric_mode2"
            and episode.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT
            and episode.emergency_chat_id is None
            and all(ev.event_type == "workout_continuation" for ev in episode.athena_events)
        )
        should_have_emergency_chat = (
            episode.emergency_chat_id is not None
            or (episode.status == Mode2EpisodeStatus.ACTIVE and not is_silent_workout_only)
        )
        if should_have_emergency_chat and not episode.emergency_chat_id:
            episode.emergency_chat_id = f"chat_{episode.cycle_id}_emg_{episode.episode_id}"[:128]

        start_dt = self._parse_iso_utc(episode.started_at_utc) or self._now_utc()
        end_dt = self._parse_iso_utc(episode.closed_at_utc) if episode.closed_at_utc else None
        if end_dt is None and episode.telemetry_samples:
            end_dt = self._parse_iso_utc(episode.telemetry_samples[-1].timestamp_utc)
        if end_dt is None:
            end_dt = self._now_utc()

        weekly_svc = self.athena_chat_service.weekly_service
        start_week, start_day, _ = weekly_svc.get_authoritative_calendar_schedule(
            episode.cycle_id, as_of=start_dt
        )
        end_week, _, _ = weekly_svc.get_authoritative_calendar_schedule(
            episode.cycle_id, as_of=end_dt
        )
        eff_start_week = int(episode.calendar_week or start_week or 1)
        eff_start_day = int(episode.calendar_day or start_day or 1)
        eff_end_week = int(end_week or eff_start_week)
        if eff_end_week < eff_start_week:
            eff_end_week = eff_start_week

        episode.calendar_week = eff_start_week
        episode.calendar_day = max(1, min(7, eff_start_day))
        touched = sorted(
            list(
                set(episode.touched_weeks or [])
                | set(range(eff_start_week, eff_end_week + 1))
            )
        )
        episode.touched_weeks = touched

        sprint_id = weekly_svc._resolve_or_create_sprint_id(
            episode.cycle_id,
            f"sprint_{episode.cycle_id}_w{eff_start_week}"[:64],
            as_of=start_dt,
            commit=False,
        )
        valid_session_id: Optional[str] = None
        if episode.session_id and self.workout_repo.get(episode.session_id) is not None:
            valid_session_id = episode.session_id

        # Register / sync server-side Emergency Chat thread contract ONLY when this episode owns one
        if should_have_emergency_chat and episode.emergency_chat_id:
            try:
                weekly_svc.ensure_emergency_chat_thread(
                    cycle_id=episode.cycle_id,
                    episode_id=episode.episode_id,
                    patient_id=episode.patient_id,
                    week_number=eff_start_week,
                    created_at_utc=episode.started_at_utc,
                    archive=(episode.status == Mode2EpisodeStatus.CLOSED),
                    archived_at_utc=episode.closed_at_utc,
                    commit=False,
                )
            except Exception:
                pass

        report = self.report_repo.create_next_version(
            cycle_id=episode.cycle_id,
            sprint_id=sprint_id,
            session_id=valid_session_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_MODE2_ALERT,
            ),
            report_type=ATHENA_MODE2_EPISODE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=episode.model_dump(),
            commit=commit,
            max_retries=8,
        )
        return report

    def _delete_report_by_id_safe(self, report_id: str) -> None:
        try:
            self.db.rollback()
            stmt = delete(ModelReport).where(ModelReport.report_id == report_id)
            self.db.execute(stmt)
            self.db.commit()
            self.db.expire_all()
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass

    def resolve_authoritative_baseline(self, cycle_id: str) -> Dict[str, Any]:
        """
        HR-02 Single Authoritative Baseline Resolver:
        Reads strictly from HR-01 `authoritative_clinical_baseline` for `cycle_id`.
        NEVER computes dynamic Baseline-15 from live operational measurements and
        NEVER introduces a hidden fallback baseline calculator.
        """
        from app.services.clinical_baseline_service import ClinicalBaselineService

        cb_svc = ClinicalBaselineService(self.db, now_provider=self._now_utc)
        baseline = cb_svc.get_latest_baseline(cycle_id=cycle_id)
        if (
            baseline is not None
            and baseline.status == "ready"
            and baseline.median_hr_bpm is not None
            and 20 <= int(baseline.median_hr_bpm) <= 300
        ):
            return {
                "available": True,
                "baseline_bpm": int(baseline.median_hr_bpm),
                "baseline_exact_bpm": baseline.median_hr_bpm_exact,
                "source": "authoritative_clinical_baseline",
                "origin": baseline.origin,
            }
        return {
            "available": False,
            "baseline_bpm": None,
            "baseline_exact_bpm": None,
            "source": "unavailable",
            "origin": None,
        }

    def determine_baseline_pulse(self, cycle_id: str, default_pulse: int = 70) -> Optional[int]:
        """
        HR-02: Returns the cycle's authoritative HR-01 clinical baseline pulse, or `None`
        when unavailable. Dynamic Baseline-15 from live telemetry is permanently eliminated
        so incoming or elevated readings can never self-contaminate the monitoring norm.
        """
        info = self.resolve_authoritative_baseline(cycle_id)
        return info["baseline_bpm"]

    def _resolve_authoritative_baseline_pulse(
        self,
        *,
        cycle_id: str,
        trigger_pulse: int,
        client_baseline_pulse: Optional[int] = None,
    ) -> Tuple[int, str, Optional[int]]:
        """
        Resolves the authoritative resting baseline pulse for a Mode 2 episode:
        Returns `(display_baseline_bpm, baseline_source, evaluation_baseline_bpm)`.
        1. Strictly prefers HR-01 `authoritative_clinical_baseline` for `cycle_id`.
        2. Never computes dynamic Baseline-15 from recent operational telemetry.
        3. If unavailable, `evaluation_baseline_bpm` is `None` (only absolute/critical
           guardrails evaluate unless an explicit valid `client_baseline_pulse` was supplied
           by an explicit Mode 2 workout-response call), while `display_baseline_bpm`
           provides a schema-safe integer for `Mode2EpisodeRecord.baseline_pulse`.
        """
        info = self.resolve_authoritative_baseline(cycle_id)
        if info["available"] and info["baseline_bpm"] is not None:
            bpm = int(info["baseline_bpm"])
            return bpm, str(info["source"]), bpm
        if client_baseline_pulse is not None and 45 <= int(client_baseline_pulse) <= 100:
            cb = int(client_baseline_pulse)
            return cb, "explicit_client_request", cb
        return 70, "unavailable", None

    def _find_unprocessed_deviating_measurement(
        self,
        cycle_id: str,
        thresholds: Dict[str, Any],
        *,
        include_simulated: bool = False,
    ) -> Optional[Any]:
        """
        Inspects recent live (non-historical) measurements in HealthMeasurementRepository
        to find the latest medically admissible measurement occurring after any closed Mode 2
        episode that satisfies Mode 2 deviation criteria.
        Strictly excludes simulated / test_chip measurements by default (`include_simulated=False`).
        """
        recent = self.meas_repo.list_by_cycle(
            cycle_id=cycle_id,
            is_historical=False,
            is_simulated=None if include_simulated else False,
            limit=15,
        )
        if not recent:
            return None

        history = self.get_episode_history(cycle_id)
        last_closed_dt: Optional[datetime] = None
        if history and history[-1].closed_at_utc:
            last_closed_dt = self._parse_iso_utc(history[-1].closed_at_utc)

        for m in reversed(recent):
            if m.pulse is None or m.pulse <= 0:
                continue
            if not include_simulated and not m.is_medically_admissible:
                continue
            m_dt = m.measured_at
            if m_dt is not None:
                m_dt_utc = m_dt.replace(tzinfo=timezone.utc) if m_dt.tzinfo is None else m_dt.astimezone(timezone.utc)
                if last_closed_dt is not None and m_dt_utc <= last_closed_dt:
                    continue
            baseline = self.determine_baseline_pulse(cycle_id, default_pulse=m.pulse)
            is_dev, _ = self.is_deviation_detected(
                pulse=m.pulse,
                spo2=m.spo2,
                baseline_pulse=baseline,
                thresholds=thresholds,
            )
            if is_dev:
                return m
        return None

    @staticmethod
    def _validate_and_normalize_provenance_input(
        *,
        cycle_id: str,
        source: Optional[Any],
        is_simulated: Optional[bool],
    ) -> Optional[str]:
        """
        Validates explicit `source` and `is_simulated` fields from a Mode 2 request.
        Rejects simulated or contradictory provenance with `mode2_simulated_measurement_not_allowed`.
        Returns the normalized explicit source string, or `None` if `source` was omitted.
        Never defaults an omitted `source` to `'watch_sensor'`.
        """
        explicit_source: Optional[str] = None
        if source is not None:
            raw = source.value if hasattr(source, "value") else str(source)
            trimmed = raw.strip().lower()
            if trimmed:
                explicit_source = trimmed

        if explicit_source is not None and explicit_source not in VALID_MEASUREMENT_SOURCES:
            raise Mode2TriggerValidationError(
                f"Unsupported measurement source '{explicit_source}'.",
                cycle_id=cycle_id,
                code="mode2_invalid_source",
                extra_detail={"source": explicit_source},
            )

        if explicit_source in SIMULATED_MEASUREMENT_SOURCES and is_simulated is False:
            raise Mode2TriggerValidationError(
                f"Contradictory measurement provenance: source='{explicit_source}' is a synthetic/test "
                "source and cannot be processed as real clinical telemetry with is_simulated=False.",
                cycle_id=cycle_id,
                code="mode2_simulated_measurement_not_allowed",
                extra_detail={
                    "source": explicit_source,
                    "is_simulated": False,
                    "contradictory_provenance": True,
                },
            )

        if is_simulated is True or explicit_source in SIMULATED_MEASUREMENT_SOURCES:
            raise Mode2TriggerValidationError(
                f"Simulated or synthetic test measurement (source='{explicit_source or 'unknown'}', "
                f"is_simulated={bool(is_simulated or explicit_source in SIMULATED_MEASUREMENT_SOURCES)}) "
                "is not admissible for clinical Mode 2 AI processing.",
                cycle_id=cycle_id,
                code="mode2_simulated_measurement_not_allowed",
                extra_detail={
                    "source": explicit_source or "unknown",
                    "is_simulated": True,
                },
            )

        return explicit_source

    def _verify_db_provenance_for_trigger(
        self,
        *,
        cycle_id: str,
        trigger_pulse: Optional[int],
        measured_at: Optional[datetime],
        explicit_source: Optional[str],
    ) -> str:
        """
        Cross-checks incoming trigger vitals against `HealthMeasurementRepository` (`health_measurements`):
        1. If matching DB measurement(s) exist for `(cycle_id, measured_at, trigger_pulse)` and are
           exclusively simulated (`is_simulated=True` or `source in ('test_chip', 'simulated')`),
           rejects with `mode2_simulated_measurement_not_allowed` even if the client sent `is_simulated=False`.
        2. If a matching medically admissible DB measurement exists, reconciles `source` (using the
           DB measurement's source when `explicit_source` was omitted).
        3. If no DB measurement exists yet (e.g. `VitalsSyncQueue` batch delayed) and `explicit_source`
           was omitted, returns `'unknown'` — never fabricating `'watch_sensor'`.
        """
        recent_all = self.meas_repo.list_by_cycle(
            cycle_id=cycle_id,
            is_historical=False,
            is_simulated=None,
            limit=50,
        )
        target_dt_utc: Optional[datetime] = None
        if measured_at is not None:
            target_dt_utc = (
                measured_at.replace(tzinfo=timezone.utc)
                if measured_at.tzinfo is None
                else measured_at.astimezone(timezone.utc)
            )

        matched_records: List[Any] = []
        if target_dt_utc is not None:
            for m in reversed(recent_all):
                if m.measured_at is None:
                    continue
                m_dt = (
                    m.measured_at.replace(tzinfo=timezone.utc)
                    if m.measured_at.tzinfo is None
                    else m.measured_at.astimezone(timezone.utc)
                )
                if abs((m_dt - target_dt_utc).total_seconds()) <= 1.0:
                    if trigger_pulse is None or m.pulse == int(trigger_pulse):
                        matched_records.append(m)
        elif trigger_pulse is not None and recent_all:
            history = self.get_episode_history(cycle_id)
            last_closed_dt: Optional[datetime] = None
            if history and history[-1].closed_at_utc:
                last_closed_dt = self._parse_iso_utc(history[-1].closed_at_utc)
            for m in reversed(recent_all):
                if m.measured_at is not None and last_closed_dt is not None:
                    m_dt = (
                        m.measured_at.replace(tzinfo=timezone.utc)
                        if m.measured_at.tzinfo is None
                        else m.measured_at.astimezone(timezone.utc)
                    )
                    if m_dt <= last_closed_dt:
                        continue
                if m.pulse == int(trigger_pulse):
                    matched_records.append(m)
                    break

        if matched_records:
            admissible = [m for m in matched_records if m.is_medically_admissible]
            if not admissible:
                sim_rec = matched_records[0]
                raise Mode2TriggerValidationError(
                    f"Trigger measurement (pulse={trigger_pulse}) matches a simulated record in "
                    f"HealthMeasurementRepository (source='{sim_rec.source}', is_simulated={bool(sim_rec.is_simulated)}) "
                    "and cannot be processed as real clinical telemetry.",
                    cycle_id=cycle_id,
                    code="mode2_simulated_measurement_not_allowed",
                    extra_detail={
                        "source": sim_rec.source or "simulated",
                        "is_simulated": True,
                    },
                )
            db_source = (admissible[0].source or "unknown").strip().lower() or "unknown"
            if explicit_source is not None:
                return explicit_source
            return db_source if db_source in VALID_MEASUREMENT_SOURCES else "unknown"

        return explicit_source if explicit_source is not None else "unknown"

    def is_deviation_detected(
        self,
        pulse: int,
        spo2: Optional[int],
        baseline_pulse: Optional[int],
        thresholds: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """
        Evaluates whether a technically valid pulse/vitals measurement represents an abnormal deviation.
        Returns (is_deviation: bool, reason: str).

        HR-02 invariants:
        - Technically invalid BPM (< 20 or > 300) is rejected before clinical evaluation.
        - Hard independent critical safety bounds (<= 40, >= 140, SpO2 <= 90) and Argon
          personal bounds (`min_pessimum_bpm`, `max_pessimum_bpm`) ALWAYS evaluate even when
          authoritative baseline is unavailable.
        - Relative spike delta (`max_spike_delta_bpm`) evaluates strictly against the
          authoritative baseline when available (never against a hidden rolling calculator).
        """
        if pulse < 20 or pulse > 300:
            return False, ""

        # 1. Hard independent safety limits
        if pulse <= thresholds["critical_bradycardia_bpm"]:
            return True, f"Критическая брадикардия: пульс {pulse} уд/мин (ниже абсолютного порога безопасности {thresholds['critical_bradycardia_bpm']} уд/мин)."
        if pulse >= thresholds["critical_tachycardia_bpm"]:
            return True, f"Выраженная тахикардия: пульс {pulse} уд/мин (выше абсолютного порога безопасности {thresholds['critical_tachycardia_bpm']} уд/мин)."
        if spo2 is not None and spo2 <= thresholds["critical_spo2"]:
            return True, f"Критическое падение сатурации: SpO2 {spo2}% (ниже порога {thresholds['critical_spo2']}%)."

        # 2. Personal / Fallback thresholds
        if pulse < thresholds["min_pessimum_bpm"]:
            return True, f"Пульс {pulse} уд/мин ниже минимальной границы ({thresholds['min_pessimum_bpm']} уд/мин, источник: {thresholds['source']})."
        if pulse > thresholds["max_pessimum_bpm"]:
            return True, f"Пульс {pulse} уд/мин превышает верхнюю границу ({thresholds['max_pessimum_bpm']} уд/мин, источник: {thresholds['source']})."

        if baseline_pulse is not None and 20 <= int(baseline_pulse) <= 300:
            delta = pulse - int(baseline_pulse)
            if delta >= thresholds["max_spike_delta_bpm"]:
                return True, f"Скачок пульса на +{delta} уд/мин от исходного уровня {int(baseline_pulse)} уд/мин (порог дельты: +{thresholds['max_spike_delta_bpm']} уд/мин)."

        return False, ""

    def is_normal_reading(
        self,
        pulse: int,
        spo2: Optional[int],
        baseline_pulse: Optional[int],
        thresholds: Dict[str, Any],
    ) -> bool:
        """
        HR-02 unified server-side normalization check.
        Consistent with `is_deviation_detected`: a reading is normal iff it is technically
        valid (20..300 BPM), satisfies SpO2 warning floor, lies within Argon min/max bounds,
        AND does NOT exceed `max_spike_delta_bpm` relative to the authoritative baseline.
        """
        if pulse < 20 or pulse > 300:
            return False
        if spo2 is not None and spo2 < thresholds["warning_spo2"]:
            return False
        is_dev, _ = self.is_deviation_detected(
            pulse=pulse,
            spo2=spo2,
            baseline_pulse=baseline_pulse,
            thresholds=thresholds,
        )
        return not is_dev

    def _effective_episode_baseline(
        self,
        cycle_id: str,
        episode: Mode2EpisodeRecord,
    ) -> Optional[int]:
        auth_info = self.resolve_authoritative_baseline(cycle_id)
        if auth_info["available"] and auth_info["baseline_bpm"] is not None:
            return int(auth_info["baseline_bpm"])
        ep_source = str((episode.thresholds_applied or {}).get("baseline_source") or "")
        if ep_source == "unavailable":
            return None
        return episode.baseline_pulse

    async def process_scheduled_batch(
        self,
        *,
        cycle_id: str,
        measurements: List[Any],
        server_now: Optional[datetime] = None,
    ) -> Optional[Mode2EpisodeRecord]:
        """
        HR-02 Routine Active Monitoring Packet Evaluator (`scheduled_batch` / multi-point live packet):

        Evaluates ALL technically valid (20..300 BPM / 50..100 SpO2) medically admissible readings
        in a routine active monitoring packet strictly in chronological `measured_at ASC` order,
        regardless of individual point age inside the packet (never dropping early minutes of a
        300s routine packet to `sync_backfill`).

        Preserves every detected episode, full telemetry trajectory, extremes (min/max), and
        confirmed normalization (`>= 2` consecutive `is_normal_reading` checks):
        - Non-critical deviation that normalizes before the end of the packet: stored cleanly as
          CLOSED (`biometric_sustained_normalization`, 0 Athena calls).
        - Critical deviation (`<= 40`, `>= 140`, `SpO2 <= 90`) that ALREADY normalized before the
          end of the same packet: receives ONE medical evaluation via existing AthenaChatService
          with explicit completed-episode context (extremes + confirmed subsequent normalization,
          NEVER misrepresenting it as still-ongoing high/low HR) and closes cleanly (`CLOSED`).
        - Still-deviating episode at the end of the packet: remains `PENDING_CONFIRMATION` (non-critical,
          0 AI calls) or `ACTIVE` (critical, 1 Emergency Athena turn).
        """
        if not measurements:
            return self.get_active_episode(cycle_id)

        # HR-03A Gate (defense-in-depth): Never evaluate automatic Mode 2 before Consilium + ATHENA Stage 1+2
        if not self.is_monitoring_activation_permitted(cycle_id):
            return None

        def _norm_dt(raw_dt: Any) -> datetime:
            if isinstance(raw_dt, datetime):
                return raw_dt.replace(tzinfo=timezone.utc) if raw_dt.tzinfo is None else raw_dt.astimezone(timezone.utc)
            return server_now or self._now_utc()

        # Pre-filter & sort chronologically: pulse readings before SpO2-only on equal timestamp
        valid_items: List[Tuple[datetime, Any]] = []
        for rec in measurements:
            if bool(getattr(rec, "is_simulated", False)) or bool(getattr(rec, "is_historical", False)):
                continue
            src = str(getattr(rec, "source", "unknown") or "unknown").strip().lower()
            if src in SIMULATED_MEASUREMENT_SOURCES:
                continue
            meta = getattr(rec, "raw_metadata", None)
            ing_mode = (
                str(meta.get("ingestion_mode") or "").strip().lower()
                if isinstance(meta, dict)
                else ""
            )
            if ing_mode in ("sync_backfill", "historical"):
                continue
            p = getattr(rec, "pulse", None)
            s = getattr(rec, "spo2", None)
            has_p = p is not None and 20 <= int(p) <= 300
            has_s = s is not None and 50 <= int(s) <= 100
            if not has_p and not has_s:
                continue
            valid_items.append((_norm_dt(getattr(rec, "measured_at", None)), rec))

        if not valid_items:
            return self.get_active_episode(cycle_id)

        valid_items.sort(
            key=lambda item: (
                item[0],
                0 if (getattr(item[1], "pulse", None) is not None and 20 <= int(getattr(item[1], "pulse")) <= 300) else 1,
            )
        )

        # Single-item batch delegates directly to process_measurement (100% existing single-point semantics)
        if len(valid_items) == 1:
            dt0, rec0 = valid_items[0]
            meta0 = getattr(rec0, "raw_metadata", None)
            ing0 = str(meta0.get("ingestion_mode") or "").strip().lower() if isinstance(meta0, dict) else None
            return await self.process_measurement(
                cycle_id=cycle_id,
                pulse=getattr(rec0, "pulse", None),
                spo2=getattr(rec0, "spo2", None),
                systolic=getattr(rec0, "systolic", None),
                diastolic=getattr(rec0, "diastolic", None),
                source=str(getattr(rec0, "source", "watch_sensor") or "watch_sensor"),
                is_simulated=False,
                measured_at=dt0,
                note=getattr(rec0, "note", None),
                phase=getattr(rec0, "phase", None),
                session_id=getattr(rec0, "session_id", None),
                ingestion_mode=ing0,
                enforce_live_freshness=False,
            )

        async def _op(lease_owner_id: str) -> Optional[Mode2EpisodeRecord]:
            thresholds = self.resolve_thresholds(cycle_id)
            cycle = self.cycle_repo.get(cycle_id)
            if cycle is None or cycle.status != "active":
                return None
            patient_id = cycle.patient_id or "unknown_patient"
            auth_info = self.resolve_authoritative_baseline(cycle_id)
            eval_baseline: Optional[int] = auth_info["baseline_bpm"]
            baseline_source: str = str(auth_info["source"])

            active_ep: Optional[Mode2EpisodeRecord] = self.get_active_episode(cycle_id)
            active_ep_existed_before_batch = active_ep is not None
            ep_had_critical = False
            ep_peak_at_iso: Optional[str] = None
            ep_nadir_at_iso: Optional[str] = None
            ep_needs_initial_athena = False
            ep_is_confirmed_workout = False
            ep_active_workout: Optional[WorkoutSession] = None
            batch_hr_min_for_ep: Optional[int] = None
            batch_hr_max_for_ep: Optional[int] = None
            batch_spo2_min_for_ep: Optional[int] = None
            last_ep_pt_dt: Optional[datetime] = None
            last_ep_pt_iso: Optional[str] = None

            if active_ep is not None:
                ep_had_critical = (
                    active_ep.status == Mode2EpisodeStatus.ACTIVE
                    or active_ep.max_pulse >= thresholds["critical_tachycardia_bpm"]
                    or active_ep.min_pulse <= thresholds["critical_bradycardia_bpm"]
                    or (active_ep.latest_spo2 is not None and active_ep.latest_spo2 <= thresholds["critical_spo2"])
                )
                ep_peak_at_iso = active_ep.started_at_utc
                ep_nadir_at_iso = active_ep.started_at_utc

            last_touched_ep: Optional[Mode2EpisodeRecord] = active_ep

            async def _notify_athena_for_batch_episode(
                ep: Mode2EpisodeRecord,
                *,
                already_normalized: bool,
                normalized_at_iso: Optional[str],
                peak_iso: Optional[str],
                nadir_iso: Optional[str],
                during_workout: bool,
            ) -> Any:
                if not ep.emergency_chat_id:
                    ep.emergency_chat_id = f"chat_{ep.cycle_id}_emg_{ep.episode_id}"[:128]
                self.save_episode(ep, commit=True, lease_owner_id=lease_owner_id)

                ep_base_label = (
                    f"база {ep.baseline_pulse}"
                    if (ep.thresholds_applied or {}).get("baseline_source") != "unavailable"
                    else "база недоступна"
                )
                if already_normalized:
                    notes_text = (
                        f"ЗАВЕРШИВШИЙСЯ КРИТИЧЕСКИЙ ЭПИЗОД (УЖЕ НОРМАЛИЗОВАЛСЯ): "
                        f"старт {ep.started_at_utc}, триггер {ep.trigger_pulse} ({ep_base_label}); "
                        f"пик {ep.max_pulse} ({peak_iso or ep.started_at_utc}), "
                        f"мин {ep.min_pulse} ({nadir_iso or ep.started_at_utc}); "
                        f"нормализация до {ep.latest_pulse} уд/мин к {normalized_at_iso or ep.closed_at_utc}. "
                        f"Пульс уже в норме — НЕ описывайте как продолжающийся; оцените перенесённый эпизод."
                    )[:500]
                    ev_type = "completed_critical_episode_assessment"
                    idem_key = f"mode2_batch_done_{ep.episode_id}"[:128]
                else:
                    base_reason = (
                        f"CRITICAL DURING CONFIRMED WORKOUT: {ep.trigger_reason}"
                        if during_workout
                        else ep.trigger_reason
                    )
                    notes_text = (
                        f"{base_reason} ({ep_base_label}; за пакет: мин {ep.min_pulse}, макс {ep.max_pulse}, "
                        f"текущий {ep.latest_pulse} уд/мин"
                        f"{f', SpO2: {ep.latest_spo2}%' if ep.latest_spo2 is not None else ''})"
                    )[:500]
                    ev_type = "initial_alert"
                    idem_key = f"mode2_init_{ep.episode_id}"[:128]

                athena_req = AthenaChatRequest(
                    event_type="vitals_alert",
                    idempotency_key=idem_key,
                    chat_id=ep.emergency_chat_id,
                    episode_id=ep.episode_id,
                    vitals_alert=AthenaVitalsAlertContext(
                        current_pulse=ep.latest_pulse,
                        baseline_pulse=ep.baseline_pulse,
                        measured_at=normalized_at_iso or ep.telemetry_samples[-1].timestamp_utc,
                        notes=notes_text,
                    ),
                    message=None,
                )
                athena_resp = await self._execute_with_lease_renewal(
                    cycle_id,
                    lease_owner_id,
                    lambda: self.athena_chat_service.handle_turn(
                        patient_id=ep.patient_id,
                        request=athena_req,
                        cycle_id=cycle_id,
                        user_display_text=None,
                    ),
                )
                ep.athena_events.append(
                    Mode2AthenaEvent(
                        event_type=ev_type,
                        timestamp_utc=normalized_at_iso or ep.telemetry_samples[-1].timestamp_utc,
                        prompt_summary=notes_text,
                        athena_reply=athena_resp.reply,
                        emergency_trigger=athena_resp.emergency_trigger,
                    )
                )
                ep.last_notified_at_utc = normalized_at_iso or ep.telemetry_samples[-1].timestamp_utc
                ep.last_notified_pulse = ep.latest_pulse
                ep.last_notified_spo2 = ep.latest_spo2
                return athena_resp

            for pt_dt, rec in valid_items:
                pt_iso = pt_dt.isoformat()
                pulse = getattr(rec, "pulse", None)
                spo2 = getattr(rec, "spo2", None)
                systolic = getattr(rec, "systolic", None)
                diastolic = getattr(rec, "diastolic", None)
                src = str(getattr(rec, "source", "watch_sensor") or "watch_sensor").strip().lower()
                note = getattr(rec, "note", None)
                phase = getattr(rec, "phase", None)
                session_id = getattr(rec, "session_id", None)

                # SpO2-only point inside batch: attach to active episode if present
                if pulse is None or not (20 <= int(pulse) <= 300):
                    if active_ep is not None and spo2 is not None and 50 <= int(spo2) <= 100:
                        s_only = int(spo2)
                        active_ep.latest_spo2 = s_only
                        batch_spo2_min_for_ep = (
                            s_only if batch_spo2_min_for_ep is None else min(batch_spo2_min_for_ep, s_only)
                        )
                        last_ep_pt_dt = pt_dt
                        last_ep_pt_iso = pt_iso
                        if s_only <= thresholds["critical_spo2"]:
                            ep_had_critical = True
                            if active_ep.status == Mode2EpisodeStatus.PENDING_CONFIRMATION:
                                active_ep.status = Mode2EpisodeStatus.ACTIVE
                                ep_needs_initial_athena = True
                            active_ep.consecutive_normal_readings = 0
                    continue

                p_int = int(pulse)
                s_int = int(spo2) if (spo2 is not None and 50 <= int(spo2) <= 100) else None

                if phase and any(r in str(phase).lower() for r in ("recovery", "recovering")):
                    act_w = self.get_active_workout_session(cycle_id, as_of=pt_dt)
                    if act_w is not None:
                        self.complete_workout_session(cycle_id, session_id=act_w.session_id, completed_at=pt_dt)

                is_crit_pt = (
                    p_int <= thresholds["critical_bradycardia_bpm"]
                    or p_int >= thresholds["critical_tachycardia_bpm"]
                    or (s_int is not None and s_int <= thresholds["critical_spo2"])
                )

                if active_ep is None:
                    is_dev, reason = self.is_deviation_detected(
                        pulse=p_int,
                        spo2=s_int,
                        baseline_pulse=eval_baseline,
                        thresholds=thresholds,
                    )
                    if not is_dev:
                        continue

                    act_w = self.get_active_workout_session(cycle_id, as_of=pt_dt)
                    is_conf_w = act_w is not None
                    is_reconfirm = False
                    ep_disp_baseline = eval_baseline if eval_baseline is not None else 70
                    if is_conf_w and not is_crit_pt:
                        norm_ok, _ = self._has_workout_normalized_since_last_confirmation(
                            cycle_id=cycle_id,
                            active_workout=act_w,
                            thresholds=thresholds,
                            now_dt=pt_dt,
                        )
                        if not norm_ok:
                            continue
                        is_dev_rc, reason_rc = self.is_deviation_detected(
                            pulse=p_int,
                            spo2=s_int,
                            baseline_pulse=eval_baseline,
                            thresholds=thresholds,
                        )
                        if not is_dev_rc:
                            continue
                        reason = f"Повторное отклонение ЧСС во время тренировки после нормализации: {reason_rc}"
                        is_reconfirm = True

                    thresholds_meta = dict(thresholds)
                    thresholds_meta["baseline_source"] = baseline_source
                    thresholds_meta["authoritative_baseline_bpm"] = eval_baseline

                    ep_id = f"ep_mode2_{cycle_id}_{uuid.uuid4().hex[:12]}"
                    resolved_ctx = (
                        Mode2WorkoutContext.CONFIRMED_WORKOUT
                        if (is_conf_w and not is_reconfirm)
                        else Mode2WorkoutContext.UNKNOWN
                    )
                    init_status = (
                        Mode2EpisodeStatus.ACTIVE
                        if is_crit_pt
                        else Mode2EpisodeStatus.PENDING_CONFIRMATION
                    )
                    active_ep = Mode2EpisodeRecord(
                        episode_id=ep_id,
                        cycle_id=cycle_id,
                        patient_id=patient_id,
                        session_id=act_w.session_id if act_w else session_id,
                        status=init_status,
                        started_at_utc=pt_iso,
                        baseline_pulse=ep_disp_baseline,
                        trigger_pulse=p_int,
                        trigger_spo2=s_int,
                        trigger_source=src,
                        trigger_reason=reason,
                        min_pulse=p_int,
                        max_pulse=p_int,
                        latest_pulse=p_int,
                        latest_spo2=s_int,
                        thresholds_applied=thresholds_meta,
                        workout_context=resolved_ctx,
                        telemetry_samples=[
                            Mode2TelemetryPoint(
                                timestamp_utc=pt_iso,
                                pulse=p_int,
                                spo2=s_int,
                                systolic=systolic,
                                diastolic=diastolic,
                                source=src,
                                phase=phase,
                                is_simulated=False,
                                note=note,
                            )
                        ],
                        athena_events=[],
                        last_notified_at_utc=pt_iso,
                        last_notified_pulse=p_int,
                        last_notified_spo2=s_int,
                        initial_two_minute_update_sent=False,
                        consecutive_normal_readings=0,
                    )
                    active_ep_existed_before_batch = False
                    ep_had_critical = is_crit_pt
                    ep_peak_at_iso = pt_iso
                    ep_nadir_at_iso = pt_iso
                    ep_needs_initial_athena = is_crit_pt
                    ep_is_confirmed_workout = is_conf_w
                    ep_active_workout = act_w
                    batch_hr_min_for_ep = p_int
                    batch_hr_max_for_ep = p_int
                    batch_spo2_min_for_ep = s_int
                    last_ep_pt_dt = pt_dt
                    last_ep_pt_iso = pt_iso
                    last_touched_ep = active_ep
                    continue

                # Active episode exists (either pre-existing or opened earlier in this batch)
                # Deduplicate identical timestamp+pulse
                if (
                    active_ep.telemetry_samples
                    and active_ep.telemetry_samples[-1].timestamp_utc == pt_iso
                    and active_ep.telemetry_samples[-1].pulse == p_int
                ):
                    continue

                started_dt = self._parse_iso_utc(active_ep.started_at_utc) or pt_dt
                if (pt_dt - started_dt).total_seconds() < 0:
                    continue

                active_ep.telemetry_samples.append(
                    Mode2TelemetryPoint(
                        timestamp_utc=pt_iso,
                        pulse=p_int,
                        spo2=s_int,
                        systolic=systolic,
                        diastolic=diastolic,
                        source=src,
                        phase=phase,
                        is_simulated=False,
                        note=note,
                    )
                )
                if p_int > active_ep.max_pulse:
                    active_ep.max_pulse = p_int
                    ep_peak_at_iso = pt_iso
                if p_int < active_ep.min_pulse:
                    active_ep.min_pulse = p_int
                    ep_nadir_at_iso = pt_iso
                active_ep.latest_pulse = p_int
                if s_int is not None:
                    active_ep.latest_spo2 = s_int
                    batch_spo2_min_for_ep = (
                        s_int if batch_spo2_min_for_ep is None else min(batch_spo2_min_for_ep, s_int)
                    )
                batch_hr_min_for_ep = (
                    p_int if batch_hr_min_for_ep is None else min(batch_hr_min_for_ep, p_int)
                )
                batch_hr_max_for_ep = (
                    p_int if batch_hr_max_for_ep is None else max(batch_hr_max_for_ep, p_int)
                )
                last_ep_pt_dt = pt_dt
                last_ep_pt_iso = pt_iso

                if is_crit_pt:
                    ep_had_critical = True
                    active_ep.consecutive_normal_readings = 0
                    if active_ep.status == Mode2EpisodeStatus.PENDING_CONFIRMATION:
                        active_ep.status = Mode2EpisodeStatus.ACTIVE
                        ep_needs_initial_athena = True
                    continue

                ep_base_for_norm = self._effective_episode_baseline(cycle_id, active_ep)
                if self.is_normal_reading(
                    pulse=p_int,
                    spo2=s_int,
                    baseline_pulse=ep_base_for_norm,
                    thresholds=thresholds,
                ):
                    active_ep.consecutive_normal_readings += 1
                    if (
                        active_ep.consecutive_normal_readings >= 2
                        and active_ep.trigger_kind == "biometric_mode2"
                    ):
                        if self._has_prior_normalization_evaluation(active_ep):
                            # EMERGENCY-CLOSURE-01: Normalization was already evaluated and closure was
                            # safely deferred due to active danger. Do not trigger repeated AI calls.
                            continue

                        # Confirmed normalization inside this scheduled batch!
                        keep_episode_open = False

                        if ep_had_critical and (ep_needs_initial_athena or len(active_ep.athena_events) == 0):
                            # Give the completed critical episode its required medical assessment
                            # with accurate normalized state (never misrepresenting as ongoing!)
                            active_ep.status = Mode2EpisodeStatus.ACTIVE
                            athena_batch_resp = await _notify_athena_for_batch_episode(
                                active_ep,
                                already_normalized=True,
                                normalized_at_iso=pt_iso,
                                peak_iso=ep_peak_at_iso,
                                nadir_iso=ep_nadir_at_iso,
                                during_workout=ep_is_confirmed_workout,
                            )
                            keep_episode_open = self._athena_evaluation_confirms_active_danger(
                                cycle_id=cycle_id,
                                episode_id=active_ep.episode_id,
                                athena_resp=athena_batch_resp,
                            )
                            if keep_episode_open and active_ep.athena_events:
                                active_ep.athena_events[-1].emergency_trigger = True
                            workout_to_finish = ep_active_workout or self.get_active_workout_session(
                                cycle_id, as_of=pt_dt
                            )
                            if workout_to_finish is not None:
                                self._finish_workout_for_emergency_escalation(
                                    cycle_id=cycle_id,
                                    active_workout=workout_to_finish,
                                    completed_at=pt_dt,
                                )
                        elif ep_had_critical and active_ep_existed_before_batch and len(active_ep.athena_events) > 0:
                            # Pre-existing ACTIVE episode normalized inside this batch -> standard closure update
                            norm_msg = (
                                f"Стойкая нормализация показателей:\n"
                                f"- Пульс стабилизировался на уровне {p_int} уд/мин "
                                f"(за эпизод: мин {active_ep.min_pulse}, макс {active_ep.max_pulse} уд/мин).\n"
                                f"- SpO2: {f'{s_int}%' if s_int is not None else 'в норме'}.\n"
                                f"- Завершение эпизода Mode 2 ({active_ep.episode_id}).\n"
                                f"Напомните пользователю продолжать прислушиваться к своему состоянию. "
                                f"ЗАПРЕЩЕНО заявлять о полном выздоровлении или восстановлении сердечно-сосудистой системы."
                            )
                            athena_norm_req = AthenaChatRequest(
                                event_type="mode2_update",
                                idempotency_key=f"mode2_norm_{active_ep.episode_id}"[:128],
                                chat_id=active_ep.emergency_chat_id,
                                episode_id=active_ep.episode_id,
                                message=norm_msg,
                            )
                            athena_resp = await self._execute_with_lease_renewal(
                                cycle_id,
                                lease_owner_id,
                                lambda: self.athena_chat_service.handle_turn(
                                    patient_id=active_ep.patient_id,
                                    request=athena_norm_req,
                                    cycle_id=cycle_id,
                                    user_display_text=None,
                                ),
                            )
                            keep_episode_open = self._athena_evaluation_confirms_active_danger(
                                cycle_id=cycle_id,
                                episode_id=active_ep.episode_id,
                                athena_resp=athena_resp,
                            )
                            active_ep.athena_events.append(
                                Mode2AthenaEvent(
                                    event_type="sustained_normalization",
                                    timestamp_utc=pt_iso,
                                    prompt_summary=f"Normalization to {p_int} bpm (min {active_ep.min_pulse}, max {active_ep.max_pulse})",
                                    athena_reply=athena_resp.reply,
                                    emergency_trigger=bool(athena_resp.emergency_trigger or keep_episode_open),
                                )
                            )
                            active_ep.last_notified_at_utc = pt_iso
                            active_ep.last_notified_pulse = p_int
                            active_ep.last_notified_spo2 = s_int

                        if keep_episode_open:
                            # EMERGENCY-CLOSURE-01: Keep episode ACTIVE & Emergency Chat open for clinical follow-up.
                            active_ep.status = Mode2EpisodeStatus.ACTIVE
                            active_ep.closed_at_utc = None
                            active_ep.closure_initiator = None
                            active_ep.closure_reason = None
                            active_ep.medical_resolution_status = "unresolved_active"
                            active_ep.initial_two_minute_update_sent = True
                            ep_needs_initial_athena = False
                            active_ep_existed_before_batch = True
                            batch_hr_min_for_ep = p_int
                            batch_hr_max_for_ep = p_int
                            batch_spo2_min_for_ep = s_int
                            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                            last_touched_ep = active_ep
                        else:
                            active_ep.closed_at_utc = pt_iso
                            active_ep.closure_initiator = "system_biometric"
                            active_ep.closure_reason = "biometric_sustained_normalization"
                            active_ep.medical_resolution_status = "biometric_normalized_not_cured"
                            active_ep.status = Mode2EpisodeStatus.CLOSED
                            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                            last_touched_ep = active_ep
                            active_ep = None
                            active_ep_existed_before_batch = False
                            ep_had_critical = False
                            ep_needs_initial_athena = False
                            ep_peak_at_iso = None
                            ep_nadir_at_iso = None
                            ep_is_confirmed_workout = False
                            ep_active_workout = None
                            batch_hr_min_for_ep = None
                            batch_hr_max_for_ep = None
                            batch_spo2_min_for_ep = None
                            last_ep_pt_dt = None
                            last_ep_pt_iso = None
                else:
                    active_ep.consecutive_normal_readings = 0
                    # Check 10-min unanswered timeout for pre-existing PENDING_CONFIRMATION
                    if (
                        active_ep.status == Mode2EpisodeStatus.PENDING_CONFIRMATION
                        and active_ep.workout_context == Mode2WorkoutContext.UNKNOWN
                        and (pt_dt - started_dt).total_seconds() >= 600.0
                    ):
                        active_ep.status = Mode2EpisodeStatus.ACTIVE
                        ep_had_critical = True
                        ep_needs_initial_athena = True

            # End of batch: persist any still-open episode and honor Mode 2 Invariant #6
            # (initial alert, 2-minute summary, and significant deterioration / SpO2 alerts)
            if active_ep is not None:
                end_dt = last_ep_pt_dt or valid_items[-1][0]
                end_iso = last_ep_pt_iso or end_dt.isoformat()
                ep_started_dt = datetime.fromisoformat(active_ep.started_at_utc)
                if ep_started_dt.tzinfo is None:
                    ep_started_dt = ep_started_dt.replace(tzinfo=timezone.utc)
                ep_elapsed_sec = (end_dt - ep_started_dt).total_seconds()

                if (
                    active_ep.status == Mode2EpisodeStatus.ACTIVE
                    and (ep_needs_initial_athena or len(active_ep.athena_events) == 0)
                ):
                    await _notify_athena_for_batch_episode(
                        active_ep,
                        already_normalized=False,
                        normalized_at_iso=None,
                        peak_iso=ep_peak_at_iso,
                        nadir_iso=ep_nadir_at_iso,
                        during_workout=ep_is_confirmed_workout,
                    )
                    if ep_active_workout is not None and ep_had_critical:
                        self._finish_workout_for_emergency_escalation(
                            cycle_id=cycle_id,
                            active_workout=ep_active_workout,
                            completed_at=end_dt,
                        )
                elif active_ep.status == Mode2EpisodeStatus.ACTIVE and len(active_ep.athena_events) > 0:
                    # CRIT-1 fix: Already-ACTIVE Mode 2 episode receiving 30s/scheduled_batch packets
                    # MUST still receive 2-minute summaries AND significant HR/SpO2 deterioration alerts!
                    prev_notified_hr = active_ep.last_notified_pulse or active_ep.trigger_pulse
                    prev_notified_spo2 = active_ep.last_notified_spo2
                    eval_hr_candidates = [
                        v
                        for v in (batch_hr_min_for_ep, batch_hr_max_for_ep, active_ep.latest_pulse)
                        if v is not None
                    ]
                    worst_hr = (
                        max(eval_hr_candidates, key=lambda v: abs(v - prev_notified_hr))
                        if eval_hr_candidates
                        else active_ep.latest_pulse
                    )
                    delta_hr = abs(worst_hr - prev_notified_hr) if worst_hr is not None else 0

                    eval_spo2 = (
                        batch_spo2_min_for_ep
                        if batch_spo2_min_for_ep is not None
                        else active_ep.latest_spo2
                    )
                    spo2_dropped = False
                    if batch_spo2_min_for_ep is not None:
                        if batch_spo2_min_for_ep <= thresholds["critical_spo2"]:
                            spo2_dropped = True
                        elif prev_notified_spo2 is None and batch_spo2_min_for_ep <= thresholds["warning_spo2"]:
                            spo2_dropped = True
                        elif prev_notified_spo2 is not None and (prev_notified_spo2 - batch_spo2_min_for_ep) >= 3:
                            spo2_dropped = True

                    is_extreme_now = any(
                        (v >= EXTREME_TACHYCARDIA_BPM or v <= CRITICAL_BRADYCARDIA_BPM)
                        for v in eval_hr_candidates
                    )
                    was_extreme = (
                        prev_notified_hr >= EXTREME_TACHYCARDIA_BPM
                        or prev_notified_hr <= CRITICAL_BRADYCARDIA_BPM
                    )
                    newly_extreme = is_extreme_now and not was_extreme

                    sent_2min = False
                    if not active_ep.initial_two_minute_update_sent and ep_elapsed_sec >= 110:
                        active_ep.initial_two_minute_update_sent = True
                        ep_base_for_2m = self._effective_episode_baseline(cycle_id, active_ep)
                        is_norm_2m = self.is_normal_reading(
                            pulse=active_ep.latest_pulse,
                            spo2=active_ep.latest_spo2,
                            baseline_pulse=ep_base_for_2m,
                            thresholds=thresholds,
                        )
                        active_ep.consecutive_normal_readings = 1 if is_norm_2m else 0
                        summary_msg = (
                            f"Сводка телеметрии через {int(ep_elapsed_sec // 60)} мин наблюдения:\n"
                            f"- Текущий пульс: {active_ep.latest_pulse} уд/мин (за эпизод: мин {active_ep.min_pulse}, макс {active_ep.max_pulse})\n"
                            f"- Исходный пульс до скачка: {active_ep.baseline_pulse} уд/мин\n"
                            f"- Сатурация SpO2: {f'{eval_spo2}%' if eval_spo2 is not None else 'не зафиксирована'}\n"
                            f"- Статус физической активности: {active_ep.workout_context.value}\n"
                        )
                        if active_ep.user_statements:
                            summary_msg += f"- Ответ пользователя: «{active_ep.user_statements[-1].text}»\n"
                        athena_2m_req = AthenaChatRequest(
                            event_type="mode2_update",
                            idempotency_key=f"mode2_2min_{active_ep.episode_id}"[:128],
                            chat_id=active_ep.emergency_chat_id,
                            episode_id=active_ep.episode_id,
                            message=summary_msg,
                        )
                        athena_2m_resp = await self._execute_with_lease_renewal(
                            cycle_id,
                            lease_owner_id,
                            lambda: self.athena_chat_service.handle_turn(
                                patient_id=active_ep.patient_id,
                                request=athena_2m_req,
                                cycle_id=cycle_id,
                                user_display_text=None,
                            ),
                        )
                        active_ep.athena_events.append(
                            Mode2AthenaEvent(
                                event_type="two_minute_summary",
                                timestamp_utc=end_iso,
                                prompt_summary=summary_msg,
                                athena_reply=athena_2m_resp.reply,
                                emergency_trigger=athena_2m_resp.emergency_trigger,
                            )
                        )
                        active_ep.last_notified_at_utc = end_iso
                        active_ep.last_notified_pulse = active_ep.latest_pulse
                        active_ep.last_notified_spo2 = eval_spo2
                        sent_2min = True

                    if (
                        not sent_2min
                        and (
                            delta_hr >= 15
                            or spo2_dropped
                            or newly_extreme
                            or (is_extreme_now and ep_elapsed_sec >= 110)
                        )
                    ):
                        det_reasons: List[str] = []
                        if delta_hr >= 15 and worst_hr is not None:
                            det_reasons.append(
                                f"изменение ЧСС на {delta_hr} уд/мин ({prev_notified_hr} -> {worst_hr} уд/мин)"
                            )
                        if spo2_dropped and eval_spo2 is not None:
                            det_reasons.append(f"падение SpO2 до {eval_spo2}%")
                        if is_extreme_now and worst_hr is not None:
                            det_reasons.append(f"экстремальный пульс {worst_hr} уд/мин")
                        update_msg = (
                            f"Значимое изменение телеметрии во время Mode 2:\n"
                            f"- Причина уведомления: {', '.join(det_reasons)}\n"
                            f"- Текущий пульс: {active_ep.latest_pulse} уд/мин "
                            f"(за эпизод: мин {active_ep.min_pulse}, макс {active_ep.max_pulse}), "
                            f"SpO2: {f'{eval_spo2}%' if eval_spo2 is not None else 'нет данных'}\n"
                            f"- Контекст тренировки: {active_ep.workout_context.value}\n"
                        )
                        sig_seq = sum(
                            1 for ev in active_ep.athena_events if ev.event_type == "significant_change"
                        ) + 1
                        athena_sig_req = AthenaChatRequest(
                            event_type="mode2_update",
                            idempotency_key=(
                                f"mode2_sig_{active_ep.episode_id}_{sig_seq}_{worst_hr or 0}_{eval_spo2 or 0}"
                            )[:128],
                            chat_id=active_ep.emergency_chat_id,
                            episode_id=active_ep.episode_id,
                            message=update_msg,
                        )
                        athena_sig_resp = await self._execute_with_lease_renewal(
                            cycle_id,
                            lease_owner_id,
                            lambda: self.athena_chat_service.handle_turn(
                                patient_id=active_ep.patient_id,
                                request=athena_sig_req,
                                cycle_id=cycle_id,
                                user_display_text=None,
                            ),
                        )
                        active_ep.athena_events.append(
                            Mode2AthenaEvent(
                                event_type="significant_change",
                                timestamp_utc=end_iso,
                                prompt_summary=update_msg,
                                athena_reply=athena_sig_resp.reply,
                                emergency_trigger=athena_sig_resp.emergency_trigger,
                            )
                        )
                        active_ep.last_notified_at_utc = end_iso
                        active_ep.last_notified_pulse = worst_hr or active_ep.latest_pulse
                        active_ep.last_notified_spo2 = eval_spo2

                self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                last_touched_ep = active_ep

            return last_touched_ep

        return await self._run_shielded_for_cycle(cycle_id, _op)

    async def process_measurement(
        self,
        cycle_id: str,
        pulse: Optional[int],
        spo2: Optional[int] = None,
        systolic: Optional[int] = None,
        diastolic: Optional[int] = None,
        source: str = "watch_sensor",
        is_simulated: bool = False,
        measured_at: Optional[datetime] = None,
        note: Optional[str] = None,
        phase: Optional[str] = None,
        session_id: Optional[str] = None,
        ingestion_mode: Optional[str] = None,
        enforce_live_freshness: bool = False,
    ) -> Optional[Mode2EpisodeRecord]:
        """
        Core operational ingestion method.
        Analyzes fresh measurement against active episode state and thresholds:
        - If no active episode and deviation detected: activates new Mode 2 episode and notifies Athena.
        - If active episode exists: records telemetry, delivers 2-minute summary, filters subsequent deltas,
          and closes upon sustained normalization.
        Protected by intra-process per-cycle asyncio.Lock and cross-process SQLite lease.
        """
        explicit_measured_at = measured_at is not None
        now_dt = measured_at or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        now_iso = now_dt.isoformat()

        has_valid_pulse = pulse is not None and 20 <= pulse <= 300
        has_valid_spo2 = spo2 is not None and 50 <= spo2 <= 100
        if not has_valid_pulse and not has_valid_spo2:
            return self.get_active_episode(cycle_id)

        norm_source = (
            (source.value if hasattr(source, "value") else str(source or "unknown"))
            .strip()
            .lower()
            or "unknown"
        )
        # Simulated / synthetic test telemetry must NEVER trigger or mutate clinical Mode 2 episodes
        if bool(is_simulated) or norm_source in SIMULATED_MEASUREMENT_SOURCES:
            return None

        # S2 Guardrail (defense-in-depth): Backfilled watch sync & historical records
        # MUST NEVER trigger or mutate live operational Mode 2 episodes.
        norm_ingestion_mode = (ingestion_mode or "").strip().lower()
        if norm_ingestion_mode in ("sync_backfill", "historical"):
            return None

        # HR-03A Gate (defense-in-depth): Never evaluate automatic Mode 2 before Consilium + ATHENA Stage 1+2
        if not self.is_monitoring_activation_permitted(cycle_id):
            return None

        if enforce_live_freshness:
            server_now = self._now_utc()
            if server_now.tzinfo is None:
                server_now = server_now.replace(tzinfo=timezone.utc)
            if (server_now - now_dt).total_seconds() > settings.mode2_live_max_staleness_seconds:
                return None
            cycle = self.cycle_repo.get(cycle_id)
            if cycle is None or cycle.status != "active":
                return None

        async def _op(lease_owner_id: str) -> Optional[Mode2EpisodeRecord]:
            return await self._process_measurement_locked(
                lease_owner_id=lease_owner_id,
                cycle_id=cycle_id,
                pulse=pulse,
                spo2=spo2,
                systolic=systolic,
                diastolic=diastolic,
                source=norm_source,
                is_simulated=False,
                now_dt=now_dt,
                now_iso=now_iso,
                explicit_measured_at=explicit_measured_at,
                note=note,
                phase=phase,
                session_id=session_id,
            )

        return await self._run_shielded_for_cycle(cycle_id, _op)

    async def _process_measurement_locked(
        self,
        *,
        lease_owner_id: str,
        cycle_id: str,
        pulse: Optional[int],
        spo2: Optional[int],
        systolic: Optional[int],
        diastolic: Optional[int],
        source: str,
        is_simulated: bool,
        now_dt: datetime,
        now_iso: str,
        explicit_measured_at: bool,
        note: Optional[str],
        phase: Optional[str],
        session_id: Optional[str],
    ) -> Optional[Mode2EpisodeRecord]:
        thresholds = self.resolve_thresholds(cycle_id)
        active_ep = self.get_active_episode(cycle_id)

        # P0-1: Handle live SpO2-only Watch SDK spot measurements strictly inside the cycle lock
        # WITHOUT fabricating an HR telemetry point or incrementing consecutive_normal_readings,
        # and ALWAYS alerting on first critical hypoxia (<= critical_spo2) or drop even when
        # last_notified_spo2 was previously None.
        if pulse is None or not (20 <= pulse <= 300):
            if spo2 is None or active_ep is None:
                return active_ep
            started_dt = datetime.fromisoformat(active_ep.started_at_utc)
            if started_dt.tzinfo is None:
                started_dt = started_dt.replace(tzinfo=timezone.utc)
            if (now_dt - started_dt).total_seconds() < 0:
                return active_ep

            prev_notified_spo2 = active_ep.last_notified_spo2
            active_ep.latest_spo2 = spo2
            is_critical_spo2 = spo2 <= thresholds["critical_spo2"]
            is_warning_first_spo2 = (
                prev_notified_spo2 is None and spo2 <= thresholds["warning_spo2"]
            )
            is_drop_spo2 = (
                prev_notified_spo2 is not None and (prev_notified_spo2 - spo2) >= 3
            )
            if is_critical_spo2 or is_warning_first_spo2 or is_drop_spo2:
                if active_ep.status == Mode2EpisodeStatus.PENDING_CONFIRMATION:
                    active_ep.status = Mode2EpisodeStatus.ACTIVE
                    self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                active_ep.consecutive_normal_readings = 0
                update_msg = (
                    f"Значимое изменение телеметрии во время Mode 2:\n"
                    f"- Причина уведомления: падение SpO2 до {spo2}%\n"
                    f"- Текущий пульс: {active_ep.latest_pulse} уд/мин, SpO2: {spo2}%\n"
                    f"- Контекст тренировки: {active_ep.workout_context.value}\n"
                )
                sig_seq = (
                    sum(1 for ev in active_ep.athena_events if ev.event_type == "significant_change") + 1
                )
                athena_det_request = AthenaChatRequest(
                    event_type="mode2_update",
                    idempotency_key=f"mode2_spo2_{active_ep.episode_id}_{sig_seq}_{spo2}"[:128],
                    chat_id=active_ep.emergency_chat_id,
                    episode_id=active_ep.episode_id,
                    message=update_msg,
                )
                athena_resp = await self._execute_with_lease_renewal(
                    cycle_id,
                    lease_owner_id,
                    lambda: self.athena_chat_service.handle_turn(
                        patient_id=active_ep.patient_id,
                        request=athena_det_request,
                        cycle_id=cycle_id,
                        user_display_text=None,
                    ),
                )
                active_ep.athena_events.append(
                    Mode2AthenaEvent(
                        event_type="significant_change",
                        timestamp_utc=now_iso,
                        prompt_summary=update_msg,
                        athena_reply=athena_resp.reply,
                        emergency_trigger=athena_resp.emergency_trigger,
                    )
                )
                active_ep.last_notified_at_utc = now_iso
                active_ep.last_notified_spo2 = spo2
                active_workout_spo2 = self.get_active_workout_session(cycle_id, as_of=now_dt)
                if active_workout_spo2 is not None:
                    self._finish_workout_for_emergency_escalation(
                        cycle_id=cycle_id,
                        active_workout=active_workout_spo2,
                        completed_at=now_dt,
                    )
            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
            return active_ep

        # Check if incoming telemetry indicates transition to post-workout recovery
        if phase and any(r in phase.lower() for r in ("recovery", "recovering")):
            act_w = self.get_active_workout_session(cycle_id, as_of=now_dt)
            if act_w is not None:
                self.complete_workout_session(cycle_id, session_id=act_w.session_id, completed_at=now_dt)

        # ----------------------------------------------------------------------
        # CRASH RECOVERY: Active episode exists in SQLite but initial_alert never completed
        # (Strictly skip PENDING_CONFIRMATION, which intentionally has 0 Athena events!)
        # ----------------------------------------------------------------------
        if (
            active_ep is not None
            and active_ep.status == Mode2EpisodeStatus.ACTIVE
            and len(active_ep.athena_events) == 0
        ):
            baseline = active_ep.baseline_pulse
            reason = active_ep.trigger_reason
            active_workout = self.get_active_workout_session(cycle_id, as_of=now_dt)
            is_confirmed_workout = (
                active_ep.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT
                or active_workout is not None
            )
            is_critical = (
                pulse <= thresholds["critical_bradycardia_bpm"]
                or pulse >= thresholds["critical_tachycardia_bpm"]
                or (spo2 is not None and spo2 <= thresholds["critical_spo2"])
            )
            if not is_confirmed_workout or is_critical:
                if not active_ep.emergency_chat_id:
                    active_ep.emergency_chat_id = (
                        f"chat_{active_ep.cycle_id}_emg_{active_ep.episode_id}"[:128]
                    )
                self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                athena_alert_request = AthenaChatRequest(
                    event_type="vitals_alert",
                    idempotency_key=f"mode2_init_{active_ep.episode_id}"[:128],
                    chat_id=active_ep.emergency_chat_id,
                    episode_id=active_ep.episode_id,
                    vitals_alert=AthenaVitalsAlertContext(
                        current_pulse=pulse,
                        baseline_pulse=baseline,
                        measured_at=now_iso,
                        notes=(
                            f"CRITICAL DURING CONFIRMED WORKOUT: {reason}"
                            if is_confirmed_workout
                            else (f"{reason} (SpO2: {spo2}%" if spo2 else reason)
                        ),
                    ),
                    message=None,
                )
                athena_resp = await self._execute_with_lease_renewal(
                    cycle_id,
                    lease_owner_id,
                    lambda: self.athena_chat_service.handle_turn(
                        patient_id=active_ep.patient_id,
                        request=athena_alert_request,
                        cycle_id=cycle_id,
                        user_display_text=None,
                    ),
                )
                active_ep.athena_events.append(
                    Mode2AthenaEvent(
                        event_type="initial_alert",
                        timestamp_utc=now_iso,
                        prompt_summary=f"HR spike: {pulse} bpm (baseline {baseline} bpm). {reason}",
                        athena_reply=athena_resp.reply,
                        emergency_trigger=athena_resp.emergency_trigger,
                    )
                )
                if active_workout is not None and is_critical:
                    self.workout_repo.complete_workout(
                        session_id=active_workout.session_id,
                        workout_completed_at=now_dt,
                        physiological_end_time=None,
                    )
                    self.workout_repo.finish_data_collection(active_workout.session_id)
                    self._record_workout_completion_meta(
                        cycle_id=cycle_id,
                        session_id=active_workout.session_id,
                        reason="emergency_escalation",
                        completed_at=now_dt,
                        is_activity_end_time_verified=False,
                    )
            else:
                active_ep.athena_events.append(
                    Mode2AthenaEvent(
                        event_type="workout_continuation",
                        timestamp_utc=now_iso,
                        prompt_summary=f"Confirmed workout continued: pulse {pulse} bpm (baseline {baseline} bpm). {reason}",
                        athena_reply="[Mode 2: Confirmed workout active, continuous observation without redundant prompt]",
                        emergency_trigger=False,
                    )
                )
            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
            return active_ep

        # ----------------------------------------------------------------------
        # SCENARIO A: NO ACTIVE EPISODE
        # ----------------------------------------------------------------------
        if active_ep is None:
            display_baseline, baseline_source, eval_baseline = (
                self._resolve_authoritative_baseline_pulse(
                    cycle_id=cycle_id,
                    trigger_pulse=pulse,
                )
            )
            is_dev, reason = self.is_deviation_detected(
                pulse=pulse,
                spo2=spo2,
                baseline_pulse=eval_baseline,
                thresholds=thresholds,
            )
            if not is_dev:
                # Check if this is an idempotent retry of the measurement that just closed the latest episode
                history = self.get_episode_history(cycle_id)
                if history:
                    last_closed = history[-1]
                    if (
                        last_closed.status == Mode2EpisodeStatus.CLOSED
                        and last_closed.closed_at_utc == now_iso
                        and last_closed.telemetry_samples
                        and last_closed.telemetry_samples[-1].timestamp_utc == now_iso
                        and last_closed.telemetry_samples[-1].pulse == pulse
                        and last_closed.telemetry_samples[-1].spo2 == spo2
                    ):
                        return last_closed
                # Normal reading, standby mode
                return None

            active_workout = self.get_active_workout_session(cycle_id, as_of=now_dt)
            is_confirmed_workout = (active_workout is not None)
            is_critical = (
                pulse <= thresholds["critical_bradycardia_bpm"]
                or pulse >= thresholds["critical_tachycardia_bpm"]
                or (spo2 is not None and spo2 <= thresholds["critical_spo2"])
            )

            # S4-C Step 1 & Part 2: During an active confirmed WorkoutSession, routine ongoing
            # non-critical elevated HR readings stay silent (60s workout cadence, 0 AI calls).
            # HOWEVER, if heart rate previously normalized (>= 2 consecutive valid readings within
            # personalized resting bounds after the last confirmation) and a NEW independent
            # non-critical deviation occurs while the WorkoutSession is still active, open a
            # fresh PENDING_CONFIRMATION prompt (0 AI calls, NO Emergency Chat) so the user can
            # confirm YES (continue same WorkoutSession) or NO (finish WorkoutSession + Mode 2).
            is_workout_reconfirmation = False
            if is_confirmed_workout and not is_critical:
                normalized_since_confirm, _ = (
                    self._has_workout_normalized_since_last_confirmation(
                        cycle_id=cycle_id,
                        active_workout=active_workout,
                        thresholds=thresholds,
                        now_dt=now_dt,
                    )
                )
                if not normalized_since_confirm:
                    return None
                is_dev_reconfirm, reason_reconfirm = self.is_deviation_detected(
                    pulse=pulse,
                    spo2=spo2,
                    baseline_pulse=eval_baseline,
                    thresholds=thresholds,
                )
                if not is_dev_reconfirm:
                    return None
                reason = f"Повторное отклонение ЧСС во время тренировки после нормализации: {reason_reconfirm}"
                is_workout_reconfirmation = True

            baseline = display_baseline
            thresholds_meta = dict(thresholds)
            thresholds_meta["baseline_source"] = baseline_source
            thresholds_meta["authoritative_baseline_bpm"] = eval_baseline

            # Open a brand NEW Mode 2 Episode
            cycle = self.cycle_repo.get(cycle_id)
            patient_id = cycle.patient_id if cycle else "unknown_patient"
            episode_id = f"ep_mode2_{cycle_id}_{uuid.uuid4().hex[:12]}"

            resolved_context = (
                Mode2WorkoutContext.CONFIRMED_WORKOUT
                if (is_confirmed_workout and not is_workout_reconfirmation)
                else Mode2WorkoutContext.UNKNOWN
            )

            new_ep = Mode2EpisodeRecord(
                episode_id=episode_id,
                cycle_id=cycle_id,
                patient_id=patient_id,
                session_id=active_workout.session_id if active_workout else session_id,
                status=Mode2EpisodeStatus.ACTIVE,
                started_at_utc=now_iso,
                baseline_pulse=baseline,
                trigger_pulse=pulse,
                trigger_spo2=spo2,
                trigger_source=source,
                trigger_reason=reason,
                min_pulse=pulse,
                max_pulse=pulse,
                latest_pulse=pulse,
                latest_spo2=spo2,
                thresholds_applied=thresholds_meta,
                workout_context=resolved_context,
                telemetry_samples=[
                    Mode2TelemetryPoint(
                        timestamp_utc=now_iso,
                        pulse=pulse,
                        spo2=spo2,
                        systolic=systolic,
                        diastolic=diastolic,
                        source=source,
                        phase=phase,
                        is_simulated=is_simulated,
                        note=note,
                    )
                ],
                athena_events=[],
                last_notified_at_utc=now_iso,
                last_notified_pulse=pulse,
                last_notified_spo2=spo2,
                initial_two_minute_update_sent=False,
                consecutive_normal_readings=0,
            )

            # S4-C Step 1 & Part 2: Non-critical HR deviation (either at rest with no active
            # workout OR a repeated independent spike after normalization during an active
            # WorkoutSession) enters PENDING_CONFIRMATION (0 AI calls, NO Emergency Chat
            # created before YES/NO). Independent critical safety bounds ALWAYS escalate
            # immediately to ACTIVE Mode 2!
            if (not is_confirmed_workout or is_workout_reconfirmation) and not is_critical:
                new_ep.status = Mode2EpisodeStatus.PENDING_CONFIRMATION
                new_ep.emergency_chat_id = None
                self.save_episode(new_ep, commit=True, lease_owner_id=lease_owner_id)
                return new_ep

            # Critical vitals (at rest OR during confirmed workout): persist ACTIVE episode &
            # emergency thread BEFORE first Athena turn so all Mode 2 messages stay in one thread.
            pre_saved_report = self.save_episode(new_ep, commit=True, lease_owner_id=lease_owner_id)

            # Direct delivery to Athena (AthenaChatService)
            athena_alert_request = AthenaChatRequest(
                event_type="vitals_alert",
                idempotency_key=f"mode2_init_{new_ep.episode_id}"[:128],
                chat_id=new_ep.emergency_chat_id,
                episode_id=new_ep.episode_id,
                vitals_alert=AthenaVitalsAlertContext(
                    current_pulse=pulse,
                    baseline_pulse=baseline,
                    measured_at=now_iso,
                    notes=(
                        f"CRITICAL DURING CONFIRMED WORKOUT: {reason}"
                        if is_confirmed_workout
                        else (f"{reason} (SpO2: {spo2}%" if spo2 else reason)
                    ),
                ),
                message=None,
            )

            try:
                athena_resp = await self._execute_with_lease_renewal(
                    cycle_id,
                    lease_owner_id,
                    lambda: self.athena_chat_service.handle_turn(
                        patient_id=patient_id,
                        request=athena_alert_request,
                        cycle_id=cycle_id,
                        user_display_text=None,
                    ),
                )
            except Exception:
                # Clean rollback of brand-new unnotified episode if initial Athena call fails (e.g. Gemini 503)
                try:
                    self.db.execute(
                        delete(ModelReport).where(ModelReport.report_id == pre_saved_report.report_id)
                    )
                    self.db.commit()
                except Exception:
                    self.db.rollback()
                raise

            new_ep.athena_events.append(
                Mode2AthenaEvent(
                    event_type="initial_alert",
                    timestamp_utc=now_iso,
                    prompt_summary=f"HR spike: {pulse} bpm (baseline {baseline} bpm). {reason}",
                    athena_reply=athena_resp.reply,
                    emergency_trigger=athena_resp.emergency_trigger,
                )
            )

            # Owner Workout Lifecycle rule: critical medical escalation during an active workout
            # automatically ends the WorkoutSession while preserving all collected measurements,
            # recording completion_reason='emergency_escalation' without fabricating exercise end time.
            if active_workout is not None and is_critical:
                self.workout_repo.complete_workout(
                    session_id=active_workout.session_id,
                    workout_completed_at=now_dt,
                    physiological_end_time=None,
                )
                self.workout_repo.finish_data_collection(active_workout.session_id)
                self._record_workout_completion_meta(
                    cycle_id=cycle_id,
                    session_id=active_workout.session_id,
                    reason="emergency_escalation",
                    completed_at=now_dt,
                    is_activity_end_time_verified=False,
                )

            self.save_episode(new_ep, commit=True, lease_owner_id=lease_owner_id)
            return new_ep

        # ----------------------------------------------------------------------
        # SCENARIO B: ACTIVE EPISODE EXISTS
        # ----------------------------------------------------------------------
        # Deduplicate exact retry / duplicate delivery of an already recorded measurement
        for existing_sample in active_ep.telemetry_samples:
            if existing_sample.pulse == pulse and (
                existing_sample.spo2 == spo2
                or existing_sample.spo2 is None
                or spo2 is None
            ):
                if existing_sample.timestamp_utc == now_iso and (
                    (existing_sample.note or "") == (note or "")
                ):
                    dirty = False
                    if existing_sample.spo2 is None and spo2 is not None:
                        existing_sample.spo2 = spo2
                        active_ep.latest_spo2 = spo2
                        dirty = True
                    if (
                        existing_sample.source == "unknown"
                        and source not in ("unknown", *SIMULATED_MEASUREMENT_SOURCES)
                    ):
                        existing_sample.source = source
                        if active_ep.trigger_source == "unknown":
                            active_ep.trigger_source = source
                        dirty = True
                    if dirty:
                        self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                    return active_ep
                if not explicit_measured_at:
                    sample_dt = self._parse_iso_utc(existing_sample.timestamp_utc)
                    if (
                        sample_dt is not None
                        and abs((now_dt - sample_dt).total_seconds()) < 2.0
                        and (existing_sample.phase or None) == (phase or None)
                        and (existing_sample.note or None) == (note or None)
                    ):
                        return active_ep

        started_dt = datetime.fromisoformat(active_ep.started_at_utc)
        if started_dt.tzinfo is None:
            started_dt = started_dt.replace(tzinfo=timezone.utc)
        elapsed_sec = (now_dt - started_dt).total_seconds()

        # Guard against delayed batch delivery containing pre-episode resting measurements
        # or the slightly earlier sensor timestamp of the trigger measurement itself.
        if elapsed_sec < 0:
            if (
                len(active_ep.telemetry_samples) == 1
                and active_ep.telemetry_samples[0].pulse == pulse
                and abs(elapsed_sec) <= 120.0
            ):
                return active_ep
            return active_ep

        if (
            active_ep.status != Mode2EpisodeStatus.PENDING_CONFIRMATION
            and active_ep.workout_context == Mode2WorkoutContext.UNKNOWN
        ):
            act_w = self.get_active_workout_session(cycle_id, as_of=now_dt)
            if act_w is not None:
                active_ep.workout_context = Mode2WorkoutContext.CONFIRMED_WORKOUT
                if not active_ep.session_id:
                    active_ep.session_id = act_w.session_id

        had_no_telemetry = len(active_ep.telemetry_samples) == 0
        active_ep.telemetry_samples.append(
            Mode2TelemetryPoint(
                timestamp_utc=now_iso,
                pulse=pulse,
                spo2=spo2,
                systolic=systolic,
                diastolic=diastolic,
                source=source,
                phase=phase,
                is_simulated=is_simulated,
                note=note,
            )
        )
        if had_no_telemetry:
            active_ep.trigger_pulse = pulse
            active_ep.min_pulse = pulse
            active_ep.max_pulse = pulse
        else:
            active_ep.min_pulse = min(active_ep.min_pulse, pulse)
            active_ep.max_pulse = max(active_ep.max_pulse, pulse)
        active_ep.latest_pulse = pulse
        if spo2 is not None:
            active_ep.latest_spo2 = spo2

        # ----------------------------------------------------------------------
        # SCENARIO B0: PENDING_CONFIRMATION (awaiting YES/NO on non-critical HR deviation)
        # - 0 AI calls while waiting < 10 min and vitals remain non-critical
        # - Sustained normalization (consistent with spike_delta_bpm!) closes silently
        # - Critical vitals OR unanswered >= 10 min while still deviating escalates to ACTIVE Mode 2!
        # ----------------------------------------------------------------------
        ep_eval_baseline = self._effective_episode_baseline(cycle_id, active_ep)
        if active_ep.status == Mode2EpisodeStatus.PENDING_CONFIRMATION:
            is_normal_pending = self.is_normal_reading(
                pulse=pulse,
                spo2=spo2,
                baseline_pulse=ep_eval_baseline,
                thresholds=thresholds,
            )
            if is_normal_pending:
                active_ep.consecutive_normal_readings += 1
                if (
                    active_ep.consecutive_normal_readings >= 2
                    and active_ep.trigger_kind == "biometric_mode2"
                ):
                    active_ep.status = Mode2EpisodeStatus.CLOSED
                    active_ep.closed_at_utc = now_iso
                    active_ep.closure_initiator = "system_biometric"
                    active_ep.closure_reason = "biometric_sustained_normalization"
                    active_ep.medical_resolution_status = "biometric_normalized_not_cured"
                self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                return active_ep

            active_ep.consecutive_normal_readings = 0
            is_critical_now = (
                pulse <= thresholds["critical_bradycardia_bpm"]
                or pulse >= thresholds["critical_tachycardia_bpm"]
                or (spo2 is not None and spo2 <= thresholds["critical_spo2"])
            )
            unanswered_timed_out = (
                active_ep.workout_context == Mode2WorkoutContext.UNKNOWN
                and elapsed_sec >= 600.0
            )
            if is_critical_now or unanswered_timed_out:
                active_ep.status = Mode2EpisodeStatus.ACTIVE
                self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                esc_reason = (
                    f"CRITICAL VITALS DURING PENDING CONFIRMATION: {active_ep.trigger_reason}"
                    if is_critical_now
                    else f"UNANSWERED WORKOUT CONFIRMATION TIMEOUT (>10 min): {active_ep.trigger_reason}"
                )
                athena_esc_request = AthenaChatRequest(
                    event_type="vitals_alert",
                    idempotency_key=f"mode2_init_{active_ep.episode_id}"[:128],
                    chat_id=active_ep.emergency_chat_id,
                    episode_id=active_ep.episode_id,
                    vitals_alert=AthenaVitalsAlertContext(
                        current_pulse=pulse,
                        baseline_pulse=active_ep.baseline_pulse,
                        measured_at=now_iso,
                        notes=f"{esc_reason} (SpO2: {spo2}%)" if spo2 else esc_reason,
                    ),
                    message=None,
                )
                athena_resp = await self._execute_with_lease_renewal(
                    cycle_id,
                    lease_owner_id,
                    lambda: self.athena_chat_service.handle_turn(
                        patient_id=active_ep.patient_id,
                        request=athena_esc_request,
                        cycle_id=cycle_id,
                        user_display_text=None,
                    ),
                )
                active_ep.athena_events.append(
                    Mode2AthenaEvent(
                        event_type="initial_alert",
                        timestamp_utc=now_iso,
                        prompt_summary=f"HR escalation: {pulse} bpm (baseline {active_ep.baseline_pulse} bpm). {esc_reason}",
                        athena_reply=athena_resp.reply,
                        emergency_trigger=athena_resp.emergency_trigger,
                    )
                )
                active_ep.last_notified_at_utc = now_iso
                active_ep.last_notified_pulse = pulse
                active_ep.last_notified_spo2 = spo2
                active_workout_b0 = self.get_active_workout_session(cycle_id, as_of=now_dt)
                if active_workout_b0 is not None:
                    self._finish_workout_for_emergency_escalation(
                        cycle_id=cycle_id,
                        active_workout=active_workout_b0,
                        completed_at=now_dt,
                    )
                self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                return active_ep

            # Still non-critical and within 10-min confirmation window: continue silent observation
            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
            return active_ep

        # Check Subcase 1: Initial 2-minute summary delivery
        if not active_ep.initial_two_minute_update_sent and elapsed_sec >= 110:
            active_ep.initial_two_minute_update_sent = True
            active_ep.last_notified_at_utc = now_iso
            active_ep.last_notified_pulse = pulse
            active_ep.last_notified_spo2 = spo2

            is_normal_now = self.is_normal_reading(
                pulse=pulse,
                spo2=spo2,
                baseline_pulse=ep_eval_baseline,
                thresholds=thresholds,
            )
            active_ep.consecutive_normal_readings = 1 if is_normal_now else 0

            summary_msg = (
                f"Сводка телеметрии через {int(elapsed_sec // 60)} мин наблюдения:\n"
                f"- Текущий пульс: {pulse} уд/мин (за эпизод: мин {active_ep.min_pulse}, макс {active_ep.max_pulse})\n"
                f"- Исходный пульс до скачка: {active_ep.baseline_pulse} уд/мин\n"
                f"- Сатурация SpO2: {f'{spo2}%' if spo2 is not None else 'не зафиксирована'}\n"
                f"- Статус физической активности: {active_ep.workout_context.value}\n"
            )
            if active_ep.user_statements:
                last_user_stmt = active_ep.user_statements[-1].text
                summary_msg += f"- Ответ пользователя: «{last_user_stmt}»\n"

            athena_update_request = AthenaChatRequest(
                event_type="mode2_update",
                idempotency_key=f"mode2_2min_{active_ep.episode_id}"[:128],
                chat_id=active_ep.emergency_chat_id,
                episode_id=active_ep.episode_id,
                message=summary_msg,
            )
            athena_resp = await self._execute_with_lease_renewal(
                cycle_id,
                lease_owner_id,
                lambda: self.athena_chat_service.handle_turn(
                    patient_id=active_ep.patient_id,
                    request=athena_update_request,
                    cycle_id=cycle_id,
                    user_display_text=None,
                ),
            )

            active_ep.athena_events.append(
                Mode2AthenaEvent(
                    event_type="two_minute_summary",
                    timestamp_utc=now_iso,
                    prompt_summary=summary_msg,
                    athena_reply=athena_resp.reply,
                    emergency_trigger=athena_resp.emergency_trigger,
                )
            )

            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
            return active_ep

        # Check Subcase 2: After 2-minute summary -> Telemetry Filtering Rules
        is_normal = self.is_normal_reading(
            pulse=pulse,
            spo2=spo2,
            baseline_pulse=ep_eval_baseline,
            thresholds=thresholds,
        )

        if is_normal:
            active_ep.consecutive_normal_readings += 1
            if (
                active_ep.consecutive_normal_readings >= 2
                and active_ep.trigger_kind == "biometric_mode2"
            ):
                if self._has_prior_normalization_evaluation(active_ep):
                    # EMERGENCY-CLOSURE-01: Normalization was already evaluated and closure was safely
                    # deferred due to active danger. Do not trigger repeated P-18 calls or duplicate events.
                    self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                    return active_ep

                # Sustained normalization -> Evaluate with Emergency Athena before closing biometric Mode 2
                norm_msg = (
                    f"Стойкая нормализация показателей:\n"
                    f"- Пульс стабилизировался на уровне {pulse} уд/мин (безопасный диапазон {thresholds['min_pessimum_bpm']}–{thresholds['max_pessimum_bpm']} уд/мин).\n"
                    f"- SpO2: {f'{spo2}%' if spo2 is not None else 'в норме'}.\n"
                    f"- Завершение эпизода Mode 2 ({active_ep.episode_id}).\n"
                    f"Напомните пользователю продолжать прислушиваться к своему состоянию. "
                    f"ЗАПРЕЩЕНО заявлять о полном выздоровлении или восстановлении сердечно-сосудистой системы."
                )

                athena_norm_request = AthenaChatRequest(
                    event_type="mode2_update",
                    idempotency_key=f"mode2_norm_{active_ep.episode_id}"[:128],
                    chat_id=active_ep.emergency_chat_id,
                    episode_id=active_ep.episode_id,
                    message=norm_msg,
                )
                athena_resp = await self._execute_with_lease_renewal(
                    cycle_id,
                    lease_owner_id,
                    lambda: self.athena_chat_service.handle_turn(
                        patient_id=active_ep.patient_id,
                        request=athena_norm_request,
                        cycle_id=cycle_id,
                        user_display_text=None,
                    ),
                )

                keep_episode_open = self._athena_evaluation_confirms_active_danger(
                    cycle_id=cycle_id,
                    episode_id=active_ep.episode_id,
                    athena_resp=athena_resp,
                )
                active_ep.athena_events.append(
                    Mode2AthenaEvent(
                        event_type="sustained_normalization",
                        timestamp_utc=now_iso,
                        prompt_summary=f"Normalization to {pulse} bpm",
                        athena_reply=athena_resp.reply,
                        emergency_trigger=bool(athena_resp.emergency_trigger or keep_episode_open),
                    )
                )
                active_ep.last_notified_at_utc = now_iso
                active_ep.last_notified_pulse = pulse
                active_ep.last_notified_spo2 = spo2

                if keep_episode_open:
                    # EMERGENCY-CLOSURE-01: Active danger confirmed by Emergency Athena despite HR normalization.
                    # Keep episode ACTIVE, Emergency Chat writable, and Emergency Banner active.
                    active_ep.status = Mode2EpisodeStatus.ACTIVE
                    active_ep.closed_at_utc = None
                    active_ep.closure_initiator = None
                    active_ep.closure_reason = None
                    active_ep.medical_resolution_status = "unresolved_active"
                else:
                    active_ep.status = Mode2EpisodeStatus.CLOSED
                    active_ep.closed_at_utc = now_iso
                    active_ep.closure_initiator = "system_biometric"
                    active_ep.closure_reason = "biometric_sustained_normalization"
                    active_ep.medical_resolution_status = "biometric_normalized_not_cured"

                self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                return active_ep
            else:
                # First normal reading (or conversational emergency episode): record silently
                self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                return active_ep

        # Still outside normal range
        active_ep.consecutive_normal_readings = 0
        last_notified = active_ep.last_notified_pulse or active_ep.trigger_pulse
        delta_hr = abs(pulse - last_notified)

        spo2_dropped = False
        if spo2 is not None:
            if spo2 <= thresholds["critical_spo2"]:
                spo2_dropped = True
            elif active_ep.last_notified_spo2 is not None and (active_ep.last_notified_spo2 - spo2) >= 3:
                spo2_dropped = True

        is_extreme = (pulse >= EXTREME_TACHYCARDIA_BPM or pulse <= CRITICAL_BRADYCARDIA_BPM)
        was_extreme = (last_notified >= EXTREME_TACHYCARDIA_BPM or last_notified <= CRITICAL_BRADYCARDIA_BPM)
        newly_extreme = is_extreme and not was_extreme

        # Significant deterioration / change threshold: delta >= 15 bpm or SpO2 drop or newly extreme (or extreme after 2-min mark)
        if delta_hr >= 15 or spo2_dropped or newly_extreme or (is_extreme and elapsed_sec >= 110):
            deterioration_reason = []
            if delta_hr >= 15:
                deterioration_reason.append(f"изменение ЧСС на {delta_hr} уд/мин ({last_notified} -> {pulse} уд/мин)")
            if spo2_dropped:
                deterioration_reason.append(f"падение SpO2 до {spo2}%")
            if is_extreme:
                deterioration_reason.append(f"экстремальный пульс {pulse} уд/мин")

            update_msg = (
                f"Значимое изменение телеметрии во время Mode 2:\n"
                f"- Причина уведомления: {', '.join(deterioration_reason)}\n"
                f"- Текущий пульс: {pulse} уд/мин, SpO2: {f'{spo2}%' if spo2 is not None else 'нет данных'}\n"
                f"- Контекст тренировки: {active_ep.workout_context.value}\n"
            )

            sig_seq = sum(1 for ev in active_ep.athena_events if ev.event_type == "significant_change") + 1
            athena_det_request = AthenaChatRequest(
                event_type="mode2_update",
                idempotency_key=f"mode2_sig_{active_ep.episode_id}_{sig_seq}_{pulse}_{spo2 or 0}"[:128],
                chat_id=active_ep.emergency_chat_id,
                episode_id=active_ep.episode_id,
                message=update_msg,
            )
            athena_resp = await self._execute_with_lease_renewal(
                cycle_id,
                lease_owner_id,
                lambda: self.athena_chat_service.handle_turn(
                    patient_id=active_ep.patient_id,
                    request=athena_det_request,
                    cycle_id=cycle_id,
                    user_display_text=None,
                ),
            )

            active_ep.athena_events.append(
                Mode2AthenaEvent(
                    event_type="significant_change",
                    timestamp_utc=now_iso,
                    prompt_summary=update_msg,
                    athena_reply=athena_resp.reply,
                    emergency_trigger=athena_resp.emergency_trigger,
                )
            )

            active_ep.last_notified_at_utc = now_iso
            active_ep.last_notified_pulse = pulse
            active_ep.last_notified_spo2 = spo2

            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
            return active_ep

        # Minor fluctuation (< 15 bpm delta, no SpO2 drop): save silently without calling Gemini
        self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
        return active_ep

    async def handle_user_statement(
        self,
        cycle_id: str,
        user_text: str,
        is_workout: Optional[bool] = None,
        symptoms: Optional[str] = None,
        as_of: Optional[datetime] = None,
        idempotency_key: Optional[str] = None,
        session_id: Optional[str] = None,
        trigger_pulse: Optional[int] = None,
        baseline_pulse: Optional[int] = None,
        spo2: Optional[int] = None,
        measured_at: Optional[datetime] = None,
        source: Optional[Any] = None,
        is_simulated: Optional[bool] = None,
    ) -> Optional[Mode2EpisodeRecord]:
        """
        Records user statements verbatim with timestamp into the active Mode 2 episode.
        If no active episode exists yet (e.g., VitalsSyncQueue batch delayed or automatic
        monitoring disabled), atomically initializes the Mode 2 episode when validated
        trigger vitals satisfy clinical deviation thresholds.
        Rejects simulated or contradictory measurement provenance before creating or mutating
        any clinical Mode 2 episode or invoking Gemini.
        Resolves physical activity context ('confirmed_workout' vs 'not_working_out')
        and binds WorkoutSession `session_id`.
        Filters for dangerous symptoms (red flags). Confirmed workout does NOT cancel safety response.
        Protected by intra-process per-cycle asyncio.Lock, cross-process SQLite lease,
        lease ownership fencing, and idempotent statement deduplication.
        """
        # Fail fast on explicitly simulated or contradictory provenance before acquiring cycle lease
        explicit_source = self._validate_and_normalize_provenance_input(
            cycle_id=cycle_id,
            source=source,
            is_simulated=is_simulated,
        )

        now_dt = as_of or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        now_iso = now_dt.isoformat()

        async def _op(lease_owner_id: str) -> Optional[Mode2EpisodeRecord]:
            return await self._handle_user_statement_locked(
                lease_owner_id=lease_owner_id,
                cycle_id=cycle_id,
                user_text=user_text,
                is_workout=is_workout,
                symptoms=symptoms,
                now_dt=now_dt,
                now_iso=now_iso,
                idempotency_key=idempotency_key,
                session_id=session_id,
                trigger_pulse=trigger_pulse,
                baseline_pulse=baseline_pulse,
                spo2=spo2,
                measured_at=measured_at,
                explicit_source=explicit_source,
                is_simulated=is_simulated,
            )

        return await self._run_shielded_for_cycle(cycle_id, _op)

    async def _handle_user_statement_locked(
        self,
        *,
        lease_owner_id: str,
        cycle_id: str,
        user_text: str,
        is_workout: Optional[bool],
        symptoms: Optional[str],
        now_dt: datetime,
        now_iso: str,
        idempotency_key: Optional[str],
        session_id: Optional[str] = None,
        trigger_pulse: Optional[int] = None,
        baseline_pulse: Optional[int] = None,
        spo2: Optional[int] = None,
        measured_at: Optional[datetime] = None,
        explicit_source: Optional[str] = None,
        is_simulated: Optional[bool] = None,
    ) -> Optional[Mode2EpisodeRecord]:
        clean_idem = idempotency_key.strip() if (idempotency_key and idempotency_key.strip()) else None
        clean_session_id = session_id.strip() if (session_id and session_id.strip()) else None
        norm_text = " ".join((user_text or "").strip().lower().split())
        norm_symptoms = " ".join((symptoms or "").strip().lower().split())

        # Cross-check against HealthMeasurementRepository so an already-ingested simulated record
        # can never be converted into a real clinical episode or pollute an active episode.
        verified_trigger_source = self._verify_db_provenance_for_trigger(
            cycle_id=cycle_id,
            trigger_pulse=trigger_pulse,
            measured_at=measured_at,
            explicit_source=explicit_source,
        )

        if clean_session_id:
            existing_ws = self.workout_repo.get(clean_session_id)
            if existing_ws is not None and existing_ws.cycle_id != cycle_id:
                raise Mode2IdempotencyConflictError(
                    f"Workout session '{clean_session_id}' belongs to a different medical cycle.",
                    cycle_id=cycle_id,
                    idempotency_key=clean_idem or clean_session_id,
                )

        active_ep = self.get_active_episode(cycle_id)

        # 0. Idempotency / Conflict Check across active episode and episode history
        if clean_idem:
            search_episodes: List[Mode2EpisodeRecord] = []
            if active_ep is not None:
                search_episodes.append(active_ep)
            for hist_ep in reversed(self.get_episode_history(cycle_id)):
                if active_ep is None or hist_ep.episode_id != active_ep.episode_id:
                    search_episodes.append(hist_ep)

            for cand_ep in search_episodes:
                for stmt_idx, existing_stmt in enumerate(cand_ep.user_statements):
                    if getattr(existing_stmt, "idempotency_key", None) != clean_idem:
                        continue
                    existing_norm_text = " ".join((existing_stmt.text or "").strip().lower().split())
                    existing_norm_symptoms = " ".join((existing_stmt.symptoms or "").strip().lower().split())
                    if (
                        existing_stmt.is_workout_confirmation != is_workout
                        or existing_norm_text != norm_text
                        or existing_norm_symptoms != norm_symptoms
                    ):
                        raise Mode2IdempotencyConflictError(
                            f"Idempotency key '{clean_idem}' was already used with a different Mode 2 workout response payload.",
                            cycle_id=cycle_id,
                            idempotency_key=clean_idem,
                        )
                    existing_stmt_source = getattr(existing_stmt, "source", None)
                    if (
                        explicit_source is not None
                        and existing_stmt_source is not None
                        and existing_stmt_source != "unknown"
                        and existing_stmt_source != explicit_source
                    ):
                        raise Mode2IdempotencyConflictError(
                            f"Idempotency key '{clean_idem}' conflicts with existing statement source "
                            f"('{existing_stmt_source}' vs '{explicit_source}').",
                            cycle_id=cycle_id,
                            idempotency_key=clean_idem,
                        )
                    if (
                        trigger_pulse is not None
                        and stmt_idx == 0
                        and len(cand_ep.telemetry_samples) == 1
                        and cand_ep.trigger_pulse != int(trigger_pulse)
                    ):
                        raise Mode2IdempotencyConflictError(
                            f"Idempotency key '{clean_idem}' conflicts with existing episode trigger_pulse "
                            f"({cand_ep.trigger_pulse} vs {trigger_pulse}).",
                            cycle_id=cycle_id,
                            idempotency_key=clean_idem,
                        )
                    if (
                        any(ev.event_type == "user_statement_reply" for ev in cand_ep.athena_events)
                        or (
                            existing_stmt.is_workout_confirmation is True
                            and cand_ep.closure_reason == "confirmed_workout_transition"
                        )
                    ):
                        cand_ep._idempotent_replay = True
                        return cand_ep

        if active_ep is not None and active_ep.user_statements:
            last_stmt = active_ep.user_statements[-1]
            last_norm_text = " ".join((last_stmt.text or "").strip().lower().split())
            last_norm_symptoms = " ".join((last_stmt.symptoms or "").strip().lower().split())
            if (
                last_norm_text == norm_text
                and last_stmt.is_workout_confirmation == is_workout
                and last_norm_symptoms == norm_symptoms
                and any(
                    ev.event_type == "user_statement_reply"
                    and " ".join((ev.prompt_summary or "").strip().lower().split()) == norm_text
                    for ev in active_ep.athena_events
                )
            ):
                if clean_idem and not last_stmt.idempotency_key:
                    last_stmt.idempotency_key = clean_idem
                    self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
                active_ep._idempotent_replay = True
                return active_ep
        elif active_ep is None and not clean_idem and is_workout is True:
            # Deduplicate concurrent keyless YES submissions after the first YES cleanly closed
            # PENDING_CONFIRMATION into confirmed_workout_transition.
            hist = self.get_episode_history(cycle_id)
            if hist:
                last_ep = hist[-1]
                closed_dt = self._parse_iso_utc(last_ep.closed_at_utc) if last_ep.closed_at_utc else None
                is_recent_transition = (
                    closed_dt is not None
                    and abs((now_dt - closed_dt).total_seconds()) <= 300.0
                )
                if (
                    last_ep.closure_reason == "confirmed_workout_transition"
                    and is_recent_transition
                    and last_ep.user_statements
                ):
                    last_stmt = last_ep.user_statements[-1]
                    last_norm_text = " ".join((last_stmt.text or "").strip().lower().split())
                    last_norm_symptoms = " ".join((last_stmt.symptoms or "").strip().lower().split())
                    if (
                        last_stmt.is_workout_confirmation is True
                        and last_norm_text == norm_text
                        and last_norm_symptoms == norm_symptoms
                    ):
                        last_ep._idempotent_replay = True
                        return last_ep

        # 0a. P0-2: Enforce strict episode-binding & 10-minute expiry for canonical `wc_{episode_id}` requests
        # so an expired/stale confirmation from an older episode can NEVER contaminate a newer episode.
        if clean_idem and clean_idem.startswith("wc_"):
            target_ep_id = clean_idem[3:].strip()
            if not target_ep_id:
                raise Mode2TriggerValidationError(
                    "Invalid workout confirmation request_id.",
                    cycle_id=cycle_id,
                    code="mode2_invalid_workout_confirmation",
                )
            if active_ep is None or active_ep.episode_id != target_ep_id:
                raise Mode2IdempotencyConflictError(
                    f"Workout confirmation '{clean_idem}' targets episode '{target_ep_id}', "
                    f"which is no longer the active episode for cycle '{cycle_id}'.",
                    cycle_id=cycle_id,
                    idempotency_key=clean_idem,
                )
            if active_ep.workout_context == Mode2WorkoutContext.UNKNOWN:
                ep_started = self._parse_iso_utc(active_ep.started_at_utc)
                if ep_started is not None and now_dt >= ep_started + timedelta(minutes=10):
                    raise Mode2TriggerValidationError(
                        f"Workout confirmation '{clean_idem}' expired at {(ep_started + timedelta(minutes=10)).isoformat()}.",
                        cycle_id=cycle_id,
                        code="mode2_workout_confirmation_expired",
                    )

        # 0b. If no active episode exists yet, atomically initialize one if valid trigger context exists
        was_newly_created_ep = active_ep is None
        if active_ep is None:
            thresholds = self.resolve_thresholds(cycle_id)
            cycle = self.cycle_repo.get(cycle_id)
            sample_dt = now_dt
            if measured_at is not None:
                sample_dt = (
                    measured_at.replace(tzinfo=timezone.utc)
                    if measured_at.tzinfo is None
                    else measured_at.astimezone(timezone.utc)
                )
                if sample_dt > now_dt + timedelta(minutes=5):
                    raise Mode2TriggerValidationError(
                        f"Measurement timestamp '{sample_dt.isoformat()}' is in the future.",
                        cycle_id=cycle_id,
                        code="mode2_invalid_timestamp",
                    )

            candidate_pulse: Optional[int] = int(trigger_pulse) if trigger_pulse is not None else None
            candidate_spo2: Optional[int] = int(spo2) if spo2 is not None else None
            trigger_source = verified_trigger_source

            if candidate_pulse is None:
                unprocessed_m = self._find_unprocessed_deviating_measurement(cycle_id, thresholds)
                if unprocessed_m is None:
                    # Check if the only unprocessed deviating measurement in DB is a simulated one
                    sim_m = self._find_unprocessed_deviating_measurement(
                        cycle_id,
                        thresholds,
                        include_simulated=True,
                    )
                    if sim_m is not None and not sim_m.is_medically_admissible:
                        raise Mode2TriggerValidationError(
                            f"Latest unprocessed deviating measurement in cycle '{cycle_id}' is simulated "
                            f"(source='{sim_m.source}', is_simulated={bool(sim_m.is_simulated)}) and cannot "
                            "initiate a clinical Mode 2 episode.",
                            cycle_id=cycle_id,
                            code="mode2_simulated_measurement_not_allowed",
                            extra_detail={
                                "source": sim_m.source or "simulated",
                                "is_simulated": True,
                            },
                        )
                    return None
                candidate_pulse = int(unprocessed_m.pulse)
                if candidate_spo2 is None and unprocessed_m.spo2 is not None:
                    candidate_spo2 = int(unprocessed_m.spo2)
                if measured_at is None and unprocessed_m.measured_at is not None:
                    m_dt = unprocessed_m.measured_at
                    sample_dt = m_dt.replace(tzinfo=timezone.utc) if m_dt.tzinfo is None else m_dt.astimezone(timezone.utc)
                db_src = (unprocessed_m.source or "unknown").strip().lower() or "unknown"
                trigger_source = explicit_source if explicit_source is not None else db_src

            resolved_baseline, resolved_baseline_source, eval_baseline = (
                self._resolve_authoritative_baseline_pulse(
                    cycle_id=cycle_id,
                    trigger_pulse=candidate_pulse,
                    client_baseline_pulse=baseline_pulse,
                )
            )
            is_dev, reason = self.is_deviation_detected(
                pulse=candidate_pulse,
                spo2=candidate_spo2,
                baseline_pulse=eval_baseline,
                thresholds=thresholds,
            )
            if not is_dev:
                if trigger_pulse is not None:
                    raise Mode2TriggerValidationError(
                        f"Provided trigger metrics (pulse={candidate_pulse} bpm, spo2={candidate_spo2}, "
                        f"baseline={resolved_baseline} bpm) do not meet Mode 2 clinical deviation thresholds.",
                        cycle_id=cycle_id,
                        code="mode2_trigger_not_deviated",
                    )
                return None

            lazy_combined = f"{user_text} {symptoms or ''}".lower()
            lazy_has_red_flags = any(rf in lazy_combined for rf in RED_FLAG_KEYWORDS)

            # Step 2 Authoritative Source of Truth: if this exact pulse event (same trigger_pulse
            # & measured_at within 15s) was ALREADY resolved on another surface (even if a stale
            # surface submits a different/fallback idempotency_key after PENDING_CONFIRMATION closed),
            # NEVER flip YES <-> NO, NEVER open a conflicting Emergency Episode/Chat, and keep
            # WorkoutSession authoritative (unless patient explicitly reports a new red-flag symptom).
            if not lazy_has_red_flags and candidate_pulse is not None:
                for prev_ep in reversed(self.get_episode_history(cycle_id)):
                    if prev_ep.workout_context not in (
                        Mode2WorkoutContext.CONFIRMED_WORKOUT,
                        Mode2WorkoutContext.NOT_WORKING_OUT,
                    ):
                        continue
                    prev_started = self._parse_iso_utc(prev_ep.started_at_utc)
                    if prev_started is None:
                        continue
                    if (
                        abs((sample_dt - prev_started).total_seconds()) <= 15.0
                        and int(prev_ep.trigger_pulse) == int(candidate_pulse)
                    ):
                        prev_is_workout = prev_ep.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT
                        if is_workout is not None and bool(is_workout) != prev_is_workout:
                            raise Mode2IdempotencyConflictError(
                                f"Workout confirmation for pulse event ({candidate_pulse} bpm at {sample_dt.isoformat()}) "
                                f"was already resolved as {'YES (workout)' if prev_is_workout else 'NO (at rest)'} "
                                f"in episode '{prev_ep.episode_id}'; conflicting answer rejected.",
                                cycle_id=cycle_id,
                                idempotency_key=clean_idem or f"wc_{prev_ep.episode_id}",
                            )
                        prev_ep._idempotent_replay = True
                        return prev_ep

            patient_id = cycle.patient_id if cycle else "unknown_patient"
            episode_id = f"ep_mode2_{cycle_id}_{uuid.uuid4().hex[:12]}"
            sample_iso = sample_dt.isoformat()
            active_workout = self.get_active_workout_session(cycle_id, as_of=now_dt)
            initial_session_id = clean_session_id or (active_workout.session_id if active_workout else None)
            initial_phase = "workout" if is_workout is True else "standby"

            initial_ep_status = Mode2EpisodeStatus.ACTIVE
            lazy_is_critical = (
                candidate_pulse <= thresholds["critical_bradycardia_bpm"]
                or candidate_pulse >= thresholds["critical_tachycardia_bpm"]
                or (candidate_spo2 is not None and candidate_spo2 <= thresholds["critical_spo2"])
            )
            if (
                (is_workout is True or any(kw in user_text.lower() for kw in WORKOUT_AFFIRMATIVE_KEYWORDS))
                and not lazy_is_critical
                and not lazy_has_red_flags
            ):
                initial_ep_status = Mode2EpisodeStatus.PENDING_CONFIRMATION

            lazy_thresholds_meta = dict(thresholds)
            lazy_thresholds_meta["baseline_source"] = resolved_baseline_source
            lazy_thresholds_meta["authoritative_baseline_bpm"] = eval_baseline

            active_ep = Mode2EpisodeRecord(
                episode_id=episode_id,
                cycle_id=cycle_id,
                patient_id=patient_id,
                session_id=initial_session_id,
                status=initial_ep_status,
                started_at_utc=sample_iso,
                baseline_pulse=resolved_baseline,
                trigger_pulse=candidate_pulse,
                trigger_spo2=candidate_spo2,
                trigger_source=trigger_source,
                trigger_reason=reason,
                min_pulse=candidate_pulse,
                max_pulse=candidate_pulse,
                latest_pulse=candidate_pulse,
                latest_spo2=candidate_spo2,
                thresholds_applied=lazy_thresholds_meta,
                workout_context=(
                    Mode2WorkoutContext.CONFIRMED_WORKOUT
                    if is_workout is True
                    else (
                        Mode2WorkoutContext.NOT_WORKING_OUT
                        if is_workout is False
                        else Mode2WorkoutContext.UNKNOWN
                    )
                ),
                telemetry_samples=[
                    Mode2TelemetryPoint(
                        timestamp_utc=sample_iso,
                        pulse=candidate_pulse,
                        spo2=candidate_spo2,
                        source=trigger_source,
                        phase=initial_phase,
                        is_simulated=False,
                    )
                ],
                athena_events=[],
                last_notified_at_utc=now_iso,
                last_notified_pulse=candidate_pulse,
                last_notified_spo2=candidate_spo2,
                initial_two_minute_update_sent=False,
                consecutive_normal_readings=0,
            )
        else:
            if clean_session_id and not active_ep.session_id:
                active_ep.session_id = clean_session_id
            if (
                explicit_source is not None
                and active_ep.trigger_source == "unknown"
                and explicit_source not in ("unknown", *SIMULATED_MEASUREMENT_SOURCES)
            ):
                active_ep.trigger_source = explicit_source
                if len(active_ep.telemetry_samples) == 1 and active_ep.telemetry_samples[0].source == "unknown":
                    active_ep.telemetry_samples[0].source = explicit_source
            if trigger_pulse is not None:
                tp = int(trigger_pulse)
                active_ep.min_pulse = min(active_ep.min_pulse, tp)
                active_ep.max_pulse = max(active_ep.max_pulse, tp)
            if spo2 is not None and active_ep.latest_spo2 is None:
                active_ep.latest_spo2 = int(spo2)

        # 1. Store statement verbatim
        active_ep.user_statements.append(
            Mode2UserStatement(
                text=user_text,
                timestamp_utc=now_iso,
                is_workout_confirmation=is_workout,
                symptoms=symptoms,
                idempotency_key=clean_idem,
                source=verified_trigger_source,
                is_simulated=False,
            )
        )

        # 2. Resolve workout context
        lower_text = user_text.lower()
        anomaly_dt = self._parse_iso_utc(active_ep.started_at_utc) or now_dt
        if is_workout is True:
            active_ep.workout_context = Mode2WorkoutContext.CONFIRMED_WORKOUT
            existing_active_workout = self.get_active_workout_session(cycle_id, as_of=now_dt)
            if existing_active_workout is not None:
                # Part 2 repeated YES: preserve original active WorkoutSession unconditionally
                # (same session_id, same start/confirmed time, no duplicate session created).
                act_w = existing_active_workout
            else:
                act_w = self._ensure_active_workout_session(
                    cycle_id=cycle_id,
                    confirmed_at=now_dt,
                    session_id=clean_session_id or active_ep.session_id,
                    anomaly_detected_at=anomaly_dt,
                )
            active_ep.session_id = act_w.session_id
        elif is_workout is False:
            active_ep.workout_context = Mode2WorkoutContext.NOT_WORKING_OUT
        else:
            if any(kw in lower_text for kw in WORKOUT_NEGATIVE_KEYWORDS):
                active_ep.workout_context = Mode2WorkoutContext.NOT_WORKING_OUT
            elif any(kw in lower_text for kw in WORKOUT_AFFIRMATIVE_KEYWORDS):
                active_ep.workout_context = Mode2WorkoutContext.CONFIRMED_WORKOUT
                existing_active_workout = self.get_active_workout_session(cycle_id, as_of=now_dt)
                if existing_active_workout is not None:
                    act_w = existing_active_workout
                else:
                    act_w = self._ensure_active_workout_session(
                        cycle_id=cycle_id,
                        confirmed_at=now_dt,
                        session_id=clean_session_id or active_ep.session_id,
                        anomaly_detected_at=anomaly_dt,
                    )
                active_ep.session_id = act_w.session_id

        # Check if user statement signals workout completion
        if any(kw in lower_text for kw in WORKOUT_FINISH_KEYWORDS):
            self.complete_workout_session(
                cycle_id=cycle_id,
                session_id=clean_session_id or active_ep.session_id,
                completed_at=now_dt,
            )

        # 3. Detect dangerous symptoms / red flags & existing critical vitals
        combined_text = f"{user_text} {symptoms or ''}".lower()
        has_red_flags = any(rf in combined_text for rf in RED_FLAG_KEYWORDS)
        thresholds_for_reply = self.resolve_thresholds(cycle_id)
        is_extreme_vitals = (
            active_ep.latest_pulse >= EXTREME_TACHYCARDIA_BPM
            or active_ep.latest_pulse <= CRITICAL_BRADYCARDIA_BPM
            or (active_ep.latest_spo2 is not None and active_ep.latest_spo2 <= CRITICAL_SPO2)
        )
        is_critical_vitals = (
            active_ep.latest_pulse <= thresholds_for_reply["critical_bradycardia_bpm"]
            or active_ep.latest_pulse >= thresholds_for_reply["critical_tachycardia_bpm"]
            or (
                active_ep.latest_spo2 is not None
                and active_ep.latest_spo2 <= thresholds_for_reply["critical_spo2"]
            )
        )
        has_active_independent_emergency = (
            not was_newly_created_ep
            and active_ep.status == Mode2EpisodeStatus.ACTIVE
            and active_ep.emergency_chat_id is not None
        )

        # S4-C Step 1: Approved product logic for non-critical YES (confirmed workout):
        # Activate WorkoutSession, close pending confirmation cleanly with 0 AI calls & NO Emergency Chat,
        # while NEVER closing an already-active independent Emergency Episode and NEVER suppressing
        # red-flag symptoms or critical/extreme vitals!
        if (
            active_ep.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT
            and not has_active_independent_emergency
            and not has_red_flags
            and not is_extreme_vitals
            and not is_critical_vitals
        ):
            active_ep.status = Mode2EpisodeStatus.CLOSED
            active_ep.closed_at_utc = now_iso
            active_ep.closure_initiator = "patient"
            active_ep.closure_reason = "confirmed_workout_transition"
            active_ep.medical_resolution_status = "confirmed_workout_no_emergency"
            active_ep.emergency_chat_id = None
            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
            return active_ep

        # Escalate PENDING_CONFIRMATION -> ACTIVE (NO, red flags, or critical vitals)
        was_promoted_from_pending = active_ep.status == Mode2EpisodeStatus.PENDING_CONFIRMATION
        if was_promoted_from_pending:
            active_ep.status = Mode2EpisodeStatus.ACTIVE

        # 4. Formulate Athena instruction
        prompt_lines = [
            f"Ответ пользователя в режиме мониторинга пульса (Mode 2):\n«{user_text}»\n",
            f"- Зафиксированный контекст тренировки: {active_ep.workout_context.value}",
            f"- Текущий пульс: {active_ep.latest_pulse} уд/мин (пик: {active_ep.max_pulse} уд/мин, исходный: {active_ep.baseline_pulse} уд/мин)",
            f"- SpO2: {f'{active_ep.latest_spo2}%' if active_ep.latest_spo2 is not None else 'нет данных'}",
        ]

        if has_red_flags or is_extreme_vitals:
            prompt_lines.append(
                "\nТРЕВОЖНЫЙ СИГНАЛ: Пользователь сообщил об опасных симптомах или показатели критические! "
                "Подтверждённая тренировка НЕ отменяет экстренную реакцию. "
                "Немедленно рекомендуйте прекратить любую физическую нагрузку, сесть, обеспечить доступ воздуха "
                "и при нарастании симптомов вызвать скорую медицинскую помощь (112). "
                "Не ставьте диагнозов и не назначайте лекарств. "
                "Если упоминалась скорая, ЗАПРЕЩЕНО заявлять о прибытии помощи без подтверждения от пользователя."
            )
        elif active_ep.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT:
            prompt_lines.append(
                "\nТренировка подтверждена пользователем, критических симптомов не заявлено. "
                "Поддержите, порекомендуйте следить за темпом и водным балансом, плавно снизить интенсивность, "
                "если пульс не снижается. Напомните, что вы продолжаете фоновый мониторинг."
            )
        else:
            prompt_lines.append(
                "\nПользователь не тренируется. Помогите заземлиться, успокоиться, сесть удобно и подышать. "
                "Уточните, как меняется самочувствие."
            )

        full_prompt = "\n".join(prompt_lines)

        stmt_seq = len(active_ep.user_statements)
        stmt_hash = hashlib.sha256(
            f"{norm_text}|{is_workout}|{norm_symptoms}".encode("utf-8")
        ).hexdigest()[:16]
        turn_idem_key = (
            clean_idem or f"mode2_stmt_{active_ep.episode_id}_{stmt_seq}_{stmt_hash}"
        )[:128]

        # Persist brand-new lazy episode OR promoted PENDING_CONFIRMATION & emergency thread BEFORE Athena turn
        # (prevents thread-split and guarantees chat_id exists in DB before handle_turn).
        pre_saved_stmt_report = (
            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
            if (was_newly_created_ep or was_promoted_from_pending)
            else None
        )

        athena_request = AthenaChatRequest(
            event_type="mode2_update",
            idempotency_key=turn_idem_key,
            chat_id=active_ep.emergency_chat_id,
            episode_id=active_ep.episode_id,
            message=full_prompt,
        )

        # Keep strictly the patient's own confirmed text in sender="user" (zero internal LLM instructions)
        clean_patient_display = user_text.strip()
        if symptoms and symptoms.strip() and symptoms.strip().lower() not in clean_patient_display.lower():
            clean_patient_display = f"{clean_patient_display} ({symptoms.strip()})"

        try:
            athena_resp = await self._execute_with_lease_renewal(
                cycle_id,
                lease_owner_id,
                lambda: self.athena_chat_service.handle_turn(
                    patient_id=active_ep.patient_id,
                    request=athena_request,
                    cycle_id=cycle_id,
                    user_display_text=clean_patient_display,
                ),
            )
        except Exception:
            if pre_saved_stmt_report is not None:
                try:
                    self.db.execute(
                        delete(ModelReport).where(ModelReport.report_id == pre_saved_stmt_report.report_id)
                    )
                    self.db.commit()
                except Exception:
                    self.db.rollback()
            raise

        active_ep.athena_events.append(
            Mode2AthenaEvent(
                event_type="user_statement_reply",
                timestamp_utc=now_iso,
                prompt_summary=user_text,
                athena_reply=athena_resp.reply,
                emergency_trigger=athena_resp.emergency_trigger,
            )
        )

        # Part 2: On repeated NO (or explicit red-flag symptoms during an active WorkoutSession),
        # cleanly complete the active WorkoutSession preserving all collected workout measurements
        # (`reason="emergency_escalation"`, `physiological_end_time=None`, unverified end time)
        # so Mode 2 immediately takes priority (30s + SpO2) and WorkoutSessionModal closes.
        if (
            active_ep.workout_context == Mode2WorkoutContext.NOT_WORKING_OUT
            or has_red_flags
        ):
            active_workout_to_close = self.get_active_workout_session(cycle_id, as_of=now_dt)
            if active_workout_to_close is not None:
                self._finish_workout_for_emergency_escalation(
                    cycle_id=cycle_id,
                    active_workout=active_workout_to_close,
                    completed_at=now_dt,
                )

        self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
        return active_ep

    def record_user_statement_sync(
        self,
        cycle_id: str,
        user_text: str,
        as_of: Optional[datetime] = None,
    ) -> Optional[Mode2EpisodeRecord]:
        """
        Synchronous helper to record a user statement into an active Mode 2 episode
        when chat turns occur through AthenaChatService.
        """
        if any((user_text or "").startswith(prefix) for prefix in INTERNAL_MODE2_PROMPT_PREFIXES):
            return self.get_active_episode(cycle_id)

        active_ep = self.get_active_episode(cycle_id)
        if active_ep is None:
            return None

        now_dt = as_of or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        now_iso = now_dt.isoformat()

        active_ep.user_statements.append(
            Mode2UserStatement(
                text=user_text,
                timestamp_utc=now_iso,
            )
        )

        lower = user_text.lower()
        if any(kw in lower for kw in WORKOUT_NEGATIVE_KEYWORDS):
            active_ep.workout_context = Mode2WorkoutContext.NOT_WORKING_OUT
        elif any(kw in lower for kw in WORKOUT_AFFIRMATIVE_KEYWORDS):
            active_ep.workout_context = Mode2WorkoutContext.CONFIRMED_WORKOUT
            act_w = self._ensure_active_workout_session(
                cycle_id=cycle_id,
                confirmed_at=now_dt,
                session_id=active_ep.session_id,
            )
            if not active_ep.session_id:
                active_ep.session_id = act_w.session_id

        if any(kw in lower for kw in WORKOUT_FINISH_KEYWORDS):
            self.complete_workout_session(cycle_id=cycle_id, completed_at=now_dt)

        self.save_episode(active_ep, commit=True)
        return active_ep

    def has_active_episode(self, cycle_id: str) -> bool:
        """Checks if a Mode 2 episode is currently active for the cycle."""
        return self.get_active_episode(cycle_id) is not None

    def close_episode(
        self,
        cycle_id: str,
        reason: str = "manual_closure",
        commit: bool = True,
    ) -> Optional[Mode2EpisodeRecord]:
        """Manually closes the active Mode 2 episode if one exists."""
        active_ep = self.get_active_episode(cycle_id)
        if active_ep is None:
            return None

        now_iso = self._now_utc().isoformat()
        active_ep.status = Mode2EpisodeStatus.CLOSED
        active_ep.closed_at_utc = now_iso
        active_ep.closure_reason = reason
        if not active_ep.closure_initiator:
            active_ep.closure_initiator = "patient" if "patient" in reason else "manual"
        if active_ep.medical_resolution_status == "unresolved_active":
            active_ep.medical_resolution_status = (
                "patient_exited_unresolved"
                if active_ep.closure_initiator == "patient"
                else "uncertain_requires_followup"
            )
        self.save_episode(active_ep, commit=commit)
        return active_ep

    def close_open_monitoring_state_for_cycle_transition(
        self,
        *,
        cycle_id: str,
        closed_at: Optional[datetime] = None,
        reason: str = "neo_cycle_transition",
        commit: bool = False,
    ) -> Dict[str, Any]:
        """
        HR-03A Atomic Cycle-Transition Closure (G-08):
        Cleanly closes any open WorkoutSession (`active` or `recovering`) and any open
        Mode2Episode (`PENDING_CONFIRMATION` or `ACTIVE`) belonging to `cycle_id` inside
        the caller's transaction (`commit=False` for `NeoCycleService.start_neo_reassessment`).
        Never deletes historical medical rows.
        """
        now_dt = closed_at or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)

        closed_workout_ids: List[str] = []
        for ws in self.workout_repo.list_by_cycle(cycle_id):
            if ws.status in ("active", "recovering"):
                if ws.workout_completed_at is None:
                    ws.workout_completed_at = now_dt
                self.workout_repo.finish_data_collection(ws.session_id, commit=commit)
                self._record_workout_completion_meta(
                    cycle_id=cycle_id,
                    session_id=ws.session_id,
                    reason=reason,
                    completed_at=now_dt,
                    is_activity_end_time_verified=False,
                    commit=commit,
                )
                closed_workout_ids.append(ws.session_id)

        closed_ep = self.close_episode(cycle_id, reason=reason, commit=commit)
        return {
            "closed_workout_session_ids": closed_workout_ids,
            "closed_episode_id": closed_ep.episode_id if closed_ep is not None else None,
        }

    def build_wellness_summary(self, episode: Mode2EpisodeRecord) -> Any:
        """
        Transforms a Mode 2 episode record into a structured Mode2EpisodeWellnessSummary
        strictly separating:
        1. Objective measurements
        2. User statements & confirmed facts
        3. Model interpretations & Athena events
        """
        from app.schemas.wellness import (
            Mode2EpisodeWellnessSummary,
            Mode2ModelContext,
            Mode2ObjectiveMetrics,
            Mode2UserFacts,
        )

        # 1. Objective measurements
        pulse_dyn = [
            {
                "timestamp_utc": p.timestamp_utc,
                "pulse": p.pulse,
                "phase": p.phase or "monitoring",
            }
            for p in episode.telemetry_samples
        ]

        spo2_history: List[Dict[str, Any]] = []
        if episode.trigger_spo2 is not None:
            spo2_history.append({
                "timestamp_utc": episode.started_at_utc,
                "spo2": episode.trigger_spo2,
            })
        for p in episode.telemetry_samples:
            if p.spo2 is not None:
                if not any(h["timestamp_utc"] == p.timestamp_utc for h in spo2_history):
                    spo2_history.append({
                        "timestamp_utc": p.timestamp_utc,
                        "spo2": p.spo2,
                    })

        spo2_vals = [h["spo2"] for h in spo2_history]
        spo2_min = min(spo2_vals) if spo2_vals else None
        spo2_max = max(spo2_vals) if spo2_vals else None

        started_dt = datetime.fromisoformat(episode.started_at_utc)
        if started_dt.tzinfo is None:
            started_dt = started_dt.replace(tzinfo=timezone.utc)

        if episode.closed_at_utc:
            end_obs_dt = datetime.fromisoformat(episode.closed_at_utc)
            if end_obs_dt.tzinfo is None:
                end_obs_dt = end_obs_dt.replace(tzinfo=timezone.utc)
        elif episode.telemetry_samples:
            last_ts = datetime.fromisoformat(episode.telemetry_samples[-1].timestamp_utc)
            end_obs_dt = last_ts if last_ts.tzinfo is not None else last_ts.replace(tzinfo=timezone.utc)
        else:
            end_obs_dt = started_dt

        duration_mins = max(round((end_obs_dt - started_dt).total_seconds() / 60.0, 1), 0.0)

        # Telemetry gaps detection
        gaps: List[str] = []
        if len(episode.telemetry_samples) >= 2:
            sorted_samples = sorted(
                episode.telemetry_samples,
                key=lambda s: datetime.fromisoformat(s.timestamp_utc),
            )
            for i in range(len(sorted_samples) - 1):
                t1 = datetime.fromisoformat(sorted_samples[i].timestamp_utc)
                t2 = datetime.fromisoformat(sorted_samples[i + 1].timestamp_utc)
                delta_m = (t2 - t1).total_seconds() / 60.0
                phase_i = sorted_samples[i].phase or ""
                phase_next = sorted_samples[i + 1].phase or ""
                if "recovery_10_50" in phase_i or "recovery_10_50" in phase_next:
                    gap_threshold = 7.0
                elif "recovery_0_10" in phase_i or "recovery_0_10" in phase_next:
                    gap_threshold = 4.0
                elif phase_i == "workout":
                    gap_threshold = 3.0
                elif episode.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT and not phase_i:
                    gap_threshold = 3.0
                else:
                    gap_threshold = 12.0
                if delta_m > gap_threshold:
                    gaps.append(
                        f"Пробел {round(delta_m, 1)} мин между {sorted_samples[i].timestamp_utc} и {sorted_samples[i+1].timestamp_utc}"
                    )

        obj_metrics = Mode2ObjectiveMetrics(
            min_pulse=episode.min_pulse,
            max_pulse=episode.max_pulse,
            trigger_pulse=episode.trigger_pulse,
            baseline_pulse=episode.baseline_pulse,
            pulse_dynamics=pulse_dyn,
            spo2_min=spo2_min,
            spo2_max=spo2_max,
            spo2_history=spo2_history,
            duration_minutes=duration_mins,
            telemetry_samples_count=len(episode.telemetry_samples),
            telemetry_gaps=gaps,
        )

        # 2. User statements & confirmed facts
        user_stmts = [s.text for s in episode.user_statements]
        symptoms_found: List[str] = []
        for s in episode.user_statements:
            s_low = f"{s.text} {s.symptoms or ''}".lower()
            for kw in RED_FLAG_KEYWORDS:
                if kw in s_low and kw not in symptoms_found:
                    symptoms_found.append(kw)
            if s.symptoms:
                for raw_sym in str(s.symptoms).split(","):
                    clean_sym = raw_sym.strip()
                    if clean_sym and clean_sym not in symptoms_found:
                        symptoms_found.append(clean_sym)

        user_facts = Mode2UserFacts(
            workout_context=episode.workout_context.value,
            user_statements=user_stmts,
            confirmed_symptoms=symptoms_found,
        )

        # 3. Model interpretations & context
        changes: List[str] = []
        for ev in episode.athena_events:
            changes.append(f"[{ev.event_type}] {ev.prompt_summary}")

        is_biometric_normalized = False
        if episode.status == Mode2EpisodeStatus.CLOSED and episode.closed_at_utc:
            if episode.medical_resolution_status == "not_medically_assessed_test":
                changes.append(
                    f"[closed] Завершение тестовой сессии Manual SOS "
                    f"(причина: {episode.closure_reason or 'test_only_user_confirmed'}, "
                    f"клинический статус: {episode.medical_resolution_status})"
                )
                is_biometric_normalized = False
                notes_str = (
                    "Тестовый запуск Manual SOS закрыт без медицинской оценки "
                    "(not_medically_assessed_test; не является медицинским выздоровлением или нормализацией биометрии)"
                )
            elif episode.medical_resolution_status == "confirmed_workout_no_emergency":
                changes.append(
                    f"[closed] Подтверждённая тренировка без экстренного эпизода "
                    f"(пульс {episode.latest_pulse} уд/мин)"
                )
                is_biometric_normalized = False
                notes_str = "Подтверждённая физическая активность; переведено в штатный режим тренировки без открытия Emergency Chat"
            elif (
                episode.trigger_kind in ("conversational_emergency", "manual_sos")
                or episode.closure_initiator == "patient"
                or episode.medical_resolution_status == "patient_exited_unresolved"
            ):
                changes.append(
                    f"[closed] Завершение экстренного диалога "
                    f"(причина: {episode.closure_reason or 'patient_initiated_exit'}, "
                    f"клинический статус: {episode.medical_resolution_status})"
                )
                is_biometric_normalized = False
                notes_str = (
                    "Экстренный диалог завершён по инициативе пациента (медицинское разрешение симптомов не подтверждено)"
                    if episode.medical_resolution_status == "patient_exited_unresolved"
                    else f"Экстренный диалог закрыт (статус: {episode.medical_resolution_status})"
                )
            else:
                changes.append(f"[closed] Завершение эпизода (нормализация ЧСС: {episode.latest_pulse} уд/мин)")
                is_biometric_normalized = True
                notes_str = "Эпизод завершён со стойкой нормализацией"
        else:
            is_biometric_normalized = False
            notes_str = (
                "Разговорный экстренный эпизод активен"
                if episode.trigger_kind == "conversational_emergency"
                else (
                    "Экстренная сессия Manual SOS активна"
                    if episode.trigger_kind == "manual_sos"
                    else "Эпизод активен"
                )
            )

        model_ctx = Mode2ModelContext(
            athena_events_count=len(episode.athena_events),
            significant_changes=changes,
            is_normalized=is_biometric_normalized,
            model_notes=notes_str,
        )

        return Mode2EpisodeWellnessSummary(
            episode_id=episode.episode_id,
            started_at_utc=episode.started_at_utc,
            closed_at_utc=episode.closed_at_utc,
            event_type=episode.trigger_reason,
            measurement_source=episode.trigger_source,
            objective_metrics=obj_metrics,
            user_facts=user_facts,
            model_context=model_ctx,
        )

    def get_wellness_episodes_for_window(
        self,
        cycle_id: str,
        start_dt: datetime,
        end_dt: datetime,
    ) -> List[Any]:
        """
        Retrieves Mode 2 episodes that occurred or were active during [start_dt, end_dt).
        Transforms each episode into Mode2EpisodeWellnessSummary for Wellness Daily analysis.
        """
        norm_start = start_dt if start_dt.tzinfo is not None else start_dt.replace(tzinfo=timezone.utc)
        norm_end = end_dt if end_dt.tzinfo is not None else end_dt.replace(tzinfo=timezone.utc)

        all_episodes = self.get_episode_history(cycle_id)
        matching_summaries: List[Any] = []

        for ep in all_episodes:
            try:
                ep_start = datetime.fromisoformat(ep.started_at_utc)
                if ep_start.tzinfo is None:
                    ep_start = ep_start.replace(tzinfo=timezone.utc)
                ep_closed = None
                if ep.closed_at_utc:
                    ep_closed = datetime.fromisoformat(ep.closed_at_utc)
                    if ep_closed.tzinfo is None:
                        ep_closed = ep_closed.replace(tzinfo=timezone.utc)
            except Exception:
                continue

            # Overlap check: started on/before end_dt AND (closed_dt is None or closed_dt >= start_dt)
            if ep_start <= norm_end and (ep_closed is None or ep_closed >= norm_start):
                matching_summaries.append(self.build_wellness_summary(ep))

        matching_summaries.sort(key=lambda s: s.started_at_utc)
        return matching_summaries
