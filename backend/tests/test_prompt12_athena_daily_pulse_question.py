"""
P-12 — Athena Daily Pulse: Active Goal Question (Days 2-7 & Week 2+ / NEO):
Targeted Mock & Integration Verification Suite.

Verifies:
1. Exact approved English production prompt, all 7 parameters, English empty-facts fallback,
   12-field [CLINICAL_REPORT] validation (+ P-08 referral fields compatibility), JSON escaping
   of dynamic values, and zero side effects on sibling prompts (P-08, P-10, P-11, P-13, P-14, P-41).
2. Continuity across P-11 -> P-14 -> P-12 (Day 2) -> P-14 -> P-12 (Day 3 unanswered revisit):
   - Prior Athena questions and user replies preserved in live Gemini `contents`.
   - Updated active goal & `known_facts` from P-09/P-14 propagated into P-12.
   - Complete active questionnaire delivered strictly ONCE via `contents[-1]["parts"][1]`
     (ATHENA-CONTEXT-01), zero duplication, zero synthetic turns, unchanged P-08 + Argon +
     Consolidated/Lifetime memory + M1 in `systemInstruction`.
   - Runtime routing: `gemini-4-hydrogen`, Thinking `LOW`, `ATHENA_GREETING`, `16384`,
     `text/plain`, API default temperature.
   - `athena_routine_question` registered as `unanswered` linked to `goal_id`, zero user quota
     consumption, proactive NOTIF-01 notification emitted, clean `[CLINICAL_REPORT]` stripping,
     idempotent daily_pulse replay, and intact Emergency escalation.
3. Preserved fallbacks: `P-13` when all weekly goals are completed (questionnaire excluded) and
   `P-15` when no weekly plan exists.
4. Week 2+ and NEO Cycle 2+ support with strict cycle isolation and preserved accumulated memory.

Real Gemini generation calls: strictly 0 (httpx.MockTransport only).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaGoalItem,
    AthenaGoalStatus,
    AthenaWeeklyPlanRecord,
)
from app.schemas.consilium import AthenaClinicalLogEntry
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import (
    ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    AthenaChatService,
)
from app.services.athena_weekly_plan_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
)
from app.services.consilium_prompts import (
    build_athena_daily_pulse_all_completed_prompt,
    build_athena_daily_pulse_question_prompt,
    build_athena_first_question_prompt,
    build_athena_initial_greeting_prompt,
    build_athena_neo_greeting_prompt,
    build_athena_routine_answer_progression_prompt,
    build_athena_system_prompt,
)
from app.services.gemini_gateway import GeminiClinicalTask, GeminiGateway, GeminiModelRole
from app.services.questionnaire_context_service import RAW_USER_ANAMNESIS_REPORT_TYPE
from app.services.weekly_consilium_service import (
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CLINICAL_LOG_REPORT_TYPE,
)


def _gemini_text_envelope(text: str) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": text}],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 1400,
            "candidatesTokenCount": 180,
            "thoughtsTokenCount": 60,
            "totalTokenCount": 1640,
        },
    }


@pytest.fixture
def db_session(tmp_path):
    db_file = tmp_path / "p12_test.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_cycle_for_p12(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
    sprint_number: int = 1,
    is_neo: bool = False,
    include_plan: bool = True,
    goals: Optional[List[AthenaGoalItem]] = None,
    questionnaire_answers: Optional[Dict[str, Any]] = None,
    include_memories: bool = True,
) -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active", created_at=now_dt))
    db.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            started_at=now_dt,
            created_at=now_dt,
        )
    )
    db.flush()
    db.add(
        WeeklySprint(
            sprint_id=f"sprint_{cycle_id}_w{sprint_number}",
            cycle_id=cycle_id,
            sprint_number=sprint_number,
            status="active",
            started_at=now_dt,
        )
    )

    if questionnaire_answers is not None:
        db.add(
            ModelReport(
                report_id=f"rep_{cycle_id}_raw_anamnesis_v1",
                cycle_id=cycle_id,
                model="patient-intake-form",
                report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={"answers": questionnaire_answers},
                created_at=now_dt,
            )
        )

    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_m1_v1",
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type="preparatory_anamnesis_m1",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "user_view": {"summary": f"M1_SUMMARY_{cycle_id}: Preventive baseline."},
                "system_logic": {"cardiovascular": {"data": "Resting HR ~60 bpm."}},
            },
            created_at=now_dt,
        )
    )

    if include_memories:
        db.add(
            ModelReport(
                report_id=f"rep_{cycle_id}_weekly_mem_v1",
                cycle_id=cycle_id,
                model="gemini-4-hydrogen",
                report_type="athena_consolidated_memory",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "schema_version": "1.0.0",
                    "cycle_id": cycle_id,
                    "patient_id": patient_id,
                    "archived_sprint_id": f"sprint_{cycle_id}_w1",
                    "archived_week_number": 1,
                    "memory_version": 1,
                    "coverage_start_utc": (now_dt - timedelta(days=7)).isoformat(),
                    "coverage_end_utc": now_dt.isoformat(),
                    "sprint_window_start_utc": (now_dt - timedelta(days=7)).isoformat(),
                    "sprint_window_end_utc": now_dt.isoformat(),
                    "created_at_utc": now_dt.isoformat(),
                    "archived_standard_message_count": 4,
                    "memory": {
                        "patient_reported_significant_facts": [
                            {
                                "fact_id": f"fact_{cycle_id}_walks",
                                "statement": f"WEEKLY_MEM_{cycle_id}: Prefers evening walks",
                                "attribution": "patient_statement",
                                "status": "active",
                                "first_seen_date_utc": "2026-12-03",
                                "last_updated_date_utc": "2026-12-09",
                                "source_message_ids": ["msg_1"],
                                "change_note": None,
                            }
                        ],
                        "preferences_and_communication_patterns": [],
                        "reported_symptoms_and_concerns": [],
                        "significant_changes": [],
                        "commitments_and_agreements": [],
                        "unresolved_discussions": [],
                        "relevant_emergency_conversations": [],
                        "contradictions_and_uncertainty": [],
                    },
                },
                created_at=now_dt,
            )
        )
        db.add(
            ModelReport(
                report_id=f"rep_{cycle_id}_lifetime_mem_v1",
                cycle_id=cycle_id,
                model="gemini-4-hydrogen",
                report_type="athena_lifetime_memory",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "schema_version": "1.0.0",
                    "patient_id": patient_id,
                    "source_cycle_id": "cyc_p12_neo_prior",
                    "target_cycle_id": cycle_id,
                    "lifetime_memory_version": 1,
                    "created_at_utc": now_dt.isoformat(),
                    "lifetime_memory": {
                        "enduring_personal_and_lifestyle_facts": [
                            {
                                "lifetime_fact_id": f"life_{cycle_id}_nonsmoker",
                                "statement": f"LIFETIME_MEM_{cycle_id}: Non-smoker long-term",
                                "attribution": "patient_statement",
                                "persistence_class": "enduring_personal_fact",
                                "still_active_expectation": "enduring_trait_or_preference",
                                "source_cycle_id": "cyc_p12_neo_prior",
                                "source_cycle_period_utc": "2026-10-01 to 2026-11-01",
                                "fact_mention_period_utc": "2026-10-12",
                                "source_fact_ids": ["f1"],
                                "source_message_ids": ["m1"],
                                "historical_note": None,
                            }
                        ],
                        "communication_preferences_and_style": [],
                        "long_term_habits_and_trajectories": [],
                        "historical_health_and_emergency_context": [],
                        "open_personal_questions_for_future_cycles": [],
                        "excluded_transient_cycle_items": [],
                    },
                },
                created_at=now_dt,
            )
        )

    chief_content: Dict[str, Any] = {
        "pro_general_shelf": f"ARGON_STRATEGY_{cycle_id}: Personalized daily observation of sleep and daytime hydration.",
        "pro_training_shelf": "Internal chief background.",
        "vitals_thresholds": {
            "min_pessimum_bpm": 48,
            "max_pessimum_bpm": 115,
            "max_spike_delta_bpm": 25,
            "clinical_rationale": "Individual thresholds.",
        },
    }
    if is_neo:
        chief_content["is_neo_reassessment"] = True
        chief_content["source_consilium"] = "neo_consilium"
        db.add(
            ModelReport(
                report_id=f"rep_{cycle_id}_neo_lineage_v1",
                cycle_id=cycle_id,
                model="aegis-neo-orchestrator",
                report_type="neo_cycle_lineage",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={"source_cycle_id": "cyc_p12_neo_prior", "target_cycle_id": cycle_id},
                created_at=now_dt,
            )
        )

    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_chief_v1",
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content=chief_content,
            created_at=now_dt,
        )
    )
    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_strat_v1",
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "active_strategy_text": f"ARGON_STRATEGY_{cycle_id}: Personalized daily observation of sleep and daytime hydration.",
                "clinical_background_text": "Internal chief background.",
                "deputy_synthesis_text": "Deputy synthesis.",
                "strategy_version": 1,
                "source_consilium": "neo_consilium" if is_neo else "primary_consilium",
                "strategy_status": "active",
                "source_report_id": f"rep_{cycle_id}_chief_v1",
            },
            created_at=now_dt,
        )
    )
    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_overall_v1",
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING.value,
            version=1,
            content={
                "title": "Health Summary",
                "summary": "Assessment complete.",
                "highlights": ["Balanced baseline"],
            },
            created_at=now_dt,
        )
    )

    if include_plan:
        plan_goals = goals or [
            AthenaGoalItem(
                goal_id="goal_1",
                title="Evening sleep consistency",
                clinical_rationale="Observe bedtime timing and morning freshness.",
                priority=1,
                known_facts=["Non-smoker", "Drinks coffee only before noon"],
                target_clarification="Typical bedtime consistency and morning energy.",
                sufficiency_criteria="User shares bedtime pattern and morning feel.",
                status=AthenaGoalStatus.ACTIVE,
                questions_asked_count=0,
            ),
            AthenaGoalItem(
                goal_id="goal_2",
                title="Daytime hydration rhythm",
                clinical_rationale="Evaluate steady water intake across work hours.",
                priority=2,
                known_facts=["Works at a desk", "No kidney conditions reported"],
                target_clarification="Whether afternoon hydration drops during busy workdays.",
                sufficiency_criteria="User describes typical afternoon fluid intake.",
                status=AthenaGoalStatus.ACTIVE,
                questions_asked_count=0,
            ),
        ]
        plan = AthenaWeeklyPlanRecord(
            plan_id=f"plan_{cycle_id}_w{sprint_number}",
            cycle_id=cycle_id,
            week_number=sprint_number,
            created_at_utc=now_dt.isoformat(),
            summary_for_curator="Weekly personalized observation plan.",
            goals=plan_goals,
            status="active",
        )
        db.add(
            ModelReport(
                report_id=f"rep_{cycle_id}_plan_w{sprint_number}_v1",
                cycle_id=cycle_id,
                model="gemini-4-hydrogen",
                report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=plan.model_dump(mode="json"),
                created_at=now_dt,
            )
        )
    db.commit()


# ==============================================================================
# 1. APPROVED ENGLISH PROMPT, 7 PARAMETERS, JSON ESCAPING & SIBLING ISOLATION
# ==============================================================================


def test_p12_approved_prompt_text_parameters_json_escaping_and_isolation():
    sprint_day = 3
    goal_id = "goal_2"
    goal_title = "Daytime hydration rhythm"
    target_clarification = "Whether afternoon hydration drops during busy workdays"
    clinical_rationale = "Evaluate steady fluid intake across work hours"
    known_facts = ["Works at a desk", "Drinks coffee before noon"]
    pro_strategy_focus = "Personalized observation of sleep and daytime hydration"

    prompt = build_athena_daily_pulse_question_prompt(
        sprint_day=sprint_day,
        goal_id=goal_id,
        goal_title=goal_title,
        target_clarification=target_clarification,
        clinical_rationale=clinical_rationale,
        known_facts=known_facts,
        pro_strategy_focus=pro_strategy_focus,
    )

    expected_prefix = f"""Service pulse: A NEW DAY HAS COME (ROUTINE MODE). Current sprint day: {sprint_day} of 7.

A new day of observation has begun. Continue the user's personalized health accompaniment and formulate today's planned question based on the current active goal of the weekly plan.

CURRENT ACTIVE OBSERVATION GOAL:

- Goal ID: {goal_id}
- Goal title: {goal_title}
- Target clarification: {target_clarification}
- Clinical rationale: {clinical_rationale}
- Known facts: Works at a desk, Drinks coffee before noon
- Current medical strategy focus: {pro_strategy_focus}

INSTRUCTIONS:

1. Greet the user warmly and naturally. Avoid repetitive greetings and formulaic opening phrases.

2. Before formulating today's question, review Athena's previous questions and the user's responses. Identify what is already known about the current active goal and what information is still missing. Continue from the current level of understanding rather than restarting the observation process.

3. Formulate exactly one specific, clear, and considerate question directed toward the current active goal.

4. Base your question on the available anamnesis, established facts, objective health data, previous answers, and conversation history.

5. When appropriate, naturally connect your question to previously provided information, earlier conversations, or documented changes. Briefly explain why the question is relevant without making the interaction feel like a medical questionnaire.

6. Do not ask for information the user has already provided. Revisit an established topic only to clarify uncertainty, assess changes over time, or obtain new meaningful information. Give precedence to more recent reliable information when it conflicts with earlier questionnaire answers.

7. If the user did not answer a previous question, do not criticize, pressure, or assume an answer. Revisit the unanswered topic naturally if it remains relevant to the current goal.

8. Do not attempt to resolve the entire observation goal in a single question. Respect the long-term nature of health accompaniment.

9. Communicate naturally, warmly, and without medical jargon. Offer 2–3 convenient response options when helpful.

10. Do not assume or invent symptoms, illnesses, habits, or changes in the user's condition. Do not use physician titles or make diagnoses.

Write your message in English.

At the end of your response, generate the hidden [CLINICAL_REPORT] according to the established output contract, with the status set to NORMAL."""

    assert prompt.startswith(expected_prefix)
    # Zero legacy Russian instructions or templates
    assert "Вы — Афина" not in prompt
    assert "ТЕКУЩАЯ АКТИВНАЯ ЦЕЛЬ" not in prompt
    assert "нет подтверждённых фактов" not in prompt
    assert "Задан ежедневный плановый вопрос" not in prompt

    # 12-field [CLINICAL_REPORT] validates strictly against AthenaClinicalLogEntry (extra="forbid")
    m = re.search(r"\[CLINICAL_REPORT\]\s*(\{[\s\S]*?\})\s*\[/CLINICAL_REPORT\]", prompt)
    assert m is not None
    parsed = json.loads(m.group(1))
    assert parsed == {
        "status": "NORMAL",
        "symptoms_mentioned": [],
        "subjective_wellbeing_score": None,
        "adherence_to_plan": "UNKNOWN",
        "red_flags": False,
        "emergency_transition_required": False,
        "symptom_temporality": "none",
        "emergency_reason": None,
        "message_intents": [],
        "answers_pending_question": False,
        "has_independent_question": False,
        "summary_for_master": f"Daily planned question asked (day {sprint_day}) for goal {goal_id}: {goal_title}",
    }
    validated = AthenaClinicalLogEntry.model_validate(parsed)
    assert validated.status == "NORMAL"
    assert validated.red_flags is False
    assert validated.emergency_transition_required is False

    # Compatible with optional P-08 active-referral fields when present
    with_ref = dict(parsed)
    with_ref["referral_visit_event"] = "NONE"
    with_ref["referral_visit_context_note"] = None
    assert AthenaClinicalLogEntry.model_validate(with_ref).referral_visit_event == "NONE"

    # Empty known_facts uses English fallback
    prompt_empty = build_athena_daily_pulse_question_prompt(
        sprint_day=2,
        goal_id=goal_id,
        goal_title=goal_title,
        target_clarification=target_clarification,
        clinical_rationale=clinical_rationale,
        known_facts=[],
        pro_strategy_focus=pro_strategy_focus,
    )
    assert "- Known facts: No confirmed facts yet" in prompt_empty
    assert "нет подтверждённых фактов" not in prompt_empty

    # JSON escaping of quotes, backslashes, and newlines in dynamic goal_id / goal_title
    tricky_id = 'goal_"2"\\beta'
    tricky_title = 'Afternoon "hydration"\n& desk \\ rhythm'
    prompt_tricky = build_athena_daily_pulse_question_prompt(
        sprint_day=4,
        goal_id=tricky_id,
        goal_title=tricky_title,
        target_clarification=target_clarification,
        clinical_rationale=clinical_rationale,
        known_facts=known_facts,
        pro_strategy_focus=pro_strategy_focus,
    )
    m_tricky = re.search(r"\[CLINICAL_REPORT\]\s*(\{[\s\S]*?\})\s*\[/CLINICAL_REPORT\]", prompt_tricky)
    assert m_tricky is not None
    parsed_tricky = json.loads(m_tricky.group(1))
    assert parsed_tricky["summary_for_master"] == f"Daily planned question asked (day 4) for goal {tricky_id}: {tricky_title}"
    AthenaClinicalLogEntry.model_validate(parsed_tricky)

    # Gateway fallback task inference preserves ATHENA_GREETING -> Hydrogen LOW
    inferred = GeminiGateway.infer_clinical_task(
        model=GeminiModelRole.FLASH,
        contents=[{"role": "user", "parts": [{"text": prompt}]}],
        system_instruction=build_athena_system_prompt("Strategy"),
    )
    assert inferred == GeminiClinicalTask.ATHENA_GREETING

    # Sibling prompts P-08, P-10, P-11, P-13, P-14, P-41 remain untouched
    assert "HIDDEN CLINICAL REPORTING RULE (MANDATORY):" in build_athena_system_prompt("Strategy")
    assert "Service pulse: INITIAL INTRODUCTION (T0)." in build_athena_initial_greeting_prompt()
    assert "Service pulse: FIRST PLANNED QUESTION (T0 + 30 SECONDS)." in build_athena_first_question_prompt(
        goal_title="G",
        target_clarification="T",
        clinical_rationale="R",
        known_facts=["F"],
        pro_strategy_focus="S",
        goal_id="goal_1",
    )
    assert "DAILY PULSE (ALL WEEKLY GOALS COMPLETED)" in build_athena_daily_pulse_all_completed_prompt(
        cycle_id="cyc_1", sprint_day=2
    )
    assert "The user has replied to a planned observation question:" in build_athena_routine_answer_progression_prompt(
        patient_answer="Ok",
        goal_id="goal_1",
        goal_title="G",
        target_clarification="T",
        clinical_rationale="R",
        sufficiency_criteria="S",
        known_facts=["F"],
        questions_asked_for_goal=1,
        questions_asked_today=1,
        daily_budget_remaining=2,
    )
    assert "NEO REASSESSMENT INTRODUCTION (T0)" in build_athena_neo_greeting_prompt()


# ==============================================================================
# 2. END-TO-END CONTINUITY: P-11 -> P-14 -> P-12 (DAY 2) -> UNANSWERED DAY 3 -> P-14 -> EMERGENCY
# ==============================================================================


@pytest.mark.anyio
async def test_p12_continuity_context_runtime_unanswered_p14_notifications_and_emergency(
    db_session: Session,
    monkeypatch,
):
    day1_dt = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p12_e2e"
    cycle_id = "cyc_p12_e2e"

    _seed_cycle_for_p12(
        db_session,
        patient_id=patient_id,
        cycle_id=cycle_id,
        now_dt=day1_dt,
        questionnaire_answers={
            "age": 33,
            "biological_sex": "Female",
            "height": 168,
            "weight": 62,
            "nicotine_status": "Never",
            "chronic_diseases": ["None"],
            "work_style": "Remote desk work",
            "user_text_hydration_note": "Often forgets water after 2 PM <keep safe>",
            "anamnesis_last_page": 16,
        },
    )

    emitted_notifs: List[Dict[str, Any]] = []
    from app.services.user_notification_service import UserNotificationService

    def _capture_notif(self, *, patient_id: str, cycle_id: str, chat_id: str, message_id: str):
        emitted_notifs.append(
            {
                "patient_id": patient_id,
                "cycle_id": cycle_id,
                "chat_id": chat_id,
                "message_id": message_id,
            }
        )
        return None

    monkeypatch.setattr(UserNotificationService, "emit_athena_proactive_message", _capture_notif)

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = ((body.get("systemInstruction") or {}).get("parts") or [{}])[0].get("text") or ""
        contents = body.get("contents") or []
        last_parts = contents[-1].get("parts") or []
        last_user_text = last_parts[0].get("text") or ""
        recorded_http.append(
            {
                "path": request.url.path,
                "system_instruction": sys_text,
                "contents": contents,
                "last_parts": last_parts,
                "last_user_text": last_user_text,
                "generation_config": dict(body.get("generationConfig") or {}),
            }
        )

        if "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "DAY1_P11_QUESTION: How consistent has your bedtime felt this past week?\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"none","emergency_reason":null,"message_intents":[],'
                    '"answers_pending_question":false,"has_independent_question":false,'
                    '"summary_for_master":"First planned question asked for goal goal_1: Evening sleep consistency"}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "The user has replied to a planned observation question:" in last_user_text and "goal_1" in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Thanks for sharing — going to bed around 11 PM with good morning energy is great to note.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                    '"adherence_to_plan":"HIGH","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"none","emergency_reason":null,"message_intents":["routine_answer"],'
                    '"answers_pending_question":true,"has_independent_question":false,'
                    '"summary_for_master":"Goal 1 sleep consistency confirmed."}\n'
                    "[/CLINICAL_REPORT]\n"
                    "[GOAL_PROGRESSION]\n"
                    '{"goal_id":"goal_1","is_sufficient":true,"decision":"completed",'
                    '"reasoning":"Bedtime and morning energy clarified.","unresolved_points":[],'
                    '"next_action":"conclude_day","clarifying_question":null}\n'
                    "[/GOAL_PROGRESSION]"
                ),
            )
        if "A NEW DAY HAS COME (ROUTINE MODE). Current sprint day: 2 of 7." in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Good morning! DAY2_P12_QUESTION: Since you work at a desk and mentioned sometimes forgetting water after 2 PM, how has your afternoon hydration been?\n"
                    "1. Steady throughout the afternoon\n"
                    "2. Drops during busy meetings\n"
                    "3. Mostly catch up in the evening\n\n"
                    "[CLINICAL_REPORT]\n"
                    "{\n"
                    '  "status": "NORMAL",\n'
                    '  "symptoms_mentioned": [],\n'
                    '  "subjective_wellbeing_score": null,\n'
                    '  "adherence_to_plan": "UNKNOWN",\n'
                    '  "red_flags": false,\n'
                    '  "emergency_transition_required": false,\n'
                    '  "symptom_temporality": "none",\n'
                    '  "emergency_reason": null,\n'
                    '  "message_intents": [],\n'
                    '  "answers_pending_question": false,\n'
                    '  "has_independent_question": false,\n'
                    '  "summary_for_master": "Daily planned question asked (day 2) for goal goal_2: Daytime hydration rhythm"\n'
                    "}\n"
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "A NEW DAY HAS COME (ROUTINE MODE). Current sprint day: 3 of 7." in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Hope your day is off to a smooth start! DAY3_P12_REVISIT: Whenever you have a moment, how is your afternoon hydration rhythm feeling this week?\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"none","emergency_reason":null,"message_intents":[],'
                    '"answers_pending_question":false,"has_independent_question":false,'
                    '"summary_for_master":"Daily planned question asked (day 3) for goal goal_2: Daytime hydration rhythm"}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "The user has replied to a planned observation question:" in last_user_text and "goal_2" in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Got it — afternoon meetings make it easy to forget water! We'll check how evening hydration feels tomorrow.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                    '"adherence_to_plan":"HIGH","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"none","emergency_reason":null,"message_intents":["routine_answer"],'
                    '"answers_pending_question":true,"has_independent_question":false,'
                    '"summary_for_master":"Goal 2 afternoon hydration drop noted; goal deferred for follow-up."}\n'
                    "[/CLINICAL_REPORT]\n"
                    "[GOAL_PROGRESSION]\n"
                    '{"goal_id":"goal_2","is_sufficient":false,"decision":"deferred",'
                    '"reasoning":"Need one more follow-up on whether evening catch-up affects sleep.","unresolved_points":["Evening catch-up fluids"],'
                    '"next_action":"conclude_day","clarifying_question":null}\n'
                    "[/GOAL_PROGRESSION]"
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Please sit down right away and contact local emergency services if chest pain continues.\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"CRITICAL","symptoms_mentioned":["acute chest pain","shortness of breath"],'
                '"subjective_wellbeing_score":2,"adherence_to_plan":"UNKNOWN","red_flags":true,'
                '"emergency_transition_required":true,"symptom_temporality":"current_acute",'
                '"emergency_reason":"Acute pressing chest pain with shortness of breath",'
                '"message_intents":["emergency"],"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"Acute chest pain reported; emergency escalated."}\n'
                "[/CLINICAL_REPORT]\n"
                "[EMERGENCY_TRIGGER]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p12",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )

    # Day 1: P-11 asks goal_1 -> user replies -> P-14 completes goal_1
    svc_d1 = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: day1_dt)
    await svc_d1.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="first_planned_question",
            message="",
            idempotency_key="p12_e2e_d1_p11",
        ),
    )
    svc_d1_ans = AthenaChatService(
        db=db_session, gateway=gw, now_provider=lambda: day1_dt + timedelta(minutes=10)
    )
    await svc_d1_ans.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="user_message",
            message="DAY1_USER_REPLY: I usually sleep at 11 PM and wake up refreshed.",
            idempotency_key="p12_e2e_d1_p14",
        ),
    )

    # Day 2: P-12 daily_pulse selects goal_2
    day2_dt = day1_dt + timedelta(days=1)
    svc_d2 = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: day2_dt)
    notifs_before_d2 = len(emitted_notifs)
    d2_resp = await svc_d2.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="daily_pulse",
            sprint_day=2,
            idempotency_key="p12_e2e_d2_dp",
        ),
    )

    assert len(recorded_http) == 3
    d2_call = recorded_http[2]

    # Context checks: P-08 + Argon + Weekly/Lifetime memory in systemInstruction, NEVER <USER_QUESTIONNAIRE_DATA>
    assert "HIDDEN CLINICAL REPORTING RULE (MANDATORY):" in d2_call["system_instruction"]
    assert f"ARGON_STRATEGY_{cycle_id}" in d2_call["system_instruction"]
    assert f"WEEKLY_MEM_{cycle_id}" in d2_call["system_instruction"]
    assert f"LIFETIME_MEM_{cycle_id}" in d2_call["system_instruction"]
    assert "<USER_QUESTIONNAIRE_DATA>" not in d2_call["system_instruction"]

    # Prior Athena P-11 question and Day 1 user reply preserved in Gemini `contents` history
    all_contents_text = "\n".join(
        p.get("text") or ""
        for turn in d2_call["contents"]
        for p in (turn.get("parts") or [])
    )
    assert "DAY1_P11_QUESTION" in all_contents_text
    assert "DAY1_USER_REPLY" in all_contents_text
    assert "Context noted" not in all_contents_text

    # Complete active questionnaire delivered strictly ONCE via contents[-1]["parts"][1]
    assert len(d2_call["last_parts"]) == 2
    p12_prompt_text = d2_call["last_parts"][0]["text"]
    p12_q_part = d2_call["last_parts"][1]["text"]

    assert "Service pulse: A NEW DAY HAS COME (ROUTINE MODE). Current sprint day: 2 of 7." in p12_prompt_text
    assert "Goal ID: goal_2" in p12_prompt_text
    assert "Goal title: Daytime hydration rhythm" in p12_prompt_text
    assert "Known facts: Works at a desk, No kidney conditions reported" in p12_prompt_text
    assert "Write your message in English." in p12_prompt_text
    assert "<USER_QUESTIONNAIRE_DATA>" not in p12_prompt_text

    assert "<USER_QUESTIONNAIRE_DATA>" in p12_q_part
    assert '"work_style":"Remote desk work"' in p12_q_part
    assert "\\u003ckeep safe\\u003e" in p12_q_part
    assert "anamnesis_last_page" not in p12_q_part
    assert all_contents_text.count("<USER_QUESTIONNAIRE_DATA>") == 1

    # Runtime routing: Hydrogen LOW, 16384, text/plain, API default temperature
    assert d2_call["path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
    assert d2_call["generation_config"].get("thinkingConfig") == {"thinkingLevel": "LOW"}
    assert d2_call["generation_config"].get("maxOutputTokens") == 16384
    assert d2_call["generation_config"].get("responseMimeType") != "application/json"
    assert "temperature" not in d2_call["generation_config"]

    # Hidden [CLINICAL_REPORT] stripped from reply & persisted chat history
    assert "[CLINICAL_REPORT]" not in d2_resp.reply
    assert "[/CLINICAL_REPORT]" not in d2_resp.reply
    assert "DAY2_P12_QUESTION" in d2_resp.reply

    # Clinical log persisted with status=NORMAL and neutral fields
    rep_repo = ModelReportRepository(db_session)
    logs = rep_repo.list_server_only(cycle_id=cycle_id, report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE)
    d2_log = logs[0].content or {}
    assert d2_log["status"] == "NORMAL"
    assert d2_log["red_flags"] is False
    assert d2_log["emergency_transition_required"] is False
    assert d2_log["symptom_temporality"] == "none"
    assert "day 2" in d2_log["summary_for_master"].lower()
    assert "goal_2" in d2_log["summary_for_master"]

    # athena_routine_question registered as unanswered linked to goal_2
    active_rq = svc_d2.get_active_routine_question(cycle_id)
    assert active_rq is not None
    assert active_rq["status"] == "unanswered"
    assert active_rq["goal_id"] == "goal_2"
    assert active_rq["source_event_type"] == "daily_pulse"
    assert "[CLINICAL_REPORT]" not in (active_rq.get("question_text") or "")

    # Quota not consumed & NOTIF-01 proactive notification emitted
    assert d2_resp.message_counted is False
    assert d2_resp.daily_messages_used == 0
    assert len(emitted_notifs) == notifs_before_d2 + 1

    # Idempotent replay on Day 2 makes ZERO extra Gemini calls
    d2_replay = await svc_d2.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="daily_pulse",
            sprint_day=2,
            idempotency_key="p12_e2e_d2_dp",
        ),
    )
    assert len(recorded_http) == 3
    assert d2_replay.reply == d2_resp.reply

    # Existing unanswered-question protection: while Day 2 question is unanswered,
    # triggering Day 3 daily_pulse without a patient reply is blocked with HTTP 409 (0 extra Gemini calls)
    day3_dt = day1_dt + timedelta(days=2)
    svc_d3 = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: day3_dt)
    with pytest.raises(HTTPException) as exc_info:
        await svc_d3.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(
                event_type="daily_pulse",
                sprint_day=3,
                idempotency_key="p12_e2e_d3_blocked_unanswered",
            ),
        )
    assert exc_info.value.status_code == 409
    assert len(recorded_http) == 3  # ZERO extra Gemini calls

    # User answers Day 2 P-12 question -> P-14 resolves routine question & extracts new known_fact into goal_2
    svc_d2_ans = AthenaChatService(
        db=db_session, gateway=gw, now_provider=lambda: day2_dt + timedelta(minutes=15)
    )
    p14_resp = await svc_d2_ans.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="user_message",
            message="DAY2_USER_REPLY: My hydration definitely drops during afternoon meetings from 2 to 5 PM.",
            idempotency_key="p12_e2e_d2_p14",
        ),
    )
    assert len(recorded_http) == 4
    assert "The user has replied to a planned observation question:" in recorded_http[3]["last_user_text"]
    assert p14_resp.routine_question_status == "answered"

    # Day 3: Now that Day 2 was answered (and goal_2 remains active with updated known_facts from P-14),
    # Day 3 P-12 receives Day 2 Q&A in contents AND the newly extracted known_fact in Known facts!
    d3_resp = await svc_d3.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="daily_pulse",
            sprint_day=3,
            idempotency_key="p12_e2e_d3_dp",
        ),
    )
    assert len(recorded_http) == 5
    d3_contents_text = "\n".join(
        p.get("text") or ""
        for turn in recorded_http[4]["contents"]
        for p in (turn.get("parts") or [])
    )
    assert "DAY2_P12_QUESTION" in d3_contents_text
    assert "DAY2_USER_REPLY" in d3_contents_text
    assert "Goal ID: goal_2" in recorded_http[4]["last_user_text"]
    assert "Current sprint day: 3 of 7." in recorded_http[4]["last_user_text"]
    assert "Known facts: Works at a desk, No kidney conditions reported" in recorded_http[4]["last_user_text"]
    assert d3_resp.routine_question_status == "unanswered"

    # Emergency escalation remains completely intact after P-12
    svc_d3_emg = AthenaChatService(
        db=db_session, gateway=gw, now_provider=lambda: day3_dt + timedelta(minutes=20)
    )
    emg_resp = await svc_d3_emg.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="user_message",
            message="I suddenly have severe pressing chest pain and shortness of breath right now!",
            idempotency_key="p12_e2e_emg",
        ),
    )
    assert emg_resp.emergency_transition_required is True or emg_resp.emergency_trigger is True


# ==============================================================================
# 3. PRESERVED P-13 & P-15 FALLBACKS ON DAILY_PULSE
# ==============================================================================


@pytest.mark.anyio
async def test_p12_preserves_p13_all_completed_and_p15_no_plan_fallbacks(db_session: Session):
    now_dt = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)

    # Case A: All goals completed -> P-13 (questionnaire excluded)
    _seed_cycle_for_p12(
        db_session,
        patient_id="pat_p12_fb_p13",
        cycle_id="cyc_p12_fb_p13",
        now_dt=now_dt,
        include_plan=True,
        goals=[
            AthenaGoalItem(
                goal_id="goal_done",
                title="Completed goal",
                clinical_rationale="Done",
                priority=1,
                known_facts=["Done"],
                target_clarification="None",
                sufficiency_criteria="Met",
                status=AthenaGoalStatus.COMPLETED,
                questions_asked_count=1,
            )
        ],
        questionnaire_answers={"age": 40, "biological_sex": "Male"},
    )

    # Case B: No weekly plan -> P-15 no-plan daily_pulse fallback (questionnaire included)
    _seed_cycle_for_p12(
        db_session,
        patient_id="pat_p12_fb_p15",
        cycle_id="cyc_p12_fb_p15",
        now_dt=now_dt,
        include_plan=False,
        questionnaire_answers={"age": 42, "biological_sex": "Female", "user_text_fb": "P15_FALLBACK_DATA"},
    )

    recorded_bodies: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_bodies.append(body)
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Checking in with you today!\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                '"adherence_to_plan":"HIGH","red_flags":false,"summary_for_master":"Fallback check-in."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-fb",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    resp_p13 = await svc.handle_turn(
        patient_id="pat_p12_fb_p13",
        cycle_id="cyc_p12_fb_p13",
        request=AthenaChatRequest(event_type="daily_pulse", sprint_day=4, idempotency_key="fb_p13"),
    )
    p13_parts = recorded_bodies[0]["contents"][-1]["parts"]
    assert "DAILY PULSE (ALL WEEKLY GOALS COMPLETED)" in p13_parts[0]["text"]
    assert len(p13_parts) == 1
    assert "<USER_QUESTIONNAIRE_DATA>" not in json.dumps(recorded_bodies[0])
    assert resp_p13.routine_question_status is None

    await svc.handle_turn(
        patient_id="pat_p12_fb_p15",
        cycle_id="cyc_p12_fb_p15",
        request=AthenaChatRequest(event_type="daily_pulse", sprint_day=4, idempotency_key="fb_p15"),
    )
    p15_parts = recorded_bodies[1]["contents"][-1]["parts"]
    assert "Ask exactly one meaningful, personalized question about the user's well-being, lifestyle, activities, or relevant changes in their condition." in p15_parts[0]["text"]
    assert len(p15_parts) == 2
    assert "P15_FALLBACK_DATA" in p15_parts[1]["text"]


# ==============================================================================
# 4. WEEK 2+ AND NEO CYCLE 2+ SUPPORT WITH STRICT CYCLE ISOLATION
# ==============================================================================


@pytest.mark.anyio
async def test_p12_week2_and_neo_cycle2_support_with_cycle_isolation(db_session: Session):
    now_dt = datetime(2026, 12, 10, 11, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p12_neo_w2"
    prior_cycle_id = "cyc_p12_neo_prior"
    neo_cycle_id = "cyc_p12_neo_2"

    # Prior closed cycle with distinct old questionnaire
    db_session.add(Patient(patient_id=patient_id, status="active", created_at=now_dt - timedelta(days=45)))
    db_session.add(
        MedicalCycle(
            cycle_id=prior_cycle_id,
            patient_id=patient_id,
            status="completed",
            started_at=now_dt - timedelta(days=45),
            created_at=now_dt - timedelta(days=45),
        )
    )
    db_session.flush()
    db_session.add(
        ModelReport(
            report_id="rep_p12_prior_raw",
            cycle_id=prior_cycle_id,
            model="patient-intake-form",
            report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={"answers": {"age": 38, "user_text_secret": "PRIOR_CYCLE_ONLY"}},
            created_at=now_dt - timedelta(days=45),
        )
    )
    db_session.commit()

    # Active NEO Cycle 2, Week 2
    _seed_cycle_for_p12(
        db_session,
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        now_dt=now_dt,
        sprint_number=2,
        is_neo=True,
        goals=[
            AthenaGoalItem(
                goal_id="neo_w2_goal_1",
                title="Week 2 recovery energy check",
                clinical_rationale="Assess adaptation in Week 2 of NEO cycle.",
                priority=1,
                known_facts=["Completed Week 1 walks", "Resting HR stable at 58 bpm"],
                target_clarification="Whether afternoon fatigue improved in Week 2.",
                sufficiency_criteria="User compares Week 2 energy with Week 1.",
                status=AthenaGoalStatus.ACTIVE,
                questions_asked_count=0,
            )
        ],
        questionnaire_answers={"age": 39, "user_text_neo": "NEO_W2_CURRENT_QUESTIONNAIRE"},
    )

    recorded_bodies: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_bodies.append(body)
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Good morning! Now that you're into Week 2 after your walks last week, how is your afternoon energy comparing?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                '"symptom_temporality":"none","emergency_reason":null,"message_intents":[],'
                '"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"Daily planned question asked (day 5) for goal neo_w2_goal_1: Week 2 recovery energy check"}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-neo-w2",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    resp = await svc.handle_turn(
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        request=AthenaChatRequest(
            event_type="daily_pulse",
            sprint_day=5,
            idempotency_key="p12_neo_w2_d5",
        ),
    )

    assert len(recorded_bodies) == 1
    body = recorded_bodies[0]
    sys_text = body["systemInstruction"]["parts"][0]["text"]
    parts = body["contents"][-1]["parts"]

    assert f"WEEKLY_MEM_{neo_cycle_id}" in sys_text
    assert f"LIFETIME_MEM_{neo_cycle_id}" in sys_text
    assert len(parts) == 2
    assert "Current sprint day: 5 of 7." in parts[0]["text"]
    assert "Goal ID: neo_w2_goal_1" in parts[0]["text"]
    assert "Known facts: Completed Week 1 walks, Resting HR stable at 58 bpm" in parts[0]["text"]
    assert "NEO_W2_CURRENT_QUESTIONNAIRE" in parts[1]["text"]
    assert "PRIOR_CYCLE_ONLY" not in parts[1]["text"]
    assert "[CLINICAL_REPORT]" not in resp.reply
    assert resp.routine_question_status == "unanswered"
