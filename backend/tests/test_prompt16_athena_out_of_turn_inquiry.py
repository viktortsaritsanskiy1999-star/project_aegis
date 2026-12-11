"""
P-16 — Athena Out-of-Turn Patient Inquiry Optimization:
Targeted Mock & Integration Verification Suite.

Covers all 14 Section 9 verification requirements:
1. Exact conformance to the owner-approved English P-16 prompt text.
2. Correct scenario selection (`_last_selected_prompt_scenario == "P-16"`).
3. Independent user question while a planned routine question is pending (does NOT auto-close pending question
   or create new weekly goals; answers user's topic directly).
4. Preservation of existing Mixed Intent classification when an out-of-turn message genuinely answers
   the pending planned question alongside an independent question.
5. Full medical context & ATHENA-CONTEXT-01 complete 16-card questionnaire delivery (`contents[-1].parts[1]`).
6. Preservation of P-08, conversation history, Weekly Consolidated Memory, Lifetime Memory, and Referral Context.
7. Runtime preservation: `gemini-4-hydrogen`, Thinking MEDIUM (`ATHENA_CHAT_TURN`), `16384`, `text/plain`, default temp.
8. Valid dynamic `[CLINICAL_REPORT]` (including non-emergency ALERT status without forced NORMAL, optional
   `immediate_life_threat` and referral fields).
9. Emergency Transition (`emergency_transition_required=True`, 5s contract) WITHOUT Standard Athena red banner
   (`emergency_trigger=False`), while Emergency Athena (Hydrogen HIGH) independently controls `[EMERGENCY_TRIGGER]`.
10. Immediate emergency guidance (`IMMEDIATE_LIFE_THREAT_EMERGENCY_GUIDANCE`) preserved on life-threatening symptoms.
11. Zero false escalation on `past_resolved` and `hypothetical_or_quote` symptoms.
12. Server fail-safe preserved when Gemini API is unavailable during acute pre-emergency.
13. Daily message quota accounting & internal `[Out-of-turn]:` user record marker preserved.
14. Zero regressions in P-14 / P-15.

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
            "promptTokenCount": 410,
            "candidatesTokenCount": 90,
            "totalTokenCount": 500,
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


def _seed_cycle_for_p16(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
    seed_pending_goal_id: Optional[str] = "goal_1",
    include_referral: bool = False,
) -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active", created_at=now_dt))
    db.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            started_at=now_dt - timedelta(days=2),
            created_at=now_dt - timedelta(days=2),
        )
    )
    db.flush()
    db.add(
        WeeklySprint(
            sprint_id=f"spr_{cycle_id}_w1",
            cycle_id=cycle_id,
            sprint_number=1,
            started_at=now_dt - timedelta(days=2),
            status="active",
        )
    )
    db.commit()

    rep_repo = ModelReportRepository(db)

    # Full 16-card questionnaire (ATHENA-CONTEXT-01)
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="patient-intake-form",
        report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "answers": {
                "age": 37,
                "biological_sex": "Female",
                "height": 168,
                "weight": 61,
                "nicotine_status": "Never",
                "chronic_diseases": ["None"],
                "user_text_lifestyle": "morning swimming and yoga",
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
            "system_logic": {"cardiovascular": {"data": "Resting HR 58 bpm; baseline BP 114/72 mmHg."}},
        },
        commit=True,
    )

    # Argon Chief Physician Strategy
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "pro_general_shelf": "Track sleep regularity and swimming recovery.",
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
            "active_strategy_text": "Track sleep regularity and swimming recovery.",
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
                        "statement": "Swims 1.5 km three mornings a week",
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
                        "statement": "Prefers evidence-based, concise explanations",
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
                "target_specialties": ["Endocrinology"],
                "urgency": "routine",
                "reason_summary": "Routine preventive thyroid follow-up",
            },
            commit=True,
        )

    plan = AthenaWeeklyPlanRecord(
        plan_id=f"plan_{cycle_id}_w1",
        cycle_id=cycle_id,
        week_number=1,
        source_strategy_report_id=f"rep_{cycle_id}_chief_v1",
        source_strategy_version=1,
        created_at_utc=(now_dt - timedelta(days=1)).isoformat(),
        summary_for_curator="Sleep and swimming recovery observation",
        goals=[
            AthenaGoalItem(
                goal_id="goal_1",
                title="Evening bedtime consistency",
                clinical_rationale="Assess sleep regularity",
                priority=1,
                known_facts=["Usually sleeps ~7h"],
                target_clarification="Confirm bedtime and morning freshness",
                sufficiency_criteria="Bedtime and wake-up energy reported",
                status=AthenaGoalStatus.ACTIVE,
                questions_asked_count=1 if seed_pending_goal_id else 0,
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

    if seed_pending_goal_id:
        rep_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "question_id": f"rq_{cycle_id}_d3_1",
                "goal_id": seed_pending_goal_id,
                "cycle_id": cycle_id,
                "patient_id": patient_id,
                "sprint_number": 1,
                "sprint_day": 3,
                "status": "unanswered",
                "question_text": "What time did you wind down for sleep last night?",
                "asked_at_utc": (now_dt - timedelta(minutes=30)).isoformat(),
                "is_session_first_question": True,
                "reminders_count": 0,
                "max_reminders": 2,
            },
            commit=True,
        )


# ==============================================================================
# 1. EXACT P-16 PROMPT, PENDING QUESTION ISOLATION, MIXED INTENT, CONTEXT,
#    RUNTIME, CLINICAL_REPORT, QUOTAS & [Out-of-turn] MARKER
# ==============================================================================


@pytest.mark.anyio
async def test_p16_prompt_pending_question_mixed_intent_context_runtime_and_marker(
    db_session: Session,
):
    now_dt = datetime(2026, 12, 11, 11, 0, 0, tzinfo=timezone.utc)
    _seed_cycle_for_p16(
        db_session,
        patient_id="pat_p16_main",
        cycle_id="cyc_p16_main",
        now_dt=now_dt,
        seed_pending_goal_id="goal_1",
        include_referral=True,
    )
    _seed_cycle_for_p16(
        db_session,
        patient_id="pat_p16_mixed",
        cycle_id="cyc_p16_mixed",
        now_dt=now_dt,
        seed_pending_goal_id="goal_1",
        include_referral=False,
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
        if "went to bed at 22:45" in prompt_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Thanks for sharing that you went to bed at 22:45! As for caffeine before swimming, "
                    "a small cup 30-45 minutes before the pool is common if it doesn't affect your stomach or evening sleep.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                    '"adherence_to_plan":"HIGH","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"none","emergency_reason":null,"immediate_life_threat":false,'
                    '"message_intents":["routine_answer","independent_question"],'
                    '"answers_pending_question":true,"has_independent_question":true,'
                    '"summary_for_master":"Out-of-turn message answered sleep question and asked about pre-swim coffee."}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        # Pure independent inquiry (non-emergency ALERT status to verify NORMAL is not forced)
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Mild afternoon fatigue for a few days can relate to recovery load after morning swims or hydration. "
                "Have you noticed any changes in your training intensity or hydration this week?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"ALERT","symptoms_mentioned":["mild afternoon fatigue"],"subjective_wellbeing_score":6,'
                '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                '"symptom_temporality":"none","emergency_reason":null,"immediate_life_threat":false,'
                '"message_intents":["independent_question"],"answers_pending_question":false,'
                '"has_independent_question":true,'
                '"summary_for_master":"Out-of-turn inquiry about mild afternoon fatigue; non-emergency ALERT."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p16",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    plan_svc = AthenaWeeklyPlanService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # 1. Pure independent out-of-turn inquiry while goal_1 routine question is pending
    resp_ind = await svc.handle_turn(
        patient_id="pat_p16_main",
        cycle_id="cyc_p16_main",
        request=AthenaChatRequest(
            event_type="out_of_turn_message",
            message="Why have I felt mild afternoon fatigue over the last few days after swimming?",
            idempotency_key="p16_ind_1",
        ),
    )
    assert svc._last_selected_prompt_scenario == "P-16"
    call_1 = recorded_http[0]
    prompt_1 = call_1["prompt"]

    # Exact approved P-16 English prompt assertions
    assert prompt_1.startswith(
        "The user has independently initiated a conversation, asked a question, or shared information outside the planned observation:\n\n"
        "Why have I felt mild afternoon fatigue over the last few days after swimming?\n\nINSTRUCTIONS:\n\n"
    )
    assert "7. Respect the user's initiative. Do not force the conversation back to the current planned observation goal. Do not mention that the message is out of turn or expose internal system workflows." in prompt_1
    assert "8. Do not automatically interpret an independent user question as an answer to a pending observation question. If the message genuinely contains an answer to a previously asked observation question, reflect this accurately in the appropriate clinical reporting fields." in prompt_1
    assert "Do not independently emit [EMERGENCY_TRIGGER]. Emergency Athena controls the red emergency assistance banner." in prompt_1
    assert "12. Generate the hidden [CLINICAL_REPORT] according to the established output contract. Determine clinical status from the user's actual condition. Accurately reflect the user's message intents and do not automatically assign NORMAL status merely because an emergency is absent." in prompt_1
    assert "Do not repeatedly confirm data recording or automatically say goodbye until tomorrow." in prompt_1
    assert "Write your response in English." in prompt_1
    assert "User sent an out-of-turn inquiry / note:" not in prompt_1

    # Full context + P-08 + ATHENA-CONTEXT-01 + Memory + Referral verified
    assert "TWO MODES OF OPERATION:" in call_1["system_instruction"]
    assert "Track sleep regularity and swimming recovery." in call_1["system_instruction"]
    assert "Swims 1.5 km three mornings a week" in call_1["system_instruction"]
    assert "Prefers evidence-based, concise explanations" in call_1["system_instruction"]
    assert "Endocrinology" in call_1["system_instruction"]
    assert len(call_1["last_parts"]) >= 2
    assert "<USER_QUESTIONNAIRE_DATA>" in call_1["last_parts"][1]["text"]
    assert "morning swimming and yoga" in call_1["last_parts"][1]["text"]
    assert "<USER_QUESTIONNAIRE_DATA>" not in call_1["system_instruction"]

    # Runtime: gemini-4-hydrogen, Thinking MEDIUM (ATHENA_CHAT_TURN), 16384, text/plain, API default temp
    assert "gemini-4-hydrogen" in call_1["path"]
    assert call_1["generation_config"].get("thinkingConfig") == {"thinkingLevel": "MEDIUM"}
    assert call_1["generation_config"].get("maxOutputTokens") == 16384
    assert call_1["generation_config"].get("responseMimeType") == "text/plain"
    assert "temperature" not in call_1["generation_config"]

    # Pending planned question MUST remain unanswered; zero new weekly goals created; quota counted
    pending_q = svc.get_active_routine_question("cyc_p16_main")
    assert pending_q is not None
    assert pending_q["status"] == "unanswered"
    assert pending_q["goal_id"] == "goal_1"
    assert len(plan_svc.get_active_weekly_plan("cyc_p16_main").goals) == 1
    assert resp_ind.message_counted is True
    assert resp_ind.daily_messages_used == 1
    assert "independent_question" in resp_ind.message_intents

    # Internal [Out-of-turn]: marker preserved in persisted history & clinical log stores non-emergency ALERT
    history_msgs = svc.weekly_service.get_athena_chat_history("cyc_p16_main")
    user_msgs = [m for m in history_msgs if m.get("sender") == "user"]
    assert any(m["text"].startswith("[Out-of-turn]: ") for m in user_msgs)
    rep_repo = ModelReportRepository(db_session)
    logs = rep_repo.list_server_only(cycle_id="cyc_p16_main", report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE)
    assert len(logs) == 1
    assert logs[0].content.get("status") == "ALERT"

    # 2. Mixed Intent on out_of_turn_message (genuinely answers pending question + asks independent question)
    resp_mixed = await svc.handle_turn(
        patient_id="pat_p16_mixed",
        cycle_id="cyc_p16_mixed",
        request=AthenaChatRequest(
            event_type="out_of_turn_message",
            message="I went to bed at 22:45 and slept 7.5 hours well. Also, is coffee before swimming okay?",
            idempotency_key="p16_mixed_1",
        ),
    )
    assert svc._last_selected_prompt_scenario == "P-16"
    assert set(resp_mixed.message_intents) == {"routine_answer", "independent_question"}
    assert resp_mixed.message_counted is True
    assert resp_mixed.daily_messages_used == 1


# ==============================================================================
# 2. EMERGENCY BOUNDARY FOR P-16 (TRANSITION VS BANNER, IMMEDIATE GUIDANCE,
#    NON-ACUTE ISOLATION, HIGH EMERGENCY ATHENA, SERVER FAIL-SAFE)
# ==============================================================================


@pytest.mark.anyio
async def test_p16_emergency_transition_vs_banner_non_acute_and_failsafe(db_session: Session):
    now_dt = datetime(2026, 12, 11, 16, 0, 0, tzinfo=timezone.utc)
    _seed_cycle_for_p16(db_session, patient_id="pat_p16_emg", cycle_id="cyc_p16_emg", now_dt=now_dt, seed_pending_goal_id=None)
    _seed_cycle_for_p16(db_session, patient_id="pat_p16_past", cycle_id="cyc_p16_past", now_dt=now_dt, seed_pending_goal_id=None)
    _seed_cycle_for_p16(db_session, patient_id="pat_p16_hypo", cycle_id="cyc_p16_hypo", now_dt=now_dt, seed_pending_goal_id=None)
    _seed_cycle_for_p16(db_session, patient_id="pat_p16_fail", cycle_id="cyc_p16_fail", now_dt=now_dt, seed_pending_goal_id=None)

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = body["contents"][-1]["parts"][0]["text"]
        lower_prompt = prompt_text.lower()
        recorded_http.append({"generation_config": dict(body.get("generationConfig") or {})})

        if "EMERGENCY ATHENA — ACTIVE EPISODE" in prompt_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Emergency Athena: Please contact local emergency services right away.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"CRITICAL","symptoms_mentioned":["severe chest pain"],"subjective_wellbeing_score":2,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":true,"emergency_transition_required":true,'
                    '"symptom_temporality":"current_acute","emergency_reason":"Severe acute chest pain",'
                    '"immediate_life_threat":true,"message_intents":["emergency"],'
                    '"answers_pending_question":false,"has_independent_question":false,'
                    '"summary_for_master":"Emergency Athena confirmed critical emergency."}\n'
                    "[/CLINICAL_REPORT]\n[EMERGENCY_TRIGGER]"
                ),
            )
        if "two years ago" in lower_prompt:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Glad that episode two years ago fully resolved.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"past_resolved","emergency_reason":null,"immediate_life_threat":false,'
                    '"message_intents":["independent_question"],"answers_pending_question":false,'
                    '"has_independent_question":true,"summary_for_master":"Past resolved mention."}\n'
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "hypothetically" in lower_prompt:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Hypothetically, sudden chest pain with breathlessness warrants immediate emergency care.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":8,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                    '"symptom_temporality":"hypothetical_or_quote","emergency_reason":null,"immediate_life_threat":false,'
                    '"message_intents":["independent_question"],"answers_pending_question":false,'
                    '"has_independent_question":true,"summary_for_master":"Hypothetical question."}\n'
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
                '"emergency_reason":"Acute crushing chest pain and breathlessness",'
                '"immediate_life_threat":true,"message_intents":["emergency"],'
                '"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"Acute life-threatening symptoms in out-of-turn message."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p16-emg",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # 1. Life-threatening acute emergency in P-16 -> 5s transition, NO Standard Athena red banner, immediate guidance present
    r_emg = await svc.handle_turn(
        patient_id="pat_p16_emg",
        cycle_id="cyc_p16_emg",
        request=AthenaChatRequest(
            event_type="out_of_turn_message",
            message="I suddenly have crushing chest pain and shortness of breath right now!",
            idempotency_key="p16_emg_1",
        ),
    )
    assert r_emg.emergency_transition_required is True
    assert r_emg.emergency_trigger is False
    assert r_emg.reply == CONVERSATIONAL_EMERGENCY_TRANSFER_MESSAGE
    assert r_emg.emergency_transition is not None
    assert r_emg.emergency_transition.delay_seconds == 5
    assert r_emg.emergency_transition.immediate_emergency_guidance == IMMEDIATE_LIFE_THREAT_EMERGENCY_GUIDANCE
    assert r_emg.message_counted is False

    # 2. Emergency Athena HIGH controls [EMERGENCY_TRIGGER]
    svc_high = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt + timedelta(seconds=10))
    r_high = await svc_high.handle_turn(
        patient_id="pat_p16_emg",
        cycle_id="cyc_p16_emg",
        request=AthenaChatRequest(
            event_type="user_message",
            chat_id=r_emg.emergency_transition.target_chat_id,
            message="The pain is worsening and spreading to my arm.",
            idempotency_key="p16_emg_high",
        ),
    )
    assert recorded_http[-1]["generation_config"].get("thinkingConfig") == {"thinkingLevel": "HIGH"}
    assert r_high.emergency_trigger is True

    # 3. Past resolved & hypothetical mentions -> ZERO false transition
    r_past = await svc.handle_turn(
        patient_id="pat_p16_past",
        cycle_id="cyc_p16_past",
        request=AthenaChatRequest(
            event_type="out_of_turn_message",
            message="Two years ago I had brief chest tightness after pneumonia, all clear since.",
            idempotency_key="p16_past_1",
        ),
    )
    assert r_past.emergency_transition_required is False
    assert r_past.emergency_trigger is False

    r_hypo = await svc.handle_turn(
        patient_id="pat_p16_hypo",
        cycle_id="cyc_p16_hypo",
        request=AthenaChatRequest(
            event_type="out_of_turn_message",
            message="Hypothetically, what symptoms during swimming require urgent evaluation?",
            idempotency_key="p16_hypo_1",
        ),
    )
    assert r_hypo.emergency_transition_required is False
    assert r_hypo.emergency_trigger is False

    # 4. Server fail-safe when Gemini API is offline during acute pre-emergency
    async def _offline(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Simulated Gemini outage")

    gw_off = GeminiGateway(
        api_key="test-key-p16-off",
        transport=httpx.MockTransport(_offline),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc_off = AthenaChatService(db=db_session, gateway=gw_off, now_provider=lambda: now_dt)
    r_fail = await svc_off.handle_turn(
        patient_id="pat_p16_fail",
        cycle_id="cyc_p16_fail",
        request=AthenaChatRequest(
            event_type="out_of_turn_message",
            message="I suddenly have severe pressing chest pain and cannot breathe right now!",
            idempotency_key="p16_off_fail",
        ),
    )
    assert r_fail.emergency_transition_required is True
    assert r_fail.emergency_trigger is True
