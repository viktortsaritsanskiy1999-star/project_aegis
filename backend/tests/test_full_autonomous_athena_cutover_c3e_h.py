"""
AEGIS — C3-E.H: Full Autonomous Athena Cutover Verification Suite.

Verifies the complete autonomous multi-week medical loop on an isolated file-based SQLite
database using deterministic Mock Gemini and ControlledClock (0 real external Gemini calls,
0 synthetic data written to canonical production SQLite):

- Target Backend Configuration (Section 3):
  * AEGIS_ENABLE_WEEKLY_PLAN = True
  * AEGIS_ENABLE_SERVER_DAILY_QUESTIONS = True
  * AEGIS_ENABLE_AUTOMATIC_WEEKLY = True
  * Unrelated medical flags remain False.
- 3-Week End-to-End Autonomous Simulation (Section 5) & Scenarios A–E (Section 4):
  * Primary Consilium -> Athena Goals W1 (post_primary_init) -> First Question (T0 + 30s)
    -> Daily Questions W1 (Days 2–7, ACTIVE-only goal selection, reactive clarifications,
       >= 24h from previous session's FIRST question regardless of reply time)
    -> Automatic Weekly Consilium 1 at T0 + 168h (Step A Flash->Pro strategy v2)
    -> Athena Autonomous Goals W2 (Step B plan_w2 linked to strategy v2)
    -> Athena Weekly Wrap-Up Message W1 (Step C)
    -> Daily Questions W2 (Days 1–7 from W2 ACTIVE goals)
    -> Automatic Weekly Consilium 2 at T0 + 336h (Step A strategy v3 -> Step B plan_w3 -> Step C wrap-up W2)
    -> Daily Questions W3 (Days 1–7 from W3 ACTIVE goals)
    -> Automatic Weekly Consilium 3 at T0 + 504h (Step A strategy v4 -> Step B plan_w4 -> Step C wrap-up W3).
- Scenario F: Backend / worker restart idempotency (0 duplicate consiliums, 0 duplicate Gemini calls,
  0 duplicate daily questions).
- Scenario G: Recovery after temporary backend downtime (no burst backfilling of expired daily windows;
  clean recovery across weekly boundary without shifting T0).
- Scenario H: Multi-worker parallel execution protection via SQLite BEGIN IMMEDIATE job lease fencing.
- Scenario I: Error handling during Weekly Consilium Step A & Step B (no fake medical strategy or stale
  overwrite; retryable_failure recorded and clean recovery after backoff).
- Scenario J: Strict isolation between two concurrent patients and closed vs active cycles.
"""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import CANONICAL_PRIMARY_VAULT_PATH, resolve_sqlite_path, settings
from app.models.base import Base
from app.models.medical_cycle import MedicalCycle
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import AthenaChatRequest
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import (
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
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    WeeklyConsiliumService,
)
from tests.test_automatic_weekly_stage_4 import (
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
    CHIEF_PHYSICIAN_USER_REPORT_TYPE,
    _gemini_envelope,
    _sample_weekly_flash_output,
    _sample_weekly_pro_output,
)


class ControlledClock:
    def __init__(self, initial_dt: datetime):
        self.current = initial_dt

    def now(self) -> datetime:
        return self.current

    def set(self, new_dt: datetime) -> None:
        self.current = new_dt

    def advance(self, **kwargs) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


def _create_isolated_sqlite(db_path: Path) -> Tuple[Any, sessionmaker]:
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 15.0},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, factory


def _seed_completed_primary_cycle(
    session: Session,
    *,
    patient_id: str,
    cycle_id: str,
    t0: datetime,
) -> None:
    p_repo = PatientRepository(session)
    if p_repo.get(patient_id) is None:
        p_repo.create(patient_id=patient_id, status="active")
    session.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            created_at=t0 - timedelta(minutes=10),
        )
    )
    session.commit()

    r_repo = ModelReportRepository(session)
    r_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "pro_general_shelf": (
                f"Первичная стратегия Pro для {cycle_id}: оценка качества сна, "
                "водного баланса, реакции ЧСС на утренний подъём и переносимости прогулок."
            ),
            "pro_training_shelf": "Базовая адаптация первой недели",
        },
        commit=False,
    )
    r_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-3.8-flash",
        report_type="deputy_chief_physician_internal",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "flash_general_shelf": f"Первичный синтез заместителя для {cycle_id}",
            "flash_training_shelf": "Начальный этап",
        },
        commit=False,
    )
    r_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Первичное заключение консилиума",
            "summary": "Первичная оценка завершена. Начинаем наблюдение с Афиной.",
            "highlights": ["Контроль сна", "Умеренная активность"],
        },
        commit=False,
    )
    r_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_USER_REPORT_TYPE,
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Рекомендации главного врача",
            "summary": "Соблюдайте умеренный режим первой недели.",
        },
        commit=True,
    )


def _build_autonomous_mock_gateway(
    call_log: List[Dict[str, Any]],
    *,
    progression_queue: Optional[List[Dict[str, Any]]] = None,
    fail_weekly_step_a_once: bool = False,
    fail_weekly_step_b_once: bool = False,
) -> GeminiGateway:
    prog_items = list(progression_queue or [])
    state = {
        "failed_step_a": False,
        "failed_step_b": False,
        "weekly_sprint_counter": 0,
    }

    def _extract_prompt_text(body: Dict[str, Any]) -> str:
        parts_acc: List[str] = []
        sys_inst = body.get("systemInstruction") or {}
        for p in sys_inst.get("parts") or []:
            if isinstance(p, dict) and p.get("text"):
                parts_acc.append(str(p["text"]))
        for c in body.get("contents") or []:
            if isinstance(c, dict):
                for p in c.get("parts") or []:
                    if isinstance(p, dict) and p.get("text"):
                        parts_acc.append(str(p["text"]))
        return "\n".join(parts_acc)

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        full_prompt = _extract_prompt_text(body)
        last_turn_prompt = str(
            ((body.get("contents") or [{}])[-1].get("parts") or [{}])[0].get("text") or ""
        )

        # 0. HR-05 Phase 4B — Weekly ATHENA Archivist (runs inline alongside Weekly Consilium Step A)
        if (
            "standard_chat_messages" in last_turn_prompt
            and "previous_consolidated_memory" in last_turn_prompt
        ):
            call_log.append({"step": "athena_archivist"})
            return httpx.Response(
                status_code=200,
                json=_gemini_envelope(
                    {
                        "patient_reported_significant_facts": [],
                        "preferences_and_communication_patterns": [],
                        "reported_symptoms_and_concerns": [],
                        "significant_changes": [],
                        "commitments_and_agreements": [],
                        "unresolved_discussions": [],
                        "relevant_emergency_conversations": [],
                        "contradictions_and_uncertainty": [],
                    }
                ),
            )

        # 1a. Weekly Consilium Step A — Chief Physician Pro
        if "You are the Chief Physician" in last_turn_prompt:
            if fail_weekly_step_a_once and not state["failed_step_a"]:
                state["failed_step_a"] = True
                call_log.append({"step": "weekly_step_a_pro_failed"})
                return httpx.Response(
                    status_code=503,
                    json={"error": {"message": "Simulated transient Gemini 503 on Step A Pro"}},
                )
            state["weekly_sprint_counter"] += 1
            sp_num = state["weekly_sprint_counter"]
            call_log.append({"step": "weekly_step_a_pro", "sprint": sp_num})
            return httpx.Response(status_code=200, json=_gemini_envelope(_sample_weekly_pro_output()))

        # 1b. Weekly Consilium Step A — Deputy Flash
        if (
            "You are the Head of Department" in last_turn_prompt
            or "Deputy Chief Physician" in last_turn_prompt
            or "weekly_deputy" in last_turn_prompt.lower()
        ):
            call_log.append({"step": "weekly_step_a_flash"})
            return httpx.Response(status_code=200, json=_gemini_envelope(_sample_weekly_flash_output()))

        # 1c. Athena Weekly Plan generation (post_primary_init W1 or WEEKLY_CONSILIUM_B W2/W3/W4)
        if (
            "Internal Weekly Plan Formulation Scenario" in last_turn_prompt
            or "ATHENA WEEKLY OBSERVATION PLAN" in last_turn_prompt
        ):
            m_week = re.search(r"Неделя\s*№?(\d+)", last_turn_prompt) or re.search(
                r"Target Week Number:\s*(\d+)", last_turn_prompt
            )
            week_num = int(m_week.group(1)) if m_week else 1
            m_cycle = re.search(r"(cyc_[a-zA-Z0-9_]+)", last_turn_prompt) or re.search(
                r"(cyc_[a-zA-Z0-9_]+)", full_prompt
            )
            cid = m_cycle.group(1).strip() if m_cycle else "cyc_sim"

            if fail_weekly_step_b_once and not state["failed_step_b"] and week_num == 2:
                state["failed_step_b"] = True
                call_log.append({"step": "weekly_step_b_plan_failed", "week": 2})
                return httpx.Response(
                    status_code=503,
                    json={"error": {"message": "Simulated transient Gemini 503 on Step B"}},
                )

            call_log.append(
                {
                    "step": "athena_weekly_plan",
                    "week": week_num,
                    "cycle_id": cid,
                }
            )
            goals = [
                {
                    "goal_id": f"w{week_num}_goal_{idx}",
                    "priority": idx,
                    "title": f"Неделя {week_num} — Цель #{idx} ({cid})",
                    "clinical_rationale": f"Клиническое обоснование недели {week_num} для цели {idx}",
                    "target_clarification": f"Уточнить динамику показателя #{idx} на неделе {week_num}",
                    "known_facts": [f"Факт недели {week_num}"],
                    "status": "active",
                    "questions_asked_count": 0,
                    "sufficiency_criteria": f"Получен точный ответ пациента по цели #{idx} недели {week_num}",
                    "progress_notes": None,
                }
                for idx in (1, 2, 3)
            ]
            payload = {
                "plan_id": f"plan_{cid}_w{week_num}",
                "cycle_id": cid,
                "week_number": week_num,
                "created_at_utc": "2026-11-10T09:00:00+00:00",
                "summary_for_curator": f"План наблюдения Афины на неделю {week_num} (стратегия недели {week_num}).",
                "goals": goals,
                "status": "active",
            }
            return httpx.Response(status_code=200, json=_gemini_envelope(payload))

        # 1d. Weekly Consilium Step C — Athena Weekly Wrap-Up Message
        if (
            "Internal Athena Weekly Wrap-up Message Formulation" in last_turn_prompt
            or "WEEKLY SUMMARY MESSAGE TO PATIENT" in last_turn_prompt
        ):
            call_log.append({"step": "weekly_step_c_wrapup"})
            return httpx.Response(
                status_code=200,
                json=_gemini_envelope(
                    {
                        "message": (
                            "Здравствуйте! Консилиум подвёл итоги вашей недели, стратегия обновлена. "
                            "Нажмите на силуэт человека на главном экране, чтобы изучить обновлённые отчёты в медицинском сейфе!"
                        )
                    }
                ),
            )

        # 2a. Initial Greeting (post_primary_init)
        if (
            "INITIAL INTRODUCTION (T0)" in last_turn_prompt
            or "NEO REASSESSMENT INTRODUCTION (T0)" in last_turn_prompt
            or "Start accompaniment" in last_turn_prompt
            or "[Initialization]:" in last_turn_prompt
        ):
            call_log.append({"step": "athena_initial_greeting"})
            reply_text = (
                "Здравствуйте! Я Афина, ваш медицинский куратор. Первичный консилиум завершён, "
                "я составила план наблюдения на первую неделю.\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "INITIALIZATION", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
                '"adherence_to_plan": "UNKNOWN", "red_flags": false, '
                '"summary_for_master": "Первичное приветствие куратора отправлено."}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(
                status_code=200,
                json={"candidates": [{"content": {"parts": [{"text": reply_text}]}}]},
            )

        # 2b. First Planned Question (T0 + 30s)
        if (
            "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in last_turn_prompt
            or "Ask first planned question" in last_turn_prompt
            or "[Planned Initiation]:" in last_turn_prompt
            or "[First Question]:" in last_turn_prompt
        ):
            call_log.append({"step": "athena_first_planned_question"})
            reply_text = (
                "Неделя 1, День 1: расскажите, как прошёл ваш сон сегодня и легко ли вы проснулись?\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
                '"adherence_to_plan": "UNKNOWN", "red_flags": false, '
                '"summary_for_master": "Задан первый плановый вопрос недели 1."}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(
                status_code=200,
                json={"candidates": [{"content": {"parts": [{"text": reply_text}]}}]},
            )

        # 2c. Daily Planned Question (daily_pulse)
        if (
            "A NEW DAY HAS COME (ROUTINE MODE)" in last_turn_prompt
            or "all observation goals for the current week are completed" in last_turn_prompt.lower()
            or "все основные цели наблюдения на текущую неделю выполнены" in last_turn_prompt.lower()
        ):
            m_day = re.search(r"Current sprint day:\s*(\d+)\s*of\s*7", last_turn_prompt)
            s_day = int(m_day.group(1)) if m_day else 1
            call_log.append({"step": "athena_daily_planned_question", "sprint_day": s_day})
            reply_text = (
                f"Плановый вопрос дня {s_day}: как ваше утреннее самочувствие и уровень бодрости сегодня?\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
                '"adherence_to_plan": "UNKNOWN", "red_flags": false, '
                f'"summary_for_master": "Плановый вопрос дня {s_day}."}}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(
                status_code=200,
                json={"candidates": [{"content": {"parts": [{"text": reply_text}]}}]},
            )

        # 2d. Routine answer with Goal Progression
        prog = (
            prog_items.pop(0)
            if prog_items
            else {
                "goal_id": None,
                "is_sufficient": True,
                "decision": "completed",
                "reasoning": "Ответ пациента полный и достаточный.",
                "unresolved_points": [],
                "next_action": "conclude_day",
            }
        )
        call_log.append({"step": "athena_routine_answer", "next_action": prog.get("next_action")})
        if prog.get("next_action") in ("ask_clarification", "ask_next_goal"):
            reply_body = f"Спасибо! Уточните, пожалуйста, дополнительную деталь ({prog.get('next_action')})?"
        else:
            reply_body = "Спасибо за подробный ответ! Я зафиксировала данные в дневнике наблюдения. До завтра!"

        reply_text = (
            f"{reply_body}\n"
            "[GOAL_PROGRESSION]\n"
            f"{json.dumps(prog, ensure_ascii=False)}\n"
            "[/GOAL_PROGRESSION]\n"
            "[CLINICAL_REPORT]\n"
            '{"status": "NORMAL", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
            '"adherence_to_plan": "HIGH", "red_flags": false, '
            '"summary_for_master": "Ответ пациента обработан."}\n'
            "[/CLINICAL_REPORT]"
        )
        return httpx.Response(
            status_code=200,
            json={"candidates": [{"content": {"parts": [{"text": reply_text}]}}]},
        )

    transport = httpx.MockTransport(_handler)
    return GeminiGateway(
        api_key="mock_autonomous_c3e_h_key",
        transport=transport,
        max_retries=1,
        initial_backoff_seconds=0.01,
    )


# ==============================================================================
# 1. TARGET BACKEND CONFIGURATION VERIFICATION (SECTION 3)
# ==============================================================================


def test_c3e_h_01_target_backend_configuration_flags_and_canonical_sqlite():
    """
    Verifies Section 3 target backend configuration:
    - AEGIS_ENABLE_WEEKLY_PLAN = True
    - AEGIS_ENABLE_SERVER_DAILY_QUESTIONS = True
    - AEGIS_ENABLE_AUTOMATIC_WEEKLY = True
    - Unrelated medical flags remain False.
    - Canonical SQLite path resolves deterministically to backend/aegis_private_vault.db.
    """
    assert settings.enable_weekly_plan is True
    assert settings.enable_server_daily_questions is True
    assert settings.enable_automatic_weekly is True

    assert settings.enable_daily_journal is False
    assert settings.enable_wellness_daily is False
    assert settings.enable_mode2_monitoring is False
    assert settings.enable_lab_revision is False
    assert settings.enable_clinical_audit is False

    resolved_default = resolve_sqlite_path("sqlite:///./aegis_private_vault.db")
    assert resolved_default == CANONICAL_PRIMARY_VAULT_PATH
    assert resolved_default.name == "aegis_private_vault.db"
    assert resolved_default.parent.name == "backend"


# ==============================================================================
# 2. THREE-WEEK FULL AUTONOMOUS SIMULATION & SCENARIOS A, B, C, D, E
# ==============================================================================


@pytest.mark.anyio
async def test_c3e_h_02_full_three_week_autonomous_simulation_scenarios_a_b_c_d_e(tmp_path: Path):
    """
    Simulates 3 full consecutive weeks (504 hours) of autonomous Athena operation:
    Primary Consilium
    -> Athena Goals W1 (Scenario A)
    -> Daily Questions W1 (Scenarios B & C: reactive questions, ACTIVE-only selection,
       >= 24h from previous session's FIRST question, unanswered question blocking)
    -> Automatic Weekly Consilium 1 at T0 + 168h (Scenario D)
    -> New Athena Goals W2 + Wrap-up W1 (Scenario E)
    -> Daily Questions W2 (Days 1..7 using w2_goal_*)
    -> Automatic Weekly Consilium 2 at T0 + 336h
    -> New Athena Goals W3 + Wrap-up W2
    -> Daily Questions W3 (Days 1..7 using w3_goal_*)
    -> Automatic Weekly Consilium 3 at T0 + 504h (New Athena Goals W4 + Wrap-up W3).
    """
    db_file = tmp_path / "c3e_h_three_week_sim.db"
    engine, SessionFactory = _create_isolated_sqlite(db_file)
    t0 = datetime(2026, 11, 1, 9, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []

    # Queue progression decisions for Week 1 Day 1 (reactive clarify + ask_next_goal + deferred):
    # - Answer 1 (for w1_goal_1): ask_clarification -> asks Q2 on w1_goal_1 (remains ACTIVE)
    # - Answer 2 (for w1_goal_1): completed + ask_next_goal -> w1_goal_1 COMPLETED, asks Q3 on w1_goal_2
    # - Answer 3 (for w1_goal_2): deferred + conclude_day -> w1_goal_2 DEFERRED, Day 1 concludes (3 questions asked)
    prog_queue: List[Dict[str, Any]] = [
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": False,
            "decision": "clarify",
            "reasoning": "Нужно уточнить время засыпания.",
            "unresolved_points": ["Время отхода ко сну"],
            "next_action": "ask_clarification",
        },
        {
            "goal_id": "w1_goal_1",
            "is_sufficient": True,
            "decision": "completed",
            "reasoning": "Режим сна полностью прояснён.",
            "unresolved_points": [],
            "next_action": "ask_next_goal",
        },
        {
            "goal_id": "w1_goal_2",
            "is_sufficient": False,
            "decision": "deferred",
            "reasoning": "Пациент измерит пульс завтра утром.",
            "unresolved_points": ["Утренний замер ЧСС"],
            "next_action": "conclude_day",
        },
    ]
    gw = _build_autonomous_mock_gateway(calls, progression_queue=prog_queue)

    patient_id = "pat_c3eh_3week"
    cycle_id = "cyc_c3eh_3week"

    with SessionFactory() as session:
        _seed_completed_primary_cycle(session, patient_id=patient_id, cycle_id=cycle_id, t0=t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=settings.enable_weekly_plan,
        enable_server_daily_questions=settings.enable_server_daily_questions,
        enable_automatic_weekly=settings.enable_automatic_weekly,
    )

    # --------------------------------------------------------------------------
    # SCENARIO A: Post-Primary Context & Initial Athena Goals (Week 1, Day 1)
    # --------------------------------------------------------------------------
    p_init = await worker.run_once(discover=True)
    assert [j.job_type for j in p_init] == [AutomationJobType.POST_PRIMARY_INIT]
    assert p_init[0].status == AutomationJobStatus.COMPLETED

    with SessionFactory() as session:
        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        w1_plan = plan_svc.get_active_weekly_plan(cycle_id, week_number=1)
        assert w1_plan is not None
        assert w1_plan.week_number == 1
        assert w1_plan.source_strategy_version == 1
        assert [g.goal_id for g in w1_plan.goals] == ["w1_goal_1", "w1_goal_2", "w1_goal_3"]
        assert all(g.status == "active" for g in w1_plan.goals)

        w_svc = WeeklyConsiliumService(db=session, gateway=gw, now_provider=clock.now)
        assert w_svc.find_schedule_anchor_timestamp(cycle_id) == t0

    # At T0 + 30s: FIRST_PLANNED_QUESTION executes for w1_goal_1
    clock.set(t0 + timedelta(seconds=30))
    p_fpq = await worker.run_once(discover=True)
    assert [j.job_type for j in p_fpq] == [AutomationJobType.FIRST_PLANNED_QUESTION]
    assert p_fpq[0].status == AutomationJobStatus.COMPLETED

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        active_q = chat_svc.get_active_routine_question(cycle_id)
        assert active_q is not None
        assert active_q["status"] == "unanswered"
        assert active_q["goal_id"] == "w1_goal_1"
        assert active_q["sprint_number"] == 1
        assert active_q["sprint_day"] == 1

    # Patient answers Q1 at T0 + 2h -> triggers reactive Q2 (ask_clarification on w1_goal_1)
    clock.set(t0 + timedelta(hours=2))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        r_ans1 = await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Спал около 7 часов"),
        )
        assert r_ans1.routine_question_status == "unanswered"
        q2 = chat_svc.get_active_routine_question(cycle_id)
        assert q2 is not None and q2["goal_id"] == "w1_goal_1"

    # Patient answers Q2 at T0 + 3h -> w1_goal_1 COMPLETED, triggers Q3 (ask_next_goal on w1_goal_2)
    clock.set(t0 + timedelta(hours=3))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        r_ans2 = await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Заснул в 23:15, проснулся бодрым"),
        )
        assert r_ans2.routine_question_status == "unanswered"
        q3 = chat_svc.get_active_routine_question(cycle_id)
        assert q3 is not None and q3["goal_id"] == "w1_goal_2"

    # Patient answers Q3 at T0 + 20h (late evening reply) -> w1_goal_2 DEFERRED, Day 1 concludes
    clock.set(t0 + timedelta(hours=20))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        r_ans3 = await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Сегодня пульс утром не замерял"),
        )
        assert r_ans3.routine_question_status == "answered"
        assert not chat_svc.has_unanswered_routine_question(cycle_id)

        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        assert plan_svc.get_daily_planned_questions_count(cycle_id, as_of=clock.now()) == 3
        w1_plan_after_d1 = plan_svc.get_active_weekly_plan(cycle_id, week_number=1)
        statuses_d1 = {g.goal_id: g.status for g in w1_plan_after_d1.goals}
        assert statuses_d1 == {
            "w1_goal_1": "completed",
            "w1_goal_2": "deferred",
            "w1_goal_3": "active",
        }

    # --------------------------------------------------------------------------
    # SCENARIO B & C: 24h Window & >= 24h from Previous Session's FIRST Question
    # --------------------------------------------------------------------------
    # Day 1's first question was asked at T0 + 30s (whereas Q3 was answered at T0 + 20h).
    # At T0 + 24h 10s (< 24h from T0 + 30s), Day 2 session is NOT eligible yet!
    clock.set(t0 + timedelta(hours=24, seconds=10))
    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(db=session, gateway=gw, now_provider=clock.now)
        sched_early = auto_svc.evaluate_daily_session_schedule(cycle_id, as_of=clock.now())
        assert sched_early["eligible"] is False
        assert sched_early["reason"] == "cooldown_24h_from_previous_first_question_not_elapsed"
    assert await worker.run_once(discover=True) == []

    # At T0 + 24h 30s (exact 24h from Day 1's FIRST question, even though Q3 was answered only 4h30m ago!):
    # Day 2 session IS eligible and selects ACTIVE goal w1_goal_3 (skipping COMPLETED w1_goal_1 & DEFERRED w1_goal_2)!
    clock.set(t0 + timedelta(hours=24, seconds=30))
    p_w1d2 = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w1d2] == [AutomationJobType.DAILY_PLANNED_QUESTION]
    assert p_w1d2[0].status == AutomationJobStatus.COMPLETED
    assert p_w1d2[0].result_metadata["calendar_week"] == 1
    assert p_w1d2[0].result_metadata["calendar_day"] == 2

    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        q_w1d2 = chat_svc.get_active_routine_question(cycle_id)
        assert q_w1d2 is not None
        assert q_w1d2["goal_id"] == "w1_goal_3"
        assert q_w1d2["sprint_number"] == 1
        assert q_w1d2["sprint_day"] == 2

    # Unanswered Day 2 question blocks Day 3 even after 24h elapsed (at T0 + 49h):
    clock.set(t0 + timedelta(hours=49))
    calls_before_blocked = len(calls)
    assert await worker.run_once(discover=True) == []
    assert len(calls) == calls_before_blocked

    # Patient answers Day 2 question late at T0 + 49h 15m -> Day 3 question becomes immediately eligible
    # because >= 24h already elapsed since Day 2's first question (T0 + 24h 30s)!
    clock.set(t0 + timedelta(hours=49, minutes=15))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ за День 2"),
        )

    p_w1d3 = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w1d3] == [AutomationJobType.DAILY_PLANNED_QUESTION]
    assert p_w1d3[0].result_metadata["calendar_week"] == 1
    assert p_w1d3[0].result_metadata["calendar_day"] == 3

    # Complete Days 4, 5, 6, 7 of Week 1
    for day_idx in (4, 5, 6, 7):
        # Answer previous day if unanswered
        with SessionFactory() as session:
            chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
            if chat_svc.has_unanswered_routine_question(cycle_id):
                await chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        event_type="routine_answer",
                        message=f"Ответ недели 1 перед днём {day_idx}",
                    ),
                )
        clock.set(t0 + timedelta(days=day_idx - 1, hours=2))
        p_day = await worker.run_once(discover=True)
        assert [j.job_type for j in p_day] == [AutomationJobType.DAILY_PLANNED_QUESTION]
        assert p_day[0].result_metadata["calendar_week"] == 1
        assert p_day[0].result_metadata["calendar_day"] == day_idx

        # Answer current day's question 1 hour later
        clock.advance(hours=1)
        with SessionFactory() as session:
            chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
            if chat_svc.has_unanswered_routine_question(cycle_id):
                await chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        event_type="routine_answer",
                        message=f"Ответ недели 1 день {day_idx}",
                    ),
                )

    # --------------------------------------------------------------------------
    # SCENARIO D & E: Automatic Weekly Consilium 1 at T0 + 168h & Week 2 Goals
    # --------------------------------------------------------------------------
    clock.set(t0 + timedelta(hours=168))
    p_w1_a = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w1_a] == [AutomationJobType.WEEKLY_CONSILIUM_A]
    assert p_w1_a[0].status == AutomationJobStatus.COMPLETED
    assert p_w1_a[0].result_metadata["sprint_number"] == 1

    p_w1_b = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w1_b] == [AutomationJobType.WEEKLY_CONSILIUM_B]
    assert p_w1_b[0].status == AutomationJobStatus.COMPLETED
    assert p_w1_b[0].result_metadata["week_number"] == 2

    p_w1_c = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w1_c] == [AutomationJobType.WEEKLY_CONSILIUM_C]
    assert p_w1_c[0].status == AutomationJobStatus.COMPLETED
    assert p_w1_c[0].result_metadata["sprint_number"] == 1

    with SessionFactory() as session:
        w_svc = WeeklyConsiliumService(db=session, gateway=gw, now_provider=clock.now)
        assert w_svc.is_weekly_consilium_completed(cycle_id, sprint_number=1)
        assert w_svc.find_schedule_anchor_timestamp(cycle_id) == t0

        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        w2_plan = plan_svc.get_active_weekly_plan(cycle_id, week_number=2)
        assert w2_plan is not None
        assert w2_plan.week_number == 2
        assert [g.goal_id for g in w2_plan.goals] == ["w2_goal_1", "w2_goal_2", "w2_goal_3"]
        # Default get_active_weekly_plan(cycle_id) now resolves to Week 2 plan
        latest_plan = plan_svc.get_active_weekly_plan(cycle_id)
        assert latest_plan is not None and latest_plan.week_number == 2

    # Simulate Week 2 Days 1..7 daily questions automatically using Week 2 goals (w2_goal_*)
    for day_idx in range(1, 8):
        clock.set(t0 + timedelta(hours=168 + (day_idx - 1) * 24 + 3))
        p_w2_day = await worker.run_once(discover=True)
        assert [j.job_type for j in p_w2_day] == [AutomationJobType.DAILY_PLANNED_QUESTION]
        assert p_w2_day[0].result_metadata["calendar_week"] == 2
        assert p_w2_day[0].result_metadata["calendar_day"] == day_idx

        with SessionFactory() as session:
            chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
            q_w2 = chat_svc.get_active_routine_question(cycle_id)
            if q_w2 is not None:
                assert q_w2["goal_id"].startswith("w2_goal_")
                assert q_w2["sprint_number"] == 2
                assert q_w2["sprint_day"] == day_idx
                clock.advance(hours=1)
                await chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        event_type="routine_answer",
                        message=f"Ответ недели 2 день {day_idx}",
                    ),
                )

    # --------------------------------------------------------------------------
    # AUTOMATIC WEEKLY CONSILIUM 2 AT T0 + 336h & WEEK 3 GOALS + DAILY QUESTIONS
    # --------------------------------------------------------------------------
    clock.set(t0 + timedelta(hours=336))
    p_w2_a = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w2_a] == [AutomationJobType.WEEKLY_CONSILIUM_A]
    assert p_w2_a[0].result_metadata["sprint_number"] == 2

    p_w2_b = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w2_b] == [AutomationJobType.WEEKLY_CONSILIUM_B]
    assert p_w2_b[0].result_metadata["week_number"] == 3

    p_w2_c = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w2_c] == [AutomationJobType.WEEKLY_CONSILIUM_C]
    assert p_w2_c[0].result_metadata["sprint_number"] == 2

    with SessionFactory() as session:
        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        w3_plan = plan_svc.get_active_weekly_plan(cycle_id, week_number=3)
        assert w3_plan is not None
        assert w3_plan.week_number == 3
        assert [g.goal_id for g in w3_plan.goals] == ["w3_goal_1", "w3_goal_2", "w3_goal_3"]

    # Simulate Week 3 Days 1..7 daily questions automatically using Week 3 goals (w3_goal_*)
    for day_idx in range(1, 8):
        clock.set(t0 + timedelta(hours=336 + (day_idx - 1) * 24 + 4))
        p_w3_day = await worker.run_once(discover=True)
        assert [j.job_type for j in p_w3_day] == [AutomationJobType.DAILY_PLANNED_QUESTION]
        assert p_w3_day[0].result_metadata["calendar_week"] == 3
        assert p_w3_day[0].result_metadata["calendar_day"] == day_idx

        with SessionFactory() as session:
            chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
            q_w3 = chat_svc.get_active_routine_question(cycle_id)
            if q_w3 is not None:
                assert q_w3["goal_id"].startswith("w3_goal_")
                assert q_w3["sprint_number"] == 3
                assert q_w3["sprint_day"] == day_idx
                clock.advance(hours=1)
                await chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        event_type="routine_answer",
                        message=f"Ответ недели 3 день {day_idx}",
                    ),
                )

    # --------------------------------------------------------------------------
    # AUTOMATIC WEEKLY CONSILIUM 3 AT T0 + 504h & WEEK 4 GOALS
    # --------------------------------------------------------------------------
    clock.set(t0 + timedelta(hours=504))
    p_w3_a = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w3_a] == [AutomationJobType.WEEKLY_CONSILIUM_A]
    assert p_w3_a[0].result_metadata["sprint_number"] == 3

    p_w3_b = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w3_b] == [AutomationJobType.WEEKLY_CONSILIUM_B]
    assert p_w3_b[0].result_metadata["week_number"] == 4

    p_w3_c = await worker.run_once(discover=True)
    assert [j.job_type for j in p_w3_c] == [AutomationJobType.WEEKLY_CONSILIUM_C]
    assert p_w3_c[0].result_metadata["sprint_number"] == 3

    with SessionFactory() as session:
        w_svc = WeeklyConsiliumService(db=session, gateway=gw, now_provider=clock.now)
        for sp in (1, 2, 3):
            assert w_svc.is_weekly_consilium_completed(cycle_id, sprint_number=sp)
        assert w_svc.find_schedule_anchor_timestamp(cycle_id) == t0

        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        for wk in (1, 2, 3, 4):
            wk_plan = plan_svc.get_active_weekly_plan(cycle_id, week_number=wk)
            assert wk_plan is not None and wk_plan.week_number == wk

        r_repo = ModelReportRepository(session)
        strat_reports = r_repo.list_server_only(
            cycle_id=cycle_id, report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE
        )
        # Version 1 (Primary Consilium) + Versions 2, 3, 4 (Automatic Weekly Consiliums 1, 2, 3)
        assert len(strat_reports) == 4
        assert [r.version for r in strat_reports] == [4, 3, 2, 1]

    engine.dispose()


# ==============================================================================
# 3. SCENARIO F & G: RESTART IDEMPOTENCY & DOWNTIME RECOVERY
# ==============================================================================


@pytest.mark.anyio
async def test_c3e_h_03_scenarios_f_and_g_restart_idempotency_and_downtime_recovery(tmp_path: Path):
    """
    Scenario F:
    - Multiple backend/worker restarts after POST_PRIMARY_INIT, FIRST_PLANNED_QUESTION,
      mid-Weekly Consilium chain (between Step A, Step B, Step C), and after daily questions
      cause 0 duplicate consiliums, 0 duplicate Gemini calls, and 0 duplicate questions.

    Scenario G:
    - Temporary backend downtime across Days 3 and 4 (offline from T0 + 28h to T0 + 100h):
      when backend resumes on Day 5 (T0 + 100h), expired windows w1_d3 and w1_d4 are NOT
      backfilled in a burst; only current window w1_d5 executes once.
    - Temporary backend downtime across weekly boundary (offline from T0 + 150h to T0 + 175h):
      when backend resumes at T0 + 175h, Weekly Consilium 1 (Steps A -> B -> C) runs once,
      schedule anchor T0 is NOT shifted (Week 2 boundary remains T0 + 336h), and w2_d1 runs once.
    """
    db_file = tmp_path / "c3e_h_restart_downtime.db"
    engine, SessionFactory = _create_isolated_sqlite(db_file)
    t0 = datetime(2026, 11, 1, 9, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    gw = _build_autonomous_mock_gateway(calls)

    patient_id = "pat_c3eh_fg"
    cycle_id = "cyc_c3eh_fg"

    with SessionFactory() as session:
        _seed_completed_primary_cycle(session, patient_id=patient_id, cycle_id=cycle_id, t0=t0)

    def _new_worker() -> ClinicalAutomationWorker:
        return ClinicalAutomationWorker(
            session_factory=SessionFactory,
            gateway_factory=lambda: gw,
            now_provider=clock.now,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
            enable_automatic_weekly=True,
        )

    # 1. Start worker_1 -> runs POST_PRIMARY_INIT, then restart (worker_2) -> 0 duplicate calls
    w1 = _new_worker()
    assert len(await w1.run_once(discover=True)) == 1
    calls_after_init = len(calls)
    w2 = _new_worker()
    assert await w2.run_once(discover=True) == []
    assert len(calls) == calls_after_init

    # 2. At T0 + 30s: run FIRST_PLANNED_QUESTION, then restart (worker_3) -> 0 duplicate calls
    clock.set(t0 + timedelta(seconds=30))
    assert len(await w2.run_once(discover=True)) == 1
    calls_after_fpq = len(calls)
    w3 = _new_worker()
    assert await w3.run_once(discover=True) == []
    assert len(calls) == calls_after_fpq

    # Answer Day 1 question at T0 + 1h, run Day 2 question at T0 + 25h, answer at T0 + 26h
    clock.set(t0 + timedelta(hours=1))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ Д1"),
        )
    clock.set(t0 + timedelta(hours=25))
    p_d2 = await _new_worker().run_once(discover=True)
    assert len(p_d2) == 1 and p_d2[0].result_metadata["calendar_day"] == 2
    clock.set(t0 + timedelta(hours=26))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ Д2"),
        )

    # 3. Scenario G: Backend is offline during Day 3 and Day 4, comes back on Day 5 (T0 + 100h)
    clock.set(t0 + timedelta(hours=100))  # Week 1, Day 5
    calls_before_d5 = len(calls)
    w_resumed = _new_worker()
    p_d5 = await w_resumed.run_once(discover=True)
    assert [j.job_type for j in p_d5] == [AutomationJobType.DAILY_PLANNED_QUESTION]
    assert p_d5[0].result_metadata["calendar_week"] == 1
    assert p_d5[0].result_metadata["calendar_day"] == 5
    # Subsequent tick runs 0 backfilled jobs for expired Days 3 or 4
    assert await w_resumed.run_once(discover=True) == []
    assert len(calls) == calls_before_d5 + 1

    # Answer Day 5 question at T0 + 101h
    clock.set(t0 + timedelta(hours=101))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ Д5"),
        )

    # 4. Scenario F & G across weekly boundary: offline from T0 + 102h until T0 + 175h (7h after 168h boundary)
    # Restart worker between Step A, Step B, Step C, and w2_d1
    clock.set(t0 + timedelta(hours=175))
    p_step_a = await _new_worker().run_once(discover=True)
    assert [j.job_type for j in p_step_a] == [AutomationJobType.WEEKLY_CONSILIUM_A]

    p_step_b = await _new_worker().run_once(discover=True)
    assert [j.job_type for j in p_step_b] == [AutomationJobType.WEEKLY_CONSILIUM_B]

    p_step_c = await _new_worker().run_once(discover=True)
    assert [j.job_type for j in p_step_c] == [AutomationJobType.WEEKLY_CONSILIUM_C]

    p_w2_d1 = await _new_worker().run_once(discover=True)
    assert [j.job_type for j in p_w2_d1] == [AutomationJobType.DAILY_PLANNED_QUESTION]
    assert p_w2_d1[0].result_metadata["calendar_week"] == 2
    assert p_w2_d1[0].result_metadata["calendar_day"] == 1

    # Further restarts at T0 + 175h execute 0 jobs and 0 Gemini calls
    calls_after_recovery = len(calls)
    assert await _new_worker().run_once(discover=True) == []
    assert len(calls) == calls_after_recovery

    with SessionFactory() as session:
        w_svc = WeeklyConsiliumService(db=session, gateway=gw, now_provider=clock.now)
        assert w_svc.find_schedule_anchor_timestamp(cycle_id) == t0
        _, _, next_boundary = w_svc.get_authoritative_calendar_schedule(cycle_id, as_of=clock.now())
        assert next_boundary == t0 + timedelta(hours=336)

    engine.dispose()


# ==============================================================================
# 4. SCENARIO H: MULTI-WORKER PARALLEL EXECUTION PROTECTION
# ==============================================================================


@pytest.mark.anyio
async def test_c3e_h_04_scenario_h_parallel_workers_no_duplicate_weekly_or_daily(tmp_path: Path):
    """
    Scenario H:
    Two concurrent ClinicalAutomationWorker instances run simultaneously via asyncio.gather
    at the weekly boundary (T0 + 168h) across Step A, Step B, Step C, and Week 2 Day 1 daily question.
    Verifies SQLite BEGIN IMMEDIATE job lease fencing prevents duplicate execution and duplicate AI calls.
    """
    db_file = tmp_path / "c3e_h_concurrency.db"
    engine, SessionFactory = _create_isolated_sqlite(db_file)
    t0 = datetime(2026, 11, 1, 9, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    gw = _build_autonomous_mock_gateway(calls)

    patient_id = "pat_c3eh_h"
    cycle_id = "cyc_c3eh_h"

    with SessionFactory() as session:
        _seed_completed_primary_cycle(session, patient_id=patient_id, cycle_id=cycle_id, t0=t0)

    worker_1 = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
        enable_automatic_weekly=True,
    )
    worker_2 = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
        enable_automatic_weekly=True,
    )

    # Parallel post_primary_init at T0
    r1, r2 = await asyncio.gather(
        worker_1.run_once(discover=True),
        worker_2.run_once(discover=True),
    )
    assert len(r1) + len(r2) == 1

    # Parallel first_planned_question at T0 + 30s
    clock.set(t0 + timedelta(seconds=30))
    r3, r4 = await asyncio.gather(
        worker_1.run_once(discover=True),
        worker_2.run_once(discover=True),
    )
    assert len(r3) + len(r4) == 1

    # Answer Day 1 question at T0 + 1h
    clock.set(t0 + timedelta(hours=1))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ Д1"),
        )

    # Parallel execution at T0 + 168h across Step A -> Step B -> Step C -> w2_d1
    clock.set(t0 + timedelta(hours=168))
    for _ in range(5):
        await asyncio.gather(
            worker_1.run_once(discover=True),
            worker_2.run_once(discover=True),
        )

    assert sum(1 for c in calls if c["step"] == "weekly_step_a_flash") == 1
    assert sum(1 for c in calls if c["step"] == "weekly_step_a_pro") == 1
    assert sum(1 for c in calls if c["step"] == "athena_weekly_plan" and c["week"] == 2) == 1
    assert sum(1 for c in calls if c["step"] == "weekly_step_c_wrapup") == 1
    assert sum(1 for c in calls if c["step"] == "athena_daily_planned_question") == 1

    engine.dispose()


# ==============================================================================
# 5. SCENARIO I: WEEKLY ANALYSIS ERROR HANDLING & SAFE RETRY RECOVERY
# ==============================================================================


@pytest.mark.anyio
async def test_c3e_h_05_scenario_i_weekly_failure_no_fake_strategy_and_clean_retry(tmp_path: Path):
    """
    Scenario I:
    - When Weekly Consilium Step A fails transiently at T0 + 168h (Gemini 503):
      * System does NOT create a fake medical strategy or publish a partial weekly report.
      * Step B and Step C are NOT enqueued prematurely.
      * Job status transitions to RETRYABLE_FAILURE with recorded error metadata.
    - After backoff (+5m), worker retries Step A -> succeeds -> enqueues Step B.
    - When Step B fails transiently once (Gemini 503):
      * Step A is NOT re-executed.
      * Job status transitions to RETRYABLE_FAILURE.
    - After backoff (+5m), worker retries Step B -> succeeds (creates Week 2 plan) -> chains Step C -> w2_d1.
    """
    db_file = tmp_path / "c3e_h_error_recovery.db"
    engine, SessionFactory = _create_isolated_sqlite(db_file)
    t0 = datetime(2026, 11, 1, 9, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    gw = _build_autonomous_mock_gateway(
        calls,
        fail_weekly_step_a_once=True,
        fail_weekly_step_b_once=True,
    )

    patient_id = "pat_c3eh_i"
    cycle_id = "cyc_c3eh_i"

    with SessionFactory() as session:
        _seed_completed_primary_cycle(session, patient_id=patient_id, cycle_id=cycle_id, t0=t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
        enable_automatic_weekly=True,
    )

    # Complete post_primary_init + Day 1 question + Day 1 answer
    await worker.run_once(discover=True)
    clock.set(t0 + timedelta(seconds=30))
    await worker.run_once(discover=True)
    clock.set(t0 + timedelta(hours=1))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ Д1"),
        )

    # At T0 + 168h: Step A fails on Pro call -> RETRYABLE_FAILURE
    clock.set(t0 + timedelta(hours=168))
    p_fail_a = await worker.run_once(discover=True)
    assert len(p_fail_a) == 1
    assert p_fail_a[0].job_type == AutomationJobType.WEEKLY_CONSILIUM_A
    assert p_fail_a[0].status == AutomationJobStatus.RETRYABLE_FAILURE
    assert p_fail_a[0].last_error is not None

    with SessionFactory() as session:
        w_svc = WeeklyConsiliumService(db=session, gateway=gw, now_provider=clock.now)
        assert not w_svc.is_weekly_consilium_completed(cycle_id, sprint_number=1)
        r_repo = ModelReportRepository(session)
        # No fake athena_active_strategy was created
        assert r_repo.list_server_only(cycle_id=cycle_id, report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE) == []
        auto_svc = ClinicalAutomationService(db=session, gateway=gw, now_provider=clock.now)
        assert auto_svc.get_job(cycle_id, AutomationJobType.WEEKLY_CONSILIUM_B, f"weekly_consilium_step_b_{cycle_id}_w1") is None

    # Advance past backoff (+5 minutes) -> Step A retry succeeds
    clock.advance(minutes=5)
    p_ok_a = await worker.run_once(discover=True)
    assert len(p_ok_a) == 1
    assert p_ok_a[0].job_type == AutomationJobType.WEEKLY_CONSILIUM_A
    assert p_ok_a[0].status == AutomationJobStatus.COMPLETED

    # Next tick: Step B fails once -> RETRYABLE_FAILURE (Step A is NOT re-run)
    p_fail_b = await worker.run_once(discover=True)
    assert len(p_fail_b) == 1
    assert p_fail_b[0].job_type == AutomationJobType.WEEKLY_CONSILIUM_B
    assert p_fail_b[0].status == AutomationJobStatus.RETRYABLE_FAILURE

    # Advance past backoff (+5 minutes) -> Step B retry succeeds -> Step C succeeds -> w2_d1 succeeds
    clock.advance(minutes=5)
    p_ok_b = await worker.run_once(discover=True)
    assert [j.job_type for j in p_ok_b] == [AutomationJobType.WEEKLY_CONSILIUM_B]
    assert p_ok_b[0].status == AutomationJobStatus.COMPLETED

    p_ok_c = await worker.run_once(discover=True)
    assert [j.job_type for j in p_ok_c] == [AutomationJobType.WEEKLY_CONSILIUM_C]
    assert p_ok_c[0].status == AutomationJobStatus.COMPLETED

    p_ok_d1 = await worker.run_once(discover=True)
    assert [j.job_type for j in p_ok_d1] == [AutomationJobType.DAILY_PLANNED_QUESTION]
    assert p_ok_d1[0].status == AutomationJobStatus.COMPLETED
    assert p_ok_d1[0].result_metadata["calendar_week"] == 2
    assert p_ok_d1[0].result_metadata["calendar_day"] == 1

    # Confirm Step A Pro succeeded strictly once after 1 failed attempt
    assert sum(1 for c in calls if c["step"] == "weekly_step_a_pro_failed") == 1
    assert sum(1 for c in calls if c["step"] == "weekly_step_a_pro") == 1

    engine.dispose()


# ==============================================================================
# 6. SCENARIO J: STRICT ISOLATION BETWEEN TWO PATIENTS AND CYCLES
# ==============================================================================


@pytest.mark.anyio
async def test_c3e_h_06_scenario_j_two_patients_and_cycles_strict_isolation(tmp_path: Path):
    """
    Scenario J:
    Two patients (`pat_alpha` with `cyc_alpha_active` + `cyc_alpha_closed`, and `pat_beta`
    with `cyc_beta_active`) execute concurrently through Week 1 -> Automatic Weekly Consilium 1
    -> Week 2 goals & daily questions.
    Verifies zero cross-patient or cross-cycle leakage of contexts, plans, goals, questions,
    chat messages, or automation jobs.
    """
    db_file = tmp_path / "c3e_h_isolation.db"
    engine, SessionFactory = _create_isolated_sqlite(db_file)
    t0 = datetime(2026, 11, 1, 9, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    gw = _build_autonomous_mock_gateway(calls)

    with SessionFactory() as session:
        _seed_completed_primary_cycle(
            session, patient_id="pat_alpha", cycle_id="cyc_alpha_active", t0=t0
        )
        session.add(
            MedicalCycle(
                cycle_id="cyc_alpha_closed",
                patient_id="pat_alpha",
                status="closed",
                created_at=t0 - timedelta(days=30),
            )
        )
        session.commit()
        _seed_completed_primary_cycle(
            session, patient_id="pat_beta", cycle_id="cyc_beta_active", t0=t0
        )

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
        enable_automatic_weekly=True,
    )

    # T0: post_primary_init for both active cycles
    await worker.run_once(discover=True)
    # T0 + 30s: first_planned_question for both active cycles
    clock.set(t0 + timedelta(seconds=30))
    await worker.run_once(discover=True)

    # Only pat_alpha answers Day 1 question; pat_beta leaves Day 1 question unanswered!
    clock.set(t0 + timedelta(hours=2))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_alpha",
            cycle_id="cyc_alpha_active",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ Альфа Д1"),
        )

    # At Day 2 (T0 + 25h): pat_alpha gets Day 2 question, while pat_beta is blocked by its own unanswered Day 1 question
    clock.set(t0 + timedelta(hours=25))
    p_d2 = await worker.run_once(discover=True)
    assert len(p_d2) == 1
    assert p_d2[0].cycle_id == "cyc_alpha_active"
    assert p_d2[0].patient_id == "pat_alpha"

    # Answer pat_alpha Day 2 and pat_beta Day 1
    clock.set(t0 + timedelta(hours=26))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_alpha",
            cycle_id="cyc_alpha_active",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ Альфа Д2"),
        )
        await chat_svc.handle_turn(
            patient_id="pat_beta",
            cycle_id="cyc_beta_active",
            request=AthenaChatRequest(event_type="routine_answer", message="Ответ Бета Д1"),
        )

    # At T0 + 168h: both active cycles independently complete Automatic Weekly Consilium 1 -> Week 2 goals -> w2_d1
    clock.set(t0 + timedelta(hours=168))
    for _ in range(6):
        await worker.run_once(discover=True)

    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(db=session, gateway=gw, now_provider=clock.now)
        assert auto_svc.list_jobs(cycle_id="cyc_alpha_closed") == []

        plan_svc = AthenaWeeklyPlanService(db=session, gateway=gw, now_provider=clock.now)
        for pid, cid in (("pat_alpha", "cyc_alpha_active"), ("pat_beta", "cyc_beta_active")):
            p_w1 = plan_svc.get_active_weekly_plan(cid, week_number=1)
            p_w2 = plan_svc.get_active_weekly_plan(cid, week_number=2)
            assert p_w1 is not None and p_w1.cycle_id == cid
            assert p_w2 is not None and p_w2.cycle_id == cid
            assert all(cid in g.title for g in p_w2.goals)

            chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
            active_q = chat_svc.get_active_routine_question(cid)
            assert active_q is not None
            assert active_q["patient_id"] == pid
            assert active_q["cycle_id"] == cid
            assert active_q["sprint_number"] == 2
            assert active_q["sprint_day"] == 1

    engine.dispose()


# ==============================================================================
# 7. C4-A.3: OPERATIONAL METADATA PRIVACY FIX (auto_job_* result_metadata)
# ==============================================================================


@pytest.mark.anyio
async def test_c4a3_07_auto_job_operational_metadata_excludes_medical_text_and_preserves_encrypted_reports(
    tmp_path: Path,
):
    """
    C4-A.3 Part B verification:
    1. _execute_first_planned_question (both normal execution and reused_existing=True branch)
       never stores 'question_text' in unencrypted auto_job_* result_metadata.
    2. _execute_weekly_consilium_c never stores 'reply' in unencrypted auto_job_* result_metadata.
    3. _execute_lab_revision never stores 'summary' in unencrypted auto_job_* result_metadata.
    4. All corresponding clinical records (athena_routine_question_state, athena_chat_history,
       athena_chat_turn, background_lab_revision_report) remain fully intact and encrypted
       at rest via ORM encryption.
    """
    import sqlite3
    from unittest.mock import AsyncMock, MagicMock
    from app.security.encryption import is_encrypted_envelope

    db_file = tmp_path / "c4a3_privacy.db"
    engine, SessionFactory = _create_isolated_sqlite(db_file)
    t0 = datetime(2026, 11, 1, 9, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    calls: List[Dict[str, Any]] = []
    gw = _build_autonomous_mock_gateway(calls)

    patient_id = "pat_c4a3_priv"
    cycle_id = "cyc_c4a3_priv"

    with SessionFactory() as session:
        _seed_completed_primary_cycle(session, patient_id=patient_id, cycle_id=cycle_id, t0=t0)

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
        enable_automatic_weekly=True,
    )

    # 1. Run POST_PRIMARY_INIT at T0 and FIRST_PLANNED_QUESTION at T0 + 30s
    await worker.run_once(discover=True)
    clock.set(t0 + timedelta(seconds=30))
    fpq_jobs = await worker.run_once(discover=True)
    assert len(fpq_jobs) == 1
    assert fpq_jobs[0].job_type == AutomationJobType.FIRST_PLANNED_QUESTION
    assert fpq_jobs[0].status == AutomationJobStatus.COMPLETED
    assert "question_text" not in fpq_jobs[0].result_metadata
    assert fpq_jobs[0].result_metadata.get("question_id") is not None

    # Also test the reused_existing=True branch of _execute_first_planned_question directly
    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(db=session, gateway=gw, now_provider=clock.now)
        reused_meta = await auto_svc._execute_first_planned_question(fpq_jobs[0])
        assert reused_meta["reused_existing"] is True
        assert "question_text" not in reused_meta
        assert reused_meta.get("question_id") is not None

        # Verify actual clinical routine question state & chat history still contain full question_text
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        active_q = chat_svc.get_active_routine_question(cycle_id)
        assert active_q is not None
        assert "Неделя 1, День 1: расскажите, как прошёл ваш сон" in active_q["question_text"]

    # 2. Answer Day 1 question and advance to T0 + 168h -> run Weekly Consilium Step A -> Step B -> Step C
    clock.set(t0 + timedelta(hours=1))
    with SessionFactory() as session:
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(event_type="routine_answer", message="Спал отлично 8 часов"),
        )

    clock.set(t0 + timedelta(hours=168))
    for _ in range(5):
        await worker.run_once(discover=True)

    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(db=session, gateway=gw, now_provider=clock.now)
        all_jobs = auto_svc.list_jobs(cycle_id=cycle_id)
        step_c_jobs = [
            j for j in all_jobs if j.job_type == AutomationJobType.WEEKLY_CONSILIUM_C
        ]
        assert len(step_c_jobs) == 1
        assert step_c_jobs[0].status == AutomationJobStatus.COMPLETED
        assert "reply" not in step_c_jobs[0].result_metadata
        assert step_c_jobs[0].result_metadata.get("message_id") is not None
        assert step_c_jobs[0].result_metadata.get("sprint_number") == 1

        # Verify actual weekly wrap-up message is preserved in chat history
        r_repo = ModelReportRepository(session)
        hist_reports = r_repo.list_server_only(cycle_id=cycle_id, report_type="athena_chat_history")
        assert len(hist_reports) >= 1
        history_msgs = [
            m
            for r in hist_reports
            for m in ((r.content or {}).get("messages") or [])
        ]
        assert any(
            "Консилиум подвёл итоги вашей недели" in str(m.get("text") or "")
            for m in history_msgs
        )

        # 3. Verify _execute_lab_revision excludes 'summary' from result_metadata while clinical report keeps it
        lab_job = auto_svc.enqueue_or_get_job(
            job_type=AutomationJobType.LAB_REVISION,
            patient_id=patient_id,
            cycle_id=cycle_id,
            idempotency_key=f"c4a3_lab_rev_{cycle_id}_v2",
        )
        claimed_lab = auto_svc.claim_job(lab_job.job_id)
        assert claimed_lab is not None and claimed_lab.job_id == lab_job.job_id

        fake_rev_record = MagicMock()
        fake_rev_record.report_id = "rep_lab_rev_c4a3_v1"
        fake_rev_record.evaluated_ledger_version = 2
        fake_rev_record.baseline_ledger_version = 1
        fake_rev_record.completed_at_utc = clock.now().isoformat()
        fake_rev_record.summary = "Конфиденциальное клиническое заключение по ферритину и ТТГ."

        auto_svc.lab_revision_service.execute_lab_revision_consilium = AsyncMock(
            return_value=fake_rev_record
        )
        auto_svc.lab_scheduling_service.complete_revision_task = MagicMock()

        lab_meta = await auto_svc._execute_lab_revision(claimed_lab)
        assert "summary" not in lab_meta
        assert lab_meta["report_id"] == "rep_lab_rev_c4a3_v1"
        assert lab_meta["status"] == "completed"
        completed_lab = auto_svc.complete_job(
            claimed_lab.job_id,
            claimed_lab.lease_owner_id,
            result_metadata=lab_meta,
        )
        assert completed_lab is not None and completed_lab.status == AutomationJobStatus.COMPLETED
        assert "summary" not in (completed_lab.result_metadata or {})

        # Persist a real clinical report and verify raw SQLite inspection
        r_repo = ModelReportRepository(session)
        r_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type="background_lab_revision_report",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"summary": fake_rev_record.summary},
            commit=True,
        )

    # 4. Raw SQLite inspection: zero auto_job_* rows contain 'question_text', 'reply', 'summary', or clinical text;
    # all clinical model_reports are encrypted AEAD envelopes when encryption is active
    raw_conn = sqlite3.connect(str(db_file))
    try:
        rows = raw_conn.execute(
            "SELECT report_type, content FROM model_reports WHERE cycle_id = ?",
            (cycle_id,),
        ).fetchall()
        assert len(rows) > 0
        for rtype, raw_content in rows:
            parsed = json.loads(raw_content) if isinstance(raw_content, str) else raw_content
            if rtype.startswith("auto_job_"):
                assert not is_encrypted_envelope(parsed)
                rmeta = parsed.get("result_metadata") or {}
                assert "question_text" not in rmeta
                assert "reply" not in rmeta
                assert "summary" not in rmeta
                raw_str = json.dumps(parsed, ensure_ascii=False)
                assert "расскажите, как прошёл ваш сон" not in raw_str
                assert "Консилиум подвёл итоги вашей недели" not in raw_str
                assert "Конфиденциальное клиническое заключение по ферритину" not in raw_str
            else:
                if settings.require_data_encryption:
                    assert is_encrypted_envelope(parsed), f"Clinical report {rtype} must be encrypted at rest"
    finally:
        raw_conn.close()
        engine.dispose()

