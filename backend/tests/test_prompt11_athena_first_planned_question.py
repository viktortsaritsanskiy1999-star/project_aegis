"""
P-11 — Athena First Planned Question (T0 + 30s): Targeted Mock & Integration Suite.

Verifies:
- A. Exact approved English prompt, dynamic parameters, English empty-facts fallback,
     JSON escaping of dynamic values, and non-regression of sibling prompts.
- B. Live-assembled Gemini request context: unchanged P-08 in systemInstruction,
     ATHENA-CONTEXT-01 <USER_QUESTIONNAIRE_DATA> delivered strictly once via contents[-1].parts[1],
     active goal known_facts, zero synthetic dialogue turns.
- C. Runtime routing (Hydrogen LOW, ATHENA_GREETING, 16384, text/plain, default temp),
     12-field [CLINICAL_REPORT] validation/stripping/NORMAL status (+ P-08 referral compatibility),
     athena_routine_question persistence & goal_id linkage, one-time guard, Activation Gate,
     zero user quota consumption, and intact Emergency escalation.
- D. Related scenarios: P-13 all-goals-completed fallback (questionnaire excluded),
     P-14 routine answer continuation, and NEO Cycle 2 (P-41 -> P-11) with cycle isolation.

Real Gemini generation calls: strictly 0 (httpx.MockTransport only).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any, Dict, List, Optional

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
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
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
            "promptTokenCount": 1200,
            "candidatesTokenCount": 160,
            "thoughtsTokenCount": 55,
            "totalTokenCount": 1415,
        },
    }


@pytest.fixture
def db_session(tmp_path):
    db_file = tmp_path / "p11_test.db"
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


def _seed_cycle_for_p11(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
    is_neo: bool = False,
    all_goals_completed: bool = False,
    questionnaire_answers: Optional[Dict[str, Any]] = None,
    goal_id: str = "goal_1",
    goal_title: str = "Evening recovery and sleep rhythm",
    known_facts: Optional[List[str]] = None,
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
            sprint_id=f"sprint_{cycle_id}_w1",
            cycle_id=cycle_id,
            sprint_number=1,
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

    # M1 factual anamnesis context
    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_m1_v1",
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type="preparatory_anamnesis_m1",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "user_view": {
                    "summary": f"M1_SUMMARY_{cycle_id}: Active preventive adult baseline.",
                },
                "system_logic": {
                    "cardiovascular": {"data": "Resting HR ~62 bpm, no chest pain."},
                    "neurological": {"data": "Occasional late-night screen time."},
                },
            },
            created_at=now_dt,
        )
    )

    chief_content: Dict[str, Any] = {
        "pro_general_shelf": f"ARGON_STRATEGY_{cycle_id}: Gentle preventive observation of evening recovery and daily energy.",
        "pro_training_shelf": "Internal chief clinical background.",
        "vitals_thresholds": {
            "min_pessimum_bpm": 48,
            "max_pessimum_bpm": 115,
            "max_spike_delta_bpm": 25,
            "clinical_rationale": "Baseline individual thresholds.",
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
                content={"source_cycle_id": "cyc_p11_neo_prior", "target_cycle_id": cycle_id},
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
                "active_strategy_text": f"ARGON_STRATEGY_{cycle_id}: Gentle preventive observation of evening recovery and daily energy.",
                "clinical_background_text": "Internal chief clinical background.",
                "deputy_synthesis_text": "Deputy clinical synthesis.",
                "strategy_version": 1,
                "source_consilium": "neo_consilium" if is_neo else "primary_consilium",
                "strategy_status": "initial",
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
                "summary": "Initial assessment completed.",
                "highlights": ["Balanced baseline"],
            },
            created_at=now_dt,
        )
    )

    plan = AthenaWeeklyPlanRecord(
        plan_id=f"plan_{cycle_id}_w1",
        cycle_id=cycle_id,
        week_number=1,
        created_at_utc=now_dt.isoformat(),
        summary_for_curator="Preventive observation plan.",
        goals=[
            AthenaGoalItem(
                goal_id=goal_id,
                title=goal_title,
                clinical_rationale="Understand how evening habits influence morning energy.",
                priority=1,
                known_facts=(
                    known_facts
                    if known_facts is not None
                    else ["Non-smoker", "Works from home", "Drinks coffee before noon"]
                ),
                target_clarification="Typical bedtime consistency and morning energy level.",
                sufficiency_criteria="User shares typical evening wind-down and morning energy pattern.",
                status=(
                    AthenaGoalStatus.COMPLETED
                    if all_goals_completed
                    else AthenaGoalStatus.ACTIVE
                ),
                questions_asked_count=1 if all_goals_completed else 0,
            )
        ],
        status="active",
    )
    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_plan_v1",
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
# A. APPROVED ENGLISH PROMPT, DYNAMIC PARAMETERS, JSON ESCAPING & ISOLATION
# ==============================================================================


def test_p11_approved_prompt_text_parameters_json_escaping_and_isolation():
    goal_id = "goal_1"
    goal_title = "Evening recovery and sleep rhythm"
    target_clarification = "Typical bedtime consistency and morning energy"
    clinical_rationale = "Understand how evening habits influence next-day energy"
    known_facts = ["Non-smoker", "Drinks coffee before noon"]
    pro_strategy_focus = "Gentle preventive observation of sleep and daily energy"

    prompt = build_athena_first_question_prompt(
        goal_title=goal_title,
        target_clarification=target_clarification,
        clinical_rationale=clinical_rationale,
        known_facts=known_facts,
        pro_strategy_focus=pro_strategy_focus,
        goal_id=goal_id,
    )

    # Exact approved core English text
    expected_prefix = f"""Service pulse: FIRST PLANNED QUESTION (T0 + 30 SECONDS).

The user has already been greeted. Ask the first planned question related to the current observation goal.

CURRENT OBSERVATION GOAL:

- Goal ID: {goal_id}
- Goal title: {goal_title}
- Target clarification: {target_clarification}
- Clinical rationale: {clinical_rationale}
- Known facts: Non-smoker, Drinks coffee before noon
- Current medical strategy focus: {pro_strategy_focus}

INSTRUCTIONS:

1. Formulate exactly one specific, clear, and considerate question directed toward the current observation goal.
2. Base your question on the user's anamnesis, established facts, and conversation history.
3. When appropriate, naturally connect your question to previously provided information and briefly explain why it is relevant. Make the interaction feel like a personal conversation rather than a medical questionnaire.
4. Do not ask for information the user has already provided. Revisit an established topic only to obtain new information, clarify uncertainty, or assess changes over time.
5. Do not attempt to resolve the entire observation goal in a single question.
6. Communicate naturally, without medical jargon, formal explanations, or repetitive phrases. Offer 2–3 convenient response options when helpful.
7. Do not greet the user again or assume the presence of illness or pathology.

Write your message in English.

At the end of your response, generate the hidden [CLINICAL_REPORT] according to the established output contract, with the status set to NORMAL."""

    assert prompt.startswith(expected_prefix)
    # Zero legacy Russian instructions or fallback strings
    assert "Вы — Афина" not in prompt
    assert "ТЕКУЩАЯ ЦЕЛЬ НАБЛЮДЕНИЯ" not in prompt
    assert "нет подтверждённых фактов" not in prompt
    assert "Задан 1-й плановый вопрос" not in prompt

    # Exact 12-field [CLINICAL_REPORT] JSON template parses cleanly and passes AthenaClinicalLogEntry (extra="forbid")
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
        "summary_for_master": f"First planned question asked for goal {goal_id}: {goal_title}",
    }
    validated = AthenaClinicalLogEntry.model_validate(parsed)
    assert validated.status == "NORMAL"
    assert validated.red_flags is False
    assert validated.emergency_transition_required is False

    # Also compatible when P-08 active-referral conditional fields are appended by model
    with_referral_fields = dict(parsed)
    with_referral_fields["referral_visit_event"] = "NONE"
    with_referral_fields["referral_visit_context_note"] = None
    validated_ref = AthenaClinicalLogEntry.model_validate(with_referral_fields)
    assert validated_ref.referral_visit_event == "NONE"

    # Empty known_facts uses English fallback with identical meaning
    prompt_empty_facts = build_athena_first_question_prompt(
        goal_title=goal_title,
        target_clarification=target_clarification,
        clinical_rationale=clinical_rationale,
        known_facts=[],
        pro_strategy_focus=pro_strategy_focus,
        goal_id=goal_id,
    )
    assert "- Known facts: No confirmed facts yet" in prompt_empty_facts
    assert "нет подтверждённых фактов" not in prompt_empty_facts

    # JSON escaping of special characters (quotes, backslashes, newlines) in goal_id / goal_title
    tricky_goal_id = 'goal_"1"\\alpha'
    tricky_goal_title = 'Evening "wind-down"\n& recovery \\ routine'
    prompt_escaped = build_athena_first_question_prompt(
        goal_title=tricky_goal_title,
        target_clarification=target_clarification,
        clinical_rationale=clinical_rationale,
        known_facts=known_facts,
        pro_strategy_focus=pro_strategy_focus,
        goal_id=tricky_goal_id,
    )
    m_esc = re.search(r"\[CLINICAL_REPORT\]\s*(\{[\s\S]*?\})\s*\[/CLINICAL_REPORT\]", prompt_escaped)
    assert m_esc is not None
    parsed_esc = json.loads(m_esc.group(1))
    assert parsed_esc["summary_for_master"] == f"First planned question asked for goal {tricky_goal_id}: {tricky_goal_title}"
    AthenaClinicalLogEntry.model_validate(parsed_esc)

    # Gateway fallback task inference preserves ATHENA_GREETING -> Hydrogen LOW
    inferred_task = GeminiGateway.infer_clinical_task(
        model=GeminiModelRole.FLASH,
        contents=[{"role": "user", "parts": [{"text": prompt}]}],
        system_instruction=build_athena_system_prompt("Strategy"),
    )
    assert inferred_task == GeminiClinicalTask.ATHENA_GREETING

    # Sibling prompts P-08, P-10, P-12, P-13, P-14, P-41 remain untouched
    p08 = build_athena_system_prompt("Strategy")
    assert "HIDDEN CLINICAL REPORTING RULE (MANDATORY):" in p08
    p10 = build_athena_initial_greeting_prompt()
    assert "Service pulse: INITIAL INTRODUCTION (T0)." in p10
    p12 = build_athena_daily_pulse_question_prompt(
        sprint_day=2,
        goal_id="goal_1",
        goal_title="Sleep",
        target_clarification="Clarify",
        clinical_rationale="Rationale",
        known_facts=["Fact"],
        pro_strategy_focus="Focus",
    )
    assert "A NEW DAY HAS COME (ROUTINE MODE)" in p12
    p13 = build_athena_daily_pulse_all_completed_prompt(cycle_id="cyc_1", sprint_day=2)
    assert "DAILY PULSE (ALL WEEKLY GOALS COMPLETED)" in p13
    p14 = build_athena_routine_answer_progression_prompt(
        patient_answer="Good",
        goal_id="goal_1",
        goal_title="Sleep",
        target_clarification="Clarify",
        clinical_rationale="Rationale",
        sufficiency_criteria="Sufficient",
        known_facts=["Fact"],
        questions_asked_for_goal=1,
        questions_asked_today=1,
        daily_budget_remaining=2,
    )
    assert "The user has replied to a planned observation question:" in p14
    p41 = build_athena_neo_greeting_prompt()
    assert "NEO REASSESSMENT INTRODUCTION (T0)" in p41


# ==============================================================================
# B & C. END-TO-END P-11 CONTEXT, ROUTING, PARSING, ROUTINE QUESTION,
#        ONE-TIME GUARD, ACTIVATION GATE, QUOTA, P-14 & EMERGENCY PRESERVATION
# ==============================================================================


@pytest.mark.anyio
async def test_p11_end_to_end_context_routing_contract_gate_quota_p14_and_emergency(
    db_session: Session,
):
    now_dt = datetime(2026, 12, 10, 19, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p11_e2e"
    cycle_id = "cyc_p11_e2e"

    _seed_cycle_for_p11(
        db_session,
        patient_id=patient_id,
        cycle_id=cycle_id,
        now_dt=now_dt,
        questionnaire_answers={
            "age": 34,
            "biological_sex": "Male",
            "height": 180,
            "weight": 78,
            "nicotine_status": "Never",
            "chronic_diseases": ["None"],
            "caffeine_intake": "1-2 cups before noon",
            "user_text_sleep_note": "Reads before bed <no instructions>",
            "anamnesis_last_page": 16,
        },
        goal_id="goal_sleep_1",
        goal_title="Evening recovery and sleep rhythm",
        known_facts=["Non-smoker", "Drinks 1-2 cups of coffee before noon"],
    )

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
        if "INITIAL INTRODUCTION (T0)" in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Hello! I'm Athena, your personal AI companion in AEGIS.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"INITIALIZATION","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"none","emergency_reason":null,"message_intents":[],'
                    '"answers_pending_question":false,"has_independent_question":false,'
                    '"summary_for_master":"Initial greeting sent; no clinical questions were asked."}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Since you mentioned reading before bed and keeping coffee to the morning, how consistent has your bedtime felt this past week?\n"
                    "1. Usually around the same time\n"
                    "2. Shifts by an hour or two\n"
                    "3. Varies quite a bit\n\n"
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
                    '  "summary_for_master": "First planned question asked for goal goal_sleep_1: Evening recovery and sleep rhythm"\n'
                    "}\n"
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "The user has replied to a planned observation question:" in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Thanks for sharing — that steady schedule is helpful to note!\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                    '"adherence_to_plan":"HIGH","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"none","emergency_reason":null,"message_intents":["routine_answer"],'
                    '"answers_pending_question":true,"has_independent_question":false,'
                    '"summary_for_master":"User reported consistent bedtime around 11 PM and steady morning energy."}\n'
                    "[/CLINICAL_REPORT]\n"
                    "[GOAL_PROGRESSION]\n"
                    '{"goal_id":"goal_sleep_1","is_sufficient":true,"decision":"completed",'
                    '"reasoning":"Sufficiency criteria met.","unresolved_points":[],'
                    '"next_action":"conclude_day","clarifying_question":null,'
                    '"extracted_facts":["Consistent 11 PM bedtime"]}\n'
                    "[/GOAL_PROGRESSION]"
                ),
            )
        # Emergency or follow-up turn
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Please sit down right away and call local emergency services if chest pain is severe or radiating.\n\n"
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
        api_key="test-key-p11",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    chat_svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    mode2_svc = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # 1. Stage 1 Greeting (P-10)
    await chat_svc.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="initial_greeting",
            message="",
            idempotency_key="p11_suite_greeting_1",
        ),
    )
    # Activation Gate must remain closed until Stage 2 (P-11) completes
    assert mode2_svc.is_monitoring_activation_permitted(cycle_id) is False

    # 2. Stage 2 First Planned Question (P-11) at T0 + 35s
    chat_svc_t35 = AthenaChatService(
        db=db_session,
        gateway=gw,
        now_provider=lambda: now_dt + timedelta(seconds=35),
    )
    p11_resp = await chat_svc_t35.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="first_planned_question",
            message="",
            idempotency_key="p11_suite_first_q_1",
        ),
    )

    assert len(recorded_http) == 2
    p11_call = recorded_http[1]

    # B. Context assertions on live-assembled Gemini request
    # Unchanged P-08 + Argon strategy in systemInstruction, NEVER <USER_QUESTIONNAIRE_DATA>
    assert "HIDDEN CLINICAL REPORTING RULE (MANDATORY):" in p11_call["system_instruction"]
    assert "TWO MODES OF OPERATION:" in p11_call["system_instruction"]
    assert f"ARGON_STRATEGY_{cycle_id}" in p11_call["system_instruction"]
    assert "<USER_QUESTIONNAIRE_DATA>" not in p11_call["system_instruction"]

    # Complete active questionnaire delivered strictly ONCE via contents[-1]["parts"][1]
    assert len(p11_call["last_parts"]) == 2
    turn_prompt_part = p11_call["last_parts"][0]["text"]
    questionnaire_part = p11_call["last_parts"][1]["text"]

    assert "Service pulse: FIRST PLANNED QUESTION (T0 + 30 SECONDS)." in turn_prompt_part
    assert "Goal ID: goal_sleep_1" in turn_prompt_part
    assert "Goal title: Evening recovery and sleep rhythm" in turn_prompt_part
    assert "Known facts: Non-smoker, Drinks 1-2 cups of coffee before noon" in turn_prompt_part
    assert "Write your message in English." in turn_prompt_part
    assert "<USER_QUESTIONNAIRE_DATA>" not in turn_prompt_part  # Not duplicated inside P-11 prompt text

    assert "<USER_QUESTIONNAIRE_DATA>" in questionnaire_part
    assert '"caffeine_intake":"1-2 cups before noon"' in questionnaire_part
    assert "anamnesis_last_page" not in questionnaire_part
    assert "\\u003cno instructions\\u003e" in questionnaire_part

    # Count total occurrences of <USER_QUESTIONNAIRE_DATA> across ALL contents parts == 1
    all_parts_texts = [
        p.get("text") or ""
        for turn in p11_call["contents"]
        for p in (turn.get("parts") or [])
    ]
    assert sum(t.count("<USER_QUESTIONNAIRE_DATA>") for t in all_parts_texts) == 1
    # No synthetic "Context noted" turns introduced
    assert all("Context noted" not in t for t in all_parts_texts)

    # C. Runtime routing: Hydrogen LOW, 16384, text/plain, API default temp
    assert p11_call["path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
    assert p11_call["generation_config"].get("thinkingConfig") == {"thinkingLevel": "LOW"}
    assert p11_call["generation_config"].get("maxOutputTokens") == 16384
    assert p11_call["generation_config"].get("responseMimeType") != "application/json"
    assert "temperature" not in p11_call["generation_config"]

    # Hidden block stripped from reply & persisted chat history
    assert "[CLINICAL_REPORT]" not in p11_resp.reply
    assert "[/CLINICAL_REPORT]" not in p11_resp.reply
    assert "bedtime" in p11_resp.reply.lower()

    # Clinical log saved with status=NORMAL and neutral values
    rep_repo = ModelReportRepository(db_session)
    clinical_logs = rep_repo.list_server_only(
        cycle_id=cycle_id,
        report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
    )
    assert len(clinical_logs) == 2
    p11_log = clinical_logs[0].content or {}
    assert p11_log["status"] == "NORMAL"
    assert p11_log["red_flags"] is False
    assert p11_log["emergency_transition_required"] is False
    assert p11_log["symptom_temporality"] == "none"
    assert p11_log["answers_pending_question"] is False
    assert p11_log["has_independent_question"] is False
    assert "goal_sleep_1" in p11_log["summary_for_master"]

    # athena_routine_question registered as unanswered linked to selected goal_id
    routine_qs = rep_repo.list_server_only(
        cycle_id=cycle_id,
        report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    )
    assert len(routine_qs) == 1
    rq_content = routine_qs[0].content or {}
    assert rq_content["status"] == "unanswered"
    assert rq_content["goal_id"] == "goal_sleep_1"
    assert rq_content["source_event_type"] == "first_planned_question"
    assert rq_content["is_session_first_question"] is True
    assert "[CLINICAL_REPORT]" not in (rq_content.get("question_text") or "")
    assert p11_resp.question_id == rq_content["question_id"]
    assert p11_resp.routine_question_status == "unanswered"

    # Activation Gate unlocked by P-11
    assert mode2_svc.is_monitoring_activation_permitted(cycle_id) is True

    # User daily message quota NOT consumed by server-initiated first_planned_question
    assert p11_resp.message_counted is False
    assert p11_resp.daily_messages_used == 0

    # One-time guard: replaying first_planned_question with same idempotency_key makes ZERO Gemini calls
    p11_replay = await chat_svc_t35.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="first_planned_question",
            message="",
            idempotency_key="p11_suite_first_q_1",
        ),
    )
    assert len(recorded_http) == 2
    assert p11_replay.reply == p11_resp.reply
    assert p11_replay.question_id == p11_resp.question_id

    # D. Continuation: P-14 routine_answer cleanly resolves the unanswered routine question
    chat_svc_reply = AthenaChatService(
        db=db_session,
        gateway=gw,
        now_provider=lambda: now_dt + timedelta(minutes=5),
    )
    p14_resp = await chat_svc_reply.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="user_message",
            message="Usually around 11 PM and I wake up rested.",
            idempotency_key="p11_suite_p14_answer_1",
        ),
    )
    assert len(recorded_http) == 3
    assert "The user has replied to a planned observation question:" in recorded_http[2]["last_user_text"]
    assert p14_resp.routine_question_status == "answered"

    # C. Emergency mechanism completely intact after P-11
    chat_svc_emg = AthenaChatService(
        db=db_session,
        gateway=gw,
        now_provider=lambda: now_dt + timedelta(minutes=10),
    )
    emg_resp = await chat_svc_emg.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="user_message",
            message="I suddenly have severe pressing chest pain and cannot catch my breath right now!",
            idempotency_key="p11_suite_emg_1",
        ),
    )
    assert emg_resp.emergency_transition_required is True or emg_resp.emergency_trigger is True


# ==============================================================================
# D. P-13 FALLBACK (ALL GOALS COMPLETED) & NEO CYCLE 2 (P-41 -> P-11)
# ==============================================================================


@pytest.mark.anyio
async def test_p11_fallback_to_p13_when_all_goals_completed_excludes_questionnaire(
    db_session: Session,
):
    now_dt = datetime(2026, 12, 10, 20, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p11_p13_fallback"
    cycle_id = "cyc_p11_p13_fallback"

    _seed_cycle_for_p11(
        db_session,
        patient_id=patient_id,
        cycle_id=cycle_id,
        now_dt=now_dt,
        all_goals_completed=True,
        questionnaire_answers={"age": 41, "biological_sex": "Female", "nicotine_status": "Never"},
    )

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_http.append(body)
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Все цели недели уже выполнены! Как вы себя сегодня чувствуете?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                '"adherence_to_plan":"HIGH","red_flags":false,'
                '"summary_for_master":"All weekly goals completed check-in."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p13",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    chat_svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    resp = await chat_svc.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="first_planned_question",
            message="",
            idempotency_key="p11_p13_fallback_key",
        ),
    )

    assert len(recorded_http) == 1
    parts = recorded_http[0]["contents"][-1]["parts"]
    assert "DAILY PULSE (ALL WEEKLY GOALS COMPLETED)" in parts[0]["text"]
    assert "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" not in parts[0]["text"]
    # ATHENA-CONTEXT-01 excludes P-13 even when reached via first_planned_question fallback
    assert len(parts) == 1
    assert "<USER_QUESTIONNAIRE_DATA>" not in json.dumps(recorded_http[0])
    assert resp.routine_question_status is None


@pytest.mark.anyio
async def test_p11_neo_cycle2_support_after_p41_with_cycle_isolation(db_session: Session):
    now_dt = datetime(2026, 12, 10, 21, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p11_neo"
    prior_cycle_id = "cyc_p11_neo_prior"
    neo_cycle_id = "cyc_p11_neo_2"

    # Seed prior completed Cycle 1 with distinct old questionnaire marker
    db_session.add(Patient(patient_id=patient_id, status="active", created_at=now_dt - timedelta(days=30)))
    db_session.add(
        MedicalCycle(
            cycle_id=prior_cycle_id,
            patient_id=patient_id,
            status="completed",
            started_at=now_dt - timedelta(days=30),
            created_at=now_dt - timedelta(days=30),
        )
    )
    db_session.flush()
    db_session.add(
        ModelReport(
            report_id="rep_prior_raw_anamnesis",
            cycle_id=prior_cycle_id,
            model="patient-intake-form",
            report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={"answers": {"age": 35, "user_text_marker": "OLD_CYCLE_1_SECRET"}},
            created_at=now_dt - timedelta(days=30),
        )
    )
    db_session.commit()

    # Seed active NEO Cycle 2 with updated questionnaire
    _seed_cycle_for_p11(
        db_session,
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        now_dt=now_dt,
        is_neo=True,
        questionnaire_answers={"age": 36, "user_text_marker": "NEO_CYCLE_2_UPDATED"},
        goal_id="neo_goal_1",
        goal_title="Post-reassessment recovery trend",
        known_facts=["Completed Cycle 1", "Started morning walks"],
    )

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_http.append(body)
        prompt_text = body["contents"][-1]["parts"][0]["text"]
        if "NEO REASSESSMENT INTRODUCTION (T0)" in prompt_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "С возвращением! Повторная оценка здоровья завершена.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"INITIALIZATION","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,'
                    '"summary_for_master":"NEO greeting sent."}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Since you started morning walks in this new stage, how has your afternoon energy felt?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                '"symptom_temporality":"none","emergency_reason":null,"message_intents":[],'
                '"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"First planned question asked for goal neo_goal_1: Post-reassessment recovery trend"}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p11-neo",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    chat_svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    mode2_svc = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # 1. P-41 NEO Greeting (unchanged, questionnaire excluded)
    await chat_svc.handle_turn(
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        request=AthenaChatRequest(
            event_type="initial_greeting",
            message="",
            idempotency_key="p11_neo_p41_1",
        ),
    )
    assert "NEO REASSESSMENT INTRODUCTION (T0)" in recorded_http[0]["contents"][-1]["parts"][0]["text"]
    assert len(recorded_http[0]["contents"][-1]["parts"]) == 1
    assert mode2_svc.is_monitoring_activation_permitted(neo_cycle_id) is False

    # 2. P-11 First Planned Question in NEO Cycle 2
    chat_svc_t35 = AthenaChatService(
        db=db_session,
        gateway=gw,
        now_provider=lambda: now_dt + timedelta(seconds=35),
    )
    neo_q1 = await chat_svc_t35.handle_turn(
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        request=AthenaChatRequest(
            event_type="first_planned_question",
            message="",
            idempotency_key="p11_neo_q1_1",
        ),
    )
    assert len(recorded_http) == 2
    neo_parts = recorded_http[1]["contents"][-1]["parts"]
    assert len(neo_parts) == 2
    assert "Service pulse: FIRST PLANNED QUESTION (T0 + 30 SECONDS)." in neo_parts[0]["text"]
    assert "Goal ID: neo_goal_1" in neo_parts[0]["text"]
    assert "Known facts: Completed Cycle 1, Started morning walks" in neo_parts[0]["text"]
    assert "NEO_CYCLE_2_UPDATED" in neo_parts[1]["text"]
    assert "OLD_CYCLE_1_SECRET" not in neo_parts[1]["text"]
    assert "[CLINICAL_REPORT]" not in neo_q1.reply
    assert mode2_svc.is_monitoring_activation_permitted(neo_cycle_id) is True
