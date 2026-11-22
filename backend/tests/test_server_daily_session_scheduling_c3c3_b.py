import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaGoalItem,
    AthenaGoalStatus,
    AthenaWeeklyPlanRecord,
)
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import (
    ATHENA_CHAT_TURN_REPORT_TYPE,
    ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    AthenaChatService,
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
from app.services.gemini_gateway import GeminiGateway
from app.services.weekly_consilium_service import (
    ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
    WeeklyConsiliumService,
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

    def set(self, new_dt: datetime) -> datetime:
        self.current = (
            new_dt.replace(tzinfo=timezone.utc)
            if new_dt.tzinfo is None
            else new_dt.astimezone(timezone.utc)
        )
        return self.current


def _create_file_db(db_path: Path, busy_timeout_ms: int = 5000):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": busy_timeout_ms / 1000.0},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)};")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _seed_completed_primary(
    session: Session,
    patient_id: str,
    cycle_id: str,
    created_dt: datetime,
) -> None:
    if session.query(Patient).filter(Patient.patient_id == patient_id).first() is None:
        session.add(Patient(patient_id=patient_id, status="active", created_at=created_dt))
    if session.query(MedicalCycle).filter(MedicalCycle.cycle_id == cycle_id).first() is None:
        session.add(
            MedicalCycle(
                cycle_id=cycle_id,
                patient_id=patient_id,
                status="active",
                created_at=created_dt,
            )
        )
    session.commit()

    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_user_overall_v1"[:64],
            cycle_id=cycle_id,
            model="aegis-primary-pro",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING.value,
            version=1,
            content={
                "title": "Первичный консилиум",
                "summary": "Базовое обследование завершено.",
            },
            created_at=created_dt,
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_chief_internal_v1"[:64],
            cycle_id=cycle_id,
            model="aegis-primary-pro",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "pro_general_shelf": "Динамический мониторинг пульса покоя, утреннего АД и качества сна.",
                "pro_training_shelf": "Умеренная аэробная активность и режим восстановления.",
            },
            created_at=created_dt,
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_deputy_internal_v1"[:64],
            cycle_id=cycle_id,
            model="aegis-primary-flash",
            report_type="deputy_chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "flash_general_shelf": "Первичный синтез: базовые показатели стабильны.",
                "flash_training_shelf": "Рекомендован контроль утреннего самочувствия.",
            },
            created_at=created_dt,
        )
    )
    session.commit()


def _sample_weekly_plan(
    cycle_id: str, week_number: int = 1, num_goals: int = 5
) -> AthenaWeeklyPlanRecord:
    goals = [
        AthenaGoalItem(
            goal_id=f"w{week_number}_goal_{i + 1}",
            title=f"Неделя {week_number} — цель наблюдения {i + 1}",
            clinical_rationale=f"Клиническое обоснование цели {i + 1} недели {week_number}",
            priority=min(5, i + 1),
            known_facts=["Не курит"],
            target_clarification=f"Уточнить показатель {i + 1} (неделя {week_number})",
            sufficiency_criteria=f"Получены конкретные данные по цели {i + 1}",
            status=AthenaGoalStatus.ACTIVE,
        )
        for i in range(num_goals)
    ]
    return AthenaWeeklyPlanRecord(
        plan_id=f"plan_{cycle_id}_w{week_number}",
        cycle_id=cycle_id,
        week_number=week_number,
        source_strategy_report_id=f"rep_{cycle_id}_chief_internal_v1"[:64],
        source_strategy_version=week_number,
        created_at_utc=datetime.now(timezone.utc).isoformat(),
        summary_for_curator=f"План Афины на неделю {week_number}",
        goals=goals,
        status="active",
    )


def _format_chat_reply(
    text: str,
    *,
    status: str = "NORMAL",
    progression: Optional[Dict[str, Any]] = None,
) -> str:
    parts = [
        text,
        "\n[CLINICAL_REPORT]\n"
        + json.dumps(
            {
                "status": status,
                "symptoms_mentioned": [],
                "subjective_wellbeing_score": 8,
                "adherence_to_plan": "HIGH" if status != "INITIALIZATION" else "UNKNOWN",
                "red_flags": False,
                "summary_for_master": f"Athena turn ({status})",
            },
            ensure_ascii=False,
        )
        + "\n[/CLINICAL_REPORT]",
    ]
    if progression is not None:
        parts.append(
            "\n[GOAL_PROGRESSION]\n"
            + json.dumps(progression, ensure_ascii=False)
            + "\n[/GOAL_PROGRESSION]"
        )
    return "\n".join(parts)


class MockSchedulingGateway(GeminiGateway):
    """
    Deterministic mock GeminiGateway with zero network calls.
    Supports configurable progression decisions for Stage 2 goal progression.
    """

    def __init__(
        self,
        call_log: List[Dict[str, Any]],
        *,
        progression_queue: Optional[List[Dict[str, Any]]] = None,
        num_goals: int = 5,
    ):
        super().__init__()
        self._api_key = "mock-c3c3b-key"
        self.call_log = call_log
        self.progression_queue = list(progression_queue or [])
        self.num_goals = num_goals

    async def generate_raw_text(self, contents: List[Dict[str, Any]], **kwargs: Any) -> str:
        last_text = (
            contents[-1]["parts"][0].get("text", "")
            if contents and contents[-1].get("parts")
            else ""
        )
        self.call_log.append(
            {
                "method": "generate_raw_text",
                "prompt": last_text,
                "calls_count": len(self.call_log) + 1,
            }
        )
        lower_prompt = last_text.lower()
        if (
            "initial introduction" in lower_prompt
            or "первое знакомство" in lower_prompt
            or "initialization" in lower_prompt
            or "initial_greeting" in lower_prompt
            or "(t0)" in lower_prompt
            or "neo reassessment introduction" in lower_prompt
        ):
            return _format_chat_reply(
                "Здравствуйте! Меня зовут Афина, я ваш персональный AI-ассистент в Aegis.",
                status="INITIALIZATION",
            )

        if self.progression_queue and (
            "goal_progression" in lower_prompt
            or "user replied" in lower_prompt
            or "patient's answer" in lower_prompt
            or "ответ пациента" in lower_prompt
        ):
            prog = self.progression_queue.pop(0)
            reply_txt = prog.get("_reply_text") or (
                "Уточните, пожалуйста, детали?"
                if prog.get("decision") == "clarify"
                or prog.get("next_action") in ("ask_clarification", "ask_next_goal")
                else "Спасибо за ответ! До завтра!"
            )
            clean_prog = {k: v for k, v in prog.items() if not k.startswith("_")}
            return _format_chat_reply(reply_txt, status="NORMAL", progression=clean_prog)

        return _format_chat_reply(
            f"Плановый вопрос Афины #{len(self.call_log)}: Как ваше утреннее самочувствие и пульс?",
            status="NORMAL",
        )

    async def generate_structured(
        self, prompt: str, response_schema: Any, **kwargs: Any
    ) -> Any:
        schema_name = getattr(response_schema, "__name__", str(response_schema))
        self.call_log.append(
            {
                "method": "generate_structured",
                "schema": schema_name,
                "prompt": prompt,
                "calls_count": len(self.call_log) + 1,
            }
        )
        if response_schema is AthenaWeeklyPlanRecord:
            wk = 2 if ("week_number: 2" in prompt.lower() or "неделя №2" in prompt.lower() or "неделя 2" in prompt.lower()) else 1
            return _sample_weekly_plan("cycle_mock", week_number=wk, num_goals=self.num_goals)
        return response_schema()


# ==============================================================================
# A & B. DAY 1 FIRST QUESTION AFTER PRIMARY + MAX 3 QUESTIONS PER DAILY SESSION
# ==============================================================================


@pytest.mark.anyio
async def test_a_and_b_day1_first_question_and_max_3_questions_per_session(tmp_path: Path):
    """
    Covers Section 8 Tests A & B:
    - A: After Primary Consilium, POST_PRIMARY_INIT generates Weekly Plan (3-7 goals),
      executes initial_greeting (T0), and schedules FIRST_PLANNED_QUESTION at T0 + 30s.
    - B: Within Day 1 session, reactive Question #2 and Question #3 are asked after patient
      replies, and after Question #3 is answered, a 4th question is strictly blocked (conclude_day).
    """
    db_file = tmp_path / "test_ab.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 10, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []

    prog_queue = [
        # Reply to Q1 -> completes Goal 1, asks Goal 2 (Question #2)
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": True,
            "decision": "completed",
            "reasoning": "Цель 1 закрыта",
            "next_action": "ask_next_goal",
            "_reply_text": "Отлично! Вопрос №2 по цели 2: как вы перенесли вчерашнюю прогулку?",
        },
        # Reply to Q2 -> needs clarification on Goal 2 (Question #3)
        {
            "goal_id": "w1_goal_2",
            "is_sufficient": False,
            "decision": "clarify",
            "reasoning": "Требуется уточнение пульса",
            "next_action": "ask_clarification",
            "_reply_text": "Вопрос №3 (уточнение по цели 2): поднимался ли пульс выше 110?",
        },
        # Reply to Q3 -> model tries to ask another question, but budget_remaining == 0 forces conclude_day!
        {
            "goal_id": "w1_goal_2",
            "is_sufficient": False,
            "decision": "clarify",
            "reasoning": "Попытка 4-го вопроса",
            "next_action": "ask_clarification",
            "_reply_text": "Спасибо за ответы, на сегодня всё! До завтра.",
        },
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue, num_goals=5)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_ab", "cyc_ab", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # 1. At T0: POST_PRIMARY_INIT creates weekly plan + initial_greeting
    await worker.run_once(discover=True)
    # 2. At T0 + 30s: FIRST_PLANNED_QUESTION creates Question #1
    clock.advance(seconds=30)
    await worker.run_once(discover=True)

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)

        active_q1 = chat_svc.get_active_routine_question("cyc_ab")
        assert active_q1 is not None
        assert active_q1["status"] == "unanswered"
        assert active_q1["is_session_first_question"] is True
        assert plan_svc.get_daily_planned_questions_count("cyc_ab", as_of=clock.now()) == 1

        # Answer Q1 -> triggers Q2
        clock.advance(minutes=10)
        resp_ans1 = await chat_svc.handle_turn(
            patient_id="pat_ab",
            cycle_id="cyc_ab",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Утреннее давление 120/80, пульс 64.",
            ),
        )
        assert resp_ans1.routine_question_status == "unanswered"
        assert plan_svc.get_daily_planned_questions_count("cyc_ab", as_of=clock.now()) == 2

        # Answer Q2 -> triggers Q3 (clarification)
        clock.advance(minutes=10)
        resp_ans2 = await chat_svc.handle_turn(
            patient_id="pat_ab",
            cycle_id="cyc_ab",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Гулял около получаса.",
            ),
        )
        assert resp_ans2.routine_question_status == "unanswered"
        assert plan_svc.get_daily_planned_questions_count("cyc_ab", as_of=clock.now()) == 3

        # Answer Q3 -> 3-question limit reached, 4th question blocked, session concludes
        clock.advance(minutes=10)
        resp_ans3 = await chat_svc.handle_turn(
            patient_id="pat_ab",
            cycle_id="cyc_ab",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Точно не замерял во время ходьбы.",
            ),
        )
        assert resp_ans3.routine_question_status == "answered"
        assert chat_svc.get_active_routine_question("cyc_ab") is None
        assert plan_svc.get_daily_planned_questions_count("cyc_ab", as_of=clock.now()) == 3

        # Running worker again inside Day 1 does NOT create a 4th question
        calls_before = len(calls)
        await worker.run_once(discover=True)
        assert len(calls) == calls_before

    engine.dispose()


# ==============================================================================
# C. CLARIFICATIONS DO NOT RESTART THE 24-HOUR TIMER FOR THE NEXT DAY
# ==============================================================================


@pytest.mark.anyio
async def test_c_clarifications_do_not_restart_next_day_timer(tmp_path: Path):
    """
    Covers Section 8 Test C:
    - Day 1 Question #1 is asked at T0 + 30s (10:00:30).
    - Patient answers vaguely 4 hours later (14:00:30) -> Clarification Question #2 asked at 14:00:30.
    - Patient answers Clarification Question #2 at 18:00:30 -> conclude_day.
    - On Day 2 at 10:00:30 (24 hours after Question #1, NOT 24 hours after Question #2 at 14:00:30!),
      Day 2 session is eligible and starts immediately.
    """
    db_file = tmp_path / "test_c.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 10, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []

    prog_queue = [
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": False,
            "decision": "clarify",
            "reasoning": "Нужны точные цифры",
            "next_action": "ask_clarification",
            "_reply_text": "Уточните, пожалуйста, точные цифры пульса?",
        },
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": True,
            "decision": "completed",
            "reasoning": "Цифры получены",
            "next_action": "conclude_day",
            "_reply_text": "Зафиксировала 65 уд/мин. До завтра!",
        },
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_c", "cyc_c", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # Day 1 T0 & T0 + 30s (10:00:30)
    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)
    q1_time = clock.now()  # 2026-11-10 10:00:30 UTC

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)

        # 14:00:30 (+4h): patient answers vaguely -> clarification Q2 asked at 14:00:30
        clock.advance(hours=4)
        resp_clar = await chat_svc.handle_turn(
            patient_id="pat_c",
            cycle_id="cyc_c",
            request=AthenaChatRequest(event_type="routine_answer", message="Нормальный пульс"),
        )
        assert resp_clar.routine_question_status == "unanswered"

        # 18:00:30 (+8h from Q1): patient answers clarification -> conclude_day
        clock.advance(hours=4)
        resp_done = await chat_svc.handle_turn(
            patient_id="pat_c",
            cycle_id="cyc_c",
            request=AthenaChatRequest(event_type="routine_answer", message="Пульс 65 уд/мин"),
        )
        assert resp_done.routine_question_status == "answered"
        assert chat_svc.get_active_routine_question("cyc_c") is None

        # Verify authoritative first question timestamp is still q1_time (10:00:30), NOT 14:00:30!
        first_q_ts = plan_svc.get_latest_session_first_question_timestamp("cyc_c")
        assert first_q_ts == q1_time

    # Day 2 at 10:00:00 (23h 59m 30s after Q1, inside Day 2 window [T0+24h, T0+48h)):
    # Still 30 seconds before Q1 + 24h -> must NOT start yet
    clock.set(t0 + timedelta(hours=24))
    calls_before_d2 = len(calls)
    await worker.run_once(discover=True)
    assert len(calls) == calls_before_d2

    # Day 2 at 10:00:30 (exactly 24 hours after Q1, even though only 20h after clarification Q2 and 16h after reply!):
    # Next session MUST start now!
    clock.set(q1_time + timedelta(hours=24))
    processed = await worker.run_once(discover=True)
    dq_jobs = [j for j in processed if j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION]
    assert len(dq_jobs) == 1
    assert dq_jobs[0].status == AutomationJobStatus.COMPLETED
    assert len(calls) == calls_before_d2 + 1

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        active_q_d2 = chat_svc.get_active_routine_question("cyc_c")
        assert active_q_d2 is not None
        assert active_q_d2["sprint_day"] == 2
        assert active_q_d2["status"] == "unanswered"

    engine.dispose()


# ==============================================================================
# D & E. REPLY AFTER 23 HOURS DOES NOT SHIFT SCHEDULE; SESSION STARTS AT Q1 + 24H
# ==============================================================================


@pytest.mark.anyio
async def test_d_and_e_reply_after_23_hours_allows_next_session_at_24_hours_from_first_question(
    tmp_path: Path,
):
    """
    Covers Section 2 & Section 8 Tests D & E:
    - Day 1, 10:00:00 — First question Q1 asked (with T0 = Day 1, 09:59:30).
    - Day 2, 09:00:00 — Patient answers Q1 after 23 hours -> day 1 session concludes.
    - At Day 2, 09:00:00..09:59:59 — Next session does NOT start yet (< 24h from Q1).
    - At Day 2, 10:00:00 — 24 hours from Q1 have elapsed (only 1 hour after patient reply!).
      Day 2 session starts immediately at Day 2, 10:00:00 (not shifted to Day 3, 09:00:00!).
    """
    db_file = tmp_path / "test_de.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 9, 59, 30, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []

    prog_queue = [
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": True,
            "decision": "completed",
            "reasoning": "Ответ получен спустя 23 часа",
            "next_action": "conclude_day",
            "_reply_text": "Спасибо, данные зафиксированы!",
        }
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_de", "cyc_de", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # T0 = 09:59:30 -> greeting
    await worker.run_once(discover=True)
    # T0 + 30s = Day 1, 10:00:00 -> First question Q1
    clock.set(datetime(2026, 11, 10, 10, 0, 0, tzinfo=timezone.utc))
    await worker.run_once(discover=True)

    # Day 2, 09:00:00 (23 hours after Q1): patient replies
    clock.set(datetime(2026, 11, 11, 9, 0, 0, tzinfo=timezone.utc))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        ans = await chat_svc.handle_turn(
            patient_id="pat_de",
            cycle_id="cyc_de",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Извините, отвечаю только сейчас: давление 118/76.",
            ),
        )
        assert ans.routine_question_status == "answered"
        assert chat_svc.get_active_routine_question("cyc_de") is None

    # At Day 2, 09:00:00 and 09:59:45 (inside Day 2 window, since T0+24h = 09:59:30,
    # but < 24h from Q1 at 10:00:00): worker must NOT start Day 2 session yet!
    calls_after_reply = len(calls)
    await worker.run_once(discover=True)
    clock.set(datetime(2026, 11, 11, 9, 59, 45, tzinfo=timezone.utc))
    await worker.run_once(discover=True)
    assert len(calls) == calls_after_reply

    # At Day 2, 10:00:00 (exactly 24 hours after Day 1, 10:00:00 Q1):
    # Next session MUST start now!
    clock.set(datetime(2026, 11, 11, 10, 0, 0, tzinfo=timezone.utc))
    processed = await worker.run_once(discover=True)
    dq_jobs = [j for j in processed if j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION]
    assert len(dq_jobs) == 1
    assert dq_jobs[0].status == AutomationJobStatus.COMPLETED
    assert len(calls) == calls_after_reply + 1

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        active_q = chat_svc.get_active_routine_question("cyc_de")
        assert active_q is not None
        assert active_q["sprint_number"] == 1
        assert active_q["sprint_day"] == 2
        assert active_q["asked_at_utc"] == "2026-11-11T10:00:00+00:00"

    engine.dispose()


# ==============================================================================
# F & Q. UNANSWERED QUESTION BLOCKS NEW SESSION WITH ZERO GEMINI CALLS
# ==============================================================================


@pytest.mark.anyio
async def test_f_and_q_unanswered_question_blocks_new_session_with_zero_ai_calls(
    tmp_path: Path,
):
    """
    Covers Section 8 Tests F & Q:
    - Day 1 Q1 remains unanswered.
    - Across Day 2, Day 3, Day 4, worker ticks make 0 Gemini calls and create 0 new questions.
    """
    db_file = tmp_path / "test_fq.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    gw = MockSchedulingGateway(calls)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_fq", "cyc_fq", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)
    calls_day1 = len(calls)
    assert calls_day1 == 3  # 1 weekly plan + 1 greeting + 1 first question

    # Advance through Day 2, Day 3, Day 4 without answering
    for day_offset in (1, 2, 3):
        clock.set(t0 + timedelta(days=day_offset, hours=2))
        processed = await worker.run_once(discover=True)
        assert len(processed) == 0
        assert len(calls) == calls_day1  # strictly 0 new Gemini calls!

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        active_q = chat_svc.get_active_routine_question("cyc_fq")
        assert active_q is not None
        assert active_q["sprint_day"] == 1
        assert active_q["status"] == "unanswered"

    engine.dispose()


# ==============================================================================
# G. LATE FIRST QUESTION PREVENTS NEXT SESSION FROM STARTING PREMATURELY
# ==============================================================================


@pytest.mark.anyio
async def test_g_late_first_question_prevents_premature_next_session(tmp_path: Path):
    """
    Covers Section 8 Test G:
    - T0 is established at Day 1, 08:00:00.
    - Due to server/worker delay, Day 1's first question is only created at Day 1, 14:00:00 (T0 + 6h),
      and answered at Day 1, 15:00:00.
    - Day 2 calendar window [T0 + 24h, T0 + 48h) starts at Day 2, 08:00:00.
    - At Day 2, 08:00:00 and 13:59:00, < 24h have elapsed since Day 1's first question (14:00:00),
      so Day 2 session MUST NOT start yet.
    - At Day 2, 14:00:00 (24h after Day 1's first question), Day 2 session starts cleanly.
    """
    db_file = tmp_path / "test_g.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    prog_queue = [
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": True,
            "decision": "completed",
            "next_action": "conclude_day",
        }
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_g", "cyc_g", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # At T0 (08:00): POST_PRIMARY_INIT runs, establishing T0 = 08:00 and scheduling Q1 for 08:00:30
    await worker.run_once(discover=True)

    # Worker is offline until Day 1, 14:00:00 (T0 + 6h), when Q1 finally executes
    clock.set(datetime(2026, 11, 10, 14, 0, 0, tzinfo=timezone.utc))
    await worker.run_once(discover=True)

    # Patient answers Q1 at Day 1, 15:00:00
    clock.set(datetime(2026, 11, 10, 15, 0, 0, tzinfo=timezone.utc))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_g",
            cycle_id="cyc_g",
            request=AthenaChatRequest(event_type="routine_answer", message="Всё в норме, 120/80."),
        )
        assert chat_svc.get_active_routine_question("cyc_g") is None

    calls_after_d1 = len(calls)

    # Day 2, 08:00:00 (T0 + 24h: Day 2 window starts, but only 18h since Q1 at 14:00:00) -> blocked!
    clock.set(datetime(2026, 11, 11, 8, 0, 0, tzinfo=timezone.utc))
    await worker.run_once(discover=True)
    assert len(calls) == calls_after_d1

    # Day 2, 13:59:59 (23h 59m 59s since Q1) -> still blocked!
    clock.set(datetime(2026, 11, 11, 13, 59, 59, tzinfo=timezone.utc))
    await worker.run_once(discover=True)
    assert len(calls) == calls_after_d1

    # Day 2, 14:00:00 (24h since Q1) -> starts!
    clock.set(datetime(2026, 11, 11, 14, 0, 0, tzinfo=timezone.utc))
    processed = await worker.run_once(discover=True)
    assert any(j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION for j in processed)
    assert len(calls) == calls_after_d1 + 1

    engine.dispose()


# ==============================================================================
# H. MISSED DAYS DO NOT CREATE A BACKLOG OF QUESTIONS
# ==============================================================================


@pytest.mark.anyio
async def test_h_missed_days_do_not_create_question_backlog(tmp_path: Path):
    """
    Covers Section 8 Test H:
    - Day 1 Q1 is asked at T0 + 30s.
    - Patient does not answer during Days 1, 2, 3, 4.
    - On Day 5 (T0 + 97h), patient finally answers Q1 (concluding Goal 1).
    - Worker runs on Day 5: creates ONLY Day 5's daily session (w1_d5),
      with ZERO jobs or questions backfilled for missed Days 2, 3, 4.
    """
    db_file = tmp_path / "test_h.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    prog_queue = [
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": True,
            "decision": "completed",
            "next_action": "conclude_day",
        }
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_h", "cyc_h", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)

    # Jump to Day 5 (T0 + 97h -> calendar Week 1, Day 5)
    clock.set(t0 + timedelta(hours=97))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_h",
            cycle_id="cyc_h",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Был в отъезде, давление 120/80, самочувствие хорошее.",
            ),
        )

    calls_before_worker = len(calls)
    processed = await worker.run_once(discover=True)
    dq_jobs = [j for j in processed if j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION]
    assert len(dq_jobs) == 1
    assert dq_jobs[0].idempotency_key == "athena_daily_pulse_cyc_h_w1_d5"
    assert len(calls) == calls_before_worker + 1

    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(db=session, gateway=gw, now_provider=clock.now)
        all_dq_jobs = [
            j
            for j in auto_svc.list_jobs(cycle_id="cyc_h")
            if j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION
        ]
        assert len(all_dq_jobs) == 1
        assert all_dq_jobs[0].idempotency_key == "athena_daily_pulse_cyc_h_w1_d5"

    engine.dispose()


# ==============================================================================
# I. TWO CONCURRENT WORKER PROCESSES CREATE AT MOST ONE DAILY SESSION
# ==============================================================================


@pytest.mark.anyio
async def test_i_two_concurrent_workers_create_at_most_one_daily_session(tmp_path: Path):
    """
    Covers Section 8 Test I:
    - Two independent ClinicalAutomationWorker instances run concurrently at Day 2
      against the same SQLite database.
    - Strictly 1 daily question job is executed, 1 Gemini call is made, and 1 question is created.
    """
    db_file = tmp_path / "test_i.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    prog_queue = [
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": True,
            "decision": "completed",
            "next_action": "conclude_day",
        }
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_i", "cyc_i", t0)

    worker_1 = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )
    worker_2 = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # Complete Day 1
    await worker_1.run_once(discover=True)
    clock.advance(seconds=30)
    await worker_1.run_once(discover=True)
    clock.advance(minutes=15)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_i",
            cycle_id="cyc_i",
            request=AthenaChatRequest(event_type="routine_answer", message="120/80, пульс 64"),
        )

    # Advance to Day 2 (T0 + 25h)
    clock.set(t0 + timedelta(hours=25))
    calls_before_d2 = len(calls)

    # Run both workers concurrently
    res_1, res_2 = await asyncio.gather(
        worker_1.run_once(discover=True),
        worker_2.run_once(discover=True),
    )

    assert len(calls) == calls_before_d2 + 1  # Strictly 1 Gemini call!

    with SessionFactory() as session:
        w_svc = WeeklyConsiliumService(db=session, now_provider=clock.now)
        history = w_svc.get_athena_chat_history("cyc_i")
        # 1 greeting + 1 Q1 + 1 user answer + 1 reply + 1 Day 2 Q1 = 5 messages total
        curator_msgs = [m for m in history if m["sender"] == "curator"]
        assert len(curator_msgs) == 4

    engine.dispose()


# ==============================================================================
# J. LEGACY FLUTTER DAILY_PULSE AND SERVER JOB DO NOT DUPLICATE
# ==============================================================================


@pytest.mark.anyio
async def test_j_flutter_daily_pulse_and_server_job_do_not_create_duplicates(tmp_path: Path):
    """
    Covers Section 7 & Section 8 Test J:
    - Order 1 (Day 2): Server job runs first (`athena_daily_pulse_{cycle}_w1_d2`), then
      legacy Flutter `AthenaTriggerService` (or second device) sends `daily_pulse`.
      -> Replays existing turn with 0 extra Gemini calls and 0 duplicate messages (even after
         patient answers Day 2's question!).
    - Order 2 (Day 3): Legacy Flutter `AthenaTriggerService` sends `daily_pulse` first,
      then server worker runs `run_once(discover=True)`.
      -> Server sees session already started in Day 3 window, makes 0 extra Gemini calls!
    """
    db_file = tmp_path / "test_j.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    prog_queue = [
        {"goal_id": "w1_goal_1", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"},
        {"goal_id": "w1_goal_2", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"},
        {"goal_id": "w1_goal_3", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"},
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_j", "cyc_j", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # Day 1 init + Q1 + answer
    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)
    clock.advance(minutes=10)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_j",
            cycle_id="cyc_j",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ День 1"),
        )

    # --- ORDER 1 (Day 2): Server Worker runs first, then Flutter daily_pulse ---
    clock.set(t0 + timedelta(hours=25))
    calls_before_d2 = len(calls)
    await worker.run_once(discover=True)
    assert len(calls) == calls_before_d2 + 1

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        # Flutter sends daily_pulse with canonical key
        flutter_resp_1 = await chat_svc.handle_turn(
            patient_id="pat_j",
            cycle_id="cyc_j",
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=2,
                idempotency_key="athena_daily_pulse_cyc_j_w1_d2",
            ),
        )
        assert len(calls) == calls_before_d2 + 1  # 0 extra Gemini calls!

        # Patient answers Day 2 question (so has_unanswered_routine_question becomes False)
        await chat_svc.handle_turn(
            patient_id="pat_j",
            cycle_id="cyc_j",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ День 2"),
        )
        calls_after_d2_ans = len(calls)

        # Second device sends daily_pulse on Day 2 (even without canonical key!) after question is answered
        device2_resp = await chat_svc.handle_turn(
            patient_id="pat_j",
            cycle_id="cyc_j",
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=2,
                idempotency_key="device_2_custom_key_w1_d2",
            ),
        )
        assert device2_resp.message_id == flutter_resp_1.message_id
        assert len(calls) == calls_after_d2_ans  # 0 extra Gemini calls!

    # --- ORDER 2 (Day 3): Flutter daily_pulse runs first, then Server Worker ---
    clock.set(t0 + timedelta(hours=50))
    calls_before_d3 = len(calls)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        flutter_d3 = await chat_svc.handle_turn(
            patient_id="pat_j",
            cycle_id="cyc_j",
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                sprint_number=1,
                sprint_day=3,
                idempotency_key="athena_daily_pulse_cyc_j_w1_d3",
            ),
        )
        assert flutter_d3.question_id is not None
    assert len(calls) == calls_before_d3 + 1

    # Now server worker ticks on Day 3 -> must NOT generate another question or Gemini call
    await worker.run_once(discover=True)
    assert len(calls) == calls_before_d3 + 1

    engine.dispose()


# ==============================================================================
# K. SERVER RESTART DOES NOT RESET FIRST-QUESTION TIMESTAMP
# ==============================================================================


@pytest.mark.anyio
async def test_k_server_restart_preserves_first_question_timestamp(tmp_path: Path):
    """
    Covers Section 8 Test K:
    - Day 1 first question is created at 11:00:00 (with T0 = 08:00:00) and answered at 12:00:00.
    - Worker/Service instances are destroyed and recreated (simulating server restart).
    - New worker reconstructs `previous_first_question_at_utc = 11:00:00` from SQLite
      and waits until Day 2, 11:00:00 before starting Day 2 session.
    """
    db_file = tmp_path / "test_k.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    prog_queue = [
        {"goal_id": "w1_goal_1", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"}
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_k", "cyc_k", t0)

    worker_before_restart = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )
    await worker_before_restart.run_once(discover=True)

    # First question created at Day 1, 11:00:00
    q1_dt = datetime(2026, 11, 10, 11, 0, 0, tzinfo=timezone.utc)
    clock.set(q1_dt)
    await worker_before_restart.run_once(discover=True)

    # Answered at Day 1, 12:00:00
    clock.set(datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_k",
            cycle_id="cyc_k",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ 120/80"),
        )

    del worker_before_restart

    # Simulate server restart on Day 2 at 09:30:00 (< 24h from 11:00:00)
    clock.set(datetime(2026, 11, 11, 9, 30, 0, tzinfo=timezone.utc))
    worker_after_restart = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )
    calls_before = len(calls)
    await worker_after_restart.run_once(discover=True)
    assert len(calls) == calls_before  # Not yet 11:00:00!

    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        sched = auto_svc.evaluate_daily_session_schedule("cyc_k", as_of=clock.now())
        assert sched["eligible"] is False
        assert sched["previous_first_question_at_utc"] == q1_dt.isoformat()
        assert sched["eligible_start_utc"] == (q1_dt + timedelta(hours=24)).isoformat()

    # Advance to Day 2, 11:00:00 -> now eligible!
    clock.set(datetime(2026, 11, 11, 11, 0, 0, tzinfo=timezone.utc))
    await worker_after_restart.run_once(discover=True)
    assert len(calls) == calls_before + 1

    engine.dispose()


# ==============================================================================
# L & M. PATIENT A / PATIENT B ISOLATION AND INITIAL / NEO CYCLE ISOLATION
# ==============================================================================


@pytest.mark.anyio
async def test_l_and_m_patient_and_neo_cycle_isolation(tmp_path: Path):
    """
    Covers Section 8 Tests L & M:
    - L: Patient A (unanswered question) is blocked on Day 2, while Patient B (answered)
      automatically receives Day 2 question.
    - M: When Patient B's Initial cycle is closed/superseded by a Neo cycle, the closed
      Initial cycle never receives new daily questions, while the active Neo cycle runs
      its own independent schedule from T0_neo.
    """
    db_file = tmp_path / "test_lm.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    prog_queue = [
        {"goal_id": "w1_goal_1", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"},
        {"goal_id": "w1_goal_1", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"},
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_A", "cyc_A", t0)
        _seed_completed_primary(session, "pat_B", "cyc_B_init", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # Day 1 for both Patient A and Patient B
    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)

    # Only Patient B answers on Day 1; Patient A stays silent
    clock.advance(minutes=10)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_B",
            cycle_id="cyc_B_init",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ пациента B"),
        )

    # Day 2 (T0 + 25h): Only Patient B gets Day 2 question; Patient A is blocked
    clock.set(t0 + timedelta(hours=25))
    processed_d2 = await worker.run_once(discover=True)
    dq_d2 = [j for j in processed_d2 if j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION]
    assert len(dq_d2) == 1
    assert dq_d2[0].cycle_id == "cyc_B_init"
    assert dq_d2[0].patient_id == "pat_B"

    # Now simulate Patient B transitioning from Initial cycle `cyc_B_init` to Neo cycle `cyc_B_neo`
    t0_neo = clock.now() + timedelta(hours=2)
    clock.set(t0_neo)
    with SessionFactory() as session:
        cycle_repo = MedicalCycleRepository(session)
        old_cycle = cycle_repo.get("cyc_B_init")
        old_cycle.status = "completed"
        session.commit()

        _seed_completed_primary(session, "pat_B", "cyc_B_neo", t0_neo)
        session.add(
            ModelReport(
                report_id="rep_cyc_B_neo_lineage",
                cycle_id="cyc_B_neo",
                model="aegis-neo",
                report_type="neo_cycle_lineage",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={"previous_cycle_id": "cyc_B_init", "neo_cycle_id": "cyc_B_neo"},
                created_at=t0_neo,
            )
        )
        session.commit()

    # Neo cycle runs POST_PRIMARY_INIT at t0_neo and FIRST_PLANNED_QUESTION at t0_neo + 30s
    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)

    # Answer Neo Day 1 question and advance 24h to Neo Day 2
    clock.advance(minutes=10)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_B",
            cycle_id="cyc_B_neo",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ в Neo День 1"),
        )

    clock.set(t0_neo + timedelta(hours=25))
    processed_neo_d2 = await worker.run_once(discover=True)
    dq_neo_d2 = [j for j in processed_neo_d2 if j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION]
    assert len(dq_neo_d2) == 1
    assert dq_neo_d2[0].cycle_id == "cyc_B_neo"
    # Closed initial cycle `cyc_B_init` never receives any new jobs
    assert all(j.cycle_id != "cyc_B_init" for j in processed_neo_d2)

    engine.dispose()


# ==============================================================================
# N, O & P. WEEK 1 -> WEEK 2 BOUNDARY, MISSING WEEKLY PLAN SAFETY, DAILY JOURNAL OFF
# ==============================================================================


@pytest.mark.anyio
async def test_n_o_p_week1_to_week2_boundary_missing_plan_safety_and_daily_journal_disabled(
    tmp_path: Path,
):
    """
    Covers Section 6 & Section 8 Tests N, O, P:
    - P: `enable_daily_journal=False` (default) does NOT block daily session scheduling.
    - O: At Week 1 -> Week 2 boundary (`T0 + 168h`), before Weekly Consilium Step B creates
      the Week 2 `athena_weekly_plan` (`week_number=2`), the scheduler does NOT auto-create
      a Week 2 plan and does NOT start Week 2 daily questions (`reason='missing_weekly_plan'`, 0 Gemini calls).
    - N: Once Week 2 `athena_weekly_plan` (`week_number=2`) is persisted, Week 2 Day 1
      (`athena_daily_pulse_{cycle}_w2_d1`) starts automatically and asks Goal 1 of Week 2!
    """
    db_file = tmp_path / "test_nop.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    prog_queue = [
        {"goal_id": "w1_goal_1", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"},
        {"goal_id": "w1_goal_2", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"},
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_nop", "cyc_nop", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
        enable_daily_journal=False,  # Test P: Daily Journal disabled
    )

    # Day 1 init + Q1 + answer
    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)
    clock.advance(minutes=10)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_nop",
            cycle_id="cyc_nop",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ День 1"),
        )

    # Day 7 (T0 + 145h -> Week 1 Day 7): worker asks Day 7 question, patient answers
    clock.set(t0 + timedelta(hours=145))
    processed_d7 = await worker.run_once(discover=True)
    assert any(
        j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION
        and j.idempotency_key == "athena_daily_pulse_cyc_nop_w1_d7"
        for j in processed_d7
    )
    clock.advance(minutes=10)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_nop",
            cycle_id="cyc_nop",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ День 7"),
        )

    # Advance to Week 2 Day 1 (T0 + 170h, which is >= 168h and >= 24h after Day 7 Q1 at T0 + 145h)
    # BEFORE Week 2 weekly plan is created:
    clock.set(t0 + timedelta(hours=170))
    calls_before_w2_no_plan = len(calls)
    processed_no_plan = await worker.run_once(discover=True)
    assert len(processed_no_plan) == 0
    assert len(calls) == calls_before_w2_no_plan  # 0 Gemini calls! No unauthorized plan created!

    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        sched_missing = auto_svc.evaluate_daily_session_schedule("cyc_nop", as_of=clock.now())
        assert sched_missing["eligible"] is False
        assert sched_missing["reason"] == "missing_weekly_plan"
        assert sched_missing["calendar_week"] == 2
        assert sched_missing["calendar_day"] == 1

        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        assert plan_svc.get_active_weekly_plan("cyc_nop", week_number=2) is None

        # Now create Week 2 plan (as Weekly Consilium Step B does)
        await plan_svc.create_or_get_weekly_plan("cyc_nop", week_number=2)

    # Now worker runs at T0 + 170h with Week 2 plan present -> starts Week 2 Day 1 session!
    calls_before_w2_start = len(calls)
    processed_w2 = await worker.run_once(discover=True)
    dq_w2 = [j for j in processed_w2 if j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION]
    assert len(dq_w2) == 1
    assert dq_w2[0].idempotency_key == "athena_daily_pulse_cyc_nop_w2_d1"
    assert dq_w2[0].status == AutomationJobStatus.COMPLETED
    assert len(calls) == calls_before_w2_start + 1

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        active_q_w2 = chat_svc.get_active_routine_question("cyc_nop")
        assert active_q_w2 is not None
        assert active_q_w2["sprint_number"] == 2
        assert active_q_w2["sprint_day"] == 1
        assert active_q_w2["goal_id"] == "w2_goal_1"

    engine.dispose()


# ==============================================================================
# R. DISABLED FEATURE FLAG PRESERVES EXISTING DEFAULT CONFIGURATION BEHAVIOR
# ==============================================================================


@pytest.mark.anyio
async def test_r_disabled_feature_flag_preserves_default_behavior(tmp_path: Path):
    """
    Covers Section 8 Test R:
    - C3-E.H activates settings.enable_server_daily_questions=True, settings.enable_weekly_plan=True,
      and settings.enable_automatic_weekly=True while keeping unrelated medical flags False.
    - When worker has `enable_server_daily_questions=False`, worker does not schedule `DAILY_PLANNED_QUESTION`
      even on Day 2 after Day 1 question is answered.
    """
    assert settings.enable_server_daily_questions is True
    assert settings.enable_weekly_plan is True
    assert settings.enable_daily_journal is False
    assert settings.enable_wellness_daily is False
    assert settings.enable_automatic_weekly is True

    db_file = tmp_path / "test_r.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    prog_queue = [
        {"goal_id": "w1_goal_1", "is_sufficient": True, "decision": "completed", "next_action": "conclude_day"}
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_r", "cyc_r", t0)

    # Worker with enable_weekly_plan=True but default enable_server_daily_questions=False
    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
    )
    assert worker.enable_server_daily_questions is False

    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)
    clock.advance(minutes=10)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_r",
            cycle_id="cyc_r",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ День 1"),
        )

    # Advance to Day 2: since enable_server_daily_questions is False, no DAILY_PLANNED_QUESTION is enqueued
    clock.set(t0 + timedelta(hours=25))
    calls_before = len(calls)
    processed = await worker.run_once(discover=True)
    assert not any(j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION for j in processed)
    assert len(calls) == calls_before

    engine.dispose()


# ==============================================================================
# C3-C3.B.1: Medical Logic Preservation (ACTIVE-only goal selection)
# ==============================================================================


@pytest.mark.anyio
async def test_c3c3_b1_01_active_only_goal_selection_and_cross_day_carryover(tmp_path: Path):
    """
    C3-C3.B.1 Requirement 1:
    - w1_goal_1 = DEFERRED (priority=1)
    - w1_goal_2 = ACTIVE (priority=2)
    - w1_goal_3 = ACTIVE (priority=3)
    get_current_active_goal selects w1_goal_2 (strictly ACTIVE, ignoring DEFERRED w1_goal_1),
    and ACTIVE goals carry over across daily sessions without resurrection of DEFERRED.
    """
    db_file = tmp_path / "test_c3c3_b1_01.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []

    prog_queue = [
        # Reply to Day 1 Q1 -> transitions w1_goal_1 (priority=1) to DEFERRED and concludes Day 1
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": False,
            "decision": "deferred",
            "reasoning": "Пациент сейчас в дороге, отложим сверку по цели 1",
            "next_action": "conclude_day",
            "_reply_text": "Хорошо, отложим этот вопрос. До завтра!",
        },
        # Reply to Day 2 Q1 -> completes w1_goal_2 (priority=2) and asks w1_goal_3 (priority=3)
        {
            "goal_id": "w1_goal_2",
            "is_sufficient": True,
            "decision": "completed",
            "reasoning": "Цель 2 закрыта",
            "next_action": "ask_next_goal",
            "_reply_text": "Отлично, цель 2 выполнена! Переходим к цели 3.",
        },
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue, num_goals=3)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_b1_1", "cyc_b1_1", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # Day 1: POST_PRIMARY_INIT + FIRST_PLANNED_QUESTION (starts on w1_goal_1)
    await worker.run_once(discover=True)
    clock.advance(seconds=30)
    await worker.run_once(discover=True)

    with SessionFactory() as session:
        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        active_before = plan_svc.get_current_active_goal("cyc_b1_1")
        assert active_before is not None
        assert active_before.goal_id == "w1_goal_1"
        assert active_before.status == AthenaGoalStatus.ACTIVE

    # Patient answers Day 1 Q1 -> w1_goal_1 transitions to DEFERRED (priority=1)
    clock.advance(minutes=10)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        await chat_svc.handle_turn(
            patient_id="pat_b1_1",
            cycle_id="cyc_b1_1",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Сейчас я в дороге, список таблеток пришлю позже.",
            ),
        )

    with SessionFactory() as session:
        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        plan = plan_svc.get_active_weekly_plan("cyc_b1_1")
        assert plan is not None
        statuses = {g.goal_id: g.status for g in plan.goals}
        assert statuses["w1_goal_1"] == AthenaGoalStatus.DEFERRED
        assert statuses["w1_goal_2"] == AthenaGoalStatus.ACTIVE
        assert statuses["w1_goal_3"] == AthenaGoalStatus.ACTIVE

        # get_current_active_goal must select w1_goal_2 (ACTIVE, priority=2), NOT w1_goal_1 (DEFERRED, priority=1)
        selected_goal = plan_svc.get_current_active_goal("cyc_b1_1")
        assert selected_goal is not None
        assert selected_goal.goal_id == "w1_goal_2"
        assert selected_goal.status == AthenaGoalStatus.ACTIVE

    # Advance 25 hours to Day 2: remaining ACTIVE goals (w1_goal_2, w1_goal_3) carry over to Day 2
    clock.set(t0 + timedelta(hours=25))
    processed = await worker.run_once(discover=True)
    assert any(j.job_type == AutomationJobType.DAILY_PLANNED_QUESTION for j in processed)

    with SessionFactory() as session:
        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        day2_active = plan_svc.get_current_active_goal("cyc_b1_1")
        assert day2_active is not None
        assert day2_active.goal_id == "w1_goal_2"

        day2_q1 = chat_svc.get_active_routine_question("cyc_b1_1")
        assert day2_q1 is not None
        assert day2_q1["goal_id"] == "w1_goal_2"

        # Answering Day 2 Q1 completes w1_goal_2 and progresses to w1_goal_3 (ACTIVE, priority=3), still ignoring DEFERRED w1_goal_1
        clock.advance(minutes=15)
        await chat_svc.handle_turn(
            patient_id="pat_b1_1",
            cycle_id="cyc_b1_1",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Моё утреннее давление 122/78, пульс 62.",
            ),
        )
        next_active = plan_svc.get_current_active_goal("cyc_b1_1")
        assert next_active is not None
        assert next_active.goal_id == "w1_goal_3"
        assert next_active.status == AthenaGoalStatus.ACTIVE

    engine.dispose()


# ==============================================================================
# C3-C3.B.1: Cutover Timing Guard Against Premature Legacy Flutter daily_pulse
# ==============================================================================


@pytest.mark.anyio
async def test_c3c3_b1_02_cutover_timing_guard_blocks_premature_legacy_flutter_daily_pulse_and_coordinates_at_eligible_start(
    tmp_path: Path,
):
    """
    C3-C3.B.1 Requirement 2:
    Scenario:
    - T0 = Day 1, 08:00:00 UTC.
    - FIRST_PLANNED_QUESTION is delayed until Day 1, 14:00:00 UTC (6h after T0).
    - Patient answers Day 1 Q1 at Day 1, 15:00:00 UTC (conclude_day -> 0 unanswered questions).
    - On Day 2 at 10:00:00 UTC (and 13:59:59 UTC):
      * Calendar window w1_d2 has already started (>= T0 + 24h = Day 2, 08:00:00 UTC).
      * However, 24 hours have NOT elapsed since prev_first_q_dt (Day 1, 14:00:00 UTC).
      * eligible_start_utc = max(Day 2 08:00, Day 2 14:00) = Day 2 14:00:00 UTC.
      * Premature legacy Flutter POST event_type="daily_pulse" at 10:00:00 and 13:59:59
        MUST be rejected with HTTP 409 Conflict BEFORE calling Gemini (0 Gemini calls, 0 new questions,
        idempotency_key NOT consumed).
      * Regular patient messages (out_of_turn_message) and idempotent replays of completed turns
        must continue working normally.
    - At Day 2, 14:00:00 UTC (eligible_start_utc):
      * Parallel execution of server job and legacy Flutter daily_pulse produces strictly 1 question
        and 1 Gemini call, and subsequent idempotent replay returns 200 OK with 0 extra Gemini calls.
    """
    from fastapi import HTTPException

    db_file = tmp_path / "test_c3c3_b1_02.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []

    prog_queue = [
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": True,
            "decision": "completed",
            "next_action": "conclude_day",
        }
    ]
    gw = MockSchedulingGateway(calls, progression_queue=prog_queue, num_goals=3)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_b1_2", "cyc_b1_2", t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
    )

    # 08:00:00 -> Run only POST_PRIMARY_INIT (establishes T0 = 08:00:00, schedules Q1 for 08:00:30)
    await worker.run_once(discover=True)

    # Delay FIRST_PLANNED_QUESTION until Day 1, 14:00:00 UTC
    day1_q1_time = datetime(2026, 11, 10, 14, 0, 0, tzinfo=timezone.utc)
    clock.set(day1_q1_time)
    await worker.run_once(discover=True)

    # Answer Day 1 Q1 at 15:00:00 UTC (conclude_day -> 0 unanswered questions)
    clock.set(datetime(2026, 11, 10, 15, 0, 0, tzinfo=timezone.utc))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        await chat_svc.handle_turn(
            patient_id="pat_b1_2",
            cycle_id="cyc_b1_2",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Моё давление утром 124/78.",
            ),
        )
        assert chat_svc.get_active_routine_question("cyc_b1_2") is None

    # Move to Day 2, 10:00:00 UTC:
    # Calendar window w1_d2 started at Day 2, 08:00:00 UTC,
    # BUT prev_first_q_dt was Day 1, 14:00:00 UTC -> eligible_start_utc is Day 2, 14:00:00 UTC.
    clock.set(datetime(2026, 11, 11, 10, 0, 0, tzinfo=timezone.utc))
    calls_before_premature = len(calls)

    # 1) Legacy Flutter sends premature POST event_type="daily_pulse" at 10:00:00 and 13:59:59 UTC
    # (both with canonical key and with custom key)
    for premature_time in [
        datetime(2026, 11, 11, 10, 0, 0, tzinfo=timezone.utc),
        datetime(2026, 11, 11, 13, 59, 59, tzinfo=timezone.utc),
    ]:
        clock.set(premature_time)
        with SessionFactory() as session:
            chat_svc = AthenaChatService(
                db=session,
                gateway=gw,
                now_provider=clock.now,
                enable_weekly_plan=True,
                enable_server_daily_questions=True,
            )
            with pytest.raises(HTTPException) as exc_info:
                await chat_svc.handle_turn(
                    patient_id="pat_b1_2",
                    cycle_id="cyc_b1_2",
                    request=AthenaChatRequest(
                        event_type="daily_pulse",
                        message="",
                        idempotency_key="athena_daily_pulse_cyc_b1_2_w1_d2",
                    ),
                )
            assert exc_info.value.status_code == 409
            assert "24-hour cooldown" in str(exc_info.value.detail).lower()

            with pytest.raises(HTTPException) as exc_info_custom:
                await chat_svc.handle_turn(
                    patient_id="pat_b1_2",
                    cycle_id="cyc_b1_2",
                    request=AthenaChatRequest(
                        event_type="daily_pulse",
                        message="",
                        idempotency_key="legacy_flutter_custom_pulse_key",
                    ),
                )
            assert exc_info_custom.value.status_code == 409

    # Zero Gemini calls and zero Day 2 questions created during premature attempts!
    assert len(calls) == calls_before_premature
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        assert chat_svc.get_active_routine_question("cyc_b1_2") is None

    # 2) Verify idempotent replay of an already-completed request still works during cooldown
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        replay_resp = await chat_svc.handle_turn(
            patient_id="pat_b1_2",
            cycle_id="cyc_b1_2",
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                idempotency_key="first_planned_q_cyc_b1_2",
            ),
        )
        assert bool(replay_resp.reply)
    assert len(calls) == calls_before_premature

    # 3) Verify regular patient out-of-turn message is NOT blocked during cooldown
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        msg_resp = await chat_svc.handle_turn(
            patient_id="pat_b1_2",
            cycle_id="cyc_b1_2",
            request=AthenaChatRequest(
                event_type="out_of_turn_message",
                message="Можно ли мне сегодня выпить кофе?",
            ),
        )
        assert bool(msg_resp.reply)
    assert len(calls) == calls_before_premature + 1

    # 4) Advance to eligible_start_utc = Day 2, 14:00:00 UTC:
    # Run server worker and legacy Flutter daily_pulse concurrently -> strictly 1 Gemini call and 1 new question
    clock.set(datetime(2026, 11, 11, 14, 0, 0, tzinfo=timezone.utc))
    calls_before_eligible = len(calls)

    async def _legacy_flutter_pulse_at_eligible():
        with SessionFactory() as s:
            svc = AthenaChatService(
                db=s,
                gateway=gw,
                now_provider=clock.now,
                enable_weekly_plan=True,
                enable_server_daily_questions=True,
            )
            return await svc.handle_turn(
                patient_id="pat_b1_2",
                cycle_id="cyc_b1_2",
                request=AthenaChatRequest(
                    event_type="daily_pulse",
                    message="",
                    idempotency_key="athena_daily_pulse_cyc_b1_2_w1_d2",
                ),
            )

    await asyncio.gather(
        worker.run_once(discover=True),
        _legacy_flutter_pulse_at_eligible(),
    )

    assert len(calls) == calls_before_eligible + 1
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
        )
        active_q2 = chat_svc.get_active_routine_question("cyc_b1_2")
        assert active_q2 is not None
        assert active_q2["status"] == "unanswered"

        # 5) While Day 2 Q1 is unanswered, another daily_pulse with a different key returns 409 unanswered
        with pytest.raises(HTTPException) as exc_unanswered:
            await chat_svc.handle_turn(
                patient_id="pat_b1_2",
                cycle_id="cyc_b1_2",
                request=AthenaChatRequest(
                    event_type="daily_pulse",
                    message="",
                    idempotency_key="another_non_canonical_pulse_key",
                ),
            )
        assert exc_unanswered.value.status_code == 409
        assert "unanswered" in str(exc_unanswered.value.detail).lower()

        # While canonical idempotent key replays 200 OK with 0 extra Gemini calls
        canonical_replay = await chat_svc.handle_turn(
            patient_id="pat_b1_2",
            cycle_id="cyc_b1_2",
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                idempotency_key="athena_daily_pulse_cyc_b1_2_w1_d2",
            ),
        )
        assert bool(canonical_replay.reply)
    assert len(calls) == calls_before_eligible + 1

    engine.dispose()


@pytest.mark.anyio
async def test_c3c3_b1_03_disabled_server_flag_preserves_legacy_daily_pulse_behavior(tmp_path: Path):
    """
    C3-C3.B.1 Requirement 3:
    When enable_server_daily_questions=False (default legacy config), direct POST event_type="daily_pulse"
    on Day 2 is not blocked by the server daily session 24h cooldown guard.
    """
    db_file = tmp_path / "test_c3c3_b1_03.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    gw = MockSchedulingGateway(calls, num_goals=3)

    with SessionFactory() as session:
        _seed_completed_primary(session, "pat_b1_3", "cyc_b1_3", t0)
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=False,
            enable_server_daily_questions=False,
        )
        await chat_svc.handle_turn(
            patient_id="pat_b1_3",
            cycle_id="cyc_b1_3",
            request=AthenaChatRequest(
                event_type="initial_greeting",
                message="",
                idempotency_key="init_greet_cyc_b1_3",
            ),
        )

    # Delayed Day 1 pulse at 14:00:00 UTC and answered at 15:00:00 UTC
    clock.set(datetime(2026, 11, 10, 14, 0, 0, tzinfo=timezone.utc))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=False,
            enable_server_daily_questions=False,
        )
        await chat_svc.handle_turn(
            patient_id="pat_b1_3",
            cycle_id="cyc_b1_3",
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                idempotency_key="athena_daily_pulse_cyc_b1_3_w1_d1",
            ),
        )

    clock.set(datetime(2026, 11, 10, 15, 0, 0, tzinfo=timezone.utc))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=False,
            enable_server_daily_questions=False,
        )
        await chat_svc.handle_turn(
            patient_id="pat_b1_3",
            cycle_id="cyc_b1_3",
            request=AthenaChatRequest(
                event_type="routine_answer",
                message="Ответ в legacy режиме",
            ),
        )

    # At Day 2, 10:00:00 UTC (< 24h after 14:00:00, but inside w1_d2), legacy daily_pulse succeeds when flag is False
    clock.set(datetime(2026, 11, 11, 10, 0, 0, tzinfo=timezone.utc))
    calls_before = len(calls)
    with SessionFactory() as session:
        chat_svc = AthenaChatService(
            db=session,
            gateway=gw,
            now_provider=clock.now,
            enable_weekly_plan=False,
            enable_server_daily_questions=False,
        )
        resp = await chat_svc.handle_turn(
            patient_id="pat_b1_3",
            cycle_id="cyc_b1_3",
            request=AthenaChatRequest(
                event_type="daily_pulse",
                message="",
                idempotency_key="athena_daily_pulse_cyc_b1_3_w1_d2",
            ),
        )
        assert bool(resp.reply)
        assert resp.routine_question_status == "unanswered"
    assert len(calls) == calls_before + 1

    engine.dispose()
