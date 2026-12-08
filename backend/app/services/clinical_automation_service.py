import asyncio
from datetime import datetime, timedelta, timezone
from enum import Enum
import hashlib
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple
import uuid

from fastapi import HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text as sql_text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import (
    ModelReportRepository,
    ReportVersionConflictError,
)
from app.schemas.chat import AthenaChatRequest
from app.schemas.privacy import PrivacyLevel
from app.schemas.wellness import WellnessTriggerType
from app.services.athena_chat_service import (
    AthenaChatService,
    POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX,
)
from app.services.athena_daily_journal_service import AthenaDailyJournalService
from app.services.gemini_gateway import GeminiGateway, GeminiGatewayError
from app.services.primary_consilium_service import (
    PrimaryConsiliumService,
    ConsiliumError,
    ConsiliumCycleNotFoundError,
    ConsiliumContextMissingError,
    ConsiliumConcurrencyConflictError,
)
from app.services.weekly_consilium_service import (
    WeeklyConsiliumService,
    ConsiliumCycleInactiveError,
)
from app.services.wellness_daily_service import WellnessDailyService

logger = logging.getLogger("aegis.clinical_automation")

AUTOMATION_SCHEDULER_MODEL: str = "aegis-automation-scheduler"
AUTOMATION_JOB_REPORT_PREFIX: str = "auto_job_"

DEFAULT_JOB_LEASE_TTL_SECONDS: int = 120
DEFAULT_JOB_HEARTBEAT_SECONDS: float = 15.0
DEFAULT_JOB_MAX_ATTEMPTS: int = 5
DEFAULT_BASE_BACKOFF_SECONDS: int = 30
DEFAULT_MAX_BACKOFF_SECONDS: int = 3600
DEFAULT_WORKER_POLL_INTERVAL_SECONDS: float = 30.0
WEEKLY_ARCHIVIST_INLINE_DEADLINE_SECONDS: float = 90.0


class AutomationJobType(str, Enum):
    """
    Stage A1/A2 durable automation job types.
    NOTE:
    - First Primary Consilium is strictly MANUAL (triggered by the patient via Flutter)
      and is NEVER scheduled as an automatic intake job.
    - Athena does NOT generate 24-hour timer questions without patient replies.
    - `post_primary_init`: post-Primary Athena initial greeting & T0 anchor.
    - `first_planned_question`: Stage 1 first planned question at T0 + 30s linked to weekly plan.
    - `daily_journal_closure`: evidence-preserving daily journal closure + internal Gemini Flash assessment (Stage A2.2).
    """
    POST_PRIMARY_INIT = "post_primary_init"
    FIRST_PLANNED_QUESTION = "first_planned_question"
    DAILY_PLANNED_QUESTION = "daily_planned_question"
    DAILY_JOURNAL_CLOSURE = "daily_journal_closure"
    WELLNESS_DAILY = "wellness_daily"
    WELLNESS_USER_FINALIZATION = "wellness_user_finalization"
    WEEKLY_CONSILIUM_A = "weekly_consilium_step_a"
    WEEKLY_CONSILIUM_B = "weekly_consilium_step_b"
    WEEKLY_CONSILIUM_C = "weekly_consilium_step_c"
    ATHENA_MEMORY_ARCHIVAL = "athena_memory_archival"
    ATHENA_CYCLE_MEMORY_ARCHIVAL = "athena_cycle_memory_archival"
    LAB_REVISION = "lab_revision"
    REFERRAL_DOCUMENT_GENERATION = "referral_document_generation"
    REFERRAL_FOLLOWUP_REMINDER = "referral_followup_reminder"


class AutomationJobStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    RETRYABLE_FAILURE = "retryable_failure"
    TERMINAL_FAILURE = "terminal_failure"


class AutomationJobRecord(BaseModel):
    """Durable SQLite automation job state persisted in `model_reports` (`server_only`)."""
    model_config = ConfigDict(extra="forbid")

    job_id: str
    report_type: str
    patient_id: str
    cycle_id: str
    job_type: AutomationJobType
    idempotency_key: str
    status: AutomationJobStatus
    attempts: int = Field(default=0, ge=0)
    max_attempts: int = Field(default=DEFAULT_JOB_MAX_ATTEMPTS, ge=1)
    next_attempt_at_utc: Optional[str] = None
    lease_owner_id: Optional[str] = None
    lease_expires_at_utc: Optional[str] = None
    renewed_at_utc: Optional[str] = None
    renewal_count: int = Field(default=0, ge=0)
    last_error: Optional[Dict[str, Any]] = None
    result_metadata: Optional[Dict[str, Any]] = None
    created_at_utc: str
    updated_at_utc: str
    version: int = Field(default=1, ge=1)


class ClinicalAutomationService:
    """
    Durable SQLite-backed automation coordinator (Stage A1/A2).
    Invariants:
    1. First Primary Consilium is NEVER auto-started after intake; it remains strictly manual.
    2. Athena NEVER generates unconditional 24-hour daily questions without a patient reply.
    3. Post-Primary initialization (`post_primary_init`) runs automatically only after a
       completed manual Primary Consilium, establishing at most one initial greeting and one T0.
    4. If the mobile client already created a valid post-Primary initial greeting / T0 anchor,
       the automation job reuses the existing event with zero extra Gemini calls.
    5. Multi-process safe via SQLite atomic claims, lease ownership fencing, separate-session
       heartbeat renewal, and bounded exponential backoff retries.
    """

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        lease_ttl_seconds: int = DEFAULT_JOB_LEASE_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = DEFAULT_JOB_HEARTBEAT_SECONDS,
        base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
        max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
        enable_daily_journal: bool = False,
        enable_weekly_plan: bool = False,
        enable_server_daily_questions: bool = False,
        enable_wellness_daily: bool = False,
        enable_wellness_user_finalization: bool = False,
        enable_automatic_weekly: bool = False,
        enable_lab_revision: bool = False,
        archivist_inline_deadline_seconds: float = WEEKLY_ARCHIVIST_INLINE_DEADLINE_SECONDS,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.lease_ttl_seconds = max(1, int(lease_ttl_seconds))
        self.lease_heartbeat_interval_seconds = max(0.001, float(lease_heartbeat_interval_seconds))
        self.base_backoff_seconds = max(1, int(base_backoff_seconds))
        self.max_backoff_seconds = max(self.base_backoff_seconds, int(max_backoff_seconds))
        self.archivist_inline_deadline_seconds = max(0.01, float(archivist_inline_deadline_seconds))
        self.enable_daily_journal = enable_daily_journal
        self.enable_weekly_plan = enable_weekly_plan
        self.enable_server_daily_questions = enable_server_daily_questions
        self.enable_wellness_daily = enable_wellness_daily
        self.enable_wellness_user_finalization = enable_wellness_user_finalization
        self.enable_automatic_weekly = enable_automatic_weekly
        self.enable_lab_revision = enable_lab_revision

        self.cycle_repo = MedicalCycleRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.primary_service = PrimaryConsiliumService(
            db=db, gateway=self.gateway, now_provider=self.now_provider
        )
        self.weekly_service = WeeklyConsiliumService(
            db=db, gateway=self.gateway, now_provider=self.now_provider
        )
        self.athena_service = AthenaChatService(
            db=db,
            gateway=self.gateway,
            now_provider=self.now_provider,
            enable_weekly_plan=self.enable_weekly_plan,
            enable_server_daily_questions=self.enable_server_daily_questions,
        )
        self.journal_service = AthenaDailyJournalService(
            db=db, now_provider=self.now_provider, gateway=self.gateway
        )
        self.wellness_service = WellnessDailyService(
            db=db, gateway=self.gateway, now_provider=self.now_provider
        )
        from app.services.lab_scheduling_service import LabSchedulingService
        from app.services.lab_revision_consilium_service import LabRevisionConsiliumService
        from app.services.referral_document_service import ReferralDocumentService

        self.lab_scheduling_service = LabSchedulingService(
            db=db, gateway=self.gateway, now_provider=self.now_provider
        )
        self.lab_revision_service = LabRevisionConsiliumService(
            db=db, gateway=self.gateway, now_provider=self.now_provider
        )
        self.referral_document_service = ReferralDocumentService(
            db=db, gateway=self.gateway, now_provider=self.now_provider
        )

    def _now_utc(self) -> datetime:
        dt = self.now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _parse_iso_utc(raw_value: Optional[str]) -> Optional[datetime]:
        if not raw_value or not isinstance(raw_value, str):
            return None
        try:
            dt = datetime.fromisoformat(raw_value)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    @staticmethod
    def compute_job_identifiers(
        cycle_id: str,
        job_type: AutomationJobType | str,
        idempotency_key: str,
    ) -> Tuple[str, str]:
        clean_cycle = cycle_id.strip()
        clean_type = job_type.value if isinstance(job_type, AutomationJobType) else str(job_type).strip()
        clean_idem = idempotency_key.strip()
        digest = hashlib.sha256(
            f"{clean_cycle}|{clean_type}|{clean_idem}".encode("utf-8")
        ).hexdigest()
        job_id = f"autojob_{digest[:48]}"[:64]
        report_type = f"{AUTOMATION_JOB_REPORT_PREFIX}{clean_type}_{digest[:16]}"[:64]
        return job_id, report_type

    @staticmethod
    def default_idempotency_key(cycle_id: str, job_type: AutomationJobType | str) -> str:
        clean_cycle = cycle_id.strip()
        resolved_type = (
            job_type
            if isinstance(job_type, AutomationJobType)
            else AutomationJobType(str(job_type).strip())
        )
        if resolved_type == AutomationJobType.POST_PRIMARY_INIT:
            return f"{POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX}{clean_cycle}"
        if resolved_type == AutomationJobType.FIRST_PLANNED_QUESTION:
            return f"first_planned_q_{clean_cycle}"
        if resolved_type == AutomationJobType.DAILY_PLANNED_QUESTION:
            return f"athena_daily_pulse_{clean_cycle}_w1_d2"
        if resolved_type == AutomationJobType.DAILY_JOURNAL_CLOSURE:
            return f"athena_daily_journal_{clean_cycle}_w1_d1"
        if resolved_type == AutomationJobType.WELLNESS_DAILY:
            return f"wellness_daily_{clean_cycle}_w1_d1"
        if resolved_type == AutomationJobType.WELLNESS_USER_FINALIZATION:
            return f"wellness_user_finalization_{clean_cycle}_w1_d1"
        if resolved_type == AutomationJobType.WEEKLY_CONSILIUM_A:
            return f"weekly_consilium_step_a_{clean_cycle}_w1"
        if resolved_type == AutomationJobType.WEEKLY_CONSILIUM_B:
            return f"weekly_consilium_step_b_{clean_cycle}_w1"
        if resolved_type == AutomationJobType.WEEKLY_CONSILIUM_C:
            return f"weekly_consilium_step_c_{clean_cycle}_w1"
        if resolved_type == AutomationJobType.LAB_REVISION:
            return f"lab_revision_{clean_cycle}"
        if resolved_type == AutomationJobType.REFERRAL_DOCUMENT_GENERATION:
            return f"referral_doc_{clean_cycle}"
        if resolved_type == AutomationJobType.REFERRAL_FOLLOWUP_REMINDER:
            return f"referral_reminder_{clean_cycle}_i1"
        return f"auto_{resolved_type.value}_{clean_cycle}"

    @staticmethod
    def _row_to_job_record(row: ModelReport) -> AutomationJobRecord:
        content = dict(row.content or {})
        content["job_id"] = str(content.get("job_id") or row.report_id)
        content["report_type"] = str(content.get("report_type") or row.report_type)
        content["cycle_id"] = str(content.get("cycle_id") or row.cycle_id)
        content["version"] = int(row.version or 1)
        content.pop("agent_role", None)
        return AutomationJobRecord.model_validate(content)

    # ==========================================================================
    # JOB ENQUEUE, DISCOVERY & QUERY
    # ==========================================================================

    def enqueue_or_get_job(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        job_type: AutomationJobType | str = AutomationJobType.POST_PRIMARY_INIT,
        idempotency_key: Optional[str] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
        next_attempt_at_utc: Optional[str] = None,
        commit: bool = True,
    ) -> AutomationJobRecord:
        clean_patient = (patient_id or "").strip()
        clean_cycle = (cycle_id or "").strip()
        if not clean_patient:
            raise ValueError("patient_id must be non-empty for automation jobs.")
        if not clean_cycle:
            raise ValueError("cycle_id must be non-empty for automation jobs.")

        try:
            resolved_type = (
                job_type
                if isinstance(job_type, AutomationJobType)
                else AutomationJobType(str(job_type).strip())
            )
        except ValueError as exc:
            raise ValueError(
                f"Unsupported automation job_type '{job_type}'. "
                "First Primary Consilium is manual; only supported automation jobs are allowed."
            ) from exc

        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{clean_cycle}' not found.")
        if cycle.patient_id and cycle.patient_id != clean_patient:
            raise ConsiliumError(
                f"Cycle '{clean_cycle}' belongs to patient '{cycle.patient_id}', not '{clean_patient}'."
            )

        if resolved_type == AutomationJobType.POST_PRIMARY_INIT:
            if not (
                self.primary_service.is_primary_consilium_completed(clean_cycle)
                or self.primary_service.is_neo_consilium_activated(clean_cycle)
            ):
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue post-Primary initialization for cycle '{clean_cycle}': "
                    "manual Primary Consilium has not been completed yet."
                )
        elif resolved_type == AutomationJobType.FIRST_PLANNED_QUESTION:
            if not (
                self.primary_service.is_primary_consilium_completed(clean_cycle)
                or self.primary_service.is_neo_consilium_activated(clean_cycle)
            ):
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue first planned question for cycle '{clean_cycle}': "
                    "manual Primary Consilium has not been completed yet."
                )
            if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue first planned question for cycle '{clean_cycle}': "
                    "schedule anchor T0 has not been established yet."
                )
        elif resolved_type == AutomationJobType.DAILY_PLANNED_QUESTION:
            if not (
                self.primary_service.is_primary_consilium_completed(clean_cycle)
                or self.primary_service.is_neo_consilium_activated(clean_cycle)
            ):
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue daily planned question for cycle '{clean_cycle}': "
                    "manual Primary Consilium has not been completed yet."
                )
            if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue daily planned question for cycle '{clean_cycle}': "
                    "schedule anchor T0 has not been established yet."
                )
        elif resolved_type == AutomationJobType.DAILY_JOURNAL_CLOSURE:
            if not self.primary_service.is_primary_consilium_completed(clean_cycle):
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue daily journal closure for cycle '{clean_cycle}': "
                    "manual Primary Consilium has not been completed yet."
                )
            if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue daily journal closure for cycle '{clean_cycle}': "
                    "schedule anchor T0 has not been established yet."
                )
        elif resolved_type in (
            AutomationJobType.WELLNESS_DAILY,
            AutomationJobType.WELLNESS_USER_FINALIZATION,
        ):
            if not (
                self.primary_service.is_primary_consilium_completed(clean_cycle)
                or self.primary_service.is_neo_consilium_activated(clean_cycle)
            ):
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue daily wellness processing for cycle '{clean_cycle}': "
                    "manual Primary Consilium has not been completed yet."
                )
            if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue daily wellness processing for cycle '{clean_cycle}': "
                    "schedule anchor T0 has not been established yet."
                )
        elif resolved_type in (
            AutomationJobType.WEEKLY_CONSILIUM_A,
            AutomationJobType.WEEKLY_CONSILIUM_B,
            AutomationJobType.WEEKLY_CONSILIUM_C,
        ):
            if not self.primary_service.is_primary_consilium_completed(clean_cycle):
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue {resolved_type.value} for cycle '{clean_cycle}': "
                    "manual Primary Consilium has not been completed yet."
                )
            if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
                raise ConsiliumContextMissingError(
                    f"Cannot enqueue {resolved_type.value} for cycle '{clean_cycle}': "
                    "schedule anchor T0 has not been established yet."
                )

        clean_idem = (
            idempotency_key.strip()
            if (idempotency_key and idempotency_key.strip())
            else self.default_idempotency_key(clean_cycle, resolved_type)
        )
        job_id, report_type = self.compute_job_identifiers(
            clean_cycle, resolved_type, clean_idem
        )

        existing_row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == job_id)
            .populate_existing()
            .first()
        )
        if existing_row is not None:
            return self._row_to_job_record(existing_row)

        now_dt = self._now_utc()
        now_iso = now_dt.isoformat()
        record = AutomationJobRecord(
            job_id=job_id,
            report_type=report_type,
            patient_id=clean_patient,
            cycle_id=clean_cycle,
            job_type=resolved_type,
            idempotency_key=clean_idem,
            status=AutomationJobStatus.PENDING,
            attempts=0,
            max_attempts=max(1, int(max_attempts)),
            next_attempt_at_utc=next_attempt_at_utc or now_iso,
            lease_owner_id=None,
            lease_expires_at_utc=None,
            renewed_at_utc=None,
            renewal_count=0,
            last_error=None,
            result_metadata=None,
            created_at_utc=now_iso,
            updated_at_utc=now_iso,
            version=1,
        )

        content_dict = record.model_dump(mode="json")
        content_dict.pop("version", None)

        try:
            row = ModelReport(
                report_id=job_id,
                cycle_id=clean_cycle,
                sprint_id=None,
                session_id=None,
                model=AUTOMATION_SCHEDULER_MODEL,
                report_type=report_type,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=content_dict,
                created_at=now_dt,
            )
            self.db.add(row)
            if commit:
                self.db.commit()
                self.db.refresh(row)
            return self._row_to_job_record(row)
        except (IntegrityError, OperationalError):
            self.db.rollback()
            concurrent_row = (
                self.db.query(ModelReport)
                .filter(ModelReport.report_id == job_id)
                .populate_existing()
                .first()
            )
            if concurrent_row is not None:
                return self._row_to_job_record(concurrent_row)
            raise

    def enqueue_post_primary_init(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
        commit: bool = True,
    ) -> Optional[AutomationJobRecord]:
        """
        Safely enqueues the post-Primary initialization job (`post_primary_init`)
        ONLY if the manual Primary Consilium or Neo Consilium is already completed for `cycle_id`
        and the cycle is associated with a valid `patient_id`.
        Supports commit=False for atomic transactional outbox enqueues.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not (
            self.primary_service.is_primary_consilium_completed(clean_cycle)
            or self.primary_service.is_neo_consilium_activated(clean_cycle)
        ):
            return None
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.POST_PRIMARY_INIT,
            idempotency_key=self.default_idempotency_key(
                clean_cycle, AutomationJobType.POST_PRIMARY_INIT
            ),
            max_attempts=max_attempts,
            commit=commit,
        )

    def enqueue_first_planned_question(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        available_at_utc: datetime,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
        commit: bool = True,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues the first planned question (first_planned_question) at T0 + 30 seconds.
        Idempotent: at most one first question job per cycle.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not (
            self.primary_service.is_primary_consilium_completed(clean_cycle)
            or self.primary_service.is_neo_consilium_activated(clean_cycle)
        ):
            return None
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return None

        idempotency_key = f"first_planned_q_{clean_cycle}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.FIRST_PLANNED_QUESTION,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=available_at_utc.isoformat(),
            commit=commit,
        )

    def evaluate_daily_session_schedule(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Deterministically evaluates whether a new server-scheduled Athena daily session
        can start for `cycle_id` at `as_of` (UTC).
        Rules (C3-C3.B):
        1. Cycle is active and associated with a valid patient_id.
        2. Primary Consilium (or Neo activation) is completed and post-Primary initial
           greeting / schedule anchor T0 is established.
        3. Day 1 of Week 1 (`(1, 1)`) is handled exclusively by `first_planned_question`.
        4. Current authoritative 24-hour window `[T0 + k*24h, T0 + (k+1)*24h)` has arrived (`k >= 1`).
           Missed historical windows are NEVER backfilled.
        5. An active `athena_weekly_plan` exists for `week_number = current_calendar_week`
           (never auto-generates a new weekly plan here).
        6. No outstanding `unanswered` routine question exists (`One Outstanding Routine Question`).
        7. At least 24 hours (`>= 86400s`) have elapsed since the FIRST question of the
           previous daily session (`prev_first_question_at_utc + 24h`). Patient reply times
           and reactive clarifications (#2, #3) NEVER reset this 24-hour clock.
        8. No daily session has already started in the current 24-hour window.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return {"eligible": False, "reason": "empty_cycle_id"}

        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None or cycle.status != "active" or not cycle.patient_id or not cycle.patient_id.strip():
            return {"eligible": False, "reason": "cycle_not_active"}

        if not (
            self.primary_service.is_primary_consilium_completed(clean_cycle)
            or self.primary_service.is_neo_consilium_activated(clean_cycle)
        ):
            return {"eligible": False, "reason": "primary_consilium_not_completed"}

        now_dt = as_of or self._now_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        else:
            now_dt = now_dt.astimezone(timezone.utc)

        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(clean_cycle)
        if anchor_dt is None or now_dt < anchor_dt:
            return {"eligible": False, "reason": "schedule_anchor_not_established"}

        if self.athena_service.find_existing_post_primary_initial_greeting(clean_cycle) is None:
            return {"eligible": False, "reason": "initial_greeting_not_completed"}

        elapsed_seconds = (now_dt - anchor_dt).total_seconds()
        k = int(elapsed_seconds // 86400)
        cal_week = (k // 7) + 1
        cal_day = (k % 7) + 1
        window_start_utc = anchor_dt + timedelta(days=k)
        window_end_utc = anchor_dt + timedelta(days=k + 1)

        if k < 1:
            return {
                "eligible": False,
                "reason": "day_1_handled_by_first_planned_question",
                "calendar_week": 1,
                "calendar_day": 1,
                "window_start_utc": window_start_utc.isoformat(),
                "window_end_utc": window_end_utc.isoformat(),
            }

        from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService

        plan_svc = AthenaWeeklyPlanService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        active_plan = plan_svc.get_active_weekly_plan(clean_cycle, week_number=cal_week)
        if active_plan is None:
            return {
                "eligible": False,
                "reason": "missing_weekly_plan",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "window_start_utc": window_start_utc.isoformat(),
                "window_end_utc": window_end_utc.isoformat(),
            }

        if cal_week > 1:
            rollover_state = self.weekly_service.get_weekly_rollover_state(
                clean_cycle, as_of=now_dt
            )
            if rollover_state.get("weekly_rollover_pending") is True:
                return {
                    "eligible": False,
                    "reason": "weekly_rollover_pending",
                    "weekly_rollover_status": rollover_state.get("weekly_rollover_status"),
                    "calendar_week": cal_week,
                    "calendar_day": cal_day,
                    "window_start_utc": window_start_utc.isoformat(),
                    "window_end_utc": window_end_utc.isoformat(),
                }

        if self.athena_service.has_unanswered_routine_question(clean_cycle):
            return {
                "eligible": False,
                "reason": "unanswered_routine_question",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "window_start_utc": window_start_utc.isoformat(),
                "window_end_utc": window_end_utc.isoformat(),
            }

        idempotency_key = f"athena_daily_pulse_{clean_cycle}_w{cal_week}_d{cal_day}"
        existing_turn = self.athena_service._find_existing_daily_session_turn(
            cycle_id=clean_cycle,
            sprint_number=cal_week,
            sprint_day=cal_day,
            auth_week=cal_week,
            auth_day=cal_day,
            as_of=now_dt,
        )
        if existing_turn is not None:
            return {
                "eligible": False,
                "reason": "session_already_started_in_window",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "window_start_utc": window_start_utc.isoformat(),
                "window_end_utc": window_end_utc.isoformat(),
                "idempotency_key": idempotency_key,
            }

        prev_first_q_dt = plan_svc.get_latest_session_first_question_timestamp(
            clean_cycle, before_or_at=now_dt
        )
        if prev_first_q_dt is not None and window_start_utc <= prev_first_q_dt < window_end_utc:
            return {
                "eligible": False,
                "reason": "session_already_started_in_window",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "window_start_utc": window_start_utc.isoformat(),
                "window_end_utc": window_end_utc.isoformat(),
                "previous_first_question_at_utc": prev_first_q_dt.isoformat(),
                "idempotency_key": idempotency_key,
            }

        min_next_session_dt = (
            prev_first_q_dt + timedelta(hours=24)
            if prev_first_q_dt is not None
            else anchor_dt + timedelta(hours=24)
        )
        eligible_start_dt = max(window_start_utc, min_next_session_dt)

        if eligible_start_dt >= window_end_utc:
            return {
                "eligible": False,
                "reason": "cooldown_extends_past_current_window",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "window_start_utc": window_start_utc.isoformat(),
                "window_end_utc": window_end_utc.isoformat(),
                "previous_first_question_at_utc": prev_first_q_dt.isoformat() if prev_first_q_dt else None,
                "eligible_start_utc": eligible_start_dt.isoformat(),
                "idempotency_key": idempotency_key,
            }

        if now_dt < eligible_start_dt:
            return {
                "eligible": False,
                "reason": "cooldown_24h_from_previous_first_question_not_elapsed",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "window_start_utc": window_start_utc.isoformat(),
                "window_end_utc": window_end_utc.isoformat(),
                "previous_first_question_at_utc": prev_first_q_dt.isoformat() if prev_first_q_dt else None,
                "eligible_start_utc": eligible_start_dt.isoformat(),
                "idempotency_key": idempotency_key,
            }

        if plan_svc.get_planned_questions_count_in_range(
            clean_cycle, eligible_start_dt, window_end_utc
        ) > 0:
            return {
                "eligible": False,
                "reason": "session_already_started_in_window",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "window_start_utc": window_start_utc.isoformat(),
                "window_end_utc": window_end_utc.isoformat(),
                "previous_first_question_at_utc": prev_first_q_dt.isoformat() if prev_first_q_dt else None,
                "eligible_start_utc": eligible_start_dt.isoformat(),
                "idempotency_key": idempotency_key,
            }

        return {
            "eligible": True,
            "reason": "ready",
            "calendar_week": cal_week,
            "calendar_day": cal_day,
            "window_start_utc": window_start_utc.isoformat(),
            "window_end_utc": window_end_utc.isoformat(),
            "previous_first_question_at_utc": prev_first_q_dt.isoformat() if prev_first_q_dt else None,
            "eligible_start_utc": eligible_start_dt.isoformat(),
            "idempotency_key": idempotency_key,
        }

    def enqueue_daily_planned_question(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        calendar_week: int,
        calendar_day: int,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
        commit: bool = True,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues the server-scheduled daily question job (`daily_planned_question`)
        for `(calendar_week, calendar_day)` using the shared deterministic daily key
        `athena_daily_pulse_{cycle_id}_w{calendar_week}_d{calendar_day}`.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None or cycle.status != "active":
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not (
            self.primary_service.is_primary_consilium_completed(clean_cycle)
            or self.primary_service.is_neo_consilium_activated(clean_cycle)
        ):
            return None
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return None

        eff_available = (available_at_utc or self._now_utc()).isoformat()
        idempotency_key = f"athena_daily_pulse_{clean_cycle}_w{calendar_week}_d{calendar_day}"
        job = self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.DAILY_PLANNED_QUESTION,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_available,
            commit=commit,
        )
        # If an earlier manual enqueue in the same window was skipped temporarily
        # (e.g. while awaiting answer or 24h cooldown) without creating a turn,
        # and the window is now eligible, reopen it to PENDING.
        if (
            job is not None
            and job.status == AutomationJobStatus.COMPLETED
            and isinstance(job.result_metadata, dict)
            and job.result_metadata.get("skipped") is True
            and not job.result_metadata.get("reused_existing")
        ):
            sched = self.evaluate_daily_session_schedule(clean_cycle)
            if (
                sched.get("eligible") is True
                and sched.get("calendar_week") == calendar_week
                and sched.get("calendar_day") == calendar_day
            ):
                row = (
                    self.db.query(ModelReport)
                    .filter(ModelReport.report_id == job.job_id)
                    .populate_existing()
                    .first()
                )
                if row is not None:
                    now_iso = self._now_utc().isoformat()
                    content = dict(row.content or {})
                    content["status"] = AutomationJobStatus.PENDING.value
                    content["lease_owner_id"] = None
                    content["lease_expires_at_utc"] = None
                    content["next_attempt_at_utc"] = eff_available
                    content["updated_at_utc"] = now_iso
                    content["result_metadata"] = None
                    stmt = (
                        update(ModelReport)
                        .where(ModelReport.report_id == row.report_id)
                        .where(ModelReport.version == row.version)
                        .values(content=content, version=int(row.version or 1) + 1)
                    )
                    res = self.db.execute(stmt)
                    if commit:
                        if res.rowcount == 1:
                            self.db.commit()
                        else:
                            self.db.rollback()
                    fresh = (
                        self.db.query(ModelReport)
                        .filter(ModelReport.report_id == row.report_id)
                        .populate_existing()
                        .first()
                    )
                    if fresh is not None:
                        return self._row_to_job_record(fresh)
        return job

    def enqueue_daily_journal_closure(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        calendar_week: int,
        calendar_day: int,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues daily journal closure for a completed observation day.
        Requires manual Primary Consilium completed and anchor T0 established.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not self.primary_service.is_primary_consilium_completed(clean_cycle):
            return None
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return None

        idempotency_key = f"athena_daily_journal_{clean_cycle}_w{calendar_week}_d{calendar_day}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.DAILY_JOURNAL_CLOSURE,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
        )

    def enqueue_wellness_daily(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        calendar_week: int,
        calendar_day: int,
        trigger: Optional[WellnessTriggerType] = None,
        next_attempt_at_utc: Optional[str] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues daily Wellness processing for an observation day.
        Requires manual Primary Consilium completed and anchor T0 established.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not (
            self.primary_service.is_primary_consilium_completed(clean_cycle)
            or self.primary_service.is_neo_consilium_activated(clean_cycle)
        ):
            return None
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return None

        idempotency_key = f"wellness_daily_{clean_cycle}_w{calendar_week}_d{calendar_day}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.WELLNESS_DAILY,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=next_attempt_at_utc,
        )

    def enqueue_wellness_user_finalization(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        calendar_week: int,
        calendar_day: int,
        next_attempt_at_utc: Optional[str] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues completed-day User Wellness Report finalization (`wellness_user_finalization`).
        Strictly requires active cycle, Primary/NEO completion, and schedule anchor T0.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None or cycle.status != "active":
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not (
            self.primary_service.is_primary_consilium_completed(clean_cycle)
            or self.primary_service.is_neo_consilium_activated(clean_cycle)
        ):
            return None
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return None

        idempotency_key = f"wellness_user_finalization_{clean_cycle}_w{calendar_week}_d{calendar_day}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.WELLNESS_USER_FINALIZATION,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=next_attempt_at_utc,
        )

    def enqueue_weekly_consilium_a(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        sprint_number: int = 1,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues Stage 4 Step A: Automatic Weekly Consilium execution.
        Targeted to become claimable strictly at T0 + 168 * sprint_number hours.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not self.primary_service.is_primary_consilium_completed(clean_cycle):
            return None
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(clean_cycle)
        if anchor_dt is None:
            return None

        eff_due_at = available_at_utc or (anchor_dt + timedelta(hours=168 * sprint_number))
        idempotency_key = f"weekly_consilium_step_a_{clean_cycle}_w{sprint_number}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.WEEKLY_CONSILIUM_A,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_due_at.isoformat(),
        )

    def enqueue_weekly_consilium_b(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        sprint_number: int = 1,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues Stage 4 Step B: Athena's autonomous weekly goal plan generation for week N+1.
        Triggered immediately upon completion of Step A.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not self.primary_service.is_primary_consilium_completed(clean_cycle):
            return None
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return None

        eff_available = (available_at_utc or self._now_utc()).isoformat()
        idempotency_key = f"weekly_consilium_step_b_{clean_cycle}_w{sprint_number}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.WEEKLY_CONSILIUM_B,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_available,
        )

    def enqueue_athena_memory_archival(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        sprint_number: int = 1,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues an idempotent retry/recovery job for the isolated ATHENA Archivist
        ONLY when the parallel Archivist branch fails during a completed weekly sprint
        (`WEEKLY_CONSILIUM_A`). Never triggered by an independent timer, chat turns,
        Emergency closure, app startup, or Wellness updates.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None or cycle.status != "active":
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not self.primary_service.is_primary_consilium_completed(clean_cycle):
            return None
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return None

        eff_available = (available_at_utc or self._now_utc()).isoformat()
        idempotency_key = f"athena_memory_archival_{clean_cycle}_w{sprint_number}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.ATHENA_MEMORY_ARCHIVAL,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_available,
        )

    def enqueue_athena_cycle_memory_archival(
        self,
        *,
        target_cycle_id: str,
        source_cycle_id: str,
        patient_id: Optional[str] = None,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues a strictly idempotent background job for the isolated ATHENA Cycle Archivist
        (Hydrogen MEDIUM) ONLY upon confirmed NEO reassessment anamnesis submission for
        `target_cycle_id` transitioning from closed `source_cycle_id` with prior conversational
        history.

        Invariants:
        - Strictly idempotent by `(patient_id, source_cycle_id)` across all patient cycles:
          at most ONE logical run and ONE `athena_lifetime_memory` version per cycle transition.
        - Never triggered for primary Cycle 1 (no `neo_cycle_lineage`), empty prior history,
          ordinary weekly sprints, cycle close without NEO, draft open/save, or app startup.
        - Executes immediately via `ClinicalAutomationWorker` in parallel with M1, labs/ECG,
          8 specialists, NEON, and ARGON without ever blocking the medical branch.
        """
        clean_target = (target_cycle_id or "").strip()
        clean_source = (source_cycle_id or "").strip()
        if not clean_target or not clean_source or clean_target == clean_source:
            return None

        target_cycle = self.cycle_repo.get_fresh(clean_target)
        if target_cycle is None or target_cycle.status not in ("pending_reassessment", "active"):
            return None
        effective_patient_id = (patient_id or target_cycle.patient_id or "").strip()
        if not effective_patient_id or target_cycle.patient_id != effective_patient_id:
            return None

        source_cycle = self.cycle_repo.get_fresh(clean_source)
        if source_cycle is None or source_cycle.patient_id != effective_patient_id:
            return None

        # Verify authoritative `neo_cycle_lineage` links target_cycle_id -> source_cycle_id
        from app.services.primary_consilium_service import NEO_CYCLE_LINEAGE_REPORT_TYPE

        lineage_rows = self.report_repo.list_server_only(
            cycle_id=clean_target,
            report_type=NEO_CYCLE_LINEAGE_REPORT_TYPE,
        )
        linked_prev_ids = {
            str(r.content.get("previous_cycle_id") or "").strip()
            for r in lineage_rows
            if isinstance(r.content, dict)
        }
        if clean_source not in linked_prev_ids:
            return None

        from app.services.athena_cycle_archivist_service import AthenaCycleArchivistService

        cycle_arch_svc = AthenaCycleArchivistService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        if not cycle_arch_svc.has_source_cycle_conversational_history(
            patient_id=effective_patient_id,
            source_cycle_id=clean_source,
        ):
            return None

        idempotency_key = f"athena_cycle_memory|{effective_patient_id}|{clean_source}"

        # Patient-wide idempotency check by (patient_id, source_cycle_id) across ALL cycles
        for existing_job in self.list_jobs():
            if (
                existing_job.patient_id == effective_patient_id
                and existing_job.job_type == AutomationJobType.ATHENA_CYCLE_MEMORY_ARCHIVAL
                and existing_job.idempotency_key == idempotency_key
            ):
                return existing_job

        existing_lm, _existing_lm_id = cycle_arch_svc.find_lifetime_memory_for_source_cycle(
            patient_id=effective_patient_id,
            source_cycle_id=clean_source,
        )
        if existing_lm is not None:
            return None

        eff_available = (available_at_utc or self._now_utc()).isoformat()
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_target,
            job_type=AutomationJobType.ATHENA_CYCLE_MEMORY_ARCHIVAL,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_available,
        )

    def enqueue_weekly_consilium_c(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        sprint_number: int = 1,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues Stage 4 Step C: Athena's separate weekly wrap-up chat message to the patient.
        Triggered immediately upon completion of Step B.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None
        if not self.primary_service.is_primary_consilium_completed(clean_cycle):
            return None
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return None

        eff_available = (available_at_utc or self._now_utc()).isoformat()
        idempotency_key = f"weekly_consilium_step_c_{clean_cycle}_w{sprint_number}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.WEEKLY_CONSILIUM_C,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_available,
        )

    def _mark_step_a_job_completed_via_manual_run(
        self,
        *,
        cycle_id: str,
        sprint_number: int,
    ) -> Optional[AutomationJobRecord]:
        """
        If a `weekly_consilium_step_a` job for `(cycle_id, sprint_number)` exists in
        `pending` or `retryable_failure` status and Step A has already been completed
        (e.g. via manual `POST /api/v1/client/cascade/run-weekly`), marks the job
        as `completed` so the background worker does not redundantly claim it.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        step_a_key = f"weekly_consilium_step_a_{clean_cycle}_w{sprint_number}"
        step_a_job = self.get_job(clean_cycle, AutomationJobType.WEEKLY_CONSILIUM_A, step_a_key)
        if step_a_job is None:
            return None
        if step_a_job.status == AutomationJobStatus.COMPLETED:
            return step_a_job
        if step_a_job.status not in (
            AutomationJobStatus.PENDING,
            AutomationJobStatus.RETRYABLE_FAILURE,
        ):
            return step_a_job

        row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == step_a_job.job_id)
            .populate_existing()
            .first()
        )
        if row is None:
            return step_a_job
        content = dict(row.content or {})
        if content.get("status") not in (
            AutomationJobStatus.PENDING.value,
            AutomationJobStatus.RETRYABLE_FAILURE.value,
        ):
            return self._row_to_job_record(row)

        now_iso = self._now_utc().isoformat()
        content["status"] = AutomationJobStatus.COMPLETED.value
        content["lease_owner_id"] = None
        content["lease_expires_at_utc"] = None
        content["next_attempt_at_utc"] = None
        content["updated_at_utc"] = now_iso
        content["result_metadata"] = {
            "reused_existing": True,
            "sprint_id": f"sprint_{clean_cycle}_w{sprint_number}",
            "sprint_number": sprint_number,
            "completed_via": "manual_run_weekly",
            "completed_at_utc": now_iso,
        }
        stmt = (
            update(ModelReport)
            .where(ModelReport.report_id == row.report_id)
            .where(ModelReport.version == row.version)
            .values(content=content, version=int(row.version or 1) + 1)
        )
        res = self.db.execute(stmt)
        if res.rowcount == 1:
            self.db.commit()
        else:
            self.db.rollback()
        fresh = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == row.report_id)
            .populate_existing()
            .first()
        )
        return self._row_to_job_record(fresh) if fresh is not None else step_a_job

    def enqueue_post_weekly_followups(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        sprint_number: int = 1,
    ) -> Dict[str, Optional[AutomationJobRecord]]:
        """
        Coordinates post-Weekly Consilium follow-up automation (Step B -> Step C, plus
        Stage 8A.2 Referral Document Generation when needed) after a manual or recovered
        Weekly Consilium (Step A) run.
        Fully idempotent across repeated manual calls, retries, and concurrent worker runs.
        """
        result: Dict[str, Optional[AutomationJobRecord]] = {
            "step_a_job": None,
            "step_b_job": None,
            "step_c_job": None,
            "referral_document_job": None,
        }
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return result
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None or cycle.status != "active":
            return result
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return result
        if not self.primary_service.is_primary_consilium_completed(clean_cycle):
            return result
        if self.weekly_service.find_schedule_anchor_timestamp(clean_cycle) is None:
            return result

        sprint_id = f"sprint_{clean_cycle}_w{sprint_number}"
        if self.weekly_service.recover_completed_response(clean_cycle, sprint_id=sprint_id) is None:
            return result

        result["step_a_job"] = self._mark_step_a_job_completed_via_manual_run(
            cycle_id=clean_cycle,
            sprint_number=sprint_number,
        )

        step_b_job = self.enqueue_weekly_consilium_b(
            cycle_id=clean_cycle,
            patient_id=effective_patient_id,
            sprint_number=sprint_number,
        )
        result["step_b_job"] = step_b_job

        from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService

        plan_svc = AthenaWeeklyPlanService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        has_next_plan = (
            plan_svc.get_active_weekly_plan(clean_cycle, week_number=sprint_number + 1)
            is not None
        )
        is_step_b_done = (
            (step_b_job is not None and step_b_job.status == AutomationJobStatus.COMPLETED)
            or has_next_plan
        )
        if is_step_b_done:
            result["step_c_job"] = self.enqueue_weekly_consilium_c(
                cycle_id=clean_cycle,
                patient_id=effective_patient_id,
                sprint_number=sprint_number,
            )

        if self.weekly_service.needs_referral_document_generation(clean_cycle):
            result["referral_document_job"] = self.enqueue_referral_document_generation(
                cycle_id=clean_cycle,
                patient_id=effective_patient_id,
            )

        return result

    def enqueue_lab_revision(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        target_ledger_version: int = 1,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues Stage 6B: background Ten-Model Lab Revision Consilium.
        Triggered when a pending task passes debounce, cooldown, and OCR checks.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None:
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None

        eff_available = (available_at_utc or self._now_utc()).isoformat()
        idempotency_key = f"lab_revision_{clean_cycle}_v{target_ledger_version}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.LAB_REVISION,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_available,
        )

    def enqueue_referral_document_generation(
        self,
        cycle_id: str,
        patient_id: Optional[str] = None,
        referral_id: Optional[str] = None,
        sprint_id: Optional[str] = None,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Enqueues Stage 8A.2 background Referral Document Generation (Flash -> Pro).
        Strictly requires an active medical cycle and an active referral lifecycle state.
        Deterministic idempotency_key prevents duplicate jobs for the same referral sprint.
        """
        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None or cycle.status != "active":
            return None
        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None

        ref_state = self.weekly_service.get_referral_lifecycle_state(clean_cycle)
        if not ref_state or ref_state.get("status") not in ("generating_document", "document_ready"):
            return None

        eff_ref_id = (referral_id or str(ref_state.get("referral_id") or "")).strip()
        eff_sprint_id = (
            sprint_id
            or str(ref_state.get("pending_document_sprint_id") or ref_state.get("sprint_id") or "")
        ).strip()
        if not eff_ref_id:
            return None

        eff_available = (available_at_utc or self._now_utc()).isoformat()
        idempotency_key = (
            f"referral_doc_{clean_cycle}_{eff_ref_id}_{eff_sprint_id}"
            if eff_sprint_id
            else f"referral_doc_{clean_cycle}_{eff_ref_id}"
        )
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.REFERRAL_DOCUMENT_GENERATION,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_available,
        )

    def enqueue_referral_followup_reminder(
        self,
        cycle_id: str,
        patient_id: Optional[str] = None,
        *,
        referral_id: Optional[str] = None,
        target_interval: Optional[int] = None,
        available_at_utc: Optional[datetime] = None,
        max_attempts: int = DEFAULT_JOB_MAX_ATTEMPTS,
    ) -> Optional[AutomationJobRecord]:
        """
        Stage 8A.4: Enqueues a durable `referral_followup_reminder` job for an active
        referral once a 168-hour interval has completed (or scheduled at `available_at_utc`).
        Never enqueues for non-active cycles or `visit_confirmed` referrals.
        """
        clean_cycle = cycle_id.strip()
        cycle = self.cycle_repo.get(clean_cycle)
        if cycle is None or cycle.status != "active":
            return None

        effective_patient_id = (patient_id or cycle.patient_id or "").strip()
        if not effective_patient_id:
            return None

        sched = self.weekly_service.get_referral_followup_reminder_schedule(
            clean_cycle, as_of=self._now_utc()
        )
        if not sched.get("eligible"):
            return None

        eff_ref_id = (referral_id or sched.get("referral_id") or "").strip()
        if not eff_ref_id:
            return None

        eff_interval = int(target_interval if target_interval is not None else sched.get("target_interval", 1))
        if eff_interval < 1:
            eff_interval = 1

        if available_at_utc is not None:
            eff_available = available_at_utc.isoformat()
        else:
            eff_available = str(sched.get("due_at_utc") or self._now_utc().isoformat())

        idempotency_key = f"referral_reminder_{clean_cycle}_{eff_ref_id}_i{eff_interval}"
        return self.enqueue_or_get_job(
            patient_id=effective_patient_id,
            cycle_id=clean_cycle,
            job_type=AutomationJobType.REFERRAL_FOLLOWUP_REMINDER,
            idempotency_key=idempotency_key,
            max_attempts=max_attempts,
            next_attempt_at_utc=eff_available,
        )

    def cancel_pending_referral_reminders(
        self,
        cycle_id: str,
        *,
        referral_id: Optional[str] = None,
        reason: str = "visit_confirmed",
        commit: bool = True,
    ) -> int:
        """
        Stage 8A.4: Marks any PENDING or RETRYABLE_FAILURE `referral_followup_reminder`
        jobs for `cycle_id` (and `referral_id` if provided) as COMPLETED with
        `skipped=True` so confirmed visits or closed cycles never execute stale reminders.
        """
        clean_cycle = cycle_id.strip()
        rows = (
            self.db.query(ModelReport)
            .filter(ModelReport.cycle_id == clean_cycle)
            .filter(ModelReport.model == AUTOMATION_SCHEDULER_MODEL)
            .filter(ModelReport.report_type.like(f"{AUTOMATION_JOB_REPORT_PREFIX}%"))
            .populate_existing()
            .all()
        )
        now_iso = self._now_utc().isoformat()
        cancelled = 0
        for row in rows:
            content = dict(row.content or {})
            if content.get("job_type") != AutomationJobType.REFERRAL_FOLLOWUP_REMINDER.value:
                continue
            if content.get("status") not in (
                AutomationJobStatus.PENDING.value,
                AutomationJobStatus.RETRYABLE_FAILURE.value,
            ):
                continue
            idem = str(content.get("idempotency_key") or "")
            if referral_id and f"_{referral_id}_" not in idem:
                continue

            content["status"] = AutomationJobStatus.COMPLETED.value
            content["lease_owner_id"] = None
            content["lease_expires_at_utc"] = None
            content["updated_at_utc"] = now_iso
            content["result_metadata"] = {
                "skipped": True,
                "reason": reason,
                "cancelled_at_utc": now_iso,
            }
            row.content = content
            row.version = int(row.version or 1) + 1
            stmt = (
                update(ModelReport)
                .where(ModelReport.report_id == row.report_id)
                .values(content=content, version=int(row.version or 1))
            )
            self.db.execute(stmt)
            cancelled += 1

        if commit and cancelled > 0:
            self.db.commit()
        return cancelled

    def cancel_all_pending_jobs_for_cycle(
        self,
        cycle_id: str,
        *,
        reason: str = "neo_cycle_transition",
        commit: bool = True,
    ) -> int:
        """
        Stage 8B.1: Atomically marks all PENDING and RETRYABLE_FAILURE automation jobs
        for `cycle_id` as COMPLETED with `skipped=True` so jobs belonging to an old cycle
        never execute after cycle closure or transition to Neo reassessment.
        """
        clean_cycle = cycle_id.strip()
        rows = (
            self.db.query(ModelReport)
            .filter(ModelReport.cycle_id == clean_cycle)
            .filter(ModelReport.model == AUTOMATION_SCHEDULER_MODEL)
            .filter(ModelReport.report_type.like(f"{AUTOMATION_JOB_REPORT_PREFIX}%"))
            .populate_existing()
            .all()
        )
        now_iso = self._now_utc().isoformat()
        cancelled = 0
        for row in rows:
            content = dict(row.content or {})
            if content.get("status") not in (
                AutomationJobStatus.PENDING.value,
                AutomationJobStatus.RETRYABLE_FAILURE.value,
            ):
                continue

            content["status"] = AutomationJobStatus.COMPLETED.value
            content["lease_owner_id"] = None
            content["lease_expires_at_utc"] = None
            content["updated_at_utc"] = now_iso
            content["result_metadata"] = {
                "skipped": True,
                "reason": reason,
                "cancelled_at_utc": now_iso,
            }
            row.content = content
            row.version = int(row.version or 1) + 1
            stmt = (
                update(ModelReport)
                .where(ModelReport.report_id == row.report_id)
                .values(content=content, version=int(row.version or 1))
            )
            self.db.execute(stmt)
            cancelled += 1

        if commit and cancelled > 0:
            self.db.commit()
        return cancelled

    def _has_due_weekly_consilium_job(self, cycle_id: str, now_dt: datetime) -> bool:
        """
        Returns True if a Weekly Consilium job (Step A, B, or C) is currently due or
        actively running for `cycle_id` so Weekly Summary (Step C) delivers the active
        referral follow-up first without racing a duplicate standalone reminder.
        """
        weekly_types = {
            AutomationJobType.WEEKLY_CONSILIUM_A,
            AutomationJobType.WEEKLY_CONSILIUM_B,
            AutomationJobType.WEEKLY_CONSILIUM_C,
        }
        for job in self.list_jobs(cycle_id=cycle_id):
            if job.job_type not in weekly_types:
                continue
            if job.status == AutomationJobStatus.RUNNING:
                return True
            if job.status in (AutomationJobStatus.PENDING, AutomationJobStatus.RETRYABLE_FAILURE):
                next_dt = self._parse_iso_utc(job.next_attempt_at_utc)
                if next_dt is None or next_dt <= now_dt:
                    return True
        return False

    def get_job_by_id(self, job_id: str) -> Optional[AutomationJobRecord]:
        row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == job_id.strip())
            .populate_existing()
            .first()
        )
        if row is None:
            return None
        return self._row_to_job_record(row)

    def get_job(
        self,
        cycle_id: str,
        job_type: AutomationJobType | str = AutomationJobType.POST_PRIMARY_INIT,
        idempotency_key: Optional[str] = None,
    ) -> Optional[AutomationJobRecord]:
        clean_cycle = cycle_id.strip()
        resolved_type = (
            job_type
            if isinstance(job_type, AutomationJobType)
            else AutomationJobType(str(job_type).strip())
        )
        clean_idem = (
            idempotency_key.strip()
            if (idempotency_key and idempotency_key.strip())
            else self.default_idempotency_key(clean_cycle, resolved_type)
        )
        job_id, _ = self.compute_job_identifiers(clean_cycle, resolved_type, clean_idem)
        return self.get_job_by_id(job_id)

    def list_jobs(
        self,
        *,
        cycle_id: Optional[str] = None,
        patient_id: Optional[str] = None,
        status: Optional[AutomationJobStatus | str] = None,
    ) -> List[AutomationJobRecord]:
        query = (
            self.db.query(ModelReport)
            .filter(ModelReport.model == AUTOMATION_SCHEDULER_MODEL)
            .filter(ModelReport.report_type.like(f"{AUTOMATION_JOB_REPORT_PREFIX}%"))
        )
        if cycle_id is not None and cycle_id.strip():
            query = query.filter(ModelReport.cycle_id == cycle_id.strip())
        rows = query.populate_existing().all()

        target_status = (
            status.value
            if isinstance(status, AutomationJobStatus)
            else (str(status).strip() if status is not None else None)
        )
        clean_patient = patient_id.strip() if (patient_id and patient_id.strip()) else None

        records: List[AutomationJobRecord] = []
        for row in rows:
            try:
                rec = self._row_to_job_record(row)
            except Exception:
                continue
            if clean_patient and rec.patient_id != clean_patient:
                continue
            if target_status and rec.status.value != target_status:
                continue
            records.append(rec)

        records.sort(key=lambda r: (r.created_at_utc, r.job_id))
        return records

    def discover_and_enqueue_jobs(
        self, *, discover_daily_journals: Optional[bool] = None
    ) -> List[AutomationJobRecord]:
        """
        Durable job discovery across server restarts:
        Scans active medical cycles associated with a patient.
        - NEVER enqueues or runs first Primary Consilium (which is strictly manual).
        - If manual Primary Consilium has completed for an active cycle, ensures the
          `post_primary_init` job is durably registered in SQLite.
        - If daily journals are enabled, discovers completed daily observation windows
          and enqueues `daily_journal_closure` jobs.
        """
        should_discover_dj = (
            discover_daily_journals
            if discover_daily_journals is not None
            else self.enable_daily_journal
        )
        active_cycles = (
            self.db.query(MedicalCycle)
            .filter(MedicalCycle.status == "active")
            .filter(MedicalCycle.patient_id.isnot(None))
            .populate_existing()
            .all()
        )
        discovered: List[AutomationJobRecord] = []
        for cycle in active_cycles:
            if not cycle.patient_id or not cycle.patient_id.strip():
                continue
            if not (
                self.primary_service.is_primary_consilium_completed(cycle.cycle_id)
                or self.primary_service.is_neo_consilium_activated(cycle.cycle_id)
            ):
                # First Primary Consilium is strictly manual — never auto-enqueue after intake
                continue
            job = self.enqueue_post_primary_init(
                cycle_id=cycle.cycle_id,
                patient_id=cycle.patient_id,
            )
            if job is not None:
                discovered.append(job)

            # Discover first_planned_question if anchor T0 established and initial greeting exists
            # HR-03A §2: Stage 2 scheduling is mandatory after Stage 1 in BOTH Primary and NEO.
            anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle.cycle_id)
            existing_greeting = self.athena_service.find_existing_post_primary_initial_greeting(cycle.cycle_id)
            if anchor_dt is not None and existing_greeting is not None:
                has_unanswered = self.athena_service.has_unanswered_routine_question(cycle.cycle_id)
                q1_key = f"first_planned_q_{cycle.cycle_id}"
                existing_q1_job = self.get_job(
                    cycle_id=cycle.cycle_id,
                    job_type=AutomationJobType.FIRST_PLANNED_QUESTION,
                    idempotency_key=q1_key,
                )
                if not has_unanswered and existing_q1_job is None:
                    q1_job = self.enqueue_first_planned_question(
                        cycle_id=cycle.cycle_id,
                        patient_id=cycle.patient_id,
                        available_at_utc=anchor_dt + timedelta(seconds=30),
                    )
                    if q1_job is not None:
                        discovered.append(q1_job)

            # Discover automatic weekly consilium (Steps A, B, C) if enabled
            # Runs before daily question discovery so due weekly boundary jobs (A -> B -> C)
            # are enqueued and prioritized before Week N+1 Day 1 daily questions.
            if self.enable_automatic_weekly:
                self.weekly_service.reconcile_weekly_chat_rollover(cycle.cycle_id, commit=True)
                anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle.cycle_id)
                if anchor_dt is not None:
                    n = 1
                    while True:
                        due_at = anchor_dt + timedelta(hours=168 * n)
                        step_a_key = f"weekly_consilium_step_a_{cycle.cycle_id}_w{n}"
                        step_a_job = self.get_job(cycle.cycle_id, AutomationJobType.WEEKLY_CONSILIUM_A, step_a_key)

                        has_completed_step_a_reports = (
                            self.weekly_service.recover_completed_response(
                                cycle.cycle_id, sprint_id=f"sprint_{cycle.cycle_id}_w{n}"
                            )
                            is not None
                        )
                        is_step_a_done = (
                            (step_a_job is not None and step_a_job.status == AutomationJobStatus.COMPLETED)
                            or has_completed_step_a_reports
                        )

                        if not is_step_a_done:
                            if step_a_job is None:
                                job = self.enqueue_weekly_consilium_a(
                                    cycle_id=cycle.cycle_id,
                                    patient_id=cycle.patient_id,
                                    sprint_number=n,
                                    available_at_utc=due_at,
                                )
                                if job is not None:
                                    discovered.append(job)
                            break
                        else:
                            if (
                                has_completed_step_a_reports
                                and step_a_job is not None
                                and step_a_job.status in (
                                    AutomationJobStatus.PENDING,
                                    AutomationJobStatus.RETRYABLE_FAILURE,
                                )
                            ):
                                self._mark_step_a_job_completed_via_manual_run(
                                    cycle_id=cycle.cycle_id,
                                    sprint_number=n,
                                )

                            step_b_key = f"weekly_consilium_step_b_{cycle.cycle_id}_w{n}"
                            step_b_job = self.get_job(cycle.cycle_id, AutomationJobType.WEEKLY_CONSILIUM_B, step_b_key)
                            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
                            plan_svc = AthenaWeeklyPlanService(db=self.db, gateway=self.gateway, now_provider=self.now_provider)
                            has_next_plan = plan_svc.get_active_weekly_plan(cycle.cycle_id, week_number=n + 1) is not None
                            is_step_b_done = (
                                (step_b_job is not None and step_b_job.status == AutomationJobStatus.COMPLETED)
                                or has_next_plan
                            )

                            if not is_step_b_done:
                                if step_b_job is None:
                                    job = self.enqueue_weekly_consilium_b(
                                        cycle_id=cycle.cycle_id,
                                        patient_id=cycle.patient_id,
                                        sprint_number=n,
                                    )
                                    if job is not None:
                                        discovered.append(job)
                                break
                            else:
                                step_c_key = f"weekly_consilium_step_c_{cycle.cycle_id}_w{n}"
                                step_c_job = self.get_job(cycle.cycle_id, AutomationJobType.WEEKLY_CONSILIUM_C, step_c_key)
                                has_wrapup = (
                                    self.athena_service._find_idempotent_turn(
                                        cycle.cycle_id, f"athena_weekly_wrapup_{cycle.cycle_id}_w{n}"
                                    ) is not None
                                    or self.weekly_service.has_weekly_wrapup_message(cycle.cycle_id, n)
                                )
                                if has_wrapup and not self.weekly_service.is_weekly_chat_rollover_completed(cycle.cycle_id, n):
                                    self.weekly_service.complete_weekly_chat_rollover(
                                        cycle.cycle_id,
                                        completed_week_number=n,
                                        commit=True,
                                    )
                                is_rollover_done = self.weekly_service.is_weekly_chat_rollover_completed(
                                    cycle.cycle_id, n
                                )
                                is_step_c_done = (
                                    (
                                        (step_c_job is not None and step_c_job.status == AutomationJobStatus.COMPLETED)
                                        or has_wrapup
                                    )
                                    and is_rollover_done
                                )

                                if not is_step_c_done:
                                    if step_c_job is None:
                                        job = self.enqueue_weekly_consilium_c(
                                            cycle_id=cycle.cycle_id,
                                            patient_id=cycle.patient_id,
                                            sprint_number=n,
                                        )
                                        if job is not None:
                                            discovered.append(job)
                                    break
                                else:
                                    n += 1
                                    if n > 52:
                                        break

            # HR-03A §6 (G-11): Daily / Wellness automations MUST wait until ATHENA Stage 1 + Stage 2
            # initialization completes in the current cycle_id (prevents NEO `neo_activation_t0` from
            # triggering DAILY_PLANNED_QUESTION, DAILY_JOURNAL_CLOSURE, or WELLNESS_DAILY prematurely).
            athena_two_stage_ready = self._is_athena_two_stage_init_completed(cycle.cycle_id)

            # Discover server-scheduled daily question session for Days 2-7 and Week 2+ (C3-C3.B / C3-E.H)
            if athena_two_stage_ready and self.enable_server_daily_questions and self.enable_weekly_plan:
                now_for_daily = self._now_utc()
                if not self._has_due_weekly_consilium_job(cycle.cycle_id, now_for_daily):
                    sched = self.evaluate_daily_session_schedule(
                        cycle.cycle_id, as_of=now_for_daily
                    )
                    if sched.get("eligible") is True:
                        avail_dt = self._parse_iso_utc(sched.get("eligible_start_utc")) or now_for_daily
                        dq_job = self.enqueue_daily_planned_question(
                            cycle_id=cycle.cycle_id,
                            patient_id=cycle.patient_id,
                            calendar_week=int(sched["calendar_week"]),
                            calendar_day=int(sched["calendar_day"]),
                            available_at_utc=avail_dt,
                        )
                        if dq_job is not None:
                            discovered.append(dq_job)

            # Discover completed observation days requiring daily journal closure
            if athena_two_stage_ready and should_discover_dj:
                anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle.cycle_id)
                if anchor_dt is not None:
                    candidate_pairs: Set[Tuple[int, int]] = set()

                    # Strictly completed 24h observation windows relative to T0 (end_dt <= now_utc).
                    # Never prematurely close a daily journal merely because an early wake-up
                    # or midday WellnessDailyReport was saved inside an ongoing 24h window.
                    completed_windows = self.journal_service.get_completed_daily_windows(
                        cycle.cycle_id, as_of=self._now_utc()
                    )
                    for w, d, _, _ in completed_windows:
                        candidate_pairs.add((w, d))

                    for w, d in sorted(candidate_pairs):
                        existing_journal = self.journal_service.get_daily_journal(
                            cycle.cycle_id, w, d
                        )
                        needs_closure = existing_journal is None or (
                            not existing_journal.athena_clinical_assessment.is_available
                            and self.journal_service.has_substantive_daily_evidence(
                                existing_journal
                            )
                        )
                        if needs_closure:
                            dj_job = self.enqueue_daily_journal_closure(
                                cycle_id=cycle.cycle_id,
                                patient_id=cycle.patient_id,
                                calendar_week=w,
                                calendar_day=d,
                            )
                            if dj_job is not None:
                                discovered.append(dj_job)

            # Discover pending daily wellness analysis if enabled
            if athena_two_stage_ready and self.enable_wellness_daily:
                anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle.cycle_id)
                if anchor_dt is not None:
                    pending_wellness = self.wellness_service.get_pending_wellness_windows(
                        cycle.cycle_id, as_of=self._now_utc()
                    )
                    for w, d, trig in pending_wellness:
                        existing_wellness = self.wellness_service.get_daily_wellness_report(
                            cycle.cycle_id, w, d
                        )
                        if existing_wellness is None:
                            w_job = self.enqueue_wellness_daily(
                                cycle_id=cycle.cycle_id,
                                patient_id=cycle.patient_id,
                                calendar_week=w,
                                calendar_day=d,
                                trigger=trig,
                            )
                            if w_job is not None:
                                discovered.append(w_job)

            # Discover completed-day User Wellness Report finalizations ONLY when explicitly enabled
            if athena_two_stage_ready and self.enable_wellness_user_finalization:
                anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle.cycle_id)
                if anchor_dt is not None:
                    completed_user_days = self.wellness_service.get_completed_pending_user_wellness_windows(
                        cycle.cycle_id, as_of=self._now_utc()
                    )
                    for w, d in completed_user_days:
                        uf_job = self.enqueue_wellness_user_finalization(
                            cycle_id=cycle.cycle_id,
                            patient_id=cycle.patient_id,
                            calendar_week=w,
                            calendar_day=d,
                        )
                        if uf_job is not None:
                            discovered.append(uf_job)

            # Stage 8A.2: Discover unfinished Referral Document Generation (Flash -> Pro) for active cycles
            if self.weekly_service.needs_referral_document_generation(cycle.cycle_id):
                ref_doc_job = self.enqueue_referral_document_generation(
                    cycle_id=cycle.cycle_id,
                    patient_id=cycle.patient_id,
                )
                if ref_doc_job is not None:
                    discovered.append(ref_doc_job)

            # Stage 8A.4: Discover due 168-hour Referral Follow-up Reminders for active cycles
            now_dt = self._now_utc()
            rem_sched = self.weekly_service.get_referral_followup_reminder_schedule(
                cycle.cycle_id, as_of=now_dt
            )
            if rem_sched.get("eligible") and rem_sched.get("is_due"):
                if not self._has_due_weekly_consilium_job(cycle.cycle_id, now_dt):
                    rem_job = self.enqueue_referral_followup_reminder(
                        cycle_id=cycle.cycle_id,
                        patient_id=cycle.patient_id,
                        referral_id=str(rem_sched.get("referral_id") or ""),
                        target_interval=int(rem_sched.get("target_interval") or 1),
                    )
                    if rem_job is not None:
                        discovered.append(rem_job)

        # Discover background Lab Revision tasks if enabled
        if self.enable_lab_revision:
            ready_tasks = self.lab_scheduling_service.get_ready_tasks_for_execution()
            for t in ready_tasks:
                job = self.enqueue_lab_revision(
                    cycle_id=t.cycle_id,
                    patient_id=t.patient_id,
                    target_ledger_version=t.target_ledger_version,
                )
                if job is not None:
                    discovered.append(job)
        return discovered

    # ==========================================================================
    # MULTI-PROCESS ATOMIC CLAIM, LEASE HEARTBEAT & RETRY STATE MACHINE
    # ==========================================================================

    def is_job_claimable(
        self,
        record: AutomationJobRecord,
        now_dt: Optional[datetime] = None,
    ) -> bool:
        effective_now = now_dt or self._now_utc()
        if record.status in (
            AutomationJobStatus.COMPLETED,
            AutomationJobStatus.TERMINAL_FAILURE,
        ):
            return False

        if record.status == AutomationJobStatus.PENDING:
            next_dt = self._parse_iso_utc(record.next_attempt_at_utc)
            return next_dt is None or next_dt <= effective_now

        if record.status == AutomationJobStatus.RETRYABLE_FAILURE:
            if record.attempts >= record.max_attempts:
                return False
            next_dt = self._parse_iso_utc(record.next_attempt_at_utc)
            return next_dt is None or next_dt <= effective_now

        if record.status == AutomationJobStatus.RUNNING:
            # Recoverable only if the previous worker's lease has expired
            expires_dt = self._parse_iso_utc(record.lease_expires_at_utc)
            return expires_dt is not None and expires_dt <= effective_now

        return False

    def claim_job(self, job_id: str) -> Optional[AutomationJobRecord]:
        """
        Atomically claims a due or lease-expired job in SQLite using `BEGIN IMMEDIATE`
        and version-fenced conditional UPDATE. Guarantees at most one worker claims
        a logical job attempt across threads and processes.
        """
        clean_id = job_id.strip()
        now_dt = self._now_utc()
        now_iso = now_dt.isoformat()

        try:
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.rollback()
            bind = self.db.get_bind()
            if bind is not None and bind.dialect.name == "sqlite":
                self.db.execute(sql_text("BEGIN IMMEDIATE"))

            row = (
                self.db.query(ModelReport)
                .filter(ModelReport.report_id == clean_id)
                .populate_existing()
                .first()
            )
            if row is None:
                self.db.rollback()
                return None

            record = self._row_to_job_record(row)
            if not self.is_job_claimable(record, now_dt):
                self.db.rollback()
                return None

            # If a running job's lease expired after exhausting max_attempts, mark terminal_failure
            if (
                record.status == AutomationJobStatus.RUNNING
                and record.attempts >= record.max_attempts
            ):
                term_content = dict(row.content or {})
                term_content["status"] = AutomationJobStatus.TERMINAL_FAILURE.value
                term_content["lease_owner_id"] = None
                term_content["lease_expires_at_utc"] = None
                term_content["next_attempt_at_utc"] = None
                term_content["updated_at_utc"] = now_iso
                term_content["last_error"] = {
                    "error_type": "LeaseExpiredMaxAttemptsExceeded",
                    "message": (
                        f"Job lease expired on attempt {record.attempts}/{record.max_attempts}; "
                        "transitioning to terminal_failure."
                    ),
                    "failed_at_utc": now_iso,
                    "attempt": record.attempts,
                    "retryable": False,
                }
                stmt = (
                    update(ModelReport)
                    .where(ModelReport.report_id == clean_id)
                    .where(ModelReport.version == row.version)
                    .values(content=term_content, version=ModelReport.version + 1)
                )
                self.db.execute(stmt)
                self.db.commit()
                return None

            lease_owner_id = f"auto_lease_{uuid.uuid4().hex}"
            expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
            new_attempts = record.attempts + 1

            updated_content = dict(row.content or {})
            updated_content["status"] = AutomationJobStatus.RUNNING.value
            updated_content["attempts"] = new_attempts
            updated_content["lease_owner_id"] = lease_owner_id
            updated_content["lease_expires_at_utc"] = expires_dt.isoformat()
            updated_content["renewed_at_utc"] = now_iso
            updated_content["updated_at_utc"] = now_iso

            stmt = (
                update(ModelReport)
                .where(ModelReport.report_id == clean_id)
                .where(ModelReport.version == row.version)
                .values(content=updated_content, version=ModelReport.version + 1)
            )
            res = self.db.execute(stmt)
            if res.rowcount != 1:
                self.db.rollback()
                return None

            self.db.commit()
            fresh_row = (
                self.db.query(ModelReport)
                .filter(ModelReport.report_id == clean_id)
                .populate_existing()
                .first()
            )
            return self._row_to_job_record(fresh_row) if fresh_row is not None else None
        except (IntegrityError, OperationalError):
            self.db.rollback()
            return None

    def renew_job_lease(
        self,
        job_id: str,
        lease_owner_id: str,
        db: Optional[Session] = None,
    ) -> AutomationJobRecord:
        """
        Verifies ownership of `lease_owner_id` and extends `lease_expires_at_utc`.
        Safe to invoke from a separate SQLAlchemy session in the background heartbeat.
        Raises `ConsiliumConcurrencyConflictError` if lease ownership was lost.
        """
        target_db = db or self.db
        clean_id = job_id.strip()
        row = (
            target_db.query(ModelReport)
            .filter(ModelReport.report_id == clean_id)
            .populate_existing()
            .first()
        )
        content = dict(row.content or {}) if row is not None else {}
        if (
            row is None
            or content.get("status") != AutomationJobStatus.RUNNING.value
            or content.get("lease_owner_id") != lease_owner_id
        ):
            raise ConsiliumConcurrencyConflictError(
                f"Automation job lease '{lease_owner_id}' for job '{clean_id}' "
                "is no longer owned by this worker; aborting execution."
            )

        now_dt = self._now_utc()
        now_iso = now_dt.isoformat()
        new_expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)

        updated_content = dict(content)
        updated_content["renewed_at_utc"] = now_iso
        updated_content["lease_expires_at_utc"] = new_expires_dt.isoformat()
        updated_content["renewal_count"] = int(updated_content.get("renewal_count", 0)) + 1
        updated_content["updated_at_utc"] = now_iso

        stmt = (
            update(ModelReport)
            .where(ModelReport.report_id == clean_id)
            .where(ModelReport.version == row.version)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            .values(content=updated_content, version=ModelReport.version + 1)
        )
        res = target_db.execute(stmt)
        if res.rowcount != 1:
            target_db.rollback()
            raise ConsiliumConcurrencyConflictError(
                f"Automation job lease '{lease_owner_id}' for job '{clean_id}' "
                "was lost during renewal; aborting execution."
            )
        target_db.commit()

        refreshed = (
            target_db.query(ModelReport)
            .filter(ModelReport.report_id == clean_id)
            .populate_existing()
            .first()
        )
        return self._row_to_job_record(refreshed)

    def complete_job(
        self,
        job_id: str,
        lease_owner_id: str,
        result_metadata: Optional[Dict[str, Any]] = None,
    ) -> AutomationJobRecord:
        """
        Transitions a claimed running job to `completed` with owner fencing.
        """
        clean_id = job_id.strip()
        row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == clean_id)
            .populate_existing()
            .first()
        )
        content = dict(row.content or {}) if row is not None else {}
        if (
            row is None
            or content.get("status") != AutomationJobStatus.RUNNING.value
            or content.get("lease_owner_id") != lease_owner_id
        ):
            raise ConsiliumConcurrencyConflictError(
                f"Cannot complete job '{clean_id}': lease '{lease_owner_id}' is no longer active."
            )

        now_iso = self._now_utc().isoformat()
        updated_content = dict(content)
        updated_content["status"] = AutomationJobStatus.COMPLETED.value
        updated_content["lease_owner_id"] = None
        updated_content["lease_expires_at_utc"] = None
        updated_content["next_attempt_at_utc"] = None
        updated_content["result_metadata"] = dict(result_metadata or {})
        updated_content["updated_at_utc"] = now_iso

        stmt = (
            update(ModelReport)
            .where(ModelReport.report_id == clean_id)
            .where(ModelReport.version == row.version)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            .values(content=updated_content, version=ModelReport.version + 1)
        )
        res = self.db.execute(stmt)
        if res.rowcount != 1:
            self.db.rollback()
            raise ConsiliumConcurrencyConflictError(
                f"Cannot complete job '{clean_id}': lease '{lease_owner_id}' was superseded."
            )
        self.db.commit()

        fresh = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == clean_id)
            .populate_existing()
            .first()
        )
        return self._row_to_job_record(fresh)

    def fail_job(
        self,
        job_id: str,
        lease_owner_id: str,
        error: BaseException,
        *,
        retryable: bool = True,
    ) -> Optional[AutomationJobRecord]:
        """
        Records a job failure with bounded exponential backoff (`retryable_failure`)
        or transitions to `terminal_failure` when `attempts >= max_attempts` or
        `retryable` is False. Never overwrites a job if `lease_owner_id` was already
        superseded by another worker.
        """
        clean_id = job_id.strip()
        try:
            self.db.rollback()
        except Exception:
            pass

        row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == clean_id)
            .populate_existing()
            .first()
        )
        if row is None:
            return None
        content = dict(row.content or {})
        if content.get("lease_owner_id") != lease_owner_id:
            return self._row_to_job_record(row)

        record = self._row_to_job_record(row)
        now_dt = self._now_utc()
        now_iso = now_dt.isoformat()

        can_retry = bool(retryable and record.attempts < record.max_attempts)
        if can_retry:
            target_status = AutomationJobStatus.RETRYABLE_FAILURE
            delay_seconds = min(
                self.max_backoff_seconds,
                self.base_backoff_seconds * (2 ** max(0, record.attempts - 1)),
            )
            next_attempt_iso: Optional[str] = (
                now_dt + timedelta(seconds=delay_seconds)
            ).isoformat()
        else:
            target_status = AutomationJobStatus.TERMINAL_FAILURE
            next_attempt_iso = None

        updated_content = dict(content)
        updated_content["status"] = target_status.value
        updated_content["lease_owner_id"] = None
        updated_content["lease_expires_at_utc"] = None
        updated_content["next_attempt_at_utc"] = next_attempt_iso
        updated_content["updated_at_utc"] = now_iso
        updated_content["last_error"] = {
            "error_type": type(error).__name__,
            "message": str(error),
            "failed_at_utc": now_iso,
            "attempt": record.attempts,
            "retryable": can_retry,
        }

        stmt = (
            update(ModelReport)
            .where(ModelReport.report_id == clean_id)
            .where(ModelReport.version == row.version)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            .values(content=updated_content, version=ModelReport.version + 1)
        )
        res = self.db.execute(stmt)
        if res.rowcount != 1:
            self.db.rollback()
            fresh = (
                self.db.query(ModelReport)
                .filter(ModelReport.report_id == clean_id)
                .populate_existing()
                .first()
            )
            return self._row_to_job_record(fresh) if fresh is not None else None

        self.db.commit()
        fresh = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == clean_id)
            .populate_existing()
            .first()
        )
        return self._row_to_job_record(fresh) if fresh is not None else None

    async def _execute_with_job_lease_renewal(
        self,
        job_id: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        """
        Executes `coro_factory` while periodically renewing `lease_owner_id` in an
        isolated SQLAlchemy session (`hb_session`), never sharing `self.db` across tasks.
        """
        self.renew_job_lease(job_id, lease_owner_id)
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
                                self.renew_job_lease(
                                    job_id, lease_owner_id, db=hb_session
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

        self.renew_job_lease(job_id, lease_owner_id)
        return result

    # ==========================================================================
    # STAGE A1/A2 WORKFLOW EXECUTION
    # ==========================================================================

    @staticmethod
    def _is_retryable_exception(exc: BaseException) -> bool:
        if isinstance(
            exc,
            (
                GeminiGatewayError,
                ConsiliumConcurrencyConflictError,
                ReportVersionConflictError,
                OperationalError,
                TimeoutError,
                asyncio.TimeoutError,
            ),
        ):
            return True
        if isinstance(exc, HTTPException):
            return exc.status_code in (408, 409, 429, 500, 502, 503, 504)
        return False

    def _is_athena_two_stage_init_completed(self, cycle_id: str) -> bool:
        """
        HR-03A Shared Server-Side Gate Check (G-01 / G-11):
        Delegates to Mode2VitalsMonitoringService.evaluate_monitoring_activation_gate so
        monitoring directives, Mode 2, and daily/wellness automations share one single
        authoritative definition of ATHENA Stage 1 + Stage 2 completion in `cycle_id`.
        """
        from app.services.mode2_vitals_service import Mode2VitalsMonitoringService

        mode2_svc = Mode2VitalsMonitoringService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        return mode2_svc.is_monitoring_activation_permitted(cycle_id)

    async def _execute_post_primary_init(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage A1 post-Primary initialization (`post_primary_init`):
        1. Verifies patient/cycle ownership and that manual Primary Consilium is completed.
        2. Yields if a cycle consilium coordination lock (`lock_consilium_coord_{cycle_id}`) is active.
        3. Generates or retrieves Athena's 7-day Weekly Plan (Stage 1).
        4. If a valid post-Primary initial greeting / T0 schedule anchor already exists
           (e.g., created by the Flutter app), reuses it without calling Gemini.
        5. Otherwise invokes `AthenaChatService.handle_turn` with `event_type="initial_greeting"`
           and the job's stable cycle-scoped idempotency key (`athena_init_greeting_{cycle_id}`).
        6. Enqueues the first planned question (`first_planned_question`) with next_attempt_at_utc = T0 + 30s.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        if not self.primary_service.is_primary_consilium_completed(job.cycle_id):
            raise ConsiliumContextMissingError(
                f"Cannot execute post-Primary initialization for cycle '{job.cycle_id}': "
                "manual Primary Consilium is not completed."
            )

        active_consilium_lock = self.weekly_service._get_active_in_flight_lock(job.cycle_id)
        if active_consilium_lock is not None:
            lock_content = active_consilium_lock.content or {}
            raise ConsiliumConcurrencyConflictError(
                f"Consilium lease active for cycle '{job.cycle_id}' "
                f"(until {lock_content.get('expires_at_utc')}); deferring post-Primary initialization."
            )

        # 1. If weekly plan is enabled, generate and save Athena's 7-day Weekly Plan (Stage 1)
        plan_id = None
        q1_available_at = None
        try:
            if self.enable_weekly_plan:
                from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
                plan_service = AthenaWeeklyPlanService(
                    db=self.db, gateway=self.gateway, now_provider=self.now_provider
                )
                plan = await plan_service.create_or_get_weekly_plan(job.cycle_id, week_number=1)
                plan_id = plan.plan_id

            # 2. Execute or reuse initial greeting at T0
            existing_greeting = self.athena_service.find_existing_post_primary_initial_greeting(
                job.cycle_id
            )
            if existing_greeting is not None:
                anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(job.cycle_id)
                reused = True
                msg_id = existing_greeting.message_id
                effective_anchor = anchor_dt or self._now_utc()
            else:
                response = await self.athena_service.handle_turn(
                    patient_id=job.patient_id,
                    cycle_id=job.cycle_id,
                    request=AthenaChatRequest(
                        message="Start accompaniment",
                        event_type="initial_greeting",
                        idempotency_key=job.idempotency_key,
                    ),
                )
                anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(job.cycle_id)
                reused = False
                msg_id = response.message_id
                effective_anchor = anchor_dt or self._now_utc()
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }

        # 3. HR-03A §2: Schedule first planned question at T0 + 30 seconds in BOTH Primary AND NEO.
        #    When `self.enable_weekly_plan` is True (standard config), step 1 above already required
        #    a valid Weekly Plan and propagated any error cleanly. When explicitly disabled in isolated
        #    configs, `first_planned_question` still runs using its existing fallback goal.
        q1_available_at = effective_anchor + timedelta(seconds=30)
        q1_job = self.enqueue_first_planned_question(
            cycle_id=job.cycle_id,
            patient_id=job.patient_id,
            available_at_utc=q1_available_at,
        )

        # If T0 + 30 seconds has already arrived by the time greeting completes,
        # safely execute the overdue first planned question immediately, preserving message order.
        now_dt = self._now_utc()
        if q1_job is not None and now_dt >= q1_available_at:
            claimed_q1 = self.claim_job(q1_job.job_id)
            if claimed_q1 is not None:
                await self.execute_claimed_job(claimed_q1)

        res_meta: Dict[str, Any] = {
            "reused_existing": reused,
            "message_id": msg_id,
            "anchor_timestamp_utc": effective_anchor.isoformat(),
        }
        if plan_id is not None:
            res_meta["weekly_plan_id"] = plan_id
        if q1_available_at is not None:
            res_meta["first_question_available_at_utc"] = q1_available_at.isoformat()
        return res_meta

    async def _execute_first_planned_question(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage 1 first planned question (`first_planned_question`):
        1. Verifies patient/cycle ownership and coordination lock.
        2. Reuses existing unanswered routine question if already formulated.
        3. Formulates the first targeted question based on Goal 1 from Athena's Weekly Plan.
        4. Registers the question as unanswered routine question in `model_reports`.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        active_consilium_lock = self.weekly_service._get_active_in_flight_lock(job.cycle_id)
        if active_consilium_lock is not None:
            lock_content = active_consilium_lock.content or {}
            raise ConsiliumConcurrencyConflictError(
                f"Consilium lease active for cycle '{job.cycle_id}' "
                f"(until {lock_content.get('expires_at_utc')}); deferring first planned question."
            )

        active_q = self.athena_service.get_active_routine_question(job.cycle_id)
        if active_q is not None and active_q.get("status") == "unanswered":
            return {
                "reused_existing": True,
                "question_id": active_q.get("question_id"),
            }

        try:
            response = await self.athena_service.handle_turn(
                patient_id=job.patient_id,
                cycle_id=job.cycle_id,
                request=AthenaChatRequest(
                    message="Ask first planned question",
                    event_type="first_planned_question",
                    idempotency_key=job.idempotency_key,
                ),
            )
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }
        return {
            "reused_existing": False,
            "message_id": response.message_id,
            "question_id": response.question_id,
            "routine_question_status": response.routine_question_status,
        }

    async def _execute_daily_planned_question(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes C3-C3.B server-scheduled daily session start (`daily_planned_question`):
        1. Validates patient/cycle ownership, active status, Primary/Neo completion, and anchor T0.
        2. Yields if a cycle consilium coordination lock is active.
        3. Parses `(calendar_week, calendar_day)` and verifies it matches the current
           authoritative 24h window (never backfills expired past windows).
        4. Verifies an active `athena_weekly_plan` exists for `calendar_week` (never auto-creates one).
        5. Enforces One Outstanding Routine Question (`0` Gemini calls if an unanswered question exists).
        6. Reuses existing daily session turn if legacy Flutter `AthenaTriggerService` or another
           worker already started today's session (`0` Gemini calls).
        7. Enforces `now_utc >= max(window_start_utc, prev_first_question_at_utc + 24h)`.
        8. Invokes `AthenaChatService.handle_turn(event_type="daily_pulse")` with the shared
           deterministic daily key `athena_daily_pulse_{cycle_id}_w{w}_d{d}`.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        if not (
            self.primary_service.is_primary_consilium_completed(job.cycle_id)
            or self.primary_service.is_neo_consilium_activated(job.cycle_id)
        ):
            raise ConsiliumContextMissingError(
                f"Cannot execute daily planned question for cycle '{job.cycle_id}': "
                "manual Primary Consilium is not completed."
            )

        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(job.cycle_id)
        if anchor_dt is None:
            raise ConsiliumContextMissingError(
                f"Cannot execute daily planned question for cycle '{job.cycle_id}': "
                "schedule anchor T0 has not been established yet."
            )

        if not self._is_athena_two_stage_init_completed(job.cycle_id):
            raise ConsiliumConcurrencyConflictError(
                f"Deferring daily planned question for cycle '{job.cycle_id}': "
                "ATHENA two-stage initialization (initial_greeting + first_planned_question) not completed yet."
            )

        active_consilium_lock = self.weekly_service._get_active_in_flight_lock(job.cycle_id)
        if active_consilium_lock is not None:
            lock_content = active_consilium_lock.content or {}
            raise ConsiliumConcurrencyConflictError(
                f"Consilium lease active for cycle '{job.cycle_id}' "
                f"(until {lock_content.get('expires_at_utc')}); deferring daily planned question."
            )

        m = re.search(r"_w(\d+)_d(\d+)$", job.idempotency_key)
        if not m:
            raise ValueError(
                f"Invalid daily planned question idempotency key format '{job.idempotency_key}'."
            )
        cal_week = int(m.group(1))
        cal_day = int(m.group(2))

        now_dt = self._now_utc()
        auth_week, auth_day, _ = self.weekly_service.get_authoritative_calendar_schedule(
            job.cycle_id, as_of=now_dt
        )
        if auth_week is None or auth_day is None:
            return {
                "skipped": True,
                "reason": "schedule_anchor_not_established",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
            }

        # Never backfill past expired calendar windows or execute future windows early
        if (cal_week, cal_day) < (auth_week, auth_day):
            return {
                "skipped": True,
                "reason": "stale_calendar_window_expired",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "current_calendar_week": auth_week,
                "current_calendar_day": auth_day,
            }
        if (cal_week, cal_day) > (auth_week, auth_day):
            return {
                "skipped": True,
                "reason": "future_calendar_window_not_reached",
                "calendar_week": cal_week,
                "calendar_day": cal_day,
                "current_calendar_week": auth_week,
                "current_calendar_day": auth_day,
            }

        # Reuse if already executed by Flutter AthenaTriggerService or concurrent worker
        existing_turn = self.athena_service._find_existing_daily_session_turn(
            cycle_id=job.cycle_id,
            sprint_number=cal_week,
            sprint_day=cal_day,
            auth_week=auth_week,
            auth_day=auth_day,
            as_of=now_dt,
        )
        if existing_turn is not None:
            return {
                "reused_existing": True,
                "message_id": existing_turn.message_id,
                "question_id": existing_turn.question_id,
                "routine_question_status": existing_turn.routine_question_status,
                "calendar_week": cal_week,
                "calendar_day": cal_day,
            }

        # Verify all C3-C3.B scheduling invariants (weekly plan, unanswered question, 24h from prev first question)
        sched = self.evaluate_daily_session_schedule(job.cycle_id, as_of=now_dt)
        if not sched.get("eligible"):
            reason = str(sched.get("reason") or "not_eligible")
            if reason == "session_already_started_in_window":
                return {
                    "reused_existing": True,
                    "skipped": True,
                    "reason": reason,
                    "calendar_week": cal_week,
                    "calendar_day": cal_day,
                }
            return {
                "skipped": True,
                "reason": reason,
                "calendar_week": cal_week,
                "calendar_day": cal_day,
            }

        try:
            response = await self.athena_service.handle_turn(
                patient_id=job.patient_id,
                cycle_id=job.cycle_id,
                request=AthenaChatRequest(
                    message="",
                    event_type="daily_pulse",
                    sprint_number=cal_week,
                    sprint_day=cal_day,
                    idempotency_key=job.idempotency_key,
                ),
            )
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }

        return {
            "reused_existing": False,
            "message_id": response.message_id,
            "question_id": response.question_id,
            "routine_question_status": response.routine_question_status,
            "calendar_week": cal_week,
            "calendar_day": cal_day,
        }

    async def _execute_daily_journal_closure(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage A2.2 daily journal closure (`daily_journal_closure`):
        1. Verifies patient/cycle ownership, Primary completion, and anchor T0 existence.
        2. Parses calendar_week and calendar_day from idempotency_key.
        3. Persists Layer 1 evidence independently of AI assessment.
        4. When substantive evidence exists, executes one internal non-chat Gemini Flash
           clinical assessment scenario and attaches it as Section D.
        5. When no substantive evidence exists, persists a missing-data journal with
           ZERO Gemini calls.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        if not self.primary_service.is_primary_consilium_completed(job.cycle_id):
            raise ConsiliumContextMissingError(
                f"Cannot execute daily journal closure for cycle '{job.cycle_id}': "
                "manual Primary Consilium is not completed."
            )

        if self.weekly_service.find_schedule_anchor_timestamp(job.cycle_id) is None:
            raise ConsiliumContextMissingError(
                f"Cannot execute daily journal closure for cycle '{job.cycle_id}': "
                "schedule anchor T0 has not been established yet."
            )

        if not self._is_athena_two_stage_init_completed(job.cycle_id):
            raise ConsiliumConcurrencyConflictError(
                f"Deferring daily journal closure for cycle '{job.cycle_id}': "
                "ATHENA two-stage initialization (initial_greeting + first_planned_question) not completed yet."
            )

        m = re.search(r'_w(\d+)_d(\d+)$', job.idempotency_key)
        if not m:
            raise ValueError(
                f"Invalid daily journal idempotency key format '{job.idempotency_key}'."
            )
        cal_week = int(m.group(1))
        cal_day = int(m.group(2))

        try:
            journal_rec, saved_row, reused = await self.journal_service.close_daily_journal(
                cycle_id=job.cycle_id,
                calendar_week=cal_week,
                calendar_day=cal_day,
                as_of=self._now_utc(),
            )
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }
        return {
            "reused_existing": reused,
            "journal_id": journal_rec.journal_id,
            "calendar_week": cal_week,
            "calendar_day": cal_day,
            "report_id": saved_row.report_id,
            "assessment_available": journal_rec.athena_clinical_assessment.is_available,
        }

    async def _execute_wellness_daily(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage 3 daily Wellness processing (`wellness_daily`):
        1. Verifies patient/cycle ownership, Primary completion, and anchor T0 existence.
        2. Parses calendar_week and calendar_day from idempotency_key.
        3. Invokes WellnessDailyService.process_wellness_for_day.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        if not (
            self.primary_service.is_primary_consilium_completed(job.cycle_id)
            or self.primary_service.is_neo_consilium_activated(job.cycle_id)
        ):
            raise ConsiliumContextMissingError(
                f"Cannot execute daily wellness processing for cycle '{job.cycle_id}': "
                "manual Primary Consilium is not completed."
            )

        if self.weekly_service.find_schedule_anchor_timestamp(job.cycle_id) is None:
            raise ConsiliumContextMissingError(
                f"Cannot execute daily wellness processing for cycle '{job.cycle_id}': "
                "schedule anchor T0 has not been established yet."
            )

        if not self._is_athena_two_stage_init_completed(job.cycle_id):
            raise ConsiliumConcurrencyConflictError(
                f"Deferring daily wellness processing for cycle '{job.cycle_id}': "
                "ATHENA two-stage initialization (initial_greeting + first_planned_question) not completed yet."
            )

        m = re.search(r'_w(\d+)_d(\d+)$', job.idempotency_key)
        if not m:
            raise ValueError(
                f"Invalid wellness daily idempotency key format '{job.idempotency_key}'."
            )
        cal_week = int(m.group(1))
        cal_day = int(m.group(2))

        try:
            report, is_new = await self.wellness_service.process_wellness_for_day(
                cycle_id=job.cycle_id,
                calendar_week=cal_week,
                calendar_day=cal_day,
                as_of=self._now_utc(),
            )
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }

        # Do NOT prematurely enqueue or close Athena Daily Journal before the 24h window completes.
        # Only enqueue closure if this 24-hour observation window has already ended.
        if self.enable_daily_journal:
            _, window_end = self.journal_service.resolve_daily_window(
                job.cycle_id, cal_week, cal_day
            )
            if self._now_utc() >= window_end:
                self.enqueue_daily_journal_closure(
                    cycle_id=job.cycle_id,
                    patient_id=job.patient_id,
                    calendar_week=cal_week,
                    calendar_day=cal_day,
                )

        return {
            "reused_existing": not is_new,
            "report_id": report.report_id,
            "status": report.status.value,
            "calendar_week": cal_week,
            "calendar_day": cal_day,
            "has_interpretation": report.interpretation is not None,
        }

    async def _execute_wellness_user_finalization(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes completed-day User Wellness Report finalization (`wellness_user_finalization`).
        Strictly refuses to finalize incomplete days; idempotent across repeated worker ticks.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }
        if not (
            self.primary_service.is_primary_consilium_completed(job.cycle_id)
            or self.primary_service.is_neo_consilium_activated(job.cycle_id)
        ):
            raise ConsiliumContextMissingError(
                f"Cannot execute user wellness finalization for cycle '{job.cycle_id}': "
                "manual Primary Consilium is not completed."
            )
        if self.weekly_service.find_schedule_anchor_timestamp(job.cycle_id) is None:
            raise ConsiliumContextMissingError(
                f"Cannot execute user wellness finalization for cycle '{job.cycle_id}': "
                "schedule anchor T0 has not been established yet."
            )

        if not self._is_athena_two_stage_init_completed(job.cycle_id):
            raise ConsiliumConcurrencyConflictError(
                f"Deferring user wellness finalization for cycle '{job.cycle_id}': "
                "ATHENA two-stage initialization (initial_greeting + first_planned_question) not completed yet."
            )

        m = re.search(r'_w(\d+)_d(\d+)$', job.idempotency_key)
        if not m:
            raise ValueError(
                f"Invalid wellness user finalization idempotency key format '{job.idempotency_key}'."
            )
        cal_week = int(m.group(1))
        cal_day = int(m.group(2))

        from app.schemas.wellness import WellnessDayStatus

        try:
            user_rep, is_new, day_status = await self.wellness_service.finalize_user_wellness_for_day(
                cycle_id=job.cycle_id,
                calendar_week=cal_week,
                calendar_day=cal_day,
                as_of=self._now_utc(),
            )
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }

        if day_status == WellnessDayStatus.FAILED_RETRYABLE:
            raise GeminiGatewayError(
                f"User wellness finalization for cycle '{job.cycle_id}' w{cal_week} d{cal_day} "
                "failed with retryable error; scheduling automatic retry."
            )
        if day_status == WellnessDayStatus.PENDING:
            raise GeminiGatewayError(
                f"User wellness finalization for cycle '{job.cycle_id}' w{cal_week} d{cal_day} "
                "is not yet ready (24-hour observation window still pending); deferring retry."
            )

        return {
            "reused_existing": not is_new,
            "calendar_week": cal_week,
            "calendar_day": cal_day,
            "day_status": day_status.value,
            "has_user_report": user_rep is not None,
        }

    async def _execute_weekly_consilium_a(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage 4 Step A: Automatic Weekly Consilium:
        1. Validates cycle, patient ownership, Primary Consilium completion, and anchor T0.
        2. Enforces fixed schedule: refuses execution if as_of < T0 + 168 * sprint_number.
        3. Executes WeeklyConsiliumService.run_weekly_consilium (Flash -> Pro cascade).
        4. Validates structured responses and publishes 8 system reports + overall user report.
        5. Automatically enqueues Step B upon successful completion.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }
        if not self.primary_service.is_primary_consilium_completed(job.cycle_id):
            raise ConsiliumContextMissingError(
                f"Cannot execute weekly consilium for cycle '{job.cycle_id}': "
                "manual Primary Consilium is not completed."
            )
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(job.cycle_id)
        if anchor_dt is None:
            raise ConsiliumContextMissingError(
                f"Cannot execute weekly consilium for cycle '{job.cycle_id}': "
                "schedule anchor T0 has not been established yet."
            )

        m = re.search(r'_w(\d+)$', job.idempotency_key)
        week_num = int(m.group(1)) if m else 1
        now_dt = self._now_utc()
        due_at = anchor_dt + timedelta(hours=168 * week_num)
        if now_dt < due_at:
            raise ConsiliumError(
                f"Cannot execute weekly consilium for week {week_num} before scheduled time {due_at.isoformat()}."
            )

        # Ensure all 7 completed daily journals of `week_num` are closed before Weekly Consilium
        # analyzes the week when daily journal automation is enabled, or wait if a daily journal
        # closure job for `week_num` is currently running on another worker.
        for day_num in range(1, 8):
            dj_idem = f"athena_daily_journal_{job.cycle_id}_w{week_num}_d{day_num}"
            dj_job = self.get_job(
                job.cycle_id,
                AutomationJobType.DAILY_JOURNAL_CLOSURE,
                dj_idem,
            )
            if dj_job is not None and dj_job.status == AutomationJobStatus.RUNNING:
                raise ConsiliumConcurrencyConflictError(
                    f"Daily journal closure for week {week_num} day {day_num} is currently running; "
                    f"deferring Weekly Consilium Step A until all 7 daily journals are ready."
                )

        if self.enable_wellness_daily and self.wellness_service is not None:
            for day_num in range(1, 8):
                if self.wellness_service.get_daily_wellness_report(job.cycle_id, week_num, day_num) is None:
                    await self.wellness_service.process_wellness_for_day(
                        cycle_id=job.cycle_id,
                        calendar_week=week_num,
                        calendar_day=day_num,
                        as_of=now_dt,
                        auto_trigger_journal=False,
                    )

        if self.enable_daily_journal:
            for day_num in range(1, 8):
                existing_j = self.journal_service.get_daily_journal(
                    job.cycle_id, week_num, day_num
                )
                needs_closure = existing_j is None or (
                    not existing_j.athena_clinical_assessment.is_available
                    and self.journal_service.has_substantive_daily_evidence(existing_j)
                )
                if needs_closure:
                    await self.journal_service.close_daily_journal(
                        cycle_id=job.cycle_id,
                        calendar_week=week_num,
                        calendar_day=day_num,
                        as_of=now_dt,
                    )
                j_key = f"athena_daily_journal_{job.cycle_id}_w{week_num}_d{day_num}"
                j_id, _ = self.compute_job_identifiers(
                    job.cycle_id,
                    AutomationJobType.DAILY_JOURNAL_CLOSURE,
                    j_key,
                )
                j_row = (
                    self.db.query(ModelReport)
                    .filter(ModelReport.report_id == j_id)
                    .populate_existing()
                    .first()
                )
                if j_row is not None:
                    j_content = dict(j_row.content or {})
                    if j_content.get("status") in (
                        AutomationJobStatus.PENDING.value,
                        AutomationJobStatus.RETRYABLE_FAILURE.value,
                    ):
                        now_iso = self._now_utc().isoformat()
                        j_content["status"] = AutomationJobStatus.COMPLETED.value
                        j_content["updated_at_utc"] = now_iso
                        j_content["lease_owner_id"] = None
                        j_content["lease_expires_at_utc"] = None
                        j_content["result_metadata"] = {
                            "journal_id": f"journal_{job.cycle_id}_w{week_num}_d{day_num}",
                            "calendar_week": week_num,
                            "calendar_day": day_num,
                            "reused_existing": True,
                            "closed_during_weekly_consilium_a": True,
                        }
                        new_ver = int(j_row.version or 1) + 1
                        j_row.content = j_content
                        j_row.version = new_ver
                        self.db.execute(
                            update(ModelReport)
                            .where(ModelReport.report_id == j_row.report_id)
                            .values(content=j_content, version=new_ver)
                        )
                        self.db.commit()

        sprint_id = f"sprint_{job.cycle_id}_w{week_num}"
        core_idem = f"weekly_consilium_core_{job.cycle_id}_w{week_num}"

        # HR-05 Phase 4B: Prepare frozen completed-week snapshot (messages strictly < cutoff)
        # right after the 7-day ATHENA package is finalized, and run the isolated ATHENA
        # Archivist (Hydrogen Medium) in parallel with the medical NEON -> ARGON branch.
        # The medical branch NEVER depends on Archivist success.
        from app.services.athena_archivist_service import AthenaArchivistService

        archivist_svc = AthenaArchivistService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        arch_snapshot = None
        arch_prep_error: Optional[str] = None
        try:
            arch_snapshot = archivist_svc.prepare_sprint_snapshot(
                cycle_id=job.cycle_id,
                sprint_id=sprint_id,
                week_number=week_num,
            )
        except Exception as prep_exc:
            arch_prep_error = str(prep_exc)[:240]

        async def _run_archivist_branch():
            if arch_snapshot is None:
                return None
            return await asyncio.wait_for(
                archivist_svc.execute_archivist_llm(arch_snapshot),
                timeout=self.archivist_inline_deadline_seconds,
            )

        weekly_outcome, arch_outcome = await asyncio.gather(
            self.weekly_service.run_weekly_consilium(
                cycle_id=job.cycle_id,
                sprint_id=sprint_id,
                idempotency_key=core_idem,
            ),
            _run_archivist_branch(),
            return_exceptions=True,
        )

        # Handle medical branch outcome first (unchanged clinical semantics)
        if isinstance(weekly_outcome, ConsiliumCycleInactiveError):
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }
        if isinstance(weekly_outcome, BaseException):
            # If Archivist succeeded while Weekly Consilium failed transiently, persist
            # Archivist result best-effort so Step A retry remains strictly exactly-once
            # without ever masking the medical branch exception.
            if (
                arch_snapshot is not None
                and arch_outcome is not None
                and not isinstance(arch_outcome, BaseException)
            ):
                try:
                    archivist_svc.persist_archivist_memory(arch_snapshot, arch_outcome)
                except Exception:
                    pass
            raise weekly_outcome

        client_resp = weekly_outcome

        # Handle isolated Archivist branch outcome (NEVER blocks Step B / medical workflow)
        archivist_status = "skipped_empty"
        archivist_report_id: Optional[str] = None
        archivist_memory_version: Optional[int] = None
        archivist_retry_job_id: Optional[str] = None
        archivist_error: Optional[str] = arch_prep_error

        if arch_prep_error is not None:
            archivist_status = "failed"
        elif isinstance(arch_outcome, (asyncio.TimeoutError, TimeoutError)):
            archivist_status = "timed_out"
            archivist_error = (
                f"Weekly Archivist inline deadline exceeded "
                f"({self.archivist_inline_deadline_seconds:.1f}s); deferred to ATHENA_MEMORY_ARCHIVAL."
            )
        elif isinstance(arch_outcome, BaseException):
            archivist_status = "failed"
            archivist_error = str(arch_outcome)[:240]
        elif arch_snapshot is not None and arch_snapshot.already_archived_record is not None:
            archivist_status = "already_archived"
            archivist_report_id = arch_snapshot.already_archived_report_id
            archivist_memory_version = arch_snapshot.already_archived_record.memory_version
        elif arch_snapshot is not None and arch_outcome is not None:
            try:
                saved_mem, saved_mem_rep_id = archivist_svc.persist_archivist_memory(
                    arch_snapshot, arch_outcome
                )
                if saved_mem is not None:
                    archivist_status = "archived"
                    archivist_report_id = saved_mem_rep_id
                    archivist_memory_version = saved_mem.memory_version
            except Exception as persist_exc:
                archivist_status = "failed"
                archivist_error = str(persist_exc)[:240]

        if archivist_status in ("failed", "timed_out"):
            retry_job = self.enqueue_athena_memory_archival(
                cycle_id=job.cycle_id,
                patient_id=job.patient_id,
                sprint_number=week_num,
                available_at_utc=self._now_utc() + timedelta(seconds=self.base_backoff_seconds),
            )
            if retry_job is not None:
                archivist_retry_job_id = retry_job.job_id

        # Enqueue Step B immediately (never blocked by Archivist or Referral Document Generation;
        # when Archivist succeeded above, fresh consolidated memory is already persisted for Step B)
        self.enqueue_weekly_consilium_b(
            cycle_id=job.cycle_id,
            patient_id=job.patient_id,
            sprint_number=week_num,
        )

        ref_state = self.weekly_service.get_referral_lifecycle_state(job.cycle_id)
        has_active_referral = bool(ref_state and ref_state.get("status") in ("generating_document", "document_ready"))

        # Stage 8A.2: Enqueue durable background Referral Document Generation (Flash -> Pro) if needed
        referral_doc_job_id: Optional[str] = None
        if has_active_referral and self.weekly_service.needs_referral_document_generation(job.cycle_id):
            ref_doc_job = self.enqueue_referral_document_generation(
                cycle_id=job.cycle_id,
                patient_id=job.patient_id,
            )
            if ref_doc_job is not None:
                referral_doc_job_id = ref_doc_job.job_id

        result_meta: Dict[str, Any] = {
            "sprint_id": client_resp.sprint_id,
            "sprint_number": client_resp.sprint_number,
            "overall_report_id": client_resp.overall_report.report_id,
            "overall_report_version": client_resp.overall_report.version,
            "system_reports_count": len(client_resp.system_reports),
            "completed_at_utc": self._now_utc().isoformat(),
            "has_active_referral": has_active_referral,
            "archivist_status": archivist_status,
        }
        if archivist_report_id is not None:
            result_meta["archivist_memory_report_id"] = archivist_report_id
        if archivist_memory_version is not None:
            result_meta["archivist_memory_version"] = archivist_memory_version
        if archivist_retry_job_id is not None:
            result_meta["archivist_retry_job_id"] = archivist_retry_job_id
        if archivist_error is not None:
            result_meta["archivist_error"] = archivist_error
        if referral_doc_job_id is not None:
            result_meta["referral_document_job_id"] = referral_doc_job_id
        return result_meta

    async def _execute_athena_memory_archival(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Safe, idempotent retry handler for a previously failed isolated ATHENA Archivist
        sprint archival. Never duplicates memory versions and never skips weekly ranges.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        week_num = 1
        marker = f"athena_memory_archival_{job.cycle_id}_w"
        if job.idempotency_key.startswith(marker):
            try:
                week_num = max(1, int(job.idempotency_key[len(marker) :]))
            except ValueError:
                week_num = 1

        sprint_id = f"sprint_{job.cycle_id}_w{week_num}"
        from app.services.athena_archivist_service import AthenaArchivistService

        archivist_svc = AthenaArchivistService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        try:
            rec, rep_id, created = await archivist_svc.archive_completed_sprint(
                cycle_id=job.cycle_id,
                sprint_id=sprint_id,
                week_number=week_num,
            )
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }
        return {
            "sprint_id": sprint_id,
            "week_number": week_num,
            "archived": rec is not None,
            "newly_created": created,
            "memory_report_id": rep_id,
            "memory_version": rec.memory_version if rec is not None else None,
            "completed_at_utc": self._now_utc().isoformat(),
        }

    async def _execute_athena_cycle_memory_archival(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Isolated, idempotent handler for Cycle Archivist (`ATHENA_CYCLE_MEMORY_ARCHIVAL`).
        Runs in parallel with NEO medical preparation & consilium (and retries safely on
        transient error/timeout) without ever blocking medical workflows.
        """
        target_cycle = self.cycle_repo.get_fresh(job.cycle_id)
        if target_cycle is None or target_cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Target cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )

        source_cycle_id: Optional[str] = None
        prefix = f"athena_cycle_memory|{job.patient_id}|"
        if job.idempotency_key.startswith(prefix):
            source_cycle_id = job.idempotency_key[len(prefix) :].strip() or None
        if not source_cycle_id:
            from app.services.primary_consilium_service import NEO_CYCLE_LINEAGE_REPORT_TYPE

            lineage_rows = self.report_repo.list_server_only(
                cycle_id=job.cycle_id,
                report_type=NEO_CYCLE_LINEAGE_REPORT_TYPE,
            )
            if lineage_rows and isinstance(lineage_rows[-1].content, dict):
                source_cycle_id = str(
                    lineage_rows[-1].content.get("previous_cycle_id") or ""
                ).strip() or None

        if not source_cycle_id:
            return {
                "skipped": True,
                "reason": "missing_source_cycle_id",
                "target_cycle_id": job.cycle_id,
            }

        from app.services.athena_cycle_archivist_service import AthenaCycleArchivistService

        cycle_arch_svc = AthenaCycleArchivistService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        rec, rep_id, created = await cycle_arch_svc.archive_closed_cycle(
            patient_id=job.patient_id,
            source_cycle_id=source_cycle_id,
            target_cycle_id=job.cycle_id,
        )
        return {
            "source_cycle_id": source_cycle_id,
            "target_cycle_id": job.cycle_id,
            "archived": rec is not None,
            "newly_created": created,
            "lifetime_memory_report_id": rep_id,
            "lifetime_memory_version": rec.lifetime_memory_version if rec is not None else None,
            "completed_at_utc": self._now_utc().isoformat(),
        }

    async def _execute_weekly_consilium_b(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage 4 Step B: Athena's Weekly Goal Plan Formulation:
        1. Verifies Step A completion.
        2. Retrieves updated Pro strategy from Step A.
        3. Invokes AthenaWeeklyPlanService.create_or_get_weekly_plan for week N+1.
        4. Saves plan under SERVER_ONLY, linked to sprint N+1 and Pro strategy version.
        5. Does NOT alter global T0.
        6. Automatically enqueues Step C upon successful completion.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        m = re.search(r'_w(\d+)$', job.idempotency_key)
        week_num = int(m.group(1)) if m else 1

        sprint_id = f"sprint_{job.cycle_id}_w{week_num}"
        completed_a = self.weekly_service.recover_completed_response(job.cycle_id, sprint_id=sprint_id)
        if completed_a is None:
            step_a_job = self.get_job(
                job.cycle_id,
                AutomationJobType.WEEKLY_CONSILIUM_A,
                f"weekly_consilium_step_a_{job.cycle_id}_w{week_num}",
            )
            if step_a_job is None or step_a_job.status != AutomationJobStatus.COMPLETED:
                raise ConsiliumContextMissingError(
                    f"Cannot execute Step B: Weekly Consilium Step A not completed for week {week_num}."
                )

        from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
        plan_svc = AthenaWeeklyPlanService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        next_week = week_num + 1
        try:
            plan = await plan_svc.create_or_get_weekly_plan(
                cycle_id=job.cycle_id,
                week_number=next_week,
            )
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }

        # Enqueue Step C immediately
        self.enqueue_weekly_consilium_c(
            cycle_id=job.cycle_id,
            patient_id=job.patient_id,
            sprint_number=week_num,
        )

        return {
            "next_week_plan_id": plan.plan_id,
            "week_number": next_week,
            "source_strategy_report_id": plan.source_strategy_report_id,
            "source_strategy_version": plan.source_strategy_version,
            "goals_count": len(plan.goals),
        }

    async def _execute_weekly_consilium_c(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage 4 Step C: Athena's Weekly Summary Chat Message:
        1. Verifies Step A and Step B completion.
        2. Generates friendly wrap-up message based strictly on published client overall report.
        3. Invites user to view human silhouette / medical vault.
        4. Does NOT ask routine questions or decrement question limits.
        5. Does NOT create daily journals or alter T0.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        m = re.search(r'_w(\d+)$', job.idempotency_key)
        week_num = int(m.group(1)) if m else 1

        sprint_id = f"sprint_{job.cycle_id}_w{week_num}"
        completed_a = self.weekly_service.recover_completed_response(job.cycle_id, sprint_id=sprint_id)
        if completed_a is None:
            raise ConsiliumContextMissingError(
                f"Cannot execute Step C: Weekly Consilium Step A not completed for week {week_num}."
            )

        from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService

        plan_svc = AthenaWeeklyPlanService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        next_week_plan = plan_svc.get_active_weekly_plan(
            job.cycle_id, week_number=week_num + 1
        )
        step_b_job = self.get_job(
            job.cycle_id,
            AutomationJobType.WEEKLY_CONSILIUM_B,
            f"weekly_consilium_step_b_{job.cycle_id}_w{week_num}",
        )
        if next_week_plan is None and (self.enable_weekly_plan or step_b_job is not None):
            if step_b_job is None or step_b_job.status != AutomationJobStatus.COMPLETED:
                raise ConsiliumContextMissingError(
                    f"Cannot execute Step C: Weekly Consilium Step B (Week {week_num + 1} plan) not completed for week {week_num}."
                )

        try:
            chat_resp = await self.athena_service.send_weekly_wrapup_message(
                cycle_id=job.cycle_id,
                sprint_number=week_num,
                idempotency_key=f"athena_weekly_wrapup_{job.cycle_id}_w{week_num}",
            )
        except (ConsiliumCycleInactiveError, HTTPException) as exc:
            if isinstance(exc, HTTPException) and exc.status_code == status.HTTP_409_CONFLICT:
                return {
                    "skipped": True,
                    "reason": "cycle_not_active",
                }
            if isinstance(exc, ConsiliumCycleInactiveError):
                return {
                    "skipped": True,
                    "reason": "cycle_not_active",
                }
            raise

        rollover_meta = self.weekly_service.complete_weekly_chat_rollover(
            job.cycle_id,
            completed_week_number=week_num,
            commit=True,
        )

        return {
            "message_id": chat_resp.message_id,
            "sprint_number": week_num,
            "created_at_utc": chat_resp.created_at,
            "archived_chat_id": rollover_meta.get("archived_chat_id"),
            "archived_chat_status": rollover_meta.get("archived_chat_status"),
            "next_active_chat_id": rollover_meta.get("next_active_chat_id"),
            "next_active_week_number": rollover_meta.get("next_active_week_number"),
        }

    async def _execute_lab_revision(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage 6B: background Ten-Model Lab Revision Consilium:
        8 Flash-Lite specialists -> Gemini Flash deputy -> Gemini Pro chief.
        1. Atomically captures the pending task and ledger version.
        2. Executes the 10-model analytical cascade via LabRevisionConsiliumService.
        3. Calls LabSchedulingService.complete_revision_task to establish the 72-hour cooldown.
        4. If newer data arrived during run, task remains pending for the next revision.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Active cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )
        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        pending_task = self.lab_scheduling_service.get_pending_task(job.cycle_id)
        target_version = pending_task.target_ledger_version if pending_task else None
        source_doc_ids = pending_task.pending_document_ids if pending_task else None

        try:
            rev_record = await self.lab_revision_service.execute_lab_revision_consilium(
                cycle_id=job.cycle_id,
                target_ledger_version=target_version,
                source_document_ids=source_doc_ids,
            )
        except ConsiliumCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }

        # Mark revision task completed in LabSchedulingService and initiate 72h cooldown
        self.lab_scheduling_service.complete_revision_task(
            cycle_id=job.cycle_id,
            evaluated_ledger_version=rev_record.evaluated_ledger_version,
        )

        return {
            "report_id": rev_record.report_id,
            "evaluated_ledger_version": rev_record.evaluated_ledger_version,
            "baseline_ledger_version": rev_record.baseline_ledger_version,
            "status": "completed",
            "completed_at_utc": rev_record.completed_at_utc,
        }

    async def _execute_referral_document_generation(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Executes Stage 8A.2 background Referral Document Generation (Flash -> Pro):
        1. Validates patient/cycle ownership.
        2. If the medical cycle is already closed (e.g., due to Neo reassessment),
           gracefully skips execution with ZERO Gemini calls and never publishes an
           outdated referral into a new active cycle.
        3. Executes ReferralDocumentService.generate_referral_document (idempotent).
        4. Never re-runs Weekly Consilium on failure.
        """
        from app.services.referral_document_service import ReferralCycleInactiveError

        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )

        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        ref_state = self.weekly_service.get_referral_lifecycle_state(job.cycle_id)
        if not ref_state or ref_state.get("status") not in ("generating_document", "document_ready"):
            return {
                "skipped": True,
                "reason": "no_active_referral",
            }

        target_sprint_id: Optional[str] = None
        ref_id = str(ref_state.get("referral_id") or "")
        key_prefix = f"referral_doc_{job.cycle_id}_{ref_id}_"
        if ref_id and job.idempotency_key.startswith(key_prefix):
            extracted = job.idempotency_key[len(key_prefix):].strip()
            if extracted:
                target_sprint_id = extracted

        try:
            res = await self.referral_document_service.generate_referral_document(
                cycle_id=job.cycle_id,
                patient_id=job.patient_id,
                sprint_id=target_sprint_id,
            )
        except ReferralCycleInactiveError:
            return {
                "skipped": True,
                "reason": "cycle_not_active",
            }

        return {
            "reused_existing": res.reused_existing,
            "referral_id": res.referral_id,
            "sprint_id": res.sprint_id,
            "sprint_number": res.sprint_number,
            "document_report_id": res.document_report_id,
            "raw_document_report_id": res.raw_document_report_id,
            "document_version": res.document_version,
            "status": res.status,
        }

    async def _execute_referral_followup_reminder(
        self, job: AutomationJobRecord
    ) -> Dict[str, Any]:
        """
        Stage 8A.4: Executes a server-scheduled 168-hour Referral Follow-up Reminder:
        1. Validates patient/cycle ownership.
        2. Gracefully skips with ZERO Gemini calls if the cycle is closed/completed,
           if the referral is already `visit_confirmed`, if 168 hours have not yet
           elapsed, or if Athena's Weekly Summary already covered this interval.
        3. Sends at most ONE reminder message via `AthenaChatService.send_referral_followup_reminder`.
        4. If Gemini/delivery fails, raises retryable error so the reminder is NOT marked sent.
        """
        cycle = self.cycle_repo.get(job.cycle_id)
        if cycle is None or cycle.patient_id != job.patient_id:
            raise ConsiliumCycleNotFoundError(
                f"Cycle '{job.cycle_id}' not found for patient '{job.patient_id}'."
            )

        if cycle.status != "active":
            return {
                "skipped": True,
                "reason": "cycle_not_active",
                "cycle_status": cycle.status,
            }

        now_dt = self._now_utc()
        sched = self.weekly_service.get_referral_followup_reminder_schedule(
            job.cycle_id, as_of=now_dt
        )
        if not sched.get("eligible"):
            return {
                "skipped": True,
                "reason": str(sched.get("reason") or "not_eligible"),
            }

        active_ref_id = str(sched.get("referral_id") or "")
        m_int = re.search(r"_i(\d+)$", job.idempotency_key)
        job_interval = int(m_int.group(1)) if m_int else int(sched.get("target_interval") or 1)

        if active_ref_id and f"_{active_ref_id}_" not in job.idempotency_key:
            return {
                "skipped": True,
                "reason": "referral_superseded",
                "active_referral_id": active_ref_id,
            }

        if int(sched.get("covered_up_to_interval") or 0) >= job_interval:
            return {
                "skipped": True,
                "reason": "interval_already_covered",
                "covered_up_to_interval": sched.get("covered_up_to_interval"),
            }

        if not sched.get("is_due"):
            return {
                "skipped": True,
                "reason": "not_due_before_168h",
                "due_at_utc": sched.get("due_at_utc"),
            }

        eff_interval = max(job_interval, int(sched.get("target_interval") or 1))
        chat_resp = await self.athena_service.send_referral_followup_reminder(
            cycle_id=job.cycle_id,
            referral_id=active_ref_id,
            target_interval=eff_interval,
            idempotency_key=job.idempotency_key,
        )
        if chat_resp is None:
            return {
                "skipped": True,
                "reason": "skipped_at_commit_guard",
            }

        return {
            "skipped": False,
            "referral_id": active_ref_id,
            "target_interval": eff_interval,
            "message_id": chat_resp.message_id,
            "created_at_utc": chat_resp.created_at,
        }

    async def execute_claimed_job(self, claimed: AutomationJobRecord) -> AutomationJobRecord:
        if not claimed.lease_owner_id:
            raise ConsiliumConcurrencyConflictError(
                f"Job '{claimed.job_id}' has no active lease_owner_id."
            )
        lease_owner_id = claimed.lease_owner_id

        try:
            if claimed.job_type == AutomationJobType.POST_PRIMARY_INIT:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_post_primary_init(claimed),
                )
            elif claimed.job_type == AutomationJobType.FIRST_PLANNED_QUESTION:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_first_planned_question(claimed),
                )
            elif claimed.job_type == AutomationJobType.DAILY_PLANNED_QUESTION:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_daily_planned_question(claimed),
                )
            elif claimed.job_type == AutomationJobType.DAILY_JOURNAL_CLOSURE:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_daily_journal_closure(claimed),
                )
            elif claimed.job_type == AutomationJobType.WELLNESS_DAILY:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_wellness_daily(claimed),
                )
            elif claimed.job_type == AutomationJobType.WELLNESS_USER_FINALIZATION:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_wellness_user_finalization(claimed),
                )
            elif claimed.job_type == AutomationJobType.WEEKLY_CONSILIUM_A:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_weekly_consilium_a(claimed),
                )
            elif claimed.job_type == AutomationJobType.WEEKLY_CONSILIUM_B:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_weekly_consilium_b(claimed),
                )
            elif claimed.job_type == AutomationJobType.WEEKLY_CONSILIUM_C:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_weekly_consilium_c(claimed),
                )
            elif claimed.job_type == AutomationJobType.ATHENA_MEMORY_ARCHIVAL:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_athena_memory_archival(claimed),
                )
            elif claimed.job_type == AutomationJobType.ATHENA_CYCLE_MEMORY_ARCHIVAL:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_athena_cycle_memory_archival(claimed),
                )
            elif claimed.job_type == AutomationJobType.LAB_REVISION:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_lab_revision(claimed),
                )
            elif claimed.job_type == AutomationJobType.REFERRAL_DOCUMENT_GENERATION:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_referral_document_generation(claimed),
                )
            elif claimed.job_type == AutomationJobType.REFERRAL_FOLLOWUP_REMINDER:
                result_meta = await self._execute_with_job_lease_renewal(
                    claimed.job_id,
                    lease_owner_id,
                    lambda: self._execute_referral_followup_reminder(claimed),
                )
            else:
                raise ValueError(f"Unsupported automation job_type '{claimed.job_type}'.")

            return self.complete_job(
                claimed.job_id,
                lease_owner_id,
                result_metadata=result_meta,
            )
        except Exception as exc:
            retryable = self._is_retryable_exception(exc)
            failed = self.fail_job(
                claimed.job_id,
                lease_owner_id,
                exc,
                retryable=retryable,
            )
            if claimed.job_type == AutomationJobType.REFERRAL_DOCUMENT_GENERATION:
                try:
                    gen_state = (
                        "retryable_failure"
                        if (failed is not None and failed.status == AutomationJobStatus.RETRYABLE_FAILURE)
                        else "terminal_failure"
                    )
                    self.weekly_service.record_referral_document_generation_status(
                        cycle_id=claimed.cycle_id,
                        generation_state=gen_state,
                        error_type=type(exc).__name__,
                        commit=True,
                    )
                except Exception:
                    pass
            if failed is not None:
                return failed
            raise

    async def process_due_jobs(
        self,
        *,
        discover: bool = True,
        discover_daily_journals: Optional[bool] = None,
        limit: int = 20,
    ) -> List[AutomationJobRecord]:
        """
        Discovers completed manual Primary Consiliums needing post-Primary initialization,
        claims due jobs atomically, and executes them.
        """
        if discover:
            self.discover_and_enqueue_jobs(discover_daily_journals=discover_daily_journals)

        now_dt = self._now_utc()
        candidates = [
            job for job in self.list_jobs() if self.is_job_claimable(job, now_dt)
        ]
        # Ensure due daily wellness and daily journal closure jobs execute ahead of
        # Weekly Consilium Step A when both become claimable in the same tick (e.g. T0 + 168h).
        if any(
            j.job_type in (AutomationJobType.WELLNESS_DAILY, AutomationJobType.DAILY_JOURNAL_CLOSURE)
            for j in candidates
        ):
            candidates.sort(
                key=lambda j: (
                    0
                    if j.job_type in (AutomationJobType.WELLNESS_DAILY, AutomationJobType.DAILY_JOURNAL_CLOSURE)
                    else 1,
                    j.created_at_utc,
                    j.job_id,
                )
            )

        processed: List[AutomationJobRecord] = []
        for candidate in candidates[: max(1, int(limit))]:
            claimed = self.claim_job(candidate.job_id)
            if claimed is None:
                continue
            outcome = await self.execute_claimed_job(claimed)
            processed.append(outcome)
        return processed


class ClinicalAutomationWorker:
    """
    Minimal background worker supporting periodic polling and immediate wake-up
    signals (`notify()`) without depending on the Flutter application being open.
    Each tick opens a dedicated SQLAlchemy session from `session_factory`.
    """

    def __init__(
        self,
        session_factory: Callable[[], Session],
        *,
        gateway_factory: Optional[Callable[[], GeminiGateway]] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        poll_interval_seconds: float = DEFAULT_WORKER_POLL_INTERVAL_SECONDS,
        lease_ttl_seconds: int = DEFAULT_JOB_LEASE_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = DEFAULT_JOB_HEARTBEAT_SECONDS,
        base_backoff_seconds: int = DEFAULT_BASE_BACKOFF_SECONDS,
        max_backoff_seconds: int = DEFAULT_MAX_BACKOFF_SECONDS,
        enable_daily_journal: bool = False,
        enable_weekly_plan: bool = False,
        enable_server_daily_questions: bool = False,
        enable_wellness_daily: bool = False,
        enable_wellness_user_finalization: bool = False,
        enable_automatic_weekly: bool = False,
        enable_lab_revision: bool = False,
    ):
        self.session_factory = session_factory
        self.gateway_factory = gateway_factory or GeminiGateway
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.poll_interval_seconds = max(0.01, float(poll_interval_seconds))
        self.lease_ttl_seconds = lease_ttl_seconds
        self.lease_heartbeat_interval_seconds = lease_heartbeat_interval_seconds
        self.base_backoff_seconds = base_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.enable_daily_journal = enable_daily_journal
        self.enable_weekly_plan = enable_weekly_plan
        self.enable_server_daily_questions = enable_server_daily_questions
        self.enable_wellness_daily = enable_wellness_daily
        self.enable_wellness_user_finalization = enable_wellness_user_finalization
        self.enable_automatic_weekly = enable_automatic_weekly
        self.enable_lab_revision = enable_lab_revision

        self._wake_event: Optional[asyncio.Event] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._task: Optional[asyncio.Task[None]] = None
        self._tick_lock: Optional[asyncio.Lock] = None
        self._tick_lock_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_tick_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._tick_lock is None or self._tick_lock_loop is not loop:
            self._tick_lock = asyncio.Lock()
            self._tick_lock_loop = loop
        return self._tick_lock

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    def notify(self) -> None:
        """Signals the worker loop to wake up immediately and process due jobs."""
        if self._wake_event is not None:
            self._wake_event.set()

    async def run_once(
        self,
        *,
        discover: bool = True,
        discover_daily_journals: Optional[bool] = None,
        limit: int = 20,
    ) -> List[AutomationJobRecord]:
        """Executes a single deterministic polling and execution tick."""
        async with self._get_tick_lock():
            with self.session_factory() as db:
                service = ClinicalAutomationService(
                    db=db,
                    gateway=self.gateway_factory(),
                    now_provider=self.now_provider,
                    lease_ttl_seconds=self.lease_ttl_seconds,
                    lease_heartbeat_interval_seconds=self.lease_heartbeat_interval_seconds,
                    base_backoff_seconds=self.base_backoff_seconds,
                    max_backoff_seconds=self.max_backoff_seconds,
                    enable_daily_journal=self.enable_daily_journal,
                    enable_weekly_plan=self.enable_weekly_plan,
                    enable_server_daily_questions=self.enable_server_daily_questions,
                    enable_wellness_daily=self.enable_wellness_daily,
                    enable_wellness_user_finalization=self.enable_wellness_user_finalization,
                    enable_automatic_weekly=self.enable_automatic_weekly,
                    enable_lab_revision=self.enable_lab_revision,
                )
                return await service.process_due_jobs(
                    discover=discover,
                    discover_daily_journals=discover_daily_journals,
                    limit=limit,
                )

    async def _run_loop(self) -> None:
        assert self._wake_event is not None
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                await self.run_once(discover=True)
            except Exception as exc:
                logger.error(f"ClinicalAutomationWorker tick error: {exc}")

            if self._stop_event.is_set():
                break

            wake_task = asyncio.create_task(self._wake_event.wait())
            stop_task = asyncio.create_task(self._stop_event.wait())
            try:
                await asyncio.wait(
                    {wake_task, stop_task},
                    timeout=self.poll_interval_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                for t in (wake_task, stop_task):
                    if not t.done():
                        t.cancel()

    async def start(self) -> None:
        if self.is_running:
            return
        self._wake_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._wake_event is not None:
            self._wake_event.set()
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
