import asyncio
from datetime import datetime, timezone, timedelta
import hashlib
import threading
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid
import weakref

from sqlalchemy import delete, update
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

    def get_active_workout_session(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> Optional[WorkoutSession]:
        """
        Retrieves the currently active workout session for the medical cycle.
        A session is active if its status is 'active' and it has not timed out (> 3 hours).
        Timed out sessions are automatically finished to prevent state leak.
        """
        now_dt = as_of or self._now_utc()
        sessions = self.workout_repo.list_by_cycle(cycle_id)
        for s in sessions:
            if s.status == "active":
                ref_time = s.activity_confirmed_at or s.anomaly_detected_at or s.created_at
                if ref_time.tzinfo is None:
                    ref_time = ref_time.replace(tzinfo=timezone.utc)
                if (now_dt - ref_time) > timedelta(hours=3):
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
            ws = self.workout_repo.complete_workout(
                session_id=clean_sid,
                workout_completed_at=now_dt,
                physiological_end_time=physiological_end_time,
            )
            if ws:
                return ws
        act = self.get_active_workout_session(cycle_id, as_of=now_dt)
        if act:
            return self.workout_repo.complete_workout(
                session_id=act.session_id,
                workout_completed_at=now_dt,
                physiological_end_time=physiological_end_time,
            )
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

    def get_active_episode(self, cycle_id: str) -> Optional[Mode2EpisodeRecord]:
        """
        Retrieves the current active Mode 2 episode for the cycle, or None if no active episode.
        Survives server restart by querying SQLite model_reports directly.
        Inspects the latest version of each unique episode_id.
        """
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_MODE2_EPISODE_REPORT_TYPE,
        )
        seen_episodes = set()
        for r in reports:
            if not r.content or "episode_id" not in r.content:
                continue
            ep_id = r.content["episode_id"]
            if ep_id in seen_episodes:
                continue
            seen_episodes.add(ep_id)
            # Since reports is ordered by version.desc(), this is the latest version of ep_id
            if r.content.get("status") == Mode2EpisodeStatus.ACTIVE.value:
                try:
                    return Mode2EpisodeRecord.model_validate(r.content)
                except Exception:
                    continue
        return None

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

        if not episode.emergency_chat_id:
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

        # Register / sync server-side Emergency Chat thread contract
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

    def determine_baseline_pulse(self, cycle_id: str, default_pulse: int = 70) -> int:
        """
        Determines the resting baseline pulse by inspecting recent non-historical,
        non-simulated measurements.
        Falls back safely to normal resting (default 70 bpm).
        """
        recent = self.meas_repo.list_by_cycle(
            cycle_id=cycle_id,
            is_historical=False,
            is_simulated=False,
            limit=15,
        )
        valid_pulses = [
            m.pulse for m in recent
            if m.pulse is not None and 45 <= m.pulse <= 100 and m.is_medically_admissible
        ]
        if valid_pulses:
            return sorted(valid_pulses)[len(valid_pulses) // 2]
        return min(default_pulse, 70) if default_pulse > 0 else 70

    def _resolve_authoritative_baseline_pulse(
        self,
        *,
        cycle_id: str,
        trigger_pulse: int,
        client_baseline_pulse: Optional[int] = None,
    ) -> int:
        """
        Resolves the authoritative resting baseline pulse for a Mode 2 episode:
        1. Prioritizes recent non-historical, non-simulated resting measurements (45..100 bpm) from server DB.
        2. If server DB has no resting measurements yet (e.g., before VitalsSyncQueue flushes),
           accepts client_baseline_pulse only if within valid resting bounds (45..100 bpm).
        3. Otherwise falls back to min(trigger_pulse, 70).
        """
        recent = self.meas_repo.list_by_cycle(
            cycle_id=cycle_id,
            is_historical=False,
            is_simulated=False,
            limit=15,
        )
        valid_pulses = [
            m.pulse for m in recent
            if m.pulse is not None and 45 <= m.pulse <= 100 and m.is_medically_admissible
        ]
        if valid_pulses:
            return sorted(valid_pulses)[len(valid_pulses) // 2]
        if client_baseline_pulse is not None and 45 <= int(client_baseline_pulse) <= 100:
            return int(client_baseline_pulse)
        return min(trigger_pulse, 70) if trigger_pulse > 0 else 70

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
        baseline_pulse: int,
        thresholds: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """
        Evaluates whether a pulse/vitals measurement represents an abnormal deviation.
        Returns (is_deviation: bool, reason: str).
        """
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

        delta = pulse - baseline_pulse
        if delta >= thresholds["max_spike_delta_bpm"]:
            return True, f"Скачок пульса на +{delta} уд/мин от исходного уровня {baseline_pulse} уд/мин (порог дельты: +{thresholds['max_spike_delta_bpm']} уд/мин)."

        return False, ""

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

        if pulse is None or pulse <= 0:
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
        pulse: int,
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

        # Check if incoming telemetry indicates transition to post-workout recovery
        if phase and any(r in phase.lower() for r in ("recovery", "recovering")):
            act_w = self.get_active_workout_session(cycle_id, as_of=now_dt)
            if act_w is not None:
                self.complete_workout_session(cycle_id, session_id=act_w.session_id, completed_at=now_dt)

        # ----------------------------------------------------------------------
        # CRASH RECOVERY: Active episode exists in SQLite but initial_alert never completed
        # ----------------------------------------------------------------------
        if active_ep is not None and len(active_ep.athena_events) == 0:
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
            baseline = self.determine_baseline_pulse(cycle_id, default_pulse=pulse)
            is_dev, reason = self.is_deviation_detected(
                pulse=pulse,
                spo2=spo2,
                baseline_pulse=baseline,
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

            # Open a brand NEW Mode 2 Episode
            cycle = self.cycle_repo.get(cycle_id)
            patient_id = cycle.patient_id if cycle else "unknown_patient"
            episode_id = f"ep_mode2_{cycle_id}_{uuid.uuid4().hex[:12]}"

            resolved_context = (
                Mode2WorkoutContext.CONFIRMED_WORKOUT
                if is_confirmed_workout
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
                thresholds_applied=thresholds,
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

            is_critical = (
                pulse <= thresholds["critical_bradycardia_bpm"]
                or pulse >= thresholds["critical_tachycardia_bpm"]
                or (spo2 is not None and spo2 <= thresholds["critical_spo2"])
            )

            if not is_confirmed_workout or is_critical:
                # Persist episode & emergency thread BEFORE first Athena turn so all Mode 2 messages stay in one thread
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
            else:
                # Confirmed workout continuation: silent logging, NO duplicate question to user!
                new_ep.athena_events.append(
                    Mode2AthenaEvent(
                        event_type="workout_continuation",
                        timestamp_utc=now_iso,
                        prompt_summary=f"Confirmed workout continued: pulse {pulse} bpm (baseline {baseline} bpm). {reason}",
                        athena_reply="[Mode 2: Confirmed workout active, continuous observation without redundant prompt]",
                        emergency_trigger=False,
                    )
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

        if active_ep.workout_context == Mode2WorkoutContext.UNKNOWN:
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

        # Check Subcase 1: Initial 2-minute summary delivery
        if not active_ep.initial_two_minute_update_sent and elapsed_sec >= 110:
            active_ep.initial_two_minute_update_sent = True
            active_ep.last_notified_at_utc = now_iso
            active_ep.last_notified_pulse = pulse
            active_ep.last_notified_spo2 = spo2

            is_normal_now = (
                thresholds["min_pessimum_bpm"] <= pulse <= thresholds["max_pessimum_bpm"]
                and (spo2 is None or spo2 >= thresholds["warning_spo2"])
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
        is_normal = (
            thresholds["min_pessimum_bpm"] <= pulse <= thresholds["max_pessimum_bpm"]
            and (spo2 is None or spo2 >= thresholds["warning_spo2"])
        )

        if is_normal:
            active_ep.consecutive_normal_readings += 1
            if (
                active_ep.consecutive_normal_readings >= 2
                and active_ep.trigger_kind == "biometric_mode2"
            ):
                # Sustained normalization -> Clean episode closure for biometric Mode 2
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

                active_ep.athena_events.append(
                    Mode2AthenaEvent(
                        event_type="sustained_normalization",
                        timestamp_utc=now_iso,
                        prompt_summary=f"Normalization to {pulse} bpm",
                        athena_reply=athena_resp.reply,
                        emergency_trigger=athena_resp.emergency_trigger,
                    )
                )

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
        if active_ep.last_notified_spo2 is not None and spo2 is not None:
            if (active_ep.last_notified_spo2 - spo2) >= 3 or spo2 <= thresholds["critical_spo2"]:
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
                    if any(ev.event_type == "user_statement_reply" for ev in cand_ep.athena_events):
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

            resolved_baseline = self._resolve_authoritative_baseline_pulse(
                cycle_id=cycle_id,
                trigger_pulse=candidate_pulse,
                client_baseline_pulse=baseline_pulse,
            )
            is_dev, reason = self.is_deviation_detected(
                pulse=candidate_pulse,
                spo2=candidate_spo2,
                baseline_pulse=resolved_baseline,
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

            patient_id = cycle.patient_id if cycle else "unknown_patient"
            episode_id = f"ep_mode2_{cycle_id}_{uuid.uuid4().hex[:12]}"
            sample_iso = sample_dt.isoformat()
            active_workout = self.get_active_workout_session(cycle_id, as_of=now_dt)
            initial_session_id = clean_session_id or (active_workout.session_id if active_workout else None)
            initial_phase = "workout" if is_workout is True else "standby"

            active_ep = Mode2EpisodeRecord(
                episode_id=episode_id,
                cycle_id=cycle_id,
                patient_id=patient_id,
                session_id=initial_session_id,
                status=Mode2EpisodeStatus.ACTIVE,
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
                thresholds_applied=thresholds,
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

        # 3. Detect dangerous symptoms / red flags
        combined_text = f"{user_text} {symptoms or ''}".lower()
        has_red_flags = any(rf in combined_text for rf in RED_FLAG_KEYWORDS)
        is_extreme_vitals = (
            active_ep.latest_pulse >= EXTREME_TACHYCARDIA_BPM
            or active_ep.latest_pulse <= CRITICAL_BRADYCARDIA_BPM
            or (active_ep.latest_spo2 is not None and active_ep.latest_spo2 <= CRITICAL_SPO2)
        )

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

        # Persist brand-new lazy episode & emergency thread BEFORE Athena turn (prevents thread-split on lazy init).
        # For an already-persisted episode, its emergency thread already exists in DB, so avoid pre-committing
        # user_statements prior to Gemini success (preserves clean retry rollback on Gemini 503).
        pre_saved_stmt_report = (
            self.save_episode(active_ep, commit=True, lease_owner_id=lease_owner_id)
            if was_newly_created_ep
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
        self.save_episode(active_ep, commit=True)
        return active_ep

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
