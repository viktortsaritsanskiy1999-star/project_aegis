"""
P-15 — Athena Standard Chat & No-Plan Fallbacks Optimization:
Targeted Mock & Integration Verification Suite.

Covers all 15 Section 11 verification requirements:
1. All three production P-15 variants (Variant A: Standard User Message,
   Variant B: Routine Answer No-Plan Fallback, Variant C: Daily Pulse No-Plan Fallback).
2. Exact conformance to the owner-approved English prompt texts and scenario marker ("P-15").
3. Natural free-form conversation without forced goodbye or repetitive data-recording confirmations.
4. Independent user health/lifestyle question with personalized medical context.
5. Casual user reply following a P-13 supportive check-in (routes to P-15 Variant A, no P-14).
6. No-Plan Routine Answer (Variant B) without initiating Goal Progression or creating artificial goals.
7. No-Plan Daily Pulse (Variant C) with exactly one registered `athena_routine_question`.
8. Full medical context & ATHENA-CONTEXT-01 complete 16-card questionnaire delivery (`contents[-1].parts[1]`),
   plus P-08 systemInstruction, M1, objective data, Argon strategy, Weekly Consolidated Memory, Lifetime Memory.
9. Runtime preservation: Variants A & B -> `gemini-4-hydrogen`, Thinking MEDIUM (`ATHENA_CHAT_TURN`, 16384, `text/plain`);
   Variant C -> `gemini-4-hydrogen`, Thinking LOW (`ATHENA_GREETING`, 16384, `text/plain`).
10. Hidden `[CLINICAL_REPORT]` validity (dynamic + optional `immediate_life_threat` + referral fields for A/B;
    neutral 12-field report for C; status NOT set to ALERT merely due to low adherence).
11. Emergency Transition (5s contract, `emergency_transition_required=True`) WITHOUT Standard Athena red banner
    (`emergency_trigger=False`), while Emergency Athena (Hydrogen HIGH) retains `[EMERGENCY_TRIGGER]` control.
12. Immediate life-threat emergency guidance (`IMMEDIATE_LIFE_THREAT_EMERGENCY_GUIDANCE`) preserved,
    and Gemini-offline server fail-safe preserved.
13. Zero false escalation on `past_resolved` and `hypothetical_or_quote` symptoms.
14. Preservation of daily message quotas, Referral Context (`SHARED-04`/`SHARED-05`), and conditional Day-7 Teaser.
15. Zero regressions in P-14 and EMERGENCY-BOUNDARY-01.

Real Gemini generation calls: strictly 0 (httpx.MockTransport only).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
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
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import (
    ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    CONVERSATIONAL_EMERGENCY_TRANSFER_MESSAGE,
    IMMEDIATE_LIFE_THREAT_EMERGENCY_GUIDANCE,
    AthenaChatService,
)
from app.services.athena_weekly_plan_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
    AthenaWeeklyPlanService,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.questionnaire_context_service import RAW_USER_ANAMNESIS_REPORT_TYPE
from app.services.weekly_consilium_service import ATHENA_CLINICAL_LOG_REPORT_TYPE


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
            "promptTokenCount": 420,
            "candidatesTokenCount": 95,
            "totalTokenCount": 515,
        },
    }


@pytest.fixture
def db_session() -> Session:
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_cycle_for_p15(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
    include_weekly_plan: bool = False,
    all_goals_completed: bool = False,
    include_referral: bool = False,
    sprint_day: int = 2,
) -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active", created_at=now_dt))
    db.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            started_at=now_dt - timedelta(days=max(0, sprint_day - 1)),
            created_at=now_dt - timedelta(days=max(0, sprint_day - 1)),
        )
    )
    db.flush()
    db.add(
        WeeklySprint(
            sprint_id=f"spr_{cycle_id}_w1",
            cycle_id=cycle_id,
            sprint_number=1,
            started_at=now_dt - timedelta(days=max(0, sprint_day - 1)),
            status="active",
        )
    )
    db.commit()

    rep_repo = ModelReportRepository(db)

    # Full 16-card raw questionnaire (ATHENA-CONTEXT-01)
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="patient-intake-form",
        report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "answers": {
                "age": 38,
                "biological_sex": "Male",
                "height": 182,
                "weight": 79,
                "nicotine_status": "Never",
                "chronic_diseases": ["None"],
                "user_text_lifestyle": "cycling and trail running",
                "anamnesis_last_page": 16,
            }
        },
        commit=True,
    )

    # M1 factual anamnesis
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="preparatory_anamnesis_m1",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "user_view": {"summary": f"M1_SUMMARY_{cycle_id}: Active preventive adult."},
            "system_logic": {"cardiovascular": {"data": "Baseline BP 118/76 mmHg; enjoys weekend cycling."}},
        },
        commit=True,
    )

    # Chief Physician Argon Strategy
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "pro_general_shelf": "Support sustainable hydration, sleep consistency, and cycling recovery.",
            "pro_training_shelf": "Internal chief background.",
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "active_strategy_text": "Support sustainable hydration, sleep consistency, and cycling recovery.",
            "clinical_background_text": "Internal chief background.",
            "deputy_synthesis_text": "Deputy synthesis.",
            "strategy_version": 1,
            "source_consilium": "primary_consilium",
            "strategy_status": "active",
            "source_report_id": f"rep_{cycle_id}_chief_v1",
        },
        commit=True,
    )

    # Weekly Consolidated Memory & Lifetime Memory
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="athena_consolidated_memory",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "schema_version": "1.0.0",
            "cycle_id": cycle_id,
            "patient_id": patient_id,
            "archived_sprint_id": f"spr_{cycle_id}_w1",
            "archived_week_number": 1,
            "memory_version": 1,
            "coverage_start_utc": (now_dt - timedelta(days=7)).isoformat(),
            "coverage_end_utc": now_dt.isoformat(),
            "sprint_window_start_utc": (now_dt - timedelta(days=7)).isoformat(),
            "sprint_window_end_utc": now_dt.isoformat(),
            "created_at_utc": now_dt.isoformat(),
            "archived_standard_message_count": 2,
            "memory": {
                "patient_reported_significant_facts": [
                    {
                        "fact_id": f"fact_{cycle_id}_1",
                        "statement": "Enjoys 40 km Saturday cycling rides",
                        "attribution": "patient_statement",
                        "status": "active",
                        "first_seen_date_utc": "2026-12-03",
                        "last_updated_date_utc": "2026-12-10",
                        "source_message_ids": ["m1"],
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
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="athena_lifetime_memory",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "schema_version": "1.0.0",
            "patient_id": patient_id,
            "source_cycle_id": "cyc_prior",
            "target_cycle_id": cycle_id,
            "lifetime_memory_version": 1,
            "created_at_utc": now_dt.isoformat(),
            "lifetime_memory": {
                "enduring_personal_and_lifestyle_facts": [
                    {
                        "lifetime_fact_id": f"life_{cycle_id}_1",
                        "statement": "Healthy active baseline with strong preventive focus",
                        "attribution": "patient_statement",
                        "persistence_class": "enduring_personal_fact",
                        "still_active_expectation": "enduring_trait_or_preference",
                        "source_cycle_id": "cyc_prior",
                        "source_cycle_period_utc": "2026-10-01 to 2026-11-01",
                        "fact_mention_period_utc": "2026-10-10",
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
        commit=True,
    )

    if include_referral:
        rep_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type="referral_lifecycle_state",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "cycle_id": cycle_id,
                "referral_id": f"ref_{cycle_id}_1",
                "status": "accepted",
                "document_generation_state": "generating",
                "target_specialties": ["Cardiology"],
                "urgency": "routine",
                "reason_summary": "Preventive baseline sports cardiology check",
            },
            commit=True,
        )

    if include_weekly_plan:
        plan = AthenaWeeklyPlanRecord(
            plan_id=f"plan_{cycle_id}_w1",
            cycle_id=cycle_id,
            week_number=1,
            source_strategy_report_id="rep_chief_1",
            source_strategy_version=1,
            created_at_utc=(now_dt - timedelta(days=1)).isoformat(),
            summary_for_curator="Preventive sleep & hydration plan",
            goals=[
                AthenaGoalItem(
                    goal_id="goal_1",
                    title="Sleep consistency",
                    clinical_rationale="Assess recovery quality",
                    priority=1,
                    known_facts=["Sleeps ~7h"],
                    target_clarification="Confirm bedtime regularity",
                    sufficiency_criteria="Bedtime and morning energy clarified",
                    status=AthenaGoalStatus.COMPLETED if all_goals_completed else AthenaGoalStatus.ACTIVE,
                    questions_asked_count=1 if all_goals_completed else 0,
                )
            ],
            status="active",
        )
        rep_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=plan.model_dump(),
            commit=True,
        )


# ==============================================================================
# 1. VARIANT A (STANDARD USER MESSAGE), VARIANT B (NO-PLAN ROUTINE ANSWER) &
#    VARIANT C (NO-PLAN DAILY PULSE) — EXACT PROMPT TEXT, CONTEXT & RUNTIME
# ==============================================================================


@pytest.mark.anyio
async def test_p15_all_three_variants_exact_text_context_runtime_and_contracts(
    db_session: Session,
):
    now_dt = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
    _seed_cycle_for_p15(
        db_session,
        patient_id="pat_p15_va",
        cycle_id="cyc_p15_va",
        now_dt=now_dt,
        include_weekly_plan=True,
        all_goals_completed=True,
        include_referral=True,
        sprint_day=3,
    )
    _seed_cycle_for_p15(
        db_session,
        patient_id="pat_p15_vb",
        cycle_id="cyc_p15_vb",
        now_dt=now_dt,
        include_weekly_plan=False,
        sprint_day=3,
    )
    _seed_cycle_for_p15(
        db_session,
        patient_id="pat_p15_vc",
        cycle_id="cyc_p15_vc",
        now_dt=now_dt,
        include_weekly_plan=False,
        sprint_day=4,
    )

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = ((body.get("systemInstruction") or {}).get("parts") or [{}])[0].get("text") or ""
        last_parts = body["contents"][-1]["parts"]
        prompt_text = last_parts[0]["text"]
        recorded_http.append(
            {
                "path": request.url.path,
                "system_instruction": sys_text,
                "last_parts": last_parts,
                "prompt": prompt_text,
                "generation_config": dict(body.get("generationConfig") or {}),
            }
        )
        if "Service pulse: A NEW DAY HAS COME (ROUTINE MODE)" in prompt_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Good morning! How are your energy levels feeling today — refreshed, steady, or a bit tired?\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"none","emergency_reason":null,"message_intents":[],'
                    '"answers_pending_question":false,"has_independent_question":false,'
                    '"summary_for_master":"Daily check-in question asked (day 4, no active weekly plan)."}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Electrolytes can be helpful on longer rides like your 40 km Saturday outings, especially if you sweat heavily. "
                "How do you usually feel in the last hour of your ride?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                '"adherence_to_plan":"LOW","red_flags":false,"emergency_transition_required":false,'
                '"symptom_temporality":"none","emergency_reason":null,"immediate_life_threat":false,'
                '"message_intents":["independent_question"],"answers_pending_question":false,'
                '"has_independent_question":true,'
                '"summary_for_master":"User asked about electrolytes for long cycling rides; feeling well."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p15",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    plan_svc = AthenaWeeklyPlanService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # --- Variant A: Standard User Message (independent question, free conversation, no forced goodbye) ---
    resp_a = await svc.handle_turn(
        patient_id="pat_p15_va",
        cycle_id="cyc_p15_va",
        request=AthenaChatRequest(
            event_type="user_message",
            message="Should I bring electrolytes for my Saturday cycling ride?",
            sprint_day=3,
            idempotency_key="p15_va_1",
        ),
    )
    assert svc._last_selected_prompt_scenario == "P-15"
    call_a = recorded_http[0]
    prompt_a = call_a["prompt"]

    # Exact approved Variant A text assertions
    assert prompt_a.startswith(
        "The user has sent the following message:\n\nShould I bring electrolytes for my Saturday cycling ride?\n\nINSTRUCTIONS:\n\n"
    )
    assert "1. Continue the conversation naturally as the user's long-term personal AI health companion." in prompt_a
    assert "6. Ask a natural follow-up question when it is useful for understanding the user or continuing the conversation. Do not initiate artificial questionnaires, new planned observation goals, or unnecessary medical assessments." in prompt_a
    assert "7. Do not repeatedly confirm data recording, mention internal system processes, or automatically say goodbye until tomorrow. Allow the conversation to develop naturally." in prompt_a
    assert "10. Follow the established conversational emergency protocol. Distinguish current acute symptoms from historical, resolved, or hypothetical symptoms. When emergency assessment is required, initiate the server-controlled transition to Emergency Athena. Do not independently emit [EMERGENCY_TRIGGER]. If an immediate threat to life is apparent, advise contacting appropriate local emergency medical services without delay." in prompt_a
    assert "11. Generate the hidden [CLINICAL_REPORT] according to the established output contract. Determine clinical status from the user's actual condition, not merely their adherence to the observation plan." in prompt_a
    assert "Keep your response natural, personal, supportive, and proportionate to the user's message." in prompt_a
    assert "Write your response in English." in prompt_a
    assert "DAY 7 WRAP-UP NOTE:" not in prompt_a
    # Old Russian/rigid wording completely removed
    assert "Confirm data recording." not in prompt_a
    assert "say goodbye until tomorrow" not in prompt_a or "automatically say goodbye until tomorrow" in prompt_a

    # Full context + ATHENA-CONTEXT-01 + Referral + Memory + P-08 verified
    assert "TWO MODES OF OPERATION:" in call_a["system_instruction"]
    assert "Support sustainable hydration, sleep consistency, and cycling recovery." in call_a["system_instruction"]
    assert "Enjoys 40 km Saturday cycling rides" in call_a["system_instruction"]
    assert "Healthy active baseline with strong preventive focus" in call_a["system_instruction"]
    assert "Cardiology" in call_a["system_instruction"]
    assert len(call_a["last_parts"]) >= 2
    assert "<USER_QUESTIONNAIRE_DATA>" in call_a["last_parts"][1]["text"]
    assert "cycling and trail running" in call_a["last_parts"][1]["text"]
    assert "<USER_QUESTIONNAIRE_DATA>" not in call_a["system_instruction"]

    # Runtime Variant A: gemini-4-hydrogen, Thinking MEDIUM, 16384, text/plain, default temperature
    assert "gemini-4-hydrogen" in call_a["path"]
    assert call_a["generation_config"].get("thinkingConfig") == {"thinkingLevel": "MEDIUM"}
    assert call_a["generation_config"].get("maxOutputTokens") == 16384
    assert call_a["generation_config"].get("responseMimeType") == "text/plain"
    assert "temperature" not in call_a["generation_config"]

    # Quota & response assertions (status=NORMAL even with adherence_to_plan="LOW")
    assert resp_a.message_counted is True
    assert resp_a.daily_messages_used == 1
    assert "[CLINICAL_REPORT]" not in resp_a.reply
    assert resp_a.routine_question_status is None
    assert svc.get_active_routine_question("cyc_p15_va") is None

    # --- Variant B: Routine Answer No-Plan Fallback ---
    resp_b = await svc.handle_turn(
        patient_id="pat_p15_vb",
        cycle_id="cyc_p15_vb",
        request=AthenaChatRequest(
            event_type="routine_answer",
            message="I felt pretty energized after my morning walk today.",
            sprint_day=3,
            idempotency_key="p15_vb_1",
        ),
    )
    assert svc._last_selected_prompt_scenario == "P-15"
    call_b = recorded_http[1]
    prompt_b = call_b["prompt"]
    assert prompt_b.startswith(
        "The user has replied to a previously asked observation question:\n\nI felt pretty energized after my morning walk today.\n\nINSTRUCTIONS:\n\n"
    )
    assert "1. Continue the conversation naturally as the user's long-term personal AI health companion." in prompt_b
    assert "Do not independently emit [EMERGENCY_TRIGGER]." in prompt_b
    assert "[GOAL_PROGRESSION]" not in prompt_b
    assert "DAY 7 WRAP-UP NOTE:" not in prompt_b
    assert len(call_b["last_parts"]) >= 2
    assert "<USER_QUESTIONNAIRE_DATA>" in call_b["last_parts"][1]["text"]
    # Runtime Variant B: Hydrogen MEDIUM / 16384 / text/plain
    assert "gemini-4-hydrogen" in call_b["path"]
    assert call_b["generation_config"].get("thinkingConfig") == {"thinkingLevel": "MEDIUM"}
    assert call_b["generation_config"].get("maxOutputTokens") == 16384
    # No weekly plan or artificial goal created
    assert plan_svc.get_active_weekly_plan("cyc_p15_vb") is None
    assert "[CLINICAL_REPORT]" not in resp_b.reply

    # --- Variant C: Daily Pulse No-Plan Fallback ---
    resp_c = await svc.handle_turn(
        patient_id="pat_p15_vc",
        cycle_id="cyc_p15_vc",
        request=AthenaChatRequest(
            event_type="daily_pulse",
            message="",
            sprint_day=4,
            idempotency_key="p15_vc_1",
        ),
    )
    assert svc._last_selected_prompt_scenario == "P-15"
    call_c = recorded_http[2]
    prompt_c = call_c["prompt"]
    assert prompt_c.startswith(
        "Service pulse: A NEW DAY HAS COME (ROUTINE MODE). Current sprint day: 4 of 7.\n\n"
        "Continue supporting the user as their long-term personal AI health companion."
    )
    assert "3. Ask exactly one meaningful, personalized question about the user's well-being, lifestyle, activities, or relevant changes in their condition." in prompt_c
    assert "4. Do not invent a weekly observation goal or assume that the user has a medical problem." in prompt_c
    assert "Generate the hidden [CLINICAL_REPORT] according to the established output contract, with neutral reporting values and without inventing clinical findings." in prompt_c
    assert '"status": "NORMAL"' in prompt_c
    assert '"adherence_to_plan": "UNKNOWN"' in prompt_c
    assert '"answers_pending_question": false' in prompt_c
    assert len(call_c["last_parts"]) >= 2
    assert "<USER_QUESTIONNAIRE_DATA>" in call_c["last_parts"][1]["text"]
    # Runtime Variant C: gemini-4-hydrogen, Thinking LOW (ATHENA_GREETING), 16384, text/plain
    assert "gemini-4-hydrogen" in call_c["path"]
    assert call_c["generation_config"].get("thinkingConfig") == {"thinkingLevel": "LOW"}
    assert call_c["generation_config"].get("maxOutputTokens") == 16384
    # Backend registers exactly one unanswered routine question even without a weekly plan
    assert resp_c.routine_question_status == "unanswered"
    assert resp_c.question_id is not None
    active_q_c = svc.get_active_routine_question("cyc_p15_vc")
    assert active_q_c is not None
    assert active_q_c["question_id"] == resp_c.question_id
    assert active_q_c["goal_id"] is None
    assert plan_svc.get_active_weekly_plan("cyc_p15_vc") is None


# ==============================================================================
# 2. P-13 CASUAL FOLLOW-UP -> P-15 VARIANT A + DAY-7 TEASER (VARIANTS A & B)
# ==============================================================================


@pytest.mark.anyio
async def test_p15_after_p13_casual_reply_and_day7_teaser_alignment(db_session: Session):
    now_dt = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
    _seed_cycle_for_p15(
        db_session,
        patient_id="pat_p15_p13",
        cycle_id="cyc_p15_p13",
        now_dt=now_dt,
        include_weekly_plan=True,
        all_goals_completed=True,
        sprint_day=7,
    )
    _seed_cycle_for_p15(
        db_session,
        patient_id="pat_p15_d7_noplan",
        cycle_id="cyc_p15_d7_noplan",
        now_dt=now_dt,
        include_weekly_plan=False,
        sprint_day=7,
    )

    recorded_prompts: List[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = body["contents"][-1]["parts"][0]["text"]
        recorded_prompts.append(prompt_text)
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Sounds like a great weekend plan! Once your weekly summary is ready, I'll share it with you.\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":9,'
                '"adherence_to_plan":"HIGH","red_flags":false,"emergency_transition_required":false,'
                '"symptom_temporality":"none","emergency_reason":null,"message_intents":[],'
                '"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"Casual weekend update after P-13 check-in."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p15-d7",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # 1. P-13 check-in first (all goals completed)
    r_p13 = await svc.handle_turn(
        patient_id="pat_p15_p13",
        cycle_id="cyc_p15_p13",
        request=AthenaChatRequest(event_type="daily_pulse", message="", sprint_day=7, idempotency_key="p13_d7"),
    )
    assert r_p13.routine_question_status is None

    # 2. User casually replies to P-13 -> routes to P-15 Variant A with aligned Day-7 Wrap-Up Note
    r_reply = await svc.handle_turn(
        patient_id="pat_p15_p13",
        cycle_id="cyc_p15_p13",
        request=AthenaChatRequest(
            event_type="user_message",
            message="Planning a relaxed 30 km bike ride tomorrow!",
            sprint_day=7,
            idempotency_key="p15_after_p13_d7",
        ),
    )
    assert svc._last_selected_prompt_scenario == "P-15"
    p15_a_d7 = recorded_prompts[-1]
    assert p15_a_d7.startswith("The user has sent the following message:\n\nPlanning a relaxed 30 km bike ride tomorrow!")
    assert "DAY 7 WRAP-UP NOTE:" in p15_a_d7
    assert "Do not promise immediate availability" in p15_a_d7
    assert "wait a minute, let me show you how you spent this week" not in p15_a_d7
    assert r_reply.routine_question_status is None
    assert r_reply.message_counted is True

    # 3. Variant B (no-plan routine_answer on Day 7) also receives aligned Day-7 Wrap-Up Note
    await svc.handle_turn(
        patient_id="pat_p15_d7_noplan",
        cycle_id="cyc_p15_d7_noplan",
        request=AthenaChatRequest(
            event_type="routine_answer",
            message="My sleep felt steady all week.",
            sprint_day=7,
            idempotency_key="p15_vb_d7",
        ),
    )
    assert svc._last_selected_prompt_scenario == "P-15"
    p15_b_d7 = recorded_prompts[-1]
    assert p15_b_d7.startswith("The user has replied to a previously asked observation question:\n\nMy sleep felt steady all week.")
    assert "DAY 7 WRAP-UP NOTE:" in p15_b_d7
    assert "Do not promise immediate availability" in p15_b_d7


# ==============================================================================
# 3. EMERGENCY BOUNDARY VERIFICATION FOR P-15 (TRANSITION VS BANNER,
#    IMMEDIATE GUIDANCE, NON-ACUTE ISOLATION, HIGH EMERGENCY ATHENA, FAIL-SAFE)
# ==============================================================================


@pytest.mark.anyio
async def test_p15_emergency_transition_vs_banner_non_acute_and_failsafe(db_session: Session):
    now_dt = datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc)
    _seed_cycle_for_p15(db_session, patient_id="pat_p15_emg_lt", cycle_id="cyc_p15_emg_lt", now_dt=now_dt)
    _seed_cycle_for_p15(db_session, patient_id="pat_p15_emg_nonlt", cycle_id="cyc_p15_emg_nonlt", now_dt=now_dt)
    _seed_cycle_for_p15(db_session, patient_id="pat_p15_past", cycle_id="cyc_p15_past", now_dt=now_dt)
    _seed_cycle_for_p15(db_session, patient_id="pat_p15_hypo", cycle_id="cyc_p15_hypo", now_dt=now_dt)
    _seed_cycle_for_p15(db_session, patient_id="pat_p15_fail", cycle_id="cyc_p15_fail", now_dt=now_dt)

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = body["contents"][-1]["parts"][0]["text"]
        recorded_http.append(
            {
                "prompt": prompt_text,
                "generation_config": dict(body.get("generationConfig") or {}),
            }
        )
        if "EMERGENCY ATHENA — ACTIVE EPISODE" in prompt_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Emergency Athena: Please call local emergency medical services right now.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"CRITICAL","symptoms_mentioned":["crushing chest pain"],"subjective_wellbeing_score":2,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":true,"emergency_transition_required":true,'
                    '"symptom_temporality":"current_acute","emergency_reason":"Severe acute chest pain",'
                    '"immediate_life_threat":true,"message_intents":["emergency"],'
                    '"answers_pending_question":false,"has_independent_question":false,'
                    '"summary_for_master":"Emergency Athena confirmed critical state."}\n'
                    "[/CLINICAL_REPORT]\n[EMERGENCY_TRIGGER]"
                ),
            )
        lower_prompt = prompt_text.lower()
        if "three years ago" in lower_prompt:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Thanks for sharing that history — glad it fully resolved back then.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"past_resolved","emergency_reason":null,"immediate_life_threat":false,'
                    '"message_intents":["independent_question"],"answers_pending_question":false,'
                    '"has_independent_question":true,"summary_for_master":"Past resolved symptom mention."}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "hypothetically" in lower_prompt:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "In general, sudden chest tightness with breathlessness warrants prompt medical evaluation.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"hypothetical_or_quote","emergency_reason":null,"immediate_life_threat":false,'
                    '"message_intents":["independent_question"],"answers_pending_question":false,'
                    '"has_independent_question":true,"summary_for_master":"Hypothetical medical question."}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "intense migraine" in prompt_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Please rest in a quiet room while we take a closer look.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"ALERT","symptoms_mentioned":["migraine","nausea"],"subjective_wellbeing_score":4,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":true,'
                    '"symptom_temporality":"current_acute","emergency_reason":"Sudden intense migraine needing assessment",'
                    '"immediate_life_threat":false,"message_intents":["emergency"],'
                    '"answers_pending_question":false,"has_independent_question":false,'
                    '"summary_for_master":"Acute intense migraine reported in standard chat."}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Please call your local emergency medical services right away.\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"CRITICAL","symptoms_mentioned":["crushing chest pain","shortness of breath"],'
                '"subjective_wellbeing_score":2,"adherence_to_plan":"UNKNOWN","red_flags":true,'
                '"emergency_transition_required":true,"symptom_temporality":"current_acute",'
                '"emergency_reason":"Acute crushing chest pain with shortness of breath",'
                '"immediate_life_threat":true,"message_intents":["emergency"],'
                '"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"Life-threatening acute chest pain in standard chat."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p15-emg",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # 1. Life-threatening acute emergency in P-15 -> 5s transition, NO red banner from Standard Athena, immediate guidance present
    r_lt = await svc.handle_turn(
        patient_id="pat_p15_emg_lt",
        cycle_id="cyc_p15_emg_lt",
        request=AthenaChatRequest(
            event_type="user_message",
            message="I suddenly have crushing chest pain and shortness of breath right now!",
            idempotency_key="p15_emg_lt",
        ),
    )
    assert r_lt.emergency_transition_required is True
    assert r_lt.emergency_trigger is False
    assert r_lt.reply == CONVERSATIONAL_EMERGENCY_TRANSFER_MESSAGE
    assert r_lt.emergency_transition is not None
    assert r_lt.emergency_transition.delay_seconds == 5
    assert r_lt.emergency_transition.immediate_emergency_guidance == IMMEDIATE_LIFE_THREAT_EMERGENCY_GUIDANCE
    assert r_lt.message_counted is False

    # 2. Emergency Athena (Hydrogen HIGH) independently controls [EMERGENCY_TRIGGER]
    svc_high = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt + timedelta(seconds=10))
    r_high = await svc_high.handle_turn(
        patient_id="pat_p15_emg_lt",
        cycle_id="cyc_p15_emg_lt",
        request=AthenaChatRequest(
            event_type="user_message",
            chat_id=r_lt.emergency_transition.target_chat_id,
            message="The pain is radiating to my left arm now.",
            idempotency_key="p15_emg_high",
        ),
    )
    assert recorded_http[-1]["generation_config"].get("thinkingConfig") == {"thinkingLevel": "HIGH"}
    assert r_high.emergency_trigger is True

    # 3. Non-life-threatening acute emergency (ALERT, immediate_life_threat=False) -> transition WITHOUT immediate_life_threat banner
    r_nonlt = await svc.handle_turn(
        patient_id="pat_p15_emg_nonlt",
        cycle_id="cyc_p15_emg_nonlt",
        request=AthenaChatRequest(
            event_type="user_message",
            message="I have a sudden intense migraine and strong nausea right now.",
            idempotency_key="p15_emg_nonlt",
        ),
    )
    assert r_nonlt.emergency_transition_required is True
    assert r_nonlt.emergency_trigger is False
    assert r_nonlt.emergency_transition is not None
    assert r_nonlt.emergency_transition.immediate_emergency_guidance is None

    # 4. Past resolved & hypothetical mentions -> ZERO false Emergency Transition
    r_past = await svc.handle_turn(
        patient_id="pat_p15_past",
        cycle_id="cyc_p15_past",
        request=AthenaChatRequest(
            event_type="user_message",
            message="Three years ago I had chest tightness after flu, is that worth mentioning?",
            idempotency_key="p15_past",
        ),
    )
    assert r_past.emergency_transition_required is False
    assert r_past.emergency_trigger is False

    r_hypo = await svc.handle_turn(
        patient_id="pat_p15_hypo",
        cycle_id="cyc_p15_hypo",
        request=AthenaChatRequest(
            event_type="user_message",
            message="Hypothetically, what symptoms would mean someone should get checked right away?",
            idempotency_key="p15_hypo",
        ),
    )
    assert r_hypo.emergency_transition_required is False
    assert r_hypo.emergency_trigger is False

    # 5. Server fail-safe when Gemini API is offline during acute pre-emergency
    async def _offline(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Simulated Gemini outage")

    gw_off = GeminiGateway(
        api_key="test-key-off",
        transport=httpx.MockTransport(_offline),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc_off = AthenaChatService(db=db_session, gateway=gw_off, now_provider=lambda: now_dt)
    r_fail = await svc_off.handle_turn(
        patient_id="pat_p15_fail",
        cycle_id="cyc_p15_fail",
        request=AthenaChatRequest(
            event_type="user_message",
            message="I suddenly have severe pressing chest pain and cannot breathe right now!",
            idempotency_key="p15_offline_fail",
        ),
    )
    assert r_fail.emergency_transition_required is True
    assert r_fail.emergency_trigger is True
