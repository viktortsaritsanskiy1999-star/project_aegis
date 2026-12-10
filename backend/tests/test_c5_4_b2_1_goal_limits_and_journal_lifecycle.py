import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaGoalItem,
    AthenaGoalStatus,
    AthenaWeeklyPlanRecord,
)
from app.schemas.privacy import PrivacyLevel
from app.schemas.wellness import WellnessStatus, WellnessTriggerType
from app.services.athena_chat_service import (
    ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    AthenaChatService,
)
from app.services.athena_daily_journal_service import (
    ATHENA_DAILY_JOURNAL_REPORT_TYPE,
    AthenaDailyJournalService,
)
from app.services.athena_weekly_plan_service import (
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    AthenaWeeklyPlanService,
)
from app.services.clinical_automation_service import (
    AutomationJobStatus,
    AutomationJobType,
    ClinicalAutomationService,
    ClinicalAutomationWorker,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
)
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.weekly_consilium_service import WeeklyConsiliumService
from app.services.wellness_daily_service import (
    WELLNESS_DAILY_REPORT_TYPE,
    WellnessDailyService,
)


class ControlledClock:
    def __init__(self, start_dt: datetime):
        self.current = (
            start_dt.replace(tzinfo=timezone.utc)
            if start_dt.tzinfo is None
            else start_dt.astimezone(timezone.utc)
        )

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: Any) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current

    def set(self, dt: datetime) -> datetime:
        self.current = (
            dt.replace(tzinfo=timezone.utc)
            if dt.tzinfo is None
            else dt.astimezone(timezone.utc)
        )
        return self.current


def _create_isolated_db(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_con, _):
        cur = dbapi_con.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA foreign_keys=ON;")
        cur.close()

    Base.metadata.create_all(bind=engine)
    sf = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, sf


def _gemini_envelope(payload: Any) -> Dict[str, Any]:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": text}],
                    "role": "model",
                },
                "finishReason": "STOP",
            }
        ]
    }


def _extract_prompt_and_system(body: Dict[str, Any]) -> str:
    parts: List[str] = []
    sys_inst = body.get("systemInstruction") or body.get("system_instruction") or {}
    for p in sys_inst.get("parts", []):
        if isinstance(p, dict) and "text" in p:
            parts.append(str(p["text"]))
    for c in body.get("contents", []):
        for p in c.get("parts", []):
            if isinstance(p, dict) and "text" in p:
                parts.append(str(p["text"]))
    return "\n".join(parts)


def _seed_patient_cycle_and_primary(
    session: Session,
    patient_id: str,
    cycle_id: str,
    anchor_dt: datetime,
) -> None:
    session.add(Patient(patient_id=patient_id, status="active", created_at=anchor_dt))
    session.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            started_at=anchor_dt,
            created_at=anchor_dt,
        )
    )
    session.commit()

    session.add_all(
        [
            ModelReport(
                report_id=f"rep_{cycle_id}_overall_v1",
                cycle_id=cycle_id,
                model="gemini-3.1-pro-preview",
                report_type="user_overall_report",
                privacy_level=PrivacyLevel.CLIENT_FACING.value,
                version=1,
                content={
                    "title": "Primary Consilium",
                    "summary": "Baseline established",
                    "highlights": ["Monitor resting pulse and blood pressure"],
                },
                created_at=anchor_dt,
            ),
            ModelReport(
                report_id=f"rep_{cycle_id}_chief_v1",
                cycle_id=cycle_id,
                model="gemini-3.1-pro-preview",
                report_type="chief_physician_internal",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "pro_general_shelf": "Control morning blood pressure, sleep quality, and evening load.",
                    "pro_training_shelf": "Cardiovascular risk stratification and autonomic monitoring.",
                },
                created_at=anchor_dt,
            ),
            ModelReport(
                report_id=f"rep_{cycle_id}_deputy_v1",
                cycle_id=cycle_id,
                model="gemini-3-flash-preview",
                report_type="deputy_chief_physician_internal",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={"flash_general_shelf": "Cardiovascular and sleep hygiene focus."},
                created_at=anchor_dt,
            ),
            ModelReport(
                report_id=f"rep_{cycle_id}_active_strat_v1",
                cycle_id=cycle_id,
                model="gemini-3.1-pro-preview",
                report_type="athena_active_strategy",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "active_strategy_text": "Отслеживать утреннее АД, качество сна и вечерний пульс.",
                    "clinical_background_text": "Контроль вегетативной регуляции.",
                    "deputy_synthesis_text": "Базовый пульс 62-70 bpm.",
                },
                created_at=anchor_dt,
            ),
        ]
    )
    session.commit()

    weekly_svc = WeeklyConsiliumService(db=session, now_provider=lambda: anchor_dt)
    weekly_svc.record_schedule_anchor(
        cycle_id=cycle_id,
        anchor_dt=anchor_dt,
        source="post_primary_greeting",
    )
    from tests.hr03a_test_helpers import seed_athena_two_stage_activation
    seed_athena_two_stage_activation(
        session,
        cycle_id,
        at_time=anchor_dt,
        commit=True,
    )


def _seed_weekly_plan(
    session: Session,
    cycle_id: str,
    anchor_dt: datetime,
    goals: List[AthenaGoalItem],
    week_number: int = 1,
) -> AthenaWeeklyPlanRecord:
    plan = AthenaWeeklyPlanRecord(
        plan_id=f"plan_{cycle_id}_w{week_number}",
        cycle_id=cycle_id,
        week_number=week_number,
        source_strategy_report_id=f"rep_{cycle_id}_active_strat_v1",
        source_strategy_version=1,
        created_at_utc=anchor_dt.isoformat(),
        summary_for_curator="7-day observation plan",
        goals=goals,
        status="active",
    )
    ModelReportRepository(session).create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content=plan.model_dump(),
        commit=True,
    )
    return plan


# ==============================================================================
# A. Лимит 2 вопросов на цель -> UNRESOLVED (включая сочетании с budget_remaining == 0)
# ==============================================================================


@pytest.mark.anyio
async def test_a_goal_limit_2_questions_becomes_unresolved_including_when_daily_budget_exhausted(
    tmp_path: Path,
):
    """
    Check A:
    1. Standard clarify path: Goal 1 receives Q1, clarification Q2 (questions_asked_count == 2),
       and after an insufficient 2nd answer transitions to UNRESOLVED.
    2. Combined boundary path (questions_asked_count == 2 AND budget_remaining == 0):
       On Day 2, Q1 completes Goal 2 and asks Q2 on Goal 3 (Goal 3 questions_asked_count == 1, daily_count == 2).
       Insufficient answer to Q2 asks clarification Q3 on Goal 3 (Goal 3 questions_asked_count == 2, daily_count == 3, budget_remaining == 0).
       Insufficient answer to Q3 (even when budget_remaining == 0) MUST transition Goal 3 to UNRESOLVED (never DEFERRED)
       and Goal 3 MUST NEVER receive a 3rd question on Day 3.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_a.db")
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    pid = "pat_c54_b21_a"
    cid = "cyc_c54_b21_a"

    next_decision: Dict[str, Any] = {
        "goal_id": "goal_1",
        "decision": "clarify",
        "is_sufficient": False,
        "reasoning": "Ответ неполный, требуется уточнение.",
        "unresolved_points": ["Не указаны точные цифры АД"],
        "next_action": "ask_clarification",
    }

    def mock_handler(request: httpx.Request) -> httpx.Response:
        reply_text = (
            "Спасибо за ответ. Уточните, пожалуйста, какие были показатели?\n"
            "[CLINICAL_REPORT]\n"
            '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "Routine turn"}\n'
            "[/CLINICAL_REPORT]\n"
            "[GOAL_PROGRESSION]\n"
            + json.dumps(next_decision, ensure_ascii=False)
            + "\n[/GOAL_PROGRESSION]"
        )
        return httpx.Response(200, json=_gemini_envelope(reply_text))

    gw = GeminiGateway(api_key="test-key", transport=httpx.MockTransport(mock_handler))

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        _seed_weekly_plan(
            db,
            cid,
            t0,
            goals=[
                AthenaGoalItem(
                    goal_id="goal_1",
                    title="Контроль утреннего АД",
                    clinical_rationale="Оценка базовой гемодинамики",
                    priority=1,
                    known_facts=[],
                    target_clarification="Точные цифры утреннего АД",
                    sufficiency_criteria="Указаны систолическое и диастолическое АД",
                ),
                AthenaGoalItem(
                    goal_id="goal_2",
                    title="Режим сна",
                    clinical_rationale="Оценка ночного восстановления",
                    priority=2,
                    known_facts=[],
                    target_clarification="Продолжительность сна и пробуждения",
                    sufficiency_criteria="Часы сна",
                ),
                AthenaGoalItem(
                    goal_id="goal_3",
                    title="Переносимость вечерней прогулки",
                    clinical_rationale="Оценка толерантности к нагрузке",
                    priority=3,
                    known_facts=[],
                    target_clarification="Пульс и одышка при ходьбе",
                    sufficiency_criteria="Пульс после прогулки",
                ),
            ],
        )

        chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=clock.now)
        plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw, now_provider=clock.now)

        # --- Sub-scenario 1: Standard clarify path on Goal 1 (budget_remaining > 0) ---
        clock.set(t0 + timedelta(minutes=1))
        q1 = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="first_planned_question",
                message="Start",
                idempotency_key="a_d1_q1",
            ),
        )
        assert q1.question_id is not None

        # Answer 1 (insufficient) -> asks Q2 clarification on goal_1 (questions_asked_count becomes 2)
        clock.advance(minutes=15)
        ans1 = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Вроде нормальное давление было.",
                idempotency_key="a_d1_ans1",
            ),
        )
        assert ans1.routine_question_status == "unanswered"
        g1 = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_1")
        assert g1.questions_asked_count == 2
        assert g1.status == AthenaGoalStatus.ACTIVE

        # Answer 2 (still insufficient, daily_count == 2 so budget_remaining == 1 > 0) -> UNRESOLVED
        clock.advance(minutes=15)
        ans2 = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Точно не помню цифры, тонометр не сохранил.",
                idempotency_key="a_d1_ans2",
            ),
        )
        assert ans2.routine_question_status == "answered"
        assert chat_svc.get_active_routine_question(cid) is None
        g1_after = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_1")
        assert g1_after.status == AthenaGoalStatus.UNRESOLVED
        assert g1_after.questions_asked_count == 2

        # --- Sub-scenario 2: Combined questions_asked_count == 2 AND budget_remaining == 0 on Day 2 ---
        clock.set(t0 + timedelta(days=1, hours=1))
        # Day 2 Q1 asks Goal 2 (daily_count = 1, Goal 2 questions_asked_count = 1)
        d2_q1 = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=2,
                idempotency_key="a_d2_q1",
            ),
        )
        assert d2_q1.question_id is not None

        # Answer to Day 2 Q1 completes Goal 2 and concludes Day 2 (single-goal-per-day rule)
        clock.advance(minutes=20)
        next_decision = {
            "goal_id": "goal_2",
            "decision": "completed",
            "is_sufficient": True,
            "reasoning": "Режим сна полностью уточнён.",
            "unresolved_points": [],
            "next_action": "conclude_day",
        }
        d2_ans1 = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Спал 7.5 часов без пробуждений.",
                idempotency_key="a_d2_ans1",
            ),
        )
        assert d2_ans1.routine_question_status == "answered"

        # Day 3 Q1 asks Goal 3 (Goal 3 questions_asked_count = 1)
        clock.set(t0 + timedelta(days=2, hours=1))
        d3_q1 = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=3,
                idempotency_key="a_d3_q1",
            ),
        )
        assert d3_q1.question_id is not None
        g3_after_q1 = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_3")
        assert g3_after_q1.questions_asked_count == 1

        # Answer to Day 3 Q1 (insufficient) -> asks Day 3 Q2 clarification on Goal 3 (questions_asked_count == 2)
        clock.advance(minutes=20)
        next_decision = {
            "goal_id": "goal_3",
            "decision": "clarify",
            "is_sufficient": False,
            "reasoning": "Нужно уточнить пульс после прогулки.",
            "unresolved_points": ["Пульс после прогулки"],
            "next_action": "ask_clarification",
        }
        d2_ans2 = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Гулял вечером полчаса.",
                idempotency_key="a_d2_ans2",
            ),
        )
        assert d2_ans2.routine_question_status == "unanswered"
        assert plan_svc.get_daily_planned_questions_count(cid, as_of=clock.now()) == 2
        g3_after_q2 = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_3")
        assert g3_after_q2.questions_asked_count == 2

        # Answer to Day 3 Q2 (still insufficient while questions_asked_count == 2)
        # MUST transition Goal 3 to UNRESOLVED (NOT DEFERRED)!
        clock.advance(minutes=20)
        d2_ans3 = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Часы разрядились, пульс не видел.",
                idempotency_key="a_d2_ans3",
            ),
        )
        assert d2_ans3.routine_question_status == "answered"
        assert chat_svc.get_active_routine_question(cid) is None

        plan_final = plan_svc.get_active_weekly_plan(cid)
        g3_final = next(g for g in plan_final.goals if g.goal_id == "goal_3")
        assert g3_final.status == AthenaGoalStatus.UNRESOLVED
        assert g3_final.questions_asked_count == 2

        # On Day 4, Goal 3 must NEVER receive a 3rd question; get_current_active_goal() returns None
        clock.set(t0 + timedelta(days=3, hours=2))
        assert plan_svc.get_current_active_goal(cid, as_of=clock.now()) is None

    engine.dispose()


# ==============================================================================
# B. DEFERRED после 1 вопроса: не возвращается в тот же день, возобновляется на следующий день (макс 2)
# ==============================================================================


@pytest.mark.anyio
async def test_b_deferred_after_1_question_cannot_resume_same_day_resumes_next_day_max_2(
    tmp_path: Path,
):
    """
    Check B:
    - Goal 1 (completed on Q1), Goal 2 (completed on Q2), Goal 3 receives Q3 (its 1st question:
      questions_asked_count == 1) when daily budget reaches 3 (budget_remaining == 0).
    - Insufficient answer to Q3 transitions Goal 3 to DEFERRED (since questions_asked_count == 1 < 2).
    - On the same observation day (Day 1), get_current_active_goal(cid, as_of=day1_evening) returns None
      (Goal 3 cannot resume on the same day it was deferred).
    - On the next observation day (Day 2), get_current_active_goal(cid, as_of=day2_morning) returns Goal 3,
      daily_pulse asks the 2nd (and final) question on Goal 3 (questions_asked_count == 2), and no 3rd question is ever asked.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_b.db")
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    pid = "pat_c54_b21_b"
    cid = "cyc_c54_b21_b"

    next_decision: Dict[str, Any] = {
        "goal_id": "goal_1",
        "decision": "completed",
        "is_sufficient": True,
        "reasoning": "Достаточно.",
        "unresolved_points": [],
        "next_action": "conclude_day",
    }

    def mock_handler(request: httpx.Request) -> httpx.Response:
        reply_text = (
            "Принято. Следующий вопрос по программе.\n"
            "[CLINICAL_REPORT]\n"
            '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "Turn ok"}\n'
            "[/CLINICAL_REPORT]\n"
            "[GOAL_PROGRESSION]\n"
            + json.dumps(next_decision, ensure_ascii=False)
            + "\n[/GOAL_PROGRESSION]"
        )
        return httpx.Response(200, json=_gemini_envelope(reply_text))

    gw = GeminiGateway(api_key="test-key", transport=httpx.MockTransport(mock_handler))

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        _seed_weekly_plan(
            db,
            cid,
            t0,
            goals=[
                AthenaGoalItem(
                    goal_id="goal_1",
                    title="Цель 1",
                    clinical_rationale="R1",
                    priority=1,
                    known_facts=[],
                    target_clarification="C1",
                    sufficiency_criteria="S1",
                ),
                AthenaGoalItem(
                    goal_id="goal_2",
                    title="Цель 2",
                    clinical_rationale="R2",
                    priority=2,
                    known_facts=[],
                    target_clarification="C2",
                    sufficiency_criteria="S2",
                ),
                AthenaGoalItem(
                    goal_id="goal_3",
                    title="Цель 3 (отложенная)",
                    clinical_rationale="R3",
                    priority=3,
                    known_facts=[],
                    target_clarification="C3",
                    sufficiency_criteria="S3",
                ),
            ],
        )

        chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=clock.now)
        plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw, now_provider=clock.now)

        # Day 1 Q1 (on Goal 1)
        clock.set(t0 + timedelta(minutes=5))
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="first_planned_question",
                message="Start",
                idempotency_key="b_d1_q1",
            ),
        )

        # Answer 1 completes Goal 1 and concludes Day 1 (single-goal-per-day rule)
        clock.advance(minutes=10)
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Ответ по цели 1 полный.",
                idempotency_key="b_d1_a1",
            ),
        )

        # Day 2 daily_pulse asks Goal 2 -> Answer completes Goal 2 and concludes Day 2
        clock.set(t0 + timedelta(days=1, hours=1))
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=2,
                idempotency_key="b_d2_q1",
            ),
        )
        clock.advance(minutes=10)
        next_decision = {
            "goal_id": "goal_2",
            "decision": "completed",
            "is_sufficient": True,
            "reasoning": "Достаточно.",
            "unresolved_points": [],
            "next_action": "conclude_day",
        }
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Ответ по цели 2 полный.",
                idempotency_key="b_d1_a2",
            ),
        )

        # Day 3 daily_pulse asks Goal 3 (Goal 3 questions_asked_count = 1)
        clock.set(t0 + timedelta(days=2, hours=1))
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=3,
                idempotency_key="b_d3_q1",
            ),
        )
        g3_asked = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_3")
        assert g3_asked.questions_asked_count == 1

        # Answer 3 to Goal 3 is deferred (questions_asked_count == 1) -> Goal 3 becomes DEFERRED!
        clock.advance(minutes=10)
        next_decision = {
            "goal_id": "goal_3",
            "decision": "deferred",
            "is_sufficient": False,
            "reasoning": "Нужно уточнить детали по цели 3 позже.",
            "unresolved_points": ["Детали по цели 3"],
            "next_action": "conclude_day",
        }
        r_defer = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Неполный ответ по цели 3.",
                idempotency_key="b_d1_a3",
            ),
        )
        assert r_defer.routine_question_status == "answered"
        assert chat_svc.get_active_routine_question(cid) is None
        g3_deferred = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_3")
        assert g3_deferred.status == AthenaGoalStatus.DEFERRED
        assert g3_deferred.questions_asked_count == 1

        # Same observation day (Day 3 evening, T0 + 2d 10h): Goal 3 MUST NOT be returned by get_current_active_goal
        clock.set(t0 + timedelta(days=2, hours=10))
        assert plan_svc.get_current_active_goal(cid, as_of=clock.now()) is None

        # Next observation day (Day 4 morning, T0 + 3d 1h): Goal 3 IS eligible and returned!
        clock.set(t0 + timedelta(days=3, hours=1))
        resumed_goal = plan_svc.get_current_active_goal(cid, as_of=clock.now())
        assert resumed_goal is not None
        assert resumed_goal.goal_id == "goal_3"
        assert resumed_goal.questions_asked_count == 1

        # Day 4 daily_pulse asks the 2nd question on Goal 3 (questions_asked_count becomes 2)
        d2_pulse = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=4,
                idempotency_key="b_d2_pulse",
            ),
        )
        assert d2_pulse.question_id is not None
        g3_q2 = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_3")
        assert g3_q2.questions_asked_count == 2
        assert g3_q2.status == AthenaGoalStatus.ACTIVE

        # If patient's 2nd answer on Goal 3 is still insufficient -> UNRESOLVED (never 3rd question)
        clock.advance(minutes=15)
        next_decision = {
            "goal_id": "goal_3",
            "decision": "clarify",
            "is_sufficient": False,
            "reasoning": "По-прежнему не хватает деталей по цели 3.",
            "unresolved_points": ["Детали по цели 3"],
            "next_action": "ask_clarification",
        }
        d2_ans = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Снова не могу ответить точно.",
                idempotency_key="b_d2_ans",
            ),
        )
        assert d2_ans.routine_question_status == "answered"
        assert chat_svc.get_active_routine_question(cid) is None
        g3_end = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_3")
        assert g3_end.status == AthenaGoalStatus.UNRESOLVED
        assert g3_end.questions_asked_count == 2

    engine.dispose()


# ==============================================================================
# C. get_current_active_goal() никогда не возвращает COMPLETED, UNRESOLVED или >= 2 вопросов
# ==============================================================================


def test_c_get_current_active_goal_never_returns_completed_unresolved_or_exhausted(
    tmp_path: Path,
):
    """
    Check C:
    get_current_active_goal() and get_next_active_goal() never return a goal with:
    - status == COMPLETED
    - status == UNRESOLVED
    - questions_asked_count >= 2 (even if status is ACTIVE or DEFERRED)
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_c.db")
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    pid = "pat_c54_b21_c"
    cid = "cyc_c54_b21_c"

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        _seed_weekly_plan(
            db,
            cid,
            t0,
            goals=[
                AthenaGoalItem(
                    goal_id="g_completed",
                    title="Завершённая цель",
                    clinical_rationale="R1",
                    priority=1,
                    target_clarification="C1",
                    sufficiency_criteria="S1",
                    status=AthenaGoalStatus.COMPLETED,
                    questions_asked_count=1,
                ),
                AthenaGoalItem(
                    goal_id="g_unresolved",
                    title="Незакрытая цель",
                    clinical_rationale="R2",
                    priority=2,
                    target_clarification="C2",
                    sufficiency_criteria="S2",
                    status=AthenaGoalStatus.UNRESOLVED,
                    questions_asked_count=2,
                ),
                AthenaGoalItem(
                    goal_id="g_active_exhausted",
                    title="Активная, но 2 вопроса уже задано",
                    clinical_rationale="R3",
                    priority=3,
                    target_clarification="C3",
                    sufficiency_criteria="S3",
                    status=AthenaGoalStatus.ACTIVE,
                    questions_asked_count=2,
                ),
                AthenaGoalItem(
                    goal_id="g_deferred_exhausted",
                    title="Отложенная, но 2 вопроса уже задано",
                    clinical_rationale="R4",
                    priority=4,
                    target_clarification="C4",
                    sufficiency_criteria="S4",
                    status=AthenaGoalStatus.DEFERRED,
                    questions_asked_count=2,
                ),
            ],
        )

        plan_svc = AthenaWeeklyPlanService(db=db, now_provider=clock.now)
        assert plan_svc.get_current_active_goal(cid, as_of=clock.now()) is None
        assert plan_svc.get_next_active_goal(cid, as_of=clock.now()) is None
        assert plan_svc.are_all_goals_completed(cid) is True

    engine.dispose()


# ==============================================================================
# D. Отсутствие доступных целей: возвращается None и сессия завершается без искусственного вопроса
# ==============================================================================


@pytest.mark.anyio
async def test_d_no_available_goals_concludes_session_cleanly_without_artificial_question(
    tmp_path: Path,
):
    """
    Check D:
    When all goals are COMPLETED or UNRESOLVED (or no goal is eligible today),
    get_current_active_goal() returns None and daily_pulse concludes cleanly without
    creating an artificial unanswered routine question.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_d.db")
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0 + timedelta(days=2))
    pid = "pat_c54_b21_d"
    cid = "cyc_c54_b21_d"

    captured_prompts: List[str] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_prompts.append(_extract_prompt_and_system(body))
        reply = (
            "Доброе утро! Все плановые вопросы этой недели уже обсуждены. Желаю спокойного дня!\n"
            "[CLINICAL_REPORT]\n"
            '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "All goals done"}\n'
            "[/CLINICAL_REPORT]"
        )
        return httpx.Response(200, json=_gemini_envelope(reply))

    gw = GeminiGateway(api_key="test-key", transport=httpx.MockTransport(mock_handler))

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        _seed_weekly_plan(
            db,
            cid,
            t0,
            goals=[
                AthenaGoalItem(
                    goal_id="g1",
                    title="Цель 1",
                    clinical_rationale="R1",
                    priority=1,
                    target_clarification="C1",
                    sufficiency_criteria="S1",
                    status=AthenaGoalStatus.COMPLETED,
                    questions_asked_count=1,
                ),
                AthenaGoalItem(
                    goal_id="g2",
                    title="Цель 2",
                    clinical_rationale="R2",
                    priority=2,
                    target_clarification="C2",
                    sufficiency_criteria="S2",
                    status=AthenaGoalStatus.UNRESOLVED,
                    questions_asked_count=2,
                ),
            ],
        )

        plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw, now_provider=clock.now)
        chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=clock.now)

        assert plan_svc.get_current_active_goal(cid, as_of=clock.now()) is None

        resp = await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=3,
                idempotency_key="d_pulse_w1_d3",
            ),
        )
        assert resp.question_id is None
        assert resp.routine_question_status is None
        assert chat_svc.get_active_routine_question(cid) is None
        assert len(captured_prompts) == 1
        assert "Все цели недели завершены досрочно; плановые вопросы не задавались." in captured_prompts[0]

    engine.dispose()


# ==============================================================================
# E. Сохранность UNRESOLVED отдельно от COMPLETED
# ==============================================================================


@pytest.mark.anyio
async def test_e_unresolved_preserved_distinct_from_completed(tmp_path: Path):
    """
    Check E:
    An UNRESOLVED goal is NOT marked COMPLETED, retains AthenaGoalStatus.UNRESOLVED in
    AthenaWeeklyPlanRecord and athena_plan_execution_log, and is explicitly distinguished
    from COMPLETED when formulating Week 2's weekly plan.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_e.db")
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0 + timedelta(days=7))
    pid = "pat_c54_b21_e"
    cid = "cyc_c54_b21_e"

    captured_w2_prompts: List[str] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_w2_prompts.append(_extract_prompt_and_system(body))
        return httpx.Response(
            200,
            json=_gemini_envelope(
                {
                    "plan_id": f"plan_{cid}_w2",
                    "cycle_id": cid,
                    "week_number": 2,
                    "created_at_utc": clock.now().isoformat(),
                    "summary_for_curator": "План на неделю 2 с учётом незакрытой цели g_unres",
                    "goals": [
                        {
                            "goal_id": "goal_w2_1",
                            "title": "Повторный контроль вечернего АД",
                            "clinical_rationale": "На неделе 1 цель g_unres осталась незакрытой.",
                            "priority": 1,
                            "known_facts": [],
                            "target_clarification": "Вечернее АД",
                            "sufficiency_criteria": "Цифры АД",
                            "status": "active",
                            "questions_asked_count": 0,
                        }
                    ],
                    "status": "active",
                }
            ),
        )

    gw = GeminiGateway(api_key="test-key", transport=httpx.MockTransport(mock_handler))

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        _seed_weekly_plan(
            db,
            cid,
            t0,
            goals=[
                AthenaGoalItem(
                    goal_id="g_comp",
                    title="Утренний пульс",
                    clinical_rationale="R1",
                    priority=1,
                    target_clarification="C1",
                    sufficiency_criteria="S1",
                    status=AthenaGoalStatus.COMPLETED,
                    questions_asked_count=1,
                ),
                AthenaGoalItem(
                    goal_id="g_unres",
                    title="Вечернее АД после нагрузки",
                    clinical_rationale="R2",
                    priority=2,
                    target_clarification="C2",
                    sufficiency_criteria="S2",
                    status=AthenaGoalStatus.UNRESOLVED,
                    questions_asked_count=2,
                    progress_notes="Maximum clarification attempts reached without meeting sufficiency criteria.",
                ),
            ],
            week_number=1,
        )

        plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw, now_provider=clock.now)
        w1_plan = plan_svc.get_active_weekly_plan(cid, week_number=1)
        g_comp = next(g for g in w1_plan.goals if g.goal_id == "g_comp")
        g_unres = next(g for g in w1_plan.goals if g.goal_id == "g_unres")
        assert g_comp.status == AthenaGoalStatus.COMPLETED
        assert g_unres.status == AthenaGoalStatus.UNRESOLVED
        assert g_comp.status != g_unres.status

        await plan_svc.create_or_get_weekly_plan(cid, week_number=2)
        assert len(captured_w2_prompts) == 1
        prompt_text = captured_w2_prompts[0]
        assert "g_comp" in prompt_text
        assert "Завершена (completed)" in prompt_text
        assert "g_unres" in prompt_text
        assert "Не закрыта / лимит 2 вопросов исчерпан (unresolved)" in prompt_text

    engine.dispose()


# ==============================================================================
# F. Wellness не закрывает журнал дня досрочно
# ==============================================================================


@pytest.mark.anyio
async def test_f_wellness_does_not_prematurely_close_daily_journal(tmp_path: Path):
    """
    Check F:
    WellnessDailyReport created at WAKE_UP (07:30) or SCHEDULED_MIDDAY (12:00)
    does NOT create or close AthenaDailyJournalRecord before the end of the 24-hour window.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_f.db")
    t0 = datetime(2026, 11, 1, 7, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    pid = "pat_c54_b21_f"
    cid = "cyc_c54_b21_f"

    def mock_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_gemini_envelope(
                {
                    "observed_trends": ["Пульс 62 bpm, сон 7.5 ч"],
                    "limitations_and_gaps": [],
                    "questionable_measurements": [],
                    "episode_evaluations": [],
                    "summary_for_athena": "Утренний Wellness: стабильный пульс 62 bpm.",
                }
            ),
        )

    gw = GeminiGateway(api_key="test-key", transport=httpx.MockTransport(mock_handler))

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        HealthMeasurementRepository(db).create(
            cycle_id=cid,
            source="wearable_sleep",
            measured_at=t0 + timedelta(minutes=15),
            pulse=62,
            systolic=118,
            diastolic=76,
            spo2=98,
            raw_metadata={"event": "wake_up", "sleep_hours": 7.5},
        )

    # 1. Run at WAKE_UP (07:30 UTC, T0 + 30m)
    clock.set(t0 + timedelta(minutes=30))
    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_wellness_daily=True,
        enable_daily_journal=True,
    )
    ran_wakeup = await worker.run_once(discover=True)
    assert any(j.job_type == AutomationJobType.WELLNESS_DAILY for j in ran_wakeup)
    assert not any(j.job_type == AutomationJobType.DAILY_JOURNAL_CLOSURE for j in ran_wakeup)

    # 2. Check at SCHEDULED_MIDDAY (12:00 UTC, T0 + 5h)
    clock.set(t0 + timedelta(hours=5))
    ran_midday = await worker.run_once(discover=True)
    assert not any(j.job_type == AutomationJobType.DAILY_JOURNAL_CLOSURE for j in ran_midday)

    with SessionFactory() as db:
        w_svc = WellnessDailyService(db=db, gateway=gw, now_provider=clock.now)
        j_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=clock.now)
        assert w_svc.get_daily_wellness_report(cid, 1, 1) is not None
        assert j_svc.get_daily_journal(cid, 1, 1) is None

    engine.dispose()


# ==============================================================================
# G. Вечерние события после утреннего/дневного Wellness попадают в журнал этого же дня
# ==============================================================================


@pytest.mark.anyio
async def test_g_evening_events_after_morning_midday_wellness_land_in_same_day_journal(
    tmp_path: Path,
):
    """
    Check G:
    After morning/midday WellnessDailyReport is created (at T0 + 4h), a patient routine answer,
    goal progression update, out-of-turn message, and Mode 2 vitals episode occurring in the
    evening (T0 + 11h .. T0 + 15h) before the 24-hour window ends (T0 + 24h) all land in
    Day 1's AthenaDailyJournalRecord alongside the morning Wellness report.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_g.db")
    t0 = datetime(2026, 11, 1, 7, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    pid = "pat_c54_b21_g"
    cid = "cyc_c54_b21_g"

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = _extract_prompt_and_system(body)
        if "Internal Daily Clinical Assessment Scenario" in prompt or "completed 24-hour observation day" in prompt:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "status": "ALERT",
                        "interpretation": "Утренний Wellness стабилен, вечером зафиксирован ответ пациента и эпизод Mode 2.",
                        "observations": ["evening_palpitations", "routine_answer_recorded"],
                        "relevant_changes": ["Вечерний подъём пульса до 138 bpm"],
                        "contradictions": [],
                        "uncertainties": [],
                        "red_flags": False,
                    }
                ),
            )
        if "daily wellness" in prompt.lower() or "wearable" in prompt.lower() and "summary_for_athena" in json.dumps(body):
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "observed_trends": ["Утренний пульс 64 bpm"],
                        "limitations_and_gaps": [],
                        "questionable_measurements": [],
                        "episode_evaluations": [],
                        "summary_for_athena": "Утренняя сводка Wellness: ЧСС 64 bpm.",
                    }
                ),
            )
        gen_cfg = body.get("generationConfig") or {}
        if gen_cfg.get("responseMimeType") == "application/json":
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "observed_trends": ["Утренний пульс 64 bpm"],
                        "limitations_and_gaps": [],
                        "questionable_measurements": [],
                        "episode_evaluations": [],
                        "summary_for_athena": "Утренняя сводка Wellness: ЧСС 64 bpm.",
                    }
                ),
            )
        reply = (
            "Записала ваши вечерние данные.\n"
            "[CLINICAL_REPORT]\n"
            '{"status": "NORMAL", "symptoms_mentioned": ["вечерняя усталость"], "red_flags": false, "summary_for_master": "Вечерний ответ пациента зафиксирован"}\n'
            "[/CLINICAL_REPORT]\n"
            "[GOAL_PROGRESSION]\n"
            '{"decision": "completed", "is_sufficient": true, "reasoning": "Цель выполнена вечером", "unresolved_points": [], "next_action": "conclude_day"}\n'
            "[/GOAL_PROGRESSION]"
        )
        return httpx.Response(200, json=_gemini_envelope(reply))

    gw = GeminiGateway(api_key="test-key", transport=httpx.MockTransport(mock_handler))

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        _seed_weekly_plan(
            db,
            cid,
            t0,
            goals=[
                AthenaGoalItem(
                    goal_id="goal_1",
                    title="Контроль вечернего АД",
                    clinical_rationale="R1",
                    priority=1,
                    target_clarification="Вечернее АД",
                    sufficiency_criteria="Цифры АД",
                )
            ],
        )
        HealthMeasurementRepository(db).create(
            cycle_id=cid,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=1),
            pulse=64,
            systolic=120,
            diastolic=78,
            spo2=98,
        )

        w_svc = WellnessDailyService(db=db, gateway=gw, now_provider=clock.now)
        j_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=clock.now)
        chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=clock.now)
        mode2_svc = Mode2VitalsMonitoringService(db=db, gateway=gw, now_provider=clock.now)
        plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw, now_provider=clock.now)

        # 1. Morning planned question at T0 + 1h
        clock.set(t0 + timedelta(hours=1))
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="first_planned_question",
                message="Start",
                idempotency_key="g_q1",
            ),
        )

        # 2. Midday Wellness report created at T0 + 4h (11:00 UTC)
        clock.set(t0 + timedelta(hours=4))
        w_rep, _ = await w_svc.process_wellness_for_day(
            cid, 1, 1, trigger=WellnessTriggerType.SCHEDULED_MIDDAY, as_of=clock.now(), auto_trigger_journal=True
        )
        assert w_rep.status == WellnessStatus.READY
        assert j_svc.get_daily_journal(cid, 1, 1) is None

        # 3. Evening patient answer at T0 + 12h (19:00 UTC) -> completes goal_1
        clock.set(t0 + timedelta(hours=12))
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Вечером давление 124/80, небольшая усталость.",
                idempotency_key="g_ans1",
            ),
        )
        g1 = next(g for g in plan_svc.get_active_weekly_plan(cid).goals if g.goal_id == "goal_1")
        assert g1.status == AthenaGoalStatus.COMPLETED

        # 4. Evening out-of-turn message at T0 + 14h (21:00 UTC)
        clock.set(t0 + timedelta(hours=14))
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="out_of_turn_message",
                message="Перед сном выпил травяной чай.",
                idempotency_key="g_oot1",
            ),
        )

        # 5. Evening Mode 2 episode at T0 + 15h (22:00 UTC)
        clock.set(t0 + timedelta(hours=15))
        ep = await mode2_svc.process_measurement(
            cycle_id=cid,
            pulse=138,
            spo2=97,
            source="watch_sensor",
            measured_at=clock.now(),
        )
        assert ep is not None
        await mode2_svc.handle_user_statement(
            cycle_id=cid,
            user_text="Поднялся по лестнице быстро",
            is_workout=False,
            symptoms="сердцебиение",
            as_of=clock.now(),
        )
        clock.advance(minutes=5)
        await mode2_svc.process_measurement(cycle_id=cid, pulse=74, measured_at=clock.now())
        clock.advance(minutes=1)
        await mode2_svc.process_measurement(cycle_id=cid, pulse=72, measured_at=clock.now())

        # 6. Close Day 1 journal after 24h window ends (T0 + 24h 1m)
        clock.set(t0 + timedelta(hours=24, minutes=1))
        journal_d1, _, _ = await j_svc.close_daily_journal(cid, 1, 1, as_of=clock.now())

        # Verify morning Wellness + ALL evening events landed in Day 1's journal
        assert journal_d1.wellness_evidence.report_reference.is_available is True
        assert journal_d1.wellness_evidence.report_reference.report_id == w_rep.report_id
        assert any("124/80" in a.text for a in journal_d1.patient_reported_evidence.patient_answers)
        assert any("травяной чай" in m.text for m in journal_d1.patient_reported_evidence.out_of_turn_messages)
        assert any(e.episode_id == ep.episode_id for e in journal_d1.wellness_evidence.mode2_episodes)
        assert any(e.event_id == ep.episode_id for e in journal_d1.exceptional_events)
        assert journal_d1.athena_clinical_assessment.is_available is True

    engine.dispose()


# ==============================================================================
# H. День 7 и Weekly Consilium: поздние события Дня 7 и ожидание готовности всех 7 журналов
# ==============================================================================


@pytest.mark.anyio
async def test_h_day_7_late_events_and_weekly_consilium_waits_for_all_7_journals(
    tmp_path: Path,
):
    """
    Check H:
    1. Late events on Day 7 (at T0 + 166h, after Day 7 midday Wellness at T0 + 148h)
       land in Day 7's AthenaDailyJournalRecord.
    2. If Day 7's DAILY_JOURNAL_CLOSURE job is still RUNNING when WEEKLY_CONSILIUM_A
       attempts to execute at T0 + 168h, WEEKLY_CONSILIUM_A safely defers with a
       retryable status instead of analyzing an incomplete 6-day week.
    3. Once Day 7 journal closure completes, Weekly Consilium receives all 7 closed
       daily journals (Days 1..7), including Day 7's final-hour events.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_h.db")
    t0 = datetime(2026, 11, 1, 7, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    pid = "pat_c54_b21_h"
    cid = "cyc_c54_b21_h"

    weekly_deputy_prompts: List[str] = []
    weekly_chief_prompts: List[str] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = _extract_prompt_and_system(body)

        if "Internal Daily Clinical Assessment Scenario" in prompt or "completed 24-hour observation day" in prompt:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "status": "NORMAL",
                        "interpretation": "Суточный синтез Афины.",
                        "observations": ["daily_obs"],
                        "relevant_changes": [],
                        "contradictions": [],
                        "uncertainties": [],
                        "red_flags": False,
                    }
                ),
            )
        if "Head of Department (Aegis Clinical Analyst)" in prompt or "weekly_deputy_analysis" in prompt:
            weekly_deputy_prompts.append(prompt)
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "weekly_deputy_analysis": "WEEKLY SUMMARY:\n1. SYMPTOM DYNAMICS: All 7 days analyzed including Day 7 evening.\n2. BOTTLENECKS: None.\n3. ADJUSTMENT: Continue.",
                        "user_system_reports": {
                            "cvs": {"summary": "CVS stable across 7 days.", "has_changes": True},
                            "gi_tract": {"summary": "GI stable.", "has_changes": False},
                            "respiratory": {"summary": "Respiratory stable.", "has_changes": False},
                            "nervous": {"summary": "Nervous stable.", "has_changes": False},
                            "musculoskeletal": {"summary": "MSK stable.", "has_changes": False},
                            "kidneys": {"summary": "Kidneys stable.", "has_changes": False},
                            "immune": {"summary": "Immune stable.", "has_changes": False},
                            "endocrine": {"summary": "Endocrine stable.", "has_changes": False},
                        },
                    }
                ),
            )
        if "Chief Physician of the Aegis expert system" in prompt or "updated_weekly_strategy" in prompt:
            weekly_chief_prompts.append(prompt)
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "updated_weekly_strategy": "Продолжить наблюдение на неделе 2 с учётом вечернего эпизода Дня 7.",
                        "strategy_status": "updated",
                        "weekly_overall_report": {
                            "title": "Итоги недели 1",
                            "summary": "Все 7 дней проанализированы.",
                            "highlights": ["Учтены события последних часов Дня 7"],
                        },
                        "flash_quality_review": {
                            "approved_for_publication": True,
                            "rejection_reason": None,
                            "corrected_user_system_reports": {},
                        },
                    }
                ),
            )
        gen_cfg = body.get("generationConfig") or {}
        if gen_cfg.get("responseMimeType") == "application/json":
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "observed_trends": ["Стабильно"],
                        "limitations_and_gaps": [],
                        "questionable_measurements": [],
                        "episode_evaluations": [],
                        "summary_for_athena": "Сводка Wellness готова.",
                    }
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_envelope(
                "Ответ зафиксирован.\n[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "Day 7 late note"}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    gw = GeminiGateway(api_key="test-key", transport=httpx.MockTransport(mock_handler))

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        j_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=clock.now)
        w_svc = WellnessDailyService(db=db, gateway=gw, now_provider=clock.now)
        chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=clock.now)
        mode2_svc = Mode2VitalsMonitoringService(db=db, gateway=gw, now_provider=clock.now)

        # Close Days 1..6 after each 24h window ends
        for day in range(1, 7):
            clock.set(t0 + timedelta(days=day, minutes=1))
            await j_svc.close_daily_journal(cid, 1, day, as_of=clock.now())

        # Day 7 midday Wellness at T0 + 148h (Day 7, 11:00 UTC)
        clock.set(t0 + timedelta(hours=148))
        await w_svc.process_wellness_for_day(
            cid, 1, 7, trigger=WellnessTriggerType.SCHEDULED_MIDDAY, as_of=clock.now(), auto_trigger_journal=True
        )
        assert j_svc.get_daily_journal(cid, 1, 7) is None

        # Late Day 7 events at T0 + 166h (2 hours before T0 + 168h weekly boundary!)
        clock.set(t0 + timedelta(hours=166))
        await chat_svc.handle_turn(
            patient_id=pid,
            cycle_id=cid,
            request=AthenaChatRequest(
                event_type="out_of_turn_message",
                message="Поздний вечер Дня 7: лёгкое головокружение после сауны.",
                idempotency_key="h_d7_late_msg",
            ),
        )
        ep_d7 = await mode2_svc.process_measurement(
            cycle_id=cid,
            pulse=144,
            spo2=97,
            source="watch_sensor",
            measured_at=clock.now(),
        )
        assert ep_d7 is not None
        clock.advance(minutes=5)
        await mode2_svc.process_measurement(cycle_id=cid, pulse=75, measured_at=clock.now())
        clock.advance(minutes=1)
        await mode2_svc.process_measurement(cycle_id=cid, pulse=72, measured_at=clock.now())

        # Advance to T0 + 168h
        clock.set(t0 + timedelta(hours=168))
        auto_svc = ClinicalAutomationService(
            db=db,
            gateway=gw,
            now_provider=clock.now,
            enable_daily_journal=True,
            enable_automatic_weekly=True,
        )

        # Simulate Day 7 DAILY_JOURNAL_CLOSURE currently RUNNING on another worker
        dj_d7_job = auto_svc.enqueue_daily_journal_closure(
            cycle_id=cid, patient_id=pid, calendar_week=1, calendar_day=7
        )
        claimed_dj_d7 = auto_svc.claim_job(dj_d7_job.job_id)
        assert claimed_dj_d7 is not None and claimed_dj_d7.status == AutomationJobStatus.RUNNING

        wc_a_job = auto_svc.enqueue_weekly_consilium_a(
            cycle_id=cid, patient_id=pid, sprint_number=1
        )
        claimed_wc_a = auto_svc.claim_job(wc_a_job.job_id)
        assert claimed_wc_a is not None

        # Attempting to execute WEEKLY_CONSILIUM_A while Day 7 journal closure is RUNNING
        # MUST defer with RETRYABLE_FAILURE and make 0 Weekly Consilium calls!
        deferred_outcome = await auto_svc.execute_claimed_job(claimed_wc_a)
        assert deferred_outcome.status == AutomationJobStatus.RETRYABLE_FAILURE
        assert len(weekly_deputy_prompts) == 0
        assert len(weekly_chief_prompts) == 0

        # Now complete Day 7 journal closure and advance past backoff so WEEKLY_CONSILIUM_A runs
        completed_dj = await auto_svc.execute_claimed_job(claimed_dj_d7)
        assert completed_dj.status == AutomationJobStatus.COMPLETED

        j7 = j_svc.get_daily_journal(cid, 1, 7)
        assert j7 is not None
        assert any("после сауны" in m.text for m in j7.patient_reported_evidence.out_of_turn_messages)
        assert any(e.episode_id == ep_d7.episode_id for e in j7.wellness_evidence.mode2_episodes)

        clock.advance(minutes=2)
        claimed_wc_a_retry = auto_svc.claim_job(wc_a_job.job_id)
        assert claimed_wc_a_retry is not None
        wc_a_done = await auto_svc.execute_claimed_job(claimed_wc_a_retry)
        assert wc_a_done.status == AutomationJobStatus.COMPLETED

        # Verify Weekly Deputy and Weekly Chief received all 7 closed daily journals including Day 7 late events
        assert len(weekly_deputy_prompts) == 1
        assert len(weekly_chief_prompts) == 1
        for day_num in range(1, 8):
            assert f"--- DAY {day_num} ---" in weekly_deputy_prompts[0]
            assert f"[MISSING DAY DECLARATION]: Daily journal not recorded for Day {day_num}" not in weekly_deputy_prompts[0]
        assert "после сауны" in weekly_deputy_prompts[0]
        assert ep_d7.episode_id in weekly_deputy_prompts[0]
        assert "после сауны" in weekly_chief_prompts[0]

    engine.dispose()


# ==============================================================================
# I. Идемпотентность и отсутствие двойного закрытия при параллельных задачах
# ==============================================================================


@pytest.mark.anyio
async def test_i_idempotency_and_no_double_closure_under_concurrency(tmp_path: Path):
    """
    Check I:
    Concurrent invocations of close_daily_journal for the same (cycle_id, week, day)
    execute at most ONE Gemini assessment call and persist a single AthenaDailyJournalRecord.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path / "test_i.db")
    t0 = datetime(2026, 11, 1, 7, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0 + timedelta(hours=24, minutes=5))
    pid = "pat_c54_b21_i"
    cid = "cyc_c54_b21_i"

    gemini_assessment_calls = 0

    async def async_mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal gemini_assessment_calls
        gemini_assessment_calls += 1
        await asyncio.sleep(0.02)
        return httpx.Response(
            200,
            json=_gemini_envelope(
                {
                    "status": "NORMAL",
                    "interpretation": "Единый идемпотентный синтез.",
                    "observations": ["pulse_stable"],
                    "relevant_changes": [],
                    "contradictions": [],
                    "uncertainties": [],
                    "red_flags": False,
                }
            ),
        )

    gw = GeminiGateway(api_key="test-key", transport=httpx.MockTransport(async_mock_handler))

    with SessionFactory() as db:
        _seed_patient_cycle_and_primary(db, pid, cid, t0)
        HealthMeasurementRepository(db).create(
            cycle_id=cid,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=3),
            pulse=65,
            systolic=118,
            diastolic=76,
            spo2=98,
        )

    async def _worker_close():
        with SessionFactory() as s:
            svc = AthenaDailyJournalService(db=s, gateway=gw, now_provider=clock.now)
            return await svc.close_daily_journal(cid, 1, 1, as_of=clock.now())

    res1, res2 = await asyncio.gather(_worker_close(), _worker_close())
    assert res1[0].journal_id == res2[0].journal_id
    assert gemini_assessment_calls == 1
    assert (res1[2] is False and res2[2] is True) or (res1[2] is True and res2[2] is False)

    with SessionFactory() as db:
        rows = (
            db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cid,
                ModelReport.report_type.like(f"{ATHENA_DAILY_JOURNAL_REPORT_TYPE}%"),
            )
            .all()
        )
        assert len(rows) == 1
        assert rows[0].model == "gemini-4-hydrogen"

    engine.dispose()


# ==============================================================================
# J. Сохранность маршрутизации моделей и уровней thinking
# ==============================================================================


def test_j_model_routing_and_thinking_preserved():
    """
    Check J:
    Verifies that C5.3-C / C5.3-D model assignments and thinking levels remain intact:
    - ATHENA_CHAT_TURN -> gemini-4-hydrogen
    - ATHENA_DAILY_JOURNAL -> gemini-4-hydrogen
    - ATHENA_WEEKLY_PLAN -> gemini-4-hydrogen
    - WELLNESS_DAILY -> gemini-4-hydrogen
    - WEEKLY_DEPUTY -> gemini-4-neon, thinking_level='high'
    - WEEKLY_CHIEF -> gemini-4-argon, thinking_level='high'
    """
    gw = GeminiGateway(api_key="test-key")
    for task in (
        GeminiClinicalTask.ATHENA_CHAT_TURN,
        GeminiClinicalTask.ATHENA_DAILY_JOURNAL,
        GeminiClinicalTask.ATHENA_WEEKLY_PLAN,
        GeminiClinicalTask.WELLNESS_DAILY,
    ):
        resolved_task, model_name, _ = gw.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=task
        )
        assert resolved_task == task
        assert model_name == "gemini-4-hydrogen"

    _, dep_model, dep_thinking = gw.resolve_clinical_routing(
        GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.WEEKLY_DEPUTY
    )
    assert dep_model == "gemini-4-neon"
    assert dep_thinking == "high"

    _, chief_model, chief_thinking = gw.resolve_clinical_routing(
        GeminiModelRole.PRO, clinical_task=GeminiClinicalTask.WEEKLY_CHIEF
    )
    assert chief_model == "gemini-4-argon"
    assert chief_thinking == "high"
