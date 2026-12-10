import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.models.health_measurement import HealthMeasurement
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import (
    ModelReportRepository,
    ReportVersionConflictError,
)
from app.repositories.sprint_repository import WeeklySprintRepository
from app.schemas.chat import (
    AthenaClinicalAssessment,
    AthenaDailyAssessmentModelOutput,
    AthenaDailyJournalRecord,
    BiometricMeasurementPoint,
    BiometricsSummary,
    ExceptionalEventEntry,
    OutOfTurnPatientMessage,
    PatientAnswerEntry,
    PatientReportedEvidence,
    RoutineQuestionJournalSection,
    WellnessEvidence,
    WellnessReportReference,
)
from app.schemas.consilium import (
    AthenaClinicalLogEntry,
)
from app.schemas.wellness import Mode2EpisodeWellnessSummary
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import (
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CHAT_TURN_REPORT_TYPE,
    ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    AthenaChatService,
)
from app.services.consilium_prompts import (
    build_athena_daily_assessment_prompt,
    build_athena_system_prompt,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
    resolve_gateway_report_model,
)
from app.services.questionnaire_context_service import gather_complete_questionnaire
from app.services.weekly_consilium_service import (
    WeeklyConsiliumService,
    ConsiliumCycleInactiveError,
)

logger = logging.getLogger("aegis.athena_daily_journal")

ATHENA_DAILY_JOURNAL_REPORT_TYPE: str = "athena_daily_journal"
ATHENA_DAILY_JOURNAL_MODEL: str = "aegis-athena-daily-journal"
ATHENA_CLINICAL_LOG_REPORT_TYPE: str = "athena_clinical_log"

# Contradiction keywords
_POOR_SLEEP_KEYWORDS = {
    "didn't sleep",
    "bad sleep",
    "sleepless",
    "insomnia",
    "poor sleep",
    "woke up tired",
    "trouble sleeping",
    "couldn't sleep",
    "не спал",
    "плохо спал",
    "бессонница",
    "не мог уснуть",
    "разбит",
    "не выспался",
}

_FEELING_FINE_KEYWORDS = {
    "feeling fine",
    "feeling great",
    "felt fine",
    "felt great",
    "no palpitations",
    "no symptoms",
    "all good",
    "perfect",
    "нет жалоб",
    "чувствую себя отлично",
    "чувствую себя хорошо",
    "всё в порядке",
    "хорошо",
    "никаких жалоб",
}

_PALPITATIONS_KEYWORDS = {
    "palpitations",
    "heart pounding",
    "racing heart",
    "fluttering heart",
    "тахикардия",
    "колотилось сердце",
    "сердцебиение",
    "сильно бьется сердце",
}


class AthenaDailyJournalService:
    """
    Evidence-Preserving Athena Daily Journal Service (Stage A2.2).

    Persists one internal, structured clinical journal for each completed observation day.
    These journals are SERVER_ONLY and invisible to the patient.
    Their purpose is to supply Weekly Consilium with seven days of original clinical
    evidence AND Athena's separately identified assessment.

    Invariants:
    1. Athena and Wellness remain independent sources.
    2. Patient statements are preserved verbatim; never rewritten or normalized.
    3. Contradictions between patient statements and wellness/wearable findings are preserved.
    4. Four clearly separated sections:
       A. patient_reported_evidence
       B. wellness_evidence
       C. exceptional_events
       D. athena_clinical_assessment
    5. Daily journal creation NEVER generates routine questions or alters their status.
    6. Uses confirmed Athena schedule anchor T0 and fixed non-overlapping 24h daily windows.
    7. Reconstructs missed days from persisted historical evidence only.
    8. At the end of a completed day with substantive evidence, runs one internal non-chat
       Gemini Flash clinical assessment scenario while preserving Layer 1 evidence independently.
    """

    def __init__(
        self,
        db: Session,
        now_provider: Optional[Callable[[], datetime]] = None,
        gateway: Optional[GeminiGateway] = None,
    ):
        self.db = db
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.gateway = gateway
        self.cycle_repo = MedicalCycleRepository(db)
        self.sprint_repo = WeeklySprintRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.measurement_repo = HealthMeasurementRepository(db)
        self.weekly_service = WeeklyConsiliumService(
            db=db, now_provider=self.now_provider
        )

    def _now_utc(self) -> datetime:
        dt = self.now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _parse_iso_utc(raw: Optional[str | datetime]) -> Optional[datetime]:
        if raw is None:
            return None
        if isinstance(raw, datetime):
            if raw.tzinfo is None:
                return raw.replace(tzinfo=timezone.utc)
            return raw.astimezone(timezone.utc)
        if not isinstance(raw, str) or not raw.strip():
            return None
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            return None

    # ==========================================================================
    # 1. OBSERVATION WINDOW CALCULATION
    # ==========================================================================

    def resolve_daily_window(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> Tuple[datetime, datetime]:
        """
        Calculates non-overlapping observation window [window_start, window_end) for
        (calendar_week, calendar_day) derived from confirmed schedule anchor T0.
        Day 1 of Week 1 includes a 10-minute backward buffer to capture the T0 initial
        greeting turn itself.
        """
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            raise ValueError(
                f"Cannot resolve daily window for cycle '{cycle_id}': schedule anchor T0 not established."
            )
        if calendar_week < 1:
            raise ValueError(f"calendar_week must be >= 1, got {calendar_week}")
        if calendar_day < 1 or calendar_day > 7:
            raise ValueError(f"calendar_day must be between 1 and 7, got {calendar_day}")

        offset_days = (calendar_week - 1) * 7 + (calendar_day - 1)
        start_dt = anchor_dt + timedelta(days=offset_days)
        end_dt = anchor_dt + timedelta(days=offset_days + 1)

        # 10-minute backward buffer for Week 1 Day 1 to capture the anchor turn
        if calendar_week == 1 and calendar_day == 1:
            start_dt = anchor_dt - timedelta(minutes=10)

        return start_dt, end_dt

    def get_completed_daily_windows(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> List[Tuple[int, int, datetime, datetime]]:
        """
        Returns all completed daily observation windows (week, day, start_dt, end_dt)
        where `end_dt <= as_of`.
        """
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            return []

        effective_now = as_of or self._now_utc()
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=timezone.utc)
        else:
            effective_now = effective_now.astimezone(timezone.utc)

        if effective_now <= anchor_dt:
            return []

        hours_elapsed = (effective_now - anchor_dt).total_seconds() / 3600.0
        completed_days_count = int(hours_elapsed // 24)

        windows: List[Tuple[int, int, datetime, datetime]] = []
        for i in range(completed_days_count):
            w = (i // 7) + 1
            d = (i % 7) + 1
            start_dt, end_dt = self.resolve_daily_window(cycle_id, w, d)
            if end_dt <= effective_now:
                windows.append((w, d, start_dt, end_dt))
        return windows

    def get_previous_daily_journal(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> Optional[AthenaDailyJournalRecord]:
        """
        Finds the most recent daily journal that preceded (calendar_week, calendar_day).
        For Week 1 Day 1, returns None.
        For Day > 1, checks (week, day - 1).
        For Day 1 (week > 1), checks (week - 1, 7).
        Falls back to any earlier completed journal if intermediate days are missing.
        """
        if calendar_day > 1:
            prev_w = calendar_week
            prev_d = calendar_day - 1
        else:
            if calendar_week > 1:
                prev_w = calendar_week - 1
                prev_d = 7
            else:
                return None

        immediate_prev = self.get_daily_journal(cycle_id, prev_w, prev_d)
        if immediate_prev is not None:
            return immediate_prev

        # Backward search within same week
        for d in range(prev_d - 1, 0, -1):
            cand = self.get_daily_journal(cycle_id, prev_w, d)
            if cand is not None:
                return cand

        # Backward search in previous week
        if prev_w > 1:
            for d in range(7, 0, -1):
                cand = self.get_daily_journal(cycle_id, prev_w - 1, d)
                if cand is not None:
                    return cand

        return None

    # ==========================================================================
    # 2. EVIDENCE GATHERING & SECTION BUILDERS
    # ==========================================================================

    def _gather_patient_reported_evidence(
        self,
        cycle_id: str,
        calendar_day: int,
        window_start: datetime,
        window_end: datetime,
    ) -> PatientReportedEvidence:
        turn_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )
        clinical_log_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
        )
        clog_by_id: Dict[str, Dict[str, Any]] = {}
        clog_by_user_msg_id: Dict[str, Dict[str, Any]] = {}
        for cr in clinical_log_reports:
            cc = cr.content or {}
            clog_by_id[str(cr.report_id)] = cc
            u_mid = cc.get("user_message_id")
            if u_mid:
                clog_by_user_msg_id[str(u_mid)] = cc

        patient_answers: List[PatientAnswerEntry] = []
        out_of_turn_messages: List[OutOfTurnPatientMessage] = []

        # Filter turns falling into the observation window
        turns_in_window: List[Dict[str, Any]] = []
        for r in turn_reports:
            c = r.content or {}
            ts_dt = self._parse_iso_utc(c.get("created_at")) or self._parse_iso_utc(r.created_at)
            if ts_dt is None or ts_dt < window_start or ts_dt >= window_end:
                continue
            turns_in_window.append(c)

        # Sort chronologically
        turns_in_window.sort(
            key=lambda item: self._parse_iso_utc(item.get("created_at"))
            or datetime.min.replace(tzinfo=timezone.utc)
        )

        # Also inspect sanitized chat history for verbatim user messages
        chat_history = self.weekly_service.get_athena_chat_history(cycle_id)
        genuine_user_msgs: List[Dict[str, Any]] = []
        for msg in chat_history:
            if not isinstance(msg, dict) or msg.get("sender") != "user":
                continue
            ts_dt = self._parse_iso_utc(msg.get("timestamp"))
            if ts_dt is None or not (window_start <= ts_dt < window_end):
                continue
            raw_text = str(msg.get("text") or "").strip()
            if not raw_text:
                continue
            # Filter out synthetic system prompts/triggers
            if raw_text.startswith((
                "[Initialization]:",
                "[Daily Pulse",
                "[First Question]:",
                "[Reminder]:",
                "[Vitals Alert]:",
                "[Wearable Event]:",
            )):
                continue

            is_oot = False
            clean_text = raw_text
            if clean_text.startswith("[Out-of-turn]:"):
                is_oot = True
                clean_text = clean_text[len("[Out-of-turn]:"):].strip()

            genuine_user_msgs.append({
                "raw_text": raw_text,
                "text": clean_text,
                "timestamp": str(msg.get("timestamp") or ts_dt.isoformat()),
                "message_id": msg.get("message_id"),
                "chat_id": msg.get("chat_id"),
                "goal_id": msg.get("goal_id"),
                "question_id": msg.get("question_id"),
                "clinical_log_report_id": msg.get("clinical_log_report_id"),
                "is_oot": is_oot,
                "used": False,
            })

        # Match turns and user messages
        for turn in turns_in_window:
            ev_type = str(turn.get("event_type") or "user_message")
            msg_id = str(turn.get("message_id") or "")
            ts_str = str(turn.get("created_at") or "")
            turn_user_msg_id = turn.get("user_message_id")
            turn_chat_id = turn.get("chat_id")
            turn_q_id = turn.get("question_id")
            turn_clin_log_id = turn.get("clinical_log_report_id")

            # If this turn was an out-of-turn message, store separately
            if ev_type == "out_of_turn_message":
                matching_msg = next(
                    (m for m in genuine_user_msgs if not m["used"] and m["is_oot"]),
                    None,
                )
                if matching_msg is None:
                    matching_msg = next(
                        (m for m in genuine_user_msgs if not m["used"]),
                        None,
                    )
                raw_text = matching_msg["text"] if matching_msg else f"[Spontaneous note at {ts_str}]"
                if matching_msg:
                    matching_msg["used"] = True
                out_of_turn_messages.append(
                    OutOfTurnPatientMessage(
                        text=raw_text,
                        timestamp_utc=ts_str,
                        source_event_id=msg_id,
                        event_type=ev_type,
                        message_id=str(
                            (matching_msg.get("message_id") if matching_msg else None)
                            or turn_user_msg_id
                            or msg_id
                        ) or None,
                        chat_id=str(
                            (matching_msg.get("chat_id") if matching_msg else None)
                            or turn_chat_id
                            or self.weekly_service.build_weekly_chat_id(cycle_id, 1)
                        ),
                        clinical_log_report_id=str(
                            (matching_msg.get("clinical_log_report_id") if matching_msg else None)
                            or turn_clin_log_id
                            or ""
                        ) or None,
                    )
                )
            elif ev_type in ("routine_answer", "user_message") or (
                ev_type == "daily_pulse" and any(not m["used"] for m in genuine_user_msgs)
            ):
                matching_msg = next(
                    (m for m in genuine_user_msgs if not m["used"] and not m["is_oot"]),
                    None,
                )
                if matching_msg is None:
                    matching_msg = next(
                        (m for m in genuine_user_msgs if not m["used"]),
                        None,
                    )
                if matching_msg is not None:
                    matching_msg["used"] = True
                    resolved_msg_id = str(
                        matching_msg.get("message_id") or turn_user_msg_id or msg_id
                    ) or None
                    resolved_cid = str(
                        matching_msg.get("chat_id")
                        or turn_chat_id
                        or self.weekly_service.build_weekly_chat_id(cycle_id, 1)
                    )
                    resolved_clog_id = str(
                        matching_msg.get("clinical_log_report_id")
                        or turn_clin_log_id
                        or ""
                    ) or None
                    linked_clog = (
                        (clog_by_id.get(resolved_clog_id) if resolved_clog_id else None)
                        or (clog_by_user_msg_id.get(resolved_msg_id) if resolved_msg_id else None)
                        or {}
                    )
                    turn_intents = list(
                        turn.get("message_intents")
                        or linked_clog.get("message_intents")
                        or []
                    )
                    is_mixed_turn = (
                        "routine_answer" in turn_intents and "independent_question" in turn_intents
                    )
                    ans_text = matching_msg["text"]
                    if is_mixed_turn:
                        ans_text = str(
                            turn.get("routine_answer_component")
                            or linked_clog.get("routine_answer_component")
                            or matching_msg["text"]
                        )
                    patient_answers.append(
                        PatientAnswerEntry(
                            text=ans_text,
                            timestamp_utc=str(matching_msg.get("timestamp") or ts_str),
                            source_event_id=msg_id,
                            event_type=ev_type,
                            question_id=str(
                                matching_msg.get("question_id")
                                or turn.get("related_question_id")
                                or linked_clog.get("question_id")
                                or turn_q_id
                                or ""
                            ) or None,
                            goal_id=str(
                                matching_msg.get("goal_id")
                                or turn.get("related_goal_id")
                                or linked_clog.get("goal_id")
                                or ""
                            ) or None,
                            message_id=resolved_msg_id,
                            chat_id=resolved_cid,
                            clinical_log_report_id=resolved_clog_id,
                        )
                    )
                    if is_mixed_turn:
                        ind_text = str(
                            turn.get("independent_question_component")
                            or linked_clog.get("independent_question_component")
                            or matching_msg["text"]
                        )
                        out_of_turn_messages.append(
                            OutOfTurnPatientMessage(
                                text=ind_text,
                                timestamp_utc=str(matching_msg.get("timestamp") or ts_str),
                                source_event_id=msg_id,
                                event_type="independent_question",
                                message_id=resolved_msg_id,
                                chat_id=resolved_cid,
                                clinical_log_report_id=resolved_clog_id,
                            )
                        )

        # Remaining genuine user messages in window not linked to a specific turn
        for u_msg in genuine_user_msgs:
            if u_msg["used"]:
                continue
            u_msg["used"] = True
            u_mid = u_msg.get("message_id")
            u_clog_id = u_msg.get("clinical_log_report_id")
            linked_clog = (
                (clog_by_id.get(str(u_clog_id)) if u_clog_id else None)
                or (clog_by_user_msg_id.get(str(u_mid)) if u_mid else None)
                or {}
            )
            clog_intents = list(linked_clog.get("message_intents") or [])
            is_mixed_msg = "routine_answer" in clog_intents and "independent_question" in clog_intents
            if u_msg["is_oot"]:
                out_of_turn_messages.append(
                    OutOfTurnPatientMessage(
                        text=u_msg["text"],
                        timestamp_utc=u_msg["timestamp"],
                        source_event_id=u_msg.get("message_id"),
                        event_type="out_of_turn_message",
                        message_id=u_msg.get("message_id"),
                        chat_id=u_msg.get("chat_id"),
                        clinical_log_report_id=u_msg.get("clinical_log_report_id"),
                    )
                )
            else:
                ans_text = str(
                    linked_clog.get("routine_answer_component") or u_msg["text"]
                ) if is_mixed_msg else u_msg["text"]
                patient_answers.append(
                    PatientAnswerEntry(
                        text=ans_text,
                        timestamp_utc=u_msg["timestamp"],
                        source_event_id=u_msg.get("message_id"),
                        event_type="user_message",
                        question_id=u_msg.get("question_id") or linked_clog.get("question_id"),
                        goal_id=u_msg.get("goal_id") or linked_clog.get("goal_id"),
                        message_id=u_msg.get("message_id"),
                        chat_id=u_msg.get("chat_id"),
                        clinical_log_report_id=u_msg.get("clinical_log_report_id"),
                    )
                )
                if is_mixed_msg:
                    ind_text = str(
                        linked_clog.get("independent_question_component") or u_msg["text"]
                    )
                    out_of_turn_messages.append(
                        OutOfTurnPatientMessage(
                            text=ind_text,
                            timestamp_utc=u_msg["timestamp"],
                            source_event_id=u_msg.get("message_id"),
                            event_type="independent_question",
                            message_id=u_msg.get("message_id"),
                            chat_id=u_msg.get("chat_id"),
                            clinical_log_report_id=u_msg.get("clinical_log_report_id"),
                        )
                    )

        # Determine routine question state for this day
        rq_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
        )
        active_q_content: Optional[Dict[str, Any]] = None
        for rq in rq_reports:
            c = rq.content or {}
            asked_dt = self._parse_iso_utc(c.get("asked_at_utc")) or self._parse_iso_utc(rq.created_at)
            if asked_dt is not None and asked_dt < window_end:
                active_q_content = c
                break

        routine_section = RoutineQuestionJournalSection()
        if active_q_content is not None:
            routine_section.question_id = active_q_content.get("question_id")
            routine_section.goal_id = active_q_content.get("goal_id")
            routine_section.question_text = active_q_content.get("question_text")
            ans_dt = self._parse_iso_utc(active_q_content.get("answered_at_utc"))
            status = str(active_q_content.get("status") or "")

            if status == "answered" and ans_dt is not None and window_start <= ans_dt < window_end:
                routine_section.was_answered = True
                routine_section.answered_at_utc = active_q_content.get("answered_at_utc")
                routine_section.unanswered_declaration = None
            elif status == "answered" and ans_dt is not None and ans_dt < window_start:
                routine_section.was_answered = True
                routine_section.answered_at_utc = active_q_content.get("answered_at_utc")
                routine_section.unanswered_declaration = None
            elif status == "answered" and ans_dt is None:
                routine_section.was_answered = True
                routine_section.answered_at_utc = patient_answers[0].timestamp_utc if patient_answers else None
                routine_section.unanswered_declaration = None
            else:
                routine_section.was_answered = False
                routine_section.answered_at_utc = None
                routine_section.unanswered_declaration = (
                    f"Routine question '{routine_section.question_id}' was asked but remained unanswered during Day {calendar_day}."
                )
        else:
            routine_section.was_answered = False
            routine_section.unanswered_declaration = (
                f"No routine question was active or pending during Day {calendar_day}."
            )

        has_interaction = bool(patient_answers or out_of_turn_messages)
        return PatientReportedEvidence(
            routine_question=routine_section,
            patient_answers=patient_answers,
            out_of_turn_messages=out_of_turn_messages,
            has_patient_interaction=has_interaction,
        )

    def _gather_wellness_evidence(
        self,
        cycle_id: str,
        calendar_day: int,
        window_start: datetime,
        window_end: datetime,
        calendar_week: int = 1,
    ) -> WellnessEvidence:
        missing_declarations: List[str] = []

        # 1. Independent Wellness Report Discovery
        # Query model_reports within the observation window for reports with "wellness" in report_type
        all_reports = self.report_repo.list_server_only(cycle_id=cycle_id)
        wellness_report_match: Optional[ModelReport] = None
        for r in all_reports:
            r_type = (r.report_type or "").lower()
            if "wellness" in r_type and r_type not in (
                ATHENA_DAILY_JOURNAL_REPORT_TYPE,
                "user_wellness_daily_status",
                "user_wellness_daily_report",
            ):
                c = r.content or {}
                rep_w = c.get("calendar_week")
                rep_d = c.get("calendar_day")
                if rep_w is not None and rep_d is not None:
                    if rep_w == calendar_week and rep_d == calendar_day:
                        wellness_report_match = r
                        break
                    continue

                created_dt = self._parse_iso_utc(r.created_at)
                if created_dt is not None and window_start <= created_dt < window_end:
                    wellness_report_match = r
                    break

        if wellness_report_match is not None:
            c = wellness_report_match.content or {}
            is_no_data = (c.get("status") == "no_data")
            ref = WellnessReportReference(
                report_id=wellness_report_match.report_id,
                report_type=wellness_report_match.report_type,
                version=wellness_report_match.version,
                timestamp_utc=(wellness_report_match.created_at or window_start).isoformat(),
                is_available=True,
                missing_reason="NO_DATA" if is_no_data else None,
            )
            if is_no_data:
                assessment = None
                missing_declarations.append(
                    f"Independent wellness report reported NO_DATA for Day {calendar_day}."
                )
            else:
                interp_obj = c.get("interpretation")
                interp_summary = (
                    interp_obj.get("summary_for_athena")
                    if isinstance(interp_obj, dict)
                    else ""
                )
                assessment = str(
                    c.get("assessment")
                    or c.get("summary")
                    or c.get("wellness_assessment")
                    or interp_summary
                    or ""
                ).strip() or None
        else:
            ref = WellnessReportReference(
                report_id=None,
                report_type=None,
                version=None,
                timestamp_utc=None,
                is_available=False,
                missing_reason=f"No independent wellness report persisted for Day {calendar_day}.",
            )
            assessment = None
            missing_declarations.append(
                f"Independent wellness report is unavailable for Day {calendar_day}."
            )

        # 2. Genuine HealthMeasurements Discovery — HR-05 Phase 4A bounded-memory
        #    chunk-by-chunk aggregation over the FULL medical-day window [window_start, window_end)
        #    (legacy rows + telemetry_hr_chunks) with ZERO silent limit=2000 truncation.
        from app.services.telemetry_aggregation_service import aggregate_telemetry_window

        norm_start = self.measurement_repo._normalize_dt(window_start)
        norm_end = self.measurement_repo._normalize_dt(window_end)

        # Mode 2 episodes discovery FIRST so critical_event_references are linked in source_references
        mode2_episodes_map: Dict[str, Mode2EpisodeWellnessSummary] = {}
        if wellness_report_match is not None:
            c = wellness_report_match.content or {}
            fact_sum = c.get("factual_summary") or {}
            raw_eps = fact_sum.get("mode2_episodes") or c.get("mode2_episodes") or []
            for ep_data in raw_eps:
                try:
                    if isinstance(ep_data, dict):
                        ep_obj = Mode2EpisodeWellnessSummary.model_validate(ep_data)
                        mode2_episodes_map[ep_obj.episode_id] = ep_obj
                except Exception:
                    pass

        try:
            from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
            mode2_svc = Mode2VitalsMonitoringService(db=self.db, now_provider=self.now_provider)
            direct_eps = mode2_svc.get_wellness_episodes_for_window(cycle_id, window_start, window_end)
            for ep_obj in direct_eps:
                if ep_obj.episode_id not in mode2_episodes_map:
                    mode2_episodes_map[ep_obj.episode_id] = ep_obj
        except Exception:
            pass

        final_mode2_episodes = list(mode2_episodes_map.values())
        final_mode2_episodes.sort(key=lambda x: x.started_at_utc)

        for ep_obj in final_mode2_episodes:
            if ep_obj.objective_metrics.spo2_min is None:
                decl = f"Mode 2 episode {ep_obj.episode_id}: SpO2 telemetry not available (pulse-only monitoring)."
                if decl not in missing_declarations:
                    missing_declarations.append(decl)

        cycle_row = self.cycle_repo.get(cycle_id)
        expected_pat_id = cycle_row.patient_id if cycle_row is not None else None

        agg = aggregate_telemetry_window(
            self.db,
            cycle_id,
            expected_patient_id=expected_pat_id,
            window_start=norm_start,
            window_end=norm_end,
            is_historical=False,
            is_simulated=False,
            deduplicate=True,
            collect_inline_records=True,
            max_inline_records=60,
            critical_event_references=[ep.episode_id for ep in final_mode2_episodes],
            repo=self.measurement_repo,
        )

        measurement_points: List[BiometricMeasurementPoint] = [
            BiometricMeasurementPoint(**pt) for pt in agg.inline_records
        ]
        sleep_records = agg.sleep_records
        step_records = agg.step_records

        # Biometric summaries (exact count, min, max, arithmetic mean, exact median)
        heart_rate_summary = agg.heart_rate_summary
        blood_pressure_summary = agg.blood_pressure_summary
        spo2_summary = agg.spo2_summary

        sleep_summary = (
            sleep_records[-1]
            if sleep_records
            else {"status": "missing", "detail": f"No sleep sensor data recorded for Day {calendar_day}"}
        )
        if not sleep_records:
            missing_declarations.append(
                f"No confirmed sleep duration or quality recorded for Day {calendar_day}."
            )

        if step_records:
            # S3 P2-3: When multiple incremental Health Connect step buckets exist (distinct step_record_id),
            # compute deduplicated total daily steps instead of showing only the last small interval bucket.
            inc_by_id: Dict[str, int] = {}
            for sr in step_records:
                rid = str(sr.get("step_record_id") or "").strip()
                val = sr.get("steps") if sr.get("steps") is not None else sr.get("step_count")
                if rid and isinstance(val, (int, float)) and not isinstance(val, bool):
                    inc_by_id[rid] = int(val)
            if len(inc_by_id) > 1:
                steps_summary = {
                    "steps": sum(inc_by_id.values()),
                    "bucket_count": len(inc_by_id),
                    "aggregation_mode": "incremental_dedup_sum",
                }
            else:
                steps_summary = step_records[-1]
        else:
            steps_summary = {"status": "missing", "detail": f"No step count recorded for Day {calendar_day}"}
        if not step_records:
            missing_declarations.append(
                f"No step count telemetry recorded for Day {calendar_day}."
            )

        if agg.total_sample_count == 0:
            missing_declarations.append(
                f"No wearable or manual biometric measurements recorded for Day {calendar_day}."
            )

        # Activity summary (routine workouts & steps) — reuse independent Wellness report when present
        activity_summary_data = None
        if wellness_report_match is not None:
            fact_sum = (wellness_report_match.content or {}).get("factual_summary") or {}
            act = fact_sum.get("activity")
            if act and isinstance(act, dict):
                activity_summary_data = act

        if activity_summary_data is None:
            workout_phase = agg.heart_rate_by_phase.get("workout")
            recovery_phase = agg.heart_rate_by_phase.get("recovery")
            detected_types = agg.detected_workout_types
            if workout_phase or recovery_phase or step_records:
                activity_summary_data = {
                    "step_count": (
                        steps_summary.get("steps")
                        if isinstance(steps_summary, dict) and steps_summary.get("steps") is not None
                        else (step_records[-1].get("steps") or step_records[-1].get("step_count") if step_records else None)
                    ),
                    "workout_type": detected_types[0] if detected_types else ("workout" if (workout_phase or recovery_phase) else None),
                    "workout_avg_bpm": workout_phase.get("avg_bpm") if workout_phase else None,
                    "workout_median_bpm": workout_phase.get("median_bpm") if workout_phase else None,
                    "workout_max_bpm": workout_phase.get("max_bpm") if workout_phase else None,
                    "workout_sample_count": workout_phase.get("sample_count") if workout_phase else 0,
                    "recovery_min_bpm": recovery_phase.get("min_bpm") if recovery_phase else None,
                    "recovery_median_bpm": recovery_phase.get("median_bpm") if recovery_phase else None,
                    "recovery_sample_count": recovery_phase.get("sample_count") if recovery_phase else 0,
                }

        biometrics = BiometricsSummary(
            heart_rate_summary=heart_rate_summary,
            blood_pressure_summary=blood_pressure_summary,
            spo2_summary=spo2_summary,
            sleep_summary=sleep_summary,
            steps_summary=steps_summary,
            activity_summary=activity_summary_data,
            raw_records_count=agg.total_sample_count,
            records=measurement_points,
            heart_rate_by_phase=agg.heart_rate_by_phase or None,
            observation_coverage=agg.coverage or None,
            source_references=agg.to_source_references_dict(),
            records_truncated_for_bulk_hr=agg.inline_records_truncated,
        )

        return WellnessEvidence(
            report_reference=ref,
            wellness_assessment=assessment,
            biometrics=biometrics,
            missing_data_declarations=missing_declarations,
            mode2_episodes=final_mode2_episodes,
        )

    def _gather_exceptional_events(
        self,
        cycle_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> List[ExceptionalEventEntry]:
        events: List[ExceptionalEventEntry] = []

        # 1. From Athena chat turns (wearable_event, vitals_alert, emergency triggers)
        turn_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )
        for r in turn_reports:
            c = r.content or {}
            ts_dt = self._parse_iso_utc(c.get("created_at")) or self._parse_iso_utc(r.created_at)
            if ts_dt is None or ts_dt < window_start or ts_dt >= window_end:
                continue

            ev_type = str(c.get("event_type") or "")
            msg_id = str(c.get("message_id") or r.report_id)
            ts_str = (ts_dt or window_start).isoformat()
            is_emerg = bool(c.get("emergency_trigger", False))
            is_trans = bool(c.get("emergency_transition_required", False))
            turn_cid = str(c["chat_id"]) if c.get("chat_id") else None
            turn_ep_id = str(c["episode_id"]) if c.get("episode_id") else None
            turn_clog_id = str(c["clinical_log_report_id"]) if c.get("clinical_log_report_id") else None

            if ev_type in ("vitals_alert", "wearable_event"):
                desc = str(c.get("emergency_notice") or c.get("reply") or f"Biometric alert ({ev_type})")
                events.append(
                    ExceptionalEventEntry(
                        event_type=ev_type,
                        event_id=msg_id,
                        timestamp_utc=ts_str,
                        source="wearable_sensor",
                        description=desc,
                        clinical_event_identity=f"{ev_type}_{msg_id}",
                        safety_tier="Mode 2 Intervention" if is_emerg else "Wearable Telemetry Alert",
                        chat_id=turn_cid,
                        episode_id=turn_ep_id,
                        message_id=msg_id,
                        clinical_log_report_id=turn_clog_id,
                    )
                )
            elif is_emerg or is_trans or c.get("chat_type") == "emergency":
                desc = str(
                    c.get("emergency_notice")
                    or (
                        f"Conversational emergency transition to {c.get('target_chat_id')}"
                        if is_trans
                        else "Emergency intervention turn"
                    )
                )
                events.append(
                    ExceptionalEventEntry(
                        event_type="emergency_trigger",
                        event_id=msg_id,
                        timestamp_utc=ts_str,
                        source="patient_message" if (is_trans or c.get("chat_type") == "emergency") else "safety_guard",
                        description=desc,
                        clinical_event_identity=f"emerg_{msg_id}",
                        safety_tier="Mode 2 Intervention",
                        chat_id=turn_cid,
                        episode_id=turn_ep_id,
                        message_id=msg_id,
                        clinical_log_report_id=turn_clog_id,
                    )
                )

        # 2. From clinical logs with red flags or critical status
        clinical_logs = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
        )
        for r in clinical_logs:
            c = r.content or {}
            ts_dt = self._parse_iso_utc(c.get("timestamp")) or self._parse_iso_utc(r.created_at)
            if ts_dt is None or ts_dt < window_start or ts_dt >= window_end:
                continue
            red_flags = bool(c.get("red_flags", False))
            status_val = str(c.get("status") or "").lower()
            is_trans_log = bool(c.get("emergency_transition_required", False))
            if red_flags or status_val == "critical" or is_trans_log:
                summary = str(c.get("summary_for_master") or f"Clinical status: {status_val}")
                events.append(
                    ExceptionalEventEntry(
                        event_type="clinical_red_flag",
                        event_id=r.report_id,
                        timestamp_utc=(ts_dt or window_start).isoformat(),
                        source="curator_clinical_log",
                        description=summary,
                        clinical_event_identity=f"red_flag_{r.report_id}",
                        safety_tier="Pre-emergency Alert",
                        chat_id=str(c["chat_id"]) if c.get("chat_id") else None,
                        episode_id=str(c["episode_id"]) if c.get("episode_id") else None,
                        message_id=str(c.get("user_message_id") or c.get("curator_message_id") or "") or None,
                        clinical_log_report_id=r.report_id,
                    )
                )

        # 3. From Mode 2 & Conversational Emergency episodes
        try:
            from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
            mode2_svc = Mode2VitalsMonitoringService(db=self.db, now_provider=self.now_provider)
            mode2_eps = mode2_svc.get_wellness_episodes_for_window(cycle_id, window_start, window_end)
            raw_ep_map = {ep.episode_id: ep for ep in mode2_svc.get_episode_history(cycle_id)}
            seen_event_ids = {e.event_id for e in events}
            for ep in mode2_eps:
                if ep.episode_id not in seen_event_ids:
                    raw_ep = raw_ep_map.get(ep.episode_id)
                    trig_kind = getattr(raw_ep, "trigger_kind", "biometric_mode2") if raw_ep else "biometric_mode2"
                    emg_cid = getattr(raw_ep, "emergency_chat_id", None) if raw_ep else None
                    orig_msg_id = getattr(raw_ep, "origin_user_message_id", None) if raw_ep else None
                    clog_id = getattr(raw_ep, "clinical_log_report_id", None) if raw_ep else None
                    res_status = getattr(raw_ep, "medical_resolution_status", "unresolved_active") if raw_ep else "unresolved_active"
                    symptom_str = ", ".join(ep.user_facts.confirmed_symptoms) if ep.user_facts.confirmed_symptoms else "none"
                    if trig_kind in ("conversational_emergency", "manual_sos"):
                        label_prefix = (
                            "Manual SOS emergency episode"
                            if trig_kind == "manual_sos"
                            else "Conversational emergency episode"
                        )
                        desc_str = (
                            f"{label_prefix} ({ep.episode_id}): "
                            f"reason={ep.event_type}, symptoms={symptom_str}, "
                            f"resolution_status={res_status}"
                        )
                    else:
                        desc_str = (
                            f"Mode 2 vitals episode: trigger={ep.objective_metrics.trigger_pulse} bpm, "
                            f"range={ep.objective_metrics.min_pulse}-{ep.objective_metrics.max_pulse} bpm, "
                            f"workout={ep.user_facts.workout_context}, "
                            f"symptoms={symptom_str}"
                        )
                    events.append(
                        ExceptionalEventEntry(
                            event_type="mode2_episode",
                            event_id=ep.episode_id,
                            timestamp_utc=ep.started_at_utc,
                            source=ep.measurement_source,
                            description=desc_str,
                            clinical_event_identity=f"mode2_{ep.episode_id}",
                            safety_tier="Mode 2",
                            chat_id=emg_cid,
                            episode_id=ep.episode_id,
                            message_id=orig_msg_id,
                            clinical_log_report_id=clog_id,
                        )
                    )
                    seen_event_ids.add(ep.episode_id)
        except Exception:
            pass

        events.sort(key=lambda item: item.timestamp_utc)
        return events

    def _detect_deterministic_contradictions(
        self,
        patient_evidence: PatientReportedEvidence,
        wellness_evidence: WellnessEvidence,
        exceptional_events: List[ExceptionalEventEntry],
    ) -> List[str]:
        contradictions: List[str] = []

        patient_text_combined = " ".join(
            [a.text.lower() for a in patient_evidence.patient_answers]
            + [m.text.lower() for m in patient_evidence.out_of_turn_messages]
        )

        # Case 1: Sleep contradiction
        has_poor_sleep_claim = any(kw in patient_text_combined for kw in _POOR_SLEEP_KEYWORDS)
        sleep_meta = wellness_evidence.biometrics.sleep_summary or {}
        sleep_hrs = sleep_meta.get("sleep_hours") or sleep_meta.get("duration_hours")
        if has_poor_sleep_claim and sleep_hrs is not None:
            try:
                hrs_val = float(sleep_hrs)
                if hrs_val >= 7.0:
                    contradictions.append(
                        f"Contradiction: Patient reported poor or inadequate sleep, but wearable/wellness data recorded {hrs_val} hours of sleep."
                    )
            except (ValueError, TypeError):
                pass

        # Case 2: Palpitations vs resting pulse
        has_palpitations_claim = any(kw in patient_text_combined for kw in _PALPITATIONS_KEYWORDS)
        hr_sum = wellness_evidence.biometrics.heart_rate_summary
        if has_palpitations_claim and hr_sum is not None:
            max_pulse = hr_sum.get("max_bpm", 0)
            avg_pulse = hr_sum.get("avg_bpm", 0)
            if max_pulse <= 75 and avg_pulse <= 70:
                contradictions.append(
                    f"Contradiction: Patient reported palpitations/tachycardia, but biometric monitoring recorded normal resting pulse (avg {avg_pulse} bpm, max {max_pulse} bpm)."
                )

        # Case 3: Feeling fine vs critical spike
        has_feeling_fine_claim = any(kw in patient_text_combined for kw in _FEELING_FINE_KEYWORDS)
        has_critical_spike = (
            hr_sum is not None and hr_sum.get("max_bpm", 0) >= 130
        ) or any(
            e.event_type in ("vitals_alert", "wearable_alert", "wearable_event", "mode2_episode")
            for e in exceptional_events
        )

        if has_feeling_fine_claim and has_critical_spike:
            contradictions.append(
                "Contradiction: Patient reported absence of symptoms / feeling well, but biometric alerts recorded tachycardia or critical vitals spike."
            )

        return contradictions

    def _get_clinical_logs_in_window(
        self,
        cycle_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> List[Tuple[str, Dict[str, Any]]]:
        clinical_logs = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
        )
        logs_in_window: List[Tuple[str, Dict[str, Any]]] = []
        for r in clinical_logs:
            c = r.content or {}
            ts_dt = self._parse_iso_utc(c.get("timestamp")) or self._parse_iso_utc(r.created_at)
            if ts_dt is not None and window_start <= ts_dt < window_end:
                logs_in_window.append((r.report_id, c))
        return logs_in_window

    def _has_non_greeting_clinical_log_in_window(
        self,
        cycle_id: str,
        window_start: datetime,
        window_end: datetime,
    ) -> bool:
        logs = self._get_clinical_logs_in_window(cycle_id, window_start, window_end)
        for _, c in logs:
            if c.get("event_type") not in (
                "initial_greeting",
                "daily_pulse",
                "first_planned_question",
            ):
                return True
        return False

    def has_substantive_daily_evidence(
        self,
        journal: AthenaDailyJournalRecord,
    ) -> bool:
        """
        Determines whether a completed observation day contains substantive clinical data
        requiring Athena's internal daily Gemini Flash assessment:
        - patient answers or out-of-turn messages;
        - independent Wellness report;
        - raw HealthMeasurement biometrics;
        - exceptional wearable/vitals/red-flag events;
        - or non-greeting Athena clinical logs in the window.
        """
        if journal.patient_reported_evidence.has_patient_interaction:
            return True
        if (
            journal.wellness_evidence.report_reference.is_available
            and journal.wellness_evidence.wellness_assessment
        ):
            return True
        if journal.wellness_evidence.biometrics.raw_records_count > 0:
            return True
        if len(journal.exceptional_events) > 0:
            return True

        window_start = self._parse_iso_utc(journal.window_start_utc)
        window_end = self._parse_iso_utc(journal.window_end_utc)
        if window_start is not None and window_end is not None:
            if self._has_non_greeting_clinical_log_in_window(
                journal.cycle_id, window_start, window_end
            ):
                return True

        return False

    def _collect_source_references(
        self,
        cycle_id: str,
        journal: AthenaDailyJournalRecord,
    ) -> List[str]:
        refs: List[str] = []
        rq = journal.patient_reported_evidence.routine_question
        if rq.question_id:
            refs.append(f"routine_question:{rq.question_id}")
        for ans in journal.patient_reported_evidence.patient_answers:
            if ans.source_event_id:
                refs.append(f"patient_answer:{ans.source_event_id}")
            else:
                refs.append(f"patient_answer_ts:{ans.timestamp_utc}")
        for oot in journal.patient_reported_evidence.out_of_turn_messages:
            if oot.source_event_id:
                refs.append(f"out_of_turn:{oot.source_event_id}")
            else:
                refs.append(f"out_of_turn_ts:{oot.timestamp_utc}")
        if (
            journal.wellness_evidence.report_reference.is_available
            and journal.wellness_evidence.report_reference.report_id
        ):
            refs.append(
                f"wellness_report:{journal.wellness_evidence.report_reference.report_id}:v{journal.wellness_evidence.report_reference.version}"
            )
        for pt in journal.wellness_evidence.biometrics.records:
            refs.append(f"biometric:{pt.source}:{pt.timestamp_utc}")
        for ee in journal.exceptional_events:
            refs.append(f"exceptional_event:{ee.event_id}")
        for ep in journal.wellness_evidence.mode2_episodes:
            refs.append(f"mode2_episode:{ep.episode_id}")

        window_start = self._parse_iso_utc(journal.window_start_utc)
        window_end = self._parse_iso_utc(journal.window_end_utc)
        if window_start is not None and window_end is not None:
            for rep_id, _ in self._get_clinical_logs_in_window(
                cycle_id, window_start, window_end
            ):
                refs.append(f"clinical_log:{rep_id}")

        return list(dict.fromkeys(refs))

    def _build_athena_clinical_assessment(
        self,
        cycle_id: str,
        calendar_day: int,
        window_start: datetime,
        window_end: datetime,
        patient_evidence: PatientReportedEvidence,
        wellness_evidence: WellnessEvidence,
        exceptional_events: List[ExceptionalEventEntry],
    ) -> AthenaClinicalAssessment:
        logs_with_ids = self._get_clinical_logs_in_window(
            cycle_id, window_start, window_end
        )
        logs_in_window = [c for _, c in logs_with_ids]

        if not logs_in_window:
            return AthenaClinicalAssessment(
                is_available=False,
                label="NO_ATHENA_ASSESSMENT_AVAILABLE",
                status=None,
                interpretation=None,
                observations=[],
                relevant_changes=[],
                contradictions=[],
                uncertainties=[
                    f"No patient interaction or curator evaluation occurred during Day {calendar_day} observation window."
                ],
                red_flags=False,
                source_references=[],
                provenance_model=None,
                absence_reason=f"No new Athena clinical model evaluation occurred for Day {calendar_day}.",
            )

        # Consolidate clinical logs in window
        latest_log = logs_in_window[-1]
        all_symptoms: List[str] = []
        any_red_flags = False
        for log in logs_in_window:
            if log.get("red_flags"):
                any_red_flags = True
            for s in log.get("symptoms_mentioned") or []:
                if s not in all_symptoms:
                    all_symptoms.append(s)

        raw_status = str(latest_log.get("status") or "NORMAL").upper()
        if raw_status not in ("NORMAL", "ALERT", "CRITICAL"):
            raw_status = "CRITICAL" if any_red_flags else "NORMAL"

        interpretation = str(latest_log.get("summary_for_master") or "").strip()
        contradictions = self._detect_deterministic_contradictions(
            patient_evidence=patient_evidence,
            wellness_evidence=wellness_evidence,
            exceptional_events=exceptional_events,
        )

        uncertainties: List[str] = []
        if wellness_evidence.missing_data_declarations:
            uncertainties.extend(wellness_evidence.missing_data_declarations)
        if not patient_evidence.has_patient_interaction:
            uncertainties.append(
                f"Subjective symptoms unconfirmed due to absence of patient response on Day {calendar_day}."
            )

        return AthenaClinicalAssessment(
            is_available=True,
            label="ATHENA_GENERATED_INTERPRETATION_NOT_RAW_EVIDENCE",
            status=raw_status,
            interpretation=interpretation or "Curator recorded stable status.",
            observations=all_symptoms,
            relevant_changes=[],
            contradictions=contradictions,
            uncertainties=uncertainties,
            red_flags=any_red_flags,
            source_references=[rep_id for rep_id, _ in logs_with_ids],
            provenance_model="athena_clinical_log_aggregation",
            absence_reason=None,
        )

    async def generate_daily_gemini_assessment(
        self,
        cycle_id: str,
        journal_record: AthenaDailyJournalRecord,
    ) -> AthenaClinicalAssessment:
        """
        Executes the INTERNAL, NON-CHAT daily clinical assessment scenario for Athena
        (Gemini Flash) using the persisted Layer 1 evidence of `journal_record`.
        Never creates a patient-facing chat turn, never generates a routine question,
        and never mutates Layer 1 source evidence.
        """
        if self.gateway is None:
            raise RuntimeError(
                "GeminiGateway is required to generate Athena daily Gemini assessment."
            )
        # Reset any prior assessment call metadata before starting a new invocation
        self._last_assessment_call_id = None
        self._last_assessment_audit_service = None

        # Load approved Athena system prompt with current Chief Physician strategy
        athena_chat = AthenaChatService(
            db=self.db,
            gateway=self.gateway,
            now_provider=self.now_provider,
        )
        try:
            system_prompt, _, _ = athena_chat._resolve_strategy_context(cycle_id)
        except Exception:
            system_prompt = build_athena_system_prompt(
                athena_chat.build_patient_medical_context(cycle_id)
            )

        window_start = self._parse_iso_utc(journal_record.window_start_utc)
        window_end = self._parse_iso_utc(journal_record.window_end_utc)
        logs_in_window: List[Dict[str, Any]] = []
        if window_start is not None and window_end is not None:
            logs_in_window = [
                {"report_id": rep_id, **content}
                for rep_id, content in self._get_clinical_logs_in_window(
                    cycle_id, window_start, window_end
                )
            ]

        wellness_evidence_for_ai = journal_record.wellness_evidence.model_dump(mode="json")
        # Never forward bulk raw HR arrays into Gemini: deterministic aggregates,
        # phase breakdown, coverage, clinical/manual records, and source_references carry full facts.
        bio_dict = wellness_evidence_for_ai.get("biometrics")
        if isinstance(bio_dict, dict):
            recs = bio_dict.get("records")
            if isinstance(recs, list) and len(recs) > 60:
                bio_dict["records"] = recs[-60:]
                bio_dict["records_truncated_for_bulk_hr"] = True

        cycle_obj = self.cycle_repo.get(cycle_id)
        eff_patient_id = (
            (cycle_obj.patient_id if cycle_obj is not None and cycle_obj.patient_id else None)
            or "unassigned_patient"
        )
        complete_questionnaire: Optional[Dict[str, Any]] = None
        try:
            complete_questionnaire = gather_complete_questionnaire(
                self.db,
                cycle_id,
                expected_patient_id=(
                    cycle_obj.patient_id
                    if cycle_obj is not None and cycle_obj.patient_id
                    else None
                ),
                report_repo=self.report_repo,
            )
        except Exception as exc:
            logger.warning(
                "Non-blocking failure loading complete questionnaire for daily journal cycle=%s: %s",
                cycle_id,
                exc,
            )

        daily_evidence_payload: Dict[str, Any] = {
            "cycle_id": journal_record.cycle_id,
            "calendar_week": journal_record.calendar_week,
            "calendar_day": journal_record.calendar_day,
            "window_start_utc": journal_record.window_start_utc,
            "window_end_utc": journal_record.window_end_utc,
            "patient_reported_evidence": journal_record.patient_reported_evidence.model_dump(
                mode="json"
            ),
            "wellness_evidence": wellness_evidence_for_ai,
            "exceptional_events": [
                e.model_dump(mode="json") for e in journal_record.exceptional_events
            ],
            "existing_athena_clinical_logs": logs_in_window,
            "missing_data_declarations": list(
                journal_record.wellness_evidence.missing_data_declarations
            ),
        }
        if complete_questionnaire is not None:
            daily_evidence_payload["complete_user_questionnaire"] = complete_questionnaire

        prompt = build_athena_daily_assessment_prompt(daily_evidence_payload)

        eff_sprint_id = f"sprint_{cycle_id}_w{journal_record.calendar_week}"[:64]
        source_refs = self._collect_source_references(cycle_id, journal_record)
        journal_source_report_ids: List[str] = []
        for item in logs_in_window:
            rid = item.get("report_id") if isinstance(item, dict) else None
            if isinstance(rid, str) and rid and rid not in journal_source_report_ids:
                journal_source_report_ids.append(rid)
        if isinstance(source_refs, list):
            for sref in source_refs:
                if isinstance(sref, str) and sref.startswith("rep_") and sref not in journal_source_report_ids:
                    journal_source_report_ids.append(sref)

        from app.services.audit_trail_service import audit_scope

        with audit_scope(
            patient_id=eff_patient_id,
            cycle_id=cycle_id,
            sprint_id=eff_sprint_id,
            stage="athena_daily_journal",
            prompt_builder="consilium_prompts.build_athena_daily_assessment_prompt",
            source_report_ids=journal_source_report_ids,
            audit_service=getattr(self.gateway, "audit_service", None),
        ) as journal_audit_ctx:
            model_out: AthenaDailyAssessmentModelOutput = (
                await self.gateway.generate_structured(
                    prompt=prompt,
                    response_schema=AthenaDailyAssessmentModelOutput,
                    model=GeminiModelRole.FLASH,
                    system_instruction=system_prompt,
                )
            )
            self._last_assessment_call_id = (
                journal_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
            )
            self._last_assessment_audit_service = (
                journal_audit_ctx.audit_service or getattr(self.gateway, "audit_service", None)
            )

        # Merge deterministic contradiction guards with Gemini's detected contradictions
        det_contradictions = self._detect_deterministic_contradictions(
            patient_evidence=journal_record.patient_reported_evidence,
            wellness_evidence=journal_record.wellness_evidence,
            exceptional_events=journal_record.exceptional_events,
        )
        merged_contradictions: List[str] = list(model_out.contradictions or [])
        for dc in det_contradictions:
            if dc not in merged_contradictions:
                merged_contradictions.append(dc)

        merged_uncertainties: List[str] = list(model_out.uncertainties or [])
        for decl in journal_record.wellness_evidence.missing_data_declarations:
            if decl not in merged_uncertainties:
                merged_uncertainties.append(decl)

        return AthenaClinicalAssessment(
            is_available=True,
            label="ATHENA_GENERATED_INTERPRETATION_NOT_RAW_EVIDENCE",
            status=model_out.status,
            interpretation=model_out.interpretation,
            observations=list(model_out.observations or []),
            relevant_changes=list(model_out.relevant_changes or []),
            contradictions=merged_contradictions,
            uncertainties=merged_uncertainties,
            red_flags=bool(model_out.red_flags),
            source_references=source_refs,
            provenance_model=GeminiModelRole.FLASH.value,
            absence_reason=None,
        )

    # ==========================================================================
    # 3. DAILY JOURNAL BUILD, CLOSURE & PERSISTENCE
    # ==========================================================================

    def build_daily_journal(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        as_of: Optional[datetime] = None,
    ) -> AthenaDailyJournalRecord:
        """
        Builds the 4-section structured daily journal for one completed observation day.
        Deterministic aggregation only; ZERO real Gemini calls.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if cycle is None:
            raise ValueError(f"Medical cycle '{cycle_id}' not found.")
        if not cycle.patient_id:
            raise ValueError(f"Medical cycle '{cycle_id}' has no associated patient_id.")

        window_start, window_end = self.resolve_daily_window(
            cycle_id, calendar_week, calendar_day
        )
        effective_now = as_of or self._now_utc()
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=timezone.utc)
        else:
            effective_now = effective_now.astimezone(timezone.utc)

        closure_type = "deterministic_utc_fallback"
        closure_ts = effective_now.isoformat()

        # Section A: Patient-Reported Evidence
        patient_evidence = self._gather_patient_reported_evidence(
            cycle_id=cycle_id,
            calendar_day=calendar_day,
            window_start=window_start,
            window_end=window_end,
        )

        # Section B: Wellness Evidence
        wellness_evidence = self._gather_wellness_evidence(
            cycle_id=cycle_id,
            calendar_day=calendar_day,
            window_start=window_start,
            window_end=window_end,
            calendar_week=calendar_week,
        )

        # Section C: Exceptional Events
        exceptional_events = self._gather_exceptional_events(
            cycle_id=cycle_id,
            window_start=window_start,
            window_end=window_end,
        )

        # Section D: Athena Clinical Assessment
        athena_assessment = self._build_athena_clinical_assessment(
            cycle_id=cycle_id,
            calendar_day=calendar_day,
            window_start=window_start,
            window_end=window_end,
            patient_evidence=patient_evidence,
            wellness_evidence=wellness_evidence,
            exceptional_events=exceptional_events,
        )

        journal_id = f"journal_{cycle_id}_w{calendar_week}_d{calendar_day}"
        return AthenaDailyJournalRecord(
            journal_id=journal_id,
            cycle_id=cycle_id,
            patient_id=cycle.patient_id,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            window_start_utc=window_start.isoformat(),
            window_end_utc=window_end.isoformat(),
            closure_timestamp_utc=closure_ts,
            closure_type=closure_type,
            patient_reported_evidence=patient_evidence,
            wellness_evidence=wellness_evidence,
            exceptional_events=exceptional_events,
            athena_clinical_assessment=athena_assessment,
        )

    _CLOSURE_LOCKS: Dict[Tuple[str, int, int, int], asyncio.Lock] = {}

    @classmethod
    def _get_closure_lock(
        cls, cycle_id: str, calendar_week: int, calendar_day: int
    ) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        key = (cycle_id.strip(), int(calendar_week), int(calendar_day), loop_id)
        lock = cls._CLOSURE_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            cls._CLOSURE_LOCKS[key] = lock
        return lock

    async def close_daily_journal(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        as_of: Optional[datetime] = None,
    ) -> Tuple[AthenaDailyJournalRecord, ModelReport, bool]:
        """
        End-of-day closure orchestration for a completed observation day:
        1. Protected by a per-(cycle_id, calendar_week, calendar_day) async lock to prevent
           double closure or duplicate Gemini calls from concurrent background tasks.
        2. Persists Layer 1 source evidence independently of AI assessment.
        3. If substantive daily evidence exists, runs one internal non-chat Gemini Flash
           clinical assessment and updates ONLY Section D (athena_clinical_assessment).
        4. If no substantive evidence exists, persists a missing-data journal with
           ZERO Gemini calls.
        5. If Gemini fails transiently, preserves Layer 1 evidence in SQLite, records
           explicit assessment-unavailable status, and re-raises for durable worker retry.
        """
        async with self._get_closure_lock(cycle_id, calendar_week, calendar_day):
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.expire_all()
            return await self._close_daily_journal_locked(
                cycle_id=cycle_id,
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                as_of=as_of,
            )

    async def _close_daily_journal_locked(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
        as_of: Optional[datetime] = None,
    ) -> Tuple[AthenaDailyJournalRecord, ModelReport, bool]:
        report_id = f"rep_journal_{cycle_id}_w{calendar_week}_d{calendar_day}"[:64]
        existing_row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == report_id)
            .populate_existing()
            .first()
        )
        existing_journal = self.get_daily_journal(cycle_id, calendar_week, calendar_day)

        if existing_journal is not None and existing_row is not None:
            # Already completed Gemini Flash assessment -> idempotent reuse
            if (
                existing_journal.athena_clinical_assessment.is_available
                and existing_journal.athena_clinical_assessment.provenance_model
                != "athena_clinical_log_aggregation"
            ):
                return existing_journal, existing_row, True

            # Empty day already persisted -> idempotent reuse with 0 Gemini calls
            if not self.has_substantive_daily_evidence(existing_journal):
                return existing_journal, existing_row, True

            journal = existing_journal
            saved_row = existing_row
        else:
            journal = self.build_daily_journal(
                cycle_id=cycle_id,
                calendar_week=calendar_week,
                calendar_day=calendar_day,
                as_of=as_of,
            )
            substantive = self.has_substantive_daily_evidence(journal)
            if not substantive:
                journal.athena_clinical_assessment = AthenaClinicalAssessment(
                    is_available=False,
                    label="NO_ATHENA_ASSESSMENT_AVAILABLE",
                    status=None,
                    interpretation=None,
                    observations=[],
                    relevant_changes=[],
                    contradictions=[],
                    uncertainties=list(
                        journal.wellness_evidence.missing_data_declarations
                    )
                    + [
                        f"No substantive patient, biometric, or wellness evidence recorded during Day {calendar_day}."
                    ],
                    red_flags=False,
                    source_references=[],
                    provenance_model=None,
                    absence_reason=f"No substantive clinical data available on Day {calendar_day}; AI assessment skipped.",
                )
                saved_row = self.save_daily_journal(cycle_id, journal, commit=True)
                return journal, saved_row, False

            # Substantive evidence exists: persist Layer 1 evidence FIRST before calling Gemini
            journal.athena_clinical_assessment = AthenaClinicalAssessment(
                is_available=False,
                label="NO_ATHENA_ASSESSMENT_AVAILABLE",
                status=None,
                interpretation=None,
                observations=[],
                relevant_changes=[],
                contradictions=self._detect_deterministic_contradictions(
                    patient_evidence=journal.patient_reported_evidence,
                    wellness_evidence=journal.wellness_evidence,
                    exceptional_events=journal.exceptional_events,
                ),
                uncertainties=list(journal.wellness_evidence.missing_data_declarations),
                red_flags=False,
                source_references=self._collect_source_references(cycle_id, journal),
                provenance_model=None,
                absence_reason="Athena daily Gemini clinical assessment pending execution.",
            )
            saved_row = self.save_daily_journal(cycle_id, journal, commit=True)

        # Execute internal Gemini Flash daily clinical assessment
        try:
            gemini_assessment = await self.generate_daily_gemini_assessment(
                cycle_id=cycle_id,
                journal_record=journal,
            )
            journal.athena_clinical_assessment = gemini_assessment
            saved_row = self.save_daily_journal(
                cycle_id,
                journal,
                commit=True,
                update_assessment_only=True,
            )
            return journal, saved_row, False
        except Exception as exc:
            journal.athena_clinical_assessment = AthenaClinicalAssessment(
                is_available=False,
                label="NO_ATHENA_ASSESSMENT_AVAILABLE",
                status=None,
                interpretation=None,
                observations=[],
                relevant_changes=[],
                contradictions=self._detect_deterministic_contradictions(
                    patient_evidence=journal.patient_reported_evidence,
                    wellness_evidence=journal.wellness_evidence,
                    exceptional_events=journal.exceptional_events,
                ),
                uncertainties=list(journal.wellness_evidence.missing_data_declarations),
                red_flags=False,
                source_references=self._collect_source_references(cycle_id, journal),
                provenance_model=None,
                absence_reason=f"Athena daily Gemini clinical assessment unavailable due to AI error: {str(exc)[:200]}",
            )
            self.save_daily_journal(
                cycle_id,
                journal,
                commit=True,
                update_assessment_only=True,
            )
            raise

    def save_daily_journal(
        self,
        cycle_id: str,
        journal_record: AthenaDailyJournalRecord,
        commit: bool = True,
        update_assessment_only: bool = False,
    ) -> ModelReport:
        """
        Persists daily journal as a SERVER_ONLY report in SQLite.
        When `update_assessment_only=True`, updates ONLY `athena_clinical_assessment`
        on the existing row while keeping Layer 1 evidence strictly immutable.
        """
        cal_week = journal_record.calendar_week
        cal_day = journal_record.calendar_day
        report_id = f"rep_journal_{cycle_id}_w{cal_week}_d{cal_day}"[:64]
        sprint_id = f"sprint_{cycle_id}_w{cal_week}"[:64]

        cycle = self.cycle_repo.get_fresh(cycle_id)
        if cycle is not None and cycle.status != "active":
            if commit:
                self.db.rollback()
            raise ConsiliumCycleInactiveError(
                f"Cannot save daily journal for inactive cycle '{cycle_id}' (status='{cycle.status}')."
            )

        now_dt = self._now_utc()
        content_dict = journal_record.model_dump(mode="json")
        if journal_record.athena_clinical_assessment.is_available:
            assessment_call_id = getattr(self, "_last_assessment_call_id", None)
            assessment_audit_svc = getattr(self, "_last_assessment_audit_service", None)
            # Consume once so subsequent days saved on a reused service instance never inherit a stale call_id
            self._last_assessment_call_id = None
            self._last_assessment_audit_service = None
        else:
            assessment_call_id = None
            assessment_audit_svc = None

        def _link_journal_audit_report(persisted_row: ModelReport) -> None:
            if not assessment_call_id:
                return
            try:
                from app.services.audit_trail_service import get_audit_trail_service

                audit_svc = assessment_audit_svc or getattr(self.gateway, "audit_service", None) or get_audit_trail_service()
                if getattr(audit_svc, "enabled", False):
                    audit_svc.link_report(
                        call_id=assessment_call_id,
                        report_id=persisted_row.report_id,
                        patient_id=cycle.patient_id if cycle is not None else None,
                        cycle_id=cycle_id,
                        privacy_level=PrivacyLevel.SERVER_ONLY.value,
                        report_type=persisted_row.report_type,
                        version=persisted_row.version,
                    )
            except Exception:
                pass

        existing_row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == report_id)
            .populate_existing()
            .first()
        )
        if existing_row is not None:
            if update_assessment_only:
                persisted_content = dict(existing_row.content or {})
                persisted_content["athena_clinical_assessment"] = content_dict[
                    "athena_clinical_assessment"
                ]
                existing_row.content = persisted_content
                if journal_record.athena_clinical_assessment.is_available:
                    existing_row.model = resolve_gateway_report_model(
                        self.gateway,
                        GeminiModelRole.FLASH,
                        GeminiClinicalTask.ATHENA_DAILY_JOURNAL,
                    )
                if commit:
                    self.db.commit()
                    self.db.refresh(existing_row)
                _link_journal_audit_report(existing_row)
            return existing_row

        # Ensure sprint row exists for foreign key constraint
        existing_sprint = self.sprint_repo.get(sprint_id)
        if existing_sprint is None:
            self.sprint_repo.create(
                sprint_id=sprint_id,
                cycle_id=cycle_id,
                sprint_number=cal_week,
                status="active",
                commit=commit,
            )

        day_report_type = f"{ATHENA_DAILY_JOURNAL_REPORT_TYPE}_w{cal_week}_d{cal_day}"
        row = ModelReport(
            report_id=report_id,
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            session_id=None,
            model=ATHENA_DAILY_JOURNAL_MODEL,
            report_type=day_report_type,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content=content_dict,
            created_at=now_dt,
        )
        try:
            self.db.add(row)
            if commit:
                self.db.commit()
                self.db.refresh(row)
            _link_journal_audit_report(row)
            return row
        except Exception:
            if commit:
                self.db.rollback()
            fresh = (
                self.db.query(ModelReport)
                .filter(ModelReport.report_id == report_id)
                .populate_existing()
                .first()
            )
            if fresh is not None:
                return fresh
            raise

    def get_daily_journal(
        self,
        cycle_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> Optional[AthenaDailyJournalRecord]:
        """
        Fetches persisted daily journal for (calendar_week, calendar_day) from SQLite.
        """
        report_id = f"rep_journal_{cycle_id}_w{calendar_week}_d{calendar_day}"[:64]
        row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == report_id)
            .populate_existing()
            .first()
        )
        if row is None or not row.content:
            return None
        try:
            return AthenaDailyJournalRecord.model_validate(row.content)
        except ValidationError:
            return None

    def get_seven_day_daily_journals(
        self,
        cycle_id: str,
        sprint_number: int,
    ) -> List[Tuple[int, Optional[AthenaDailyJournalRecord]]]:
        """
        Returns list of 7 tuples: (day_number 1..7, journal_record or None)
        for the specified sprint_number.
        """
        result: List[Tuple[int, Optional[AthenaDailyJournalRecord]]] = []
        for day in range(1, 8):
            journal = self.get_daily_journal(cycle_id, sprint_number, day)
            result.append((day, journal))
        return result

    def list_daily_journals(
        self,
        cycle_id: str,
    ) -> List[AthenaDailyJournalRecord]:
        """
        Returns all persisted daily journals for the medical cycle, ordered by creation time.
        """
        rows = (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type.like(f"{ATHENA_DAILY_JOURNAL_REPORT_TYPE}%"),
                ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
            )
            .order_by(ModelReport.created_at.asc())
            .all()
        )
        records: List[AthenaDailyJournalRecord] = []
        for r in rows:
            if r.content:
                try:
                    records.append(AthenaDailyJournalRecord.model_validate(r.content))
                except Exception:
                    pass
        return records

    # ==========================================================================
    # 4. WEEKLY CONSILIUM TWO-LAYER FORMATTER
    # ==========================================================================

    def get_unjournaled_patient_evidence(
        self,
        cycle_id: str,
        sprint_number: int,
        sprint_end_dt: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """
        Collects genuine user responses and out-of-turn messages within the sprint window
        that have NOT yet been captured in any closed daily journal for this sprint.
        Guarantees that events strictly >= sprint_end_dt are NEVER included.
        """
        journals_list = self.get_seven_day_daily_journals(cycle_id, sprint_number)
        used_timestamps: Set[str] = set()
        used_source_ids: Set[str] = set()
        for _, j in journals_list:
            if j is None:
                continue
            pe = j.patient_reported_evidence
            for ans in pe.patient_answers:
                used_timestamps.add(ans.timestamp_utc)
                if ans.source_event_id:
                    used_source_ids.add(ans.source_event_id)
            for oot in pe.out_of_turn_messages:
                used_timestamps.add(oot.timestamp_utc)
                if oot.source_event_id:
                    used_source_ids.add(oot.source_event_id)

        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is not None:
            if sprint_number == 1:
                sprint_start = anchor_dt - timedelta(minutes=10)
                nominal_end = anchor_dt + timedelta(hours=168)
            else:
                sprint_start = anchor_dt + timedelta(hours=168 * (sprint_number - 1))
                nominal_end = anchor_dt + timedelta(hours=168 * sprint_number)
        else:
            now_dt = self._now_utc()
            sprint_start = now_dt - timedelta(days=7)
            nominal_end = now_dt

        effective_end = sprint_end_dt or nominal_end

        chat_history = self.weekly_service.get_athena_chat_history(cycle_id)
        unjournaled_msgs: List[Dict[str, Any]] = []
        for msg in chat_history:
            if not isinstance(msg, dict) or msg.get("sender") != "user":
                continue
            ts_dt = self._parse_iso_utc(msg.get("timestamp"))
            if ts_dt is None or not (sprint_start <= ts_dt < effective_end):
                continue
            raw_text = str(msg.get("text") or "").strip()
            if not raw_text or raw_text.startswith((
                "[Initialization]:",
                "[Daily Pulse",
                "[First Question]:",
                "[Reminder]:",
                "[Vitals Alert]:",
                "[Wearable Event]:",
            )):
                continue
            clean_text = raw_text
            is_oot = False
            if clean_text.startswith("[Out-of-turn]:"):
                is_oot = True
                clean_text = clean_text[len("[Out-of-turn]:"):].strip()
            ts_iso = str(msg.get("timestamp") or ts_dt.isoformat())
            if ts_iso in used_timestamps:
                continue
            unjournaled_msgs.append({
                "text": clean_text,
                "timestamp": ts_iso,
                "is_oot": is_oot,
                "event_type": "out_of_turn_message" if is_oot else "user_message",
            })

        return unjournaled_msgs

    def get_unjournaled_mode2_episodes(
        self,
        cycle_id: str,
        sprint_number: int,
        sprint_end_dt: Optional[datetime] = None,
        already_journaled_ids: Optional[set] = None,
    ) -> List[Dict[str, Any]]:
        """
        Collects Mode 2 episodes within the sprint window that have NOT yet been captured
        in any closed daily journal for this sprint.
        Guarantees that events strictly >= sprint_end_dt are NEVER included.
        If an episode crosses the sprint cutoff boundary, annotates it as [BOUNDARY-CROSSING],
        filters telemetry up to sprint_end_dt, and preserves the original episode_id.
        """
        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is not None:
            if sprint_number == 1:
                sprint_start = anchor_dt - timedelta(minutes=10)
                nominal_end = anchor_dt + timedelta(hours=168)
            else:
                sprint_start = anchor_dt + timedelta(hours=168 * (sprint_number - 1))
                nominal_end = anchor_dt + timedelta(hours=168 * sprint_number)
        else:
            now_dt = self._now_utc()
            sprint_start = now_dt - timedelta(days=7)
            nominal_end = now_dt

        effective_end = sprint_end_dt or nominal_end
        journaled_ids = already_journaled_ids or set()

        from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
        mode2_svc = Mode2VitalsMonitoringService(db=self.db, now_provider=self.now_provider)
        all_episodes = mode2_svc.get_episode_history(cycle_id)

        unjournaled_results: List[Dict[str, Any]] = []

        for ep in all_episodes:
            ep_start = self._parse_iso_utc(ep.started_at_utc)
            if ep_start is None:
                continue

            if ep_start > effective_end or ep_start < sprint_start:
                continue

            if ep.episode_id in journaled_ids:
                continue

            ep_closed = self._parse_iso_utc(ep.closed_at_utc) if ep.closed_at_utc else None
            is_boundary_crossing = (ep_closed is None or ep_closed > effective_end)

            summary = mode2_svc.build_wellness_summary(ep)
            om = summary.objective_metrics
            uf = summary.user_facts
            mc = summary.model_context

            effective_pulse_dyn = []
            for p in om.pulse_dynamics:
                p_ts = self._parse_iso_utc(p.get("timestamp_utc"))
                if p_ts is not None and p_ts <= effective_end:
                    effective_pulse_dyn.append(p)
                elif p_ts is None:
                    effective_pulse_dyn.append(p)

            effective_spo2_hist = []
            for s in om.spo2_history:
                s_ts = self._parse_iso_utc(s.get("timestamp_utc"))
                if s_ts is not None and s_ts <= effective_end:
                    effective_spo2_hist.append(s)
                elif s_ts is None:
                    effective_spo2_hist.append(s)

            pulse_values = [p.get("pulse") for p in effective_pulse_dyn if p.get("pulse") is not None]
            if not pulse_values:
                pulse_values = [om.trigger_pulse, om.max_pulse]

            spo2_values = [s.get("spo2") for s in effective_spo2_hist if s.get("spo2") is not None]

            if is_boundary_crossing:
                duration_min = round(max((effective_end - ep_start).total_seconds() / 60.0, 0.0), 1)
            else:
                duration_min = om.duration_minutes

            obj_metrics = {
                "min_pulse": min(pulse_values),
                "max_pulse": max(pulse_values),
                "trigger_pulse": om.trigger_pulse,
                "baseline_pulse": om.baseline_pulse,
                "duration_minutes": duration_min,
                "spo2_min": min(spo2_values) if spo2_values else None,
                "spo2_max": max(spo2_values) if spo2_values else None,
                "telemetry_samples_count": len(effective_pulse_dyn),
            }

            unjournaled_results.append({
                "episode_id": ep.episode_id,
                "started_at_utc": ep.started_at_utc,
                "closed_at_utc": ep.closed_at_utc if not is_boundary_crossing else None,
                "is_boundary_crossing": is_boundary_crossing,
                "cutoff_utc": effective_end.isoformat(),
                "objective_metrics": obj_metrics,
                "user_facts": {
                    "workout_context": uf.workout_context,
                    "user_statements": list(uf.user_statements),
                    "confirmed_symptoms": list(uf.confirmed_symptoms),
                },
                "model_context": {
                    "athena_events_count": mc.athena_events_count,
                    "is_normalized": mc.is_normalized,
                    "model_notes": mc.model_notes,
                },
            })

        unjournaled_results.sort(key=lambda x: x["started_at_utc"])
        return unjournaled_results

    @staticmethod
    def get_unique_mode2_episode_ids(journal: AthenaDailyJournalRecord) -> set[str]:
        """
        Deduplicates Mode 2 episodes across Section B (wellness_evidence.mode2_episodes)
        and Section C (exceptional_events) by episode_id.
        """
        unique_ids: set[str] = set()
        for ep in journal.wellness_evidence.mode2_episodes:
            if ep.episode_id:
                unique_ids.add(ep.episode_id)
        for ee in journal.exceptional_events:
            if ee.event_type == "mode2_episode" and ee.event_id:
                unique_ids.add(ee.event_id)
        return unique_ids

    def format_seven_day_journals_for_consilium(
        self,
        cycle_id: str,
        sprint_number: int,
        sprint_end_dt: Optional[datetime] = None,
        allow_empty: bool = False,
    ) -> Optional[str]:
        """
        Formats the 7-day diary for Weekly Consilium with both Layer 1 and Layer 2:
        LAYER 1: Original structured evidence (verbatim statements, wellness findings,
                 exceptional events, missing declarations).
        LAYER 2: Athena's separately labeled clinical assessment.
        UNJOURNALED EVIDENCE: Verbatim meaningful patient answers prior to sprint cutoff
                              not captured in any closed daily journal.

        Returns None if NO daily journals and NO unjournaled evidence exist for sprint_number,
        allowing the caller to fall back to legacy format for backwards compatibility with pre-A2.2 tests.
        """
        journals_list = self.get_seven_day_daily_journals(cycle_id, sprint_number)
        unjournaled = self.get_unjournaled_patient_evidence(
            cycle_id=cycle_id,
            sprint_number=sprint_number,
            sprint_end_dt=sprint_end_dt,
        )

        journaled_mode2_ids: set[str] = set()
        for _, j in journals_list:
            if j is not None:
                for ep in j.wellness_evidence.mode2_episodes:
                    journaled_mode2_ids.add(ep.episode_id)
                for ee in j.exceptional_events:
                    if ee.event_type == "mode2_episode":
                        journaled_mode2_ids.add(ee.event_id)

        unjournaled_mode2 = self.get_unjournaled_mode2_episodes(
            cycle_id=cycle_id,
            sprint_number=sprint_number,
            sprint_end_dt=sprint_end_dt,
            already_journaled_ids=journaled_mode2_ids,
        )

        has_any_journal = any(j is not None for _, j in journals_list)
        if not has_any_journal and not unjournaled and not unjournaled_mode2 and not allow_empty:
            return None

        lines: List[str] = [
            f"=== SEVEN-DAY ATHENA CLINICAL JOURNALS (WEEK {sprint_number}, DAYS 1-7) ===",
            "NOTE FOR DEPUTY & CHIEF PHYSICIAN: Evidence (Layer 1) and Athena Interpretation (Layer 2) are separated.",
            "Do not turn Athena clinical hypotheses into raw physical facts.",
            "DEDUPLICATION RULE: Mode 2 vitals episodes appear in Section B (telemetry details) and Section C (safety tier logging) with identical episode_id. They are the same single occurrence; deduplicate by episode_id and never count them as two distinct episodes.",
            "--------------------------------------------------",
        ]

        for day_num, journal in journals_list:
            lines.append(f"--- DAY {day_num} ---")
            if journal is None:
                lines.append(f"[MISSING DAY DECLARATION]: Daily journal not recorded for Day {day_num} (observation incomplete or missing).")
                lines.append("--------------------------------------------------")
                continue

            # Layer 1: Original Evidence
            lines.append("[LAYER 1: ORIGINAL EVIDENCE]")

            # A. Patient Statements
            pe = journal.patient_reported_evidence
            if pe.patient_answers:
                lines.append("  • Patient answers (verbatim):")
                for ans in pe.patient_answers:
                    lines.append(f"    - \"{ans.text}\" (timestamp: {ans.timestamp_utc}, event: {ans.event_type})")
            else:
                lines.append("  • Patient answers: None recorded during this day.")

            rq = pe.routine_question
            if rq.question_id:
                status_str = f"Answered at {rq.answered_at_utc}" if rq.was_answered else f"Unanswered ({rq.unanswered_declaration})"
                lines.append(f"  • Routine question [{rq.question_id}]: {status_str}")

            if pe.out_of_turn_messages:
                lines.append("  • Out-of-turn patient messages (verbatim, separate from routine):")
                for oot in pe.out_of_turn_messages:
                    lines.append(f"    - \"{oot.text}\" (timestamp: {oot.timestamp_utc})")

            # B. Wellness & Measurements
            we = journal.wellness_evidence
            lines.append("  • Wellness & Biometric Evidence:")
            if we.report_reference.is_available:
                lines.append(f"    - Independent report reference: {we.report_reference.report_id} (type: {we.report_reference.report_type}, v{we.report_reference.version})")
                if we.wellness_assessment:
                    lines.append(f"    - Wellness assessment: {we.wellness_assessment}")
            else:
                lines.append(f"    - Independent report: Unavailable ({we.report_reference.missing_reason})")

            bio = we.biometrics
            if bio.heart_rate_summary:
                hr = bio.heart_rate_summary
                lines.append(f"    - Heart rate: min {hr.get('min_bpm')}, avg {hr.get('avg_bpm')}, max {hr.get('max_bpm')} bpm (samples: {hr.get('sample_count')})")
            if bio.blood_pressure_summary:
                bp = bio.blood_pressure_summary
                lines.append(f"    - Blood pressure: {bp.get('avg_systolic')}/{bp.get('avg_diastolic')} mmHg (samples: {bp.get('sample_count')})")
            if bio.spo2_summary:
                spo2 = bio.spo2_summary
                lines.append(f"    - SpO2: avg {spo2.get('avg_spo2')}% (min {spo2.get('min_spo2')}%)")

            if we.mode2_episodes:
                lines.append("    - Mode 2 Vitals Episodes:")
                for ep in we.mode2_episodes:
                    om = ep.objective_metrics
                    uf = ep.user_facts
                    symptoms_s = ", ".join(uf.confirmed_symptoms) if uf.confirmed_symptoms else "none"
                    lines.append(f"      * [Episode {ep.episode_id}] Started: {ep.started_at_utc}, Closed: {ep.closed_at_utc or 'Ongoing'}")
                    lines.append(f"        Trigger: {om.trigger_pulse} bpm, Range: {om.min_pulse}-{om.max_pulse} bpm, Duration: {om.duration_minutes:.1f}m")
                    if om.spo2_min is not None:
                        lines.append(f"        SpO2: min {om.spo2_min}%, max {om.spo2_max}%")
                    else:
                        lines.append("        SpO2: not measured (missing telemetry)")
                    lines.append(f"        Workout context: {uf.workout_context}, Symptoms: {symptoms_s}")
                    if uf.user_statements:
                        lines.append(f"        Patient statements (verbatim): {'; '.join(uf.user_statements)}")
                    if om.telemetry_gaps:
                        lines.append(f"        Telemetry gaps: {'; '.join(om.telemetry_gaps)}")

            if bio.activity_summary:
                act = bio.activity_summary
                act_parts = []
                if act.get("workout_type"):
                    act_parts.append(f"Workout: {act['workout_type']}")
                if act.get("workout_avg_bpm") is not None:
                    act_parts.append(f"avg {act['workout_avg_bpm']} bpm")
                if act.get("workout_max_bpm") is not None:
                    act_parts.append(f"max {act['workout_max_bpm']} bpm")
                if act.get("recovery_min_bpm") is not None:
                    act_parts.append(f"recovery min {act['recovery_min_bpm']} bpm")
                if act.get("step_count") is not None:
                    act_parts.append(f"steps: {act['step_count']}")
                if act_parts:
                    lines.append(f"    - Activity & Routine Workout: {', '.join(act_parts)}")

            if we.missing_data_declarations:
                lines.append("    - Missing data declarations:")
                for decl in we.missing_data_declarations:
                    lines.append(f"      * {decl}")

            # C. Exceptional Events
            if journal.exceptional_events:
                lines.append("  • Exceptional clinical events:")
                for ee in journal.exceptional_events:
                    if ee.event_type == "mode2_episode" and ee.event_id:
                        lines.append(
                            f"    - [{ee.event_type} | {ee.safety_tier or 'Standard'} | episode_id: {ee.event_id}] "
                            f"{ee.description} (source: {ee.source}, timestamp: {ee.timestamp_utc}) "
                            f"[Cross-reference: Same clinical incident as Episode {ee.event_id} in Section B above; DO NOT count as a separate event]"
                        )
                    else:
                        lines.append(f"    - [{ee.event_type} | {ee.safety_tier or 'Standard'}] {ee.description} (source: {ee.source}, timestamp: {ee.timestamp_utc})")
            else:
                lines.append("  • Exceptional clinical events: None recorded.")

            # Layer 2: Athena Clinical Assessment
            lines.append("")
            lines.append("[LAYER 2: ATHENA CLINICAL ASSESSMENT]")
            aa = journal.athena_clinical_assessment
            lines.append(f"  • Label: {aa.label}")
            if aa.is_available:
                if aa.status:
                    lines.append(f"  • Status: {aa.status} (Red flags: {aa.red_flags})")
                lines.append(f"  • Interpretation: {aa.interpretation}")
                if aa.observations:
                    lines.append(f"  • Symptoms / observations: {', '.join(aa.observations)}")
                if aa.relevant_changes:
                    lines.append(f"  • Relevant changes: {', '.join(aa.relevant_changes)}")
                if aa.contradictions:
                    lines.append("  • Detected contradictions with physical evidence:")
                    for c_text in aa.contradictions:
                        lines.append(f"    * {c_text}")
                if aa.uncertainties:
                    lines.append(f"  • Stated uncertainties: {'; '.join(aa.uncertainties)}")
                if aa.source_references:
                    lines.append(f"  • Source references: {', '.join(aa.source_references)}")
            else:
                lines.append("  • Status: ASSESSMENT_UNAVAILABLE")
                lines.append(f"  • Assessment: None ({aa.absence_reason})")

            lines.append("--------------------------------------------------")

        if unjournaled:
            lines.append("=== UNJOURNALED PATIENT RESPONSES (PRIOR TO WEEKLY BOUNDARY) ===")
            lines.append("Source: Direct Chat Turn (prior to Weekly cutoff, not yet captured in a closed daily journal)")
            for u in unjournaled:
                lines.append(f"  • \"{u['text']}\" (timestamp: {u['timestamp']}, event: {u['event_type']})")
            lines.append("--------------------------------------------------")

        if unjournaled_mode2:
            lines.append("=== UNJOURNALED MODE 2 EPISODES (PRIOR TO WEEKLY BOUNDARY) ===")
            lines.append("Source: Server Mode 2 Episode Log (prior to Weekly cutoff, not yet captured in a closed daily journal)")
            for u in unjournaled_mode2:
                om = u["objective_metrics"]
                uf = u["user_facts"]
                symptoms_s = ", ".join(uf["confirmed_symptoms"]) if uf.get("confirmed_symptoms") else "none"
                lines.append(f"  • [Episode {u['episode_id']}] Started: {u['started_at_utc']}, Closed: {u.get('closed_at_utc') or 'Ongoing'}")
                if u.get("is_boundary_crossing"):
                    lines.append(f"    [BOUNDARY-CROSSING]: Started prior to cutoff ({u['cutoff_utc']}), telemetry evaluated up to cutoff.")
                lines.append(f"    Trigger: {om['trigger_pulse']} bpm, Range: {om['min_pulse']}-{om['max_pulse']} bpm, Duration in sprint: {om['duration_minutes']:.1f}m")
                if om.get("spo2_min") is not None:
                    lines.append(f"    SpO2: min {om['spo2_min']}%, max {om['spo2_max']}%")
                else:
                    lines.append("    SpO2: not measured (missing telemetry)")
                lines.append(f"    Workout context: {uf['workout_context']}, Symptoms: {symptoms_s}")
                if uf.get("user_statements"):
                    lines.append(f"    Patient statements (verbatim): {'; '.join(uf['user_statements'])}")
            lines.append("--------------------------------------------------")

        return "\n".join(lines)
