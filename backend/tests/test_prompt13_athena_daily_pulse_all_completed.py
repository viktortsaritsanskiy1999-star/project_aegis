"""
P-13 — Athena Daily Pulse: Supportive Check-In (No Available Active Goals):
Targeted Mock & Integration Verification Suite.

Verifies:
1. Exact verbatim approved English prompt, original signature `(cycle_id, sprint_day)`,
   preserved scenario marker `Service pulse: DAILY PULSE (ALL WEEKLY GOALS COMPLETED).`,
   12-field `[CLINICAL_REPORT]` with `status="NORMAL"` and `adherence_to_plan="UNKNOWN"`
   (compatible with `AthenaClinicalLogEntry` and optional `P-08` referral fields),
   and isolation from sibling prompts (`P-08`, `P-10`, `P-11`, `P-12`, `P-14`, `P-41`).
2. `daily_pulse` entry point when all goals are COMPLETED AND mock reply contains an
   informal optional question:
   - Preserves `P-08`, Argon strategy, M1, Weekly/Lifetime memory, conversation history.
   - Excludes full `ATHENA-CONTEXT-01` `<USER_QUESTIONNAIRE_DATA>` (`len(parts) == 1`).
   - Preserves runtime: `gemini-4-hydrogen`, Thinking `LOW`, `ATHENA_GREETING`, `16384`,
     `text/plain`, API default temperature.
   - Strips `[CLINICAL_REPORT]` from user reply and persisted chat history.
   - Persists clinical log with `status="NORMAL"` and `adherence_to_plan="UNKNOWN"`.
   - Does NOT register any `athena_routine_question` (`question_id=None`, `routine_question_status=None`),
     does NOT modify weekly plan / Goal Progression, does NOT consume user quota, and emits NOTIF-01.
   - User's casual reply to Athena's informal question routes to Standard Chat (`P-15`),
     NOT `P-14`, and respects standard quota behavior without creating routine reminders.
   - Subsequent acute symptom message still triggers Emergency escalation cleanly.
3. `daily_pulse` entry point when NO active goals are available WITHOUT full completion
   (e.g., `UNRESOLVED` / `DEFERRED` goals) AND mock reply contains NO question:
   - Triggers `P-13` cleanly, excludes `<USER_QUESTIONNAIRE_DATA>`, sets `adherence_to_plan="UNKNOWN"`,
     registers zero `athena_routine_question`, and preserves `UNRESOLVED`/`DEFERRED` goal statuses.
4. `first_planned_question` entry point fallback to `P-13` when no active goals are available:
   - Triggers `P-13`, excludes `<USER_QUESTIONNAIRE_DATA>`, registers zero `athena_routine_question`,
     and consumes zero user quota.

Real Gemini generation calls: strictly 0 (httpx.MockTransport only).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import inspect
import json
import re
from typing import Any, Dict, List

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
from app.services.gemini_gateway import GeminiGateway
from app.services.questionnaire_context_service import RAW_USER_ANAMNESIS_REPORT_TYPE
from app.services.user_notification_service import UserNotificationService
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
            "promptTokenCount": 1100,
            "candidatesTokenCount": 130,
            "thoughtsTokenCount": 50,
            "totalTokenCount": 1280,
        },
    }


@pytest.fixture
def db_session(tmp_path):
    db_file = tmp_path / "p13_test.db"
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


def _seed_cycle_for_p13(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
    goals: List[AthenaGoalItem],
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

    # Full raw questionnaire present in DB (must NOT be attached to P-13 per ATHENA-CONTEXT-01)
    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_raw_anamnesis_v1",
            cycle_id=cycle_id,
            model="patient-intake-form",
            report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "answers": {
                    "age": 35,
                    "biological_sex": "Male",
                    "user_text_hobby": "RAW_QUESTIONNAIRE_ONLY_TOKEN_MUST_NOT_APPEAR_IN_P13",
                }
            },
            created_at=now_dt,
        )
    )

    # M1 factual context
    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_m1_v1",
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type="preparatory_anamnesis_m1",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "user_view": {"summary": f"M1_SUMMARY_{cycle_id}: Active adult enjoying weekend cycling."},
                "system_logic": {"cardiovascular": {"data": "Resting HR ~60 bpm."}},
            },
            created_at=now_dt,
        )
    )

    # Weekly Consolidated Memory & Lifetime Memory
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
                "archived_standard_message_count": 3,
                "memory": {
                    "patient_reported_significant_facts": [
                        {
                            "fact_id": f"fact_{cycle_id}_cycling",
                            "statement": f"WEEKLY_MEM_{cycle_id}: Enjoys weekend cycling rides",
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
                "source_cycle_id": "cyc_prior",
                "target_cycle_id": cycle_id,
                "lifetime_memory_version": 1,
                "created_at_utc": now_dt.isoformat(),
                "lifetime_memory": {
                    "enduring_personal_and_lifestyle_facts": [
                        {
                            "lifetime_fact_id": f"life_{cycle_id}_coffee",
                            "statement": f"LIFETIME_MEM_{cycle_id}: Prefers morning pour-over coffee",
                            "attribution": "patient_statement",
                            "persistence_class": "enduring_personal_fact",
                            "still_active_expectation": "enduring_trait_or_preference",
                            "source_cycle_id": "cyc_prior",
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

    # Prior chat history for personalization continuity
    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_hist_v1",
            cycle_id=cycle_id,
            model="athena-chat",
            report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "chat_id": f"chat_{cycle_id}_w1",
                "chat_type": "weekly",
                "messages": [
                    {
                        "message_id": "msg_hist_1",
                        "sender": "user",
                        "text": "PRIOR_HISTORY_NOTE: Planning a short park ride this Saturday.",
                        "created_at": (now_dt - timedelta(days=1)).isoformat(),
                    },
                    {
                        "message_id": "msg_hist_2",
                        "sender": "curator",
                        "text": "Sounds like a lovely plan for Saturday!",
                        "created_at": (now_dt - timedelta(days=1, minutes=-1)).isoformat(),
                    },
                ],
            },
            created_at=now_dt - timedelta(days=1),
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
            content={
                "pro_general_shelf": f"ARGON_STRATEGY_{cycle_id}: Gentle supportive preventive observation.",
                "pro_training_shelf": "Internal chief background.",
            },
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
                "active_strategy_text": f"ARGON_STRATEGY_{cycle_id}: Gentle supportive preventive observation.",
                "clinical_background_text": "Internal chief background.",
                "deputy_synthesis_text": "Deputy synthesis.",
                "strategy_version": 1,
                "source_consilium": "primary_consilium",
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
                "summary": "Initial assessment complete.",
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
        summary_for_curator="Weekly observation plan.",
        goals=goals,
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
# 1. VERBATIM APPROVED PROMPT, SIGNATURE, 12-FIELD CLINICAL_REPORT & ISOLATION
# ==============================================================================


def test_p13_approved_prompt_signature_clinical_report_and_isolation():
    sig = inspect.signature(build_athena_daily_pulse_all_completed_prompt)
    assert list(sig.parameters.keys()) == ["cycle_id", "sprint_day"]

    prompt = build_athena_daily_pulse_all_completed_prompt(cycle_id="cyc_123", sprint_day=5)

    expected_prefix = """Service pulse: DAILY PULSE (ALL WEEKLY GOALS COMPLETED). Current sprint day: 5 of 7.

There are currently no active planned observation questions requiring further discussion.

Continue building a natural, supportive relationship with the user as their long-term personal AI health companion.

INSTRUCTIONS:

1. Greet the user warmly and naturally, unless they have already been greeted in the current interaction.

2. Personalize your message using the available anamnesis, established facts, previous conversations, health observations, and accumulated knowledge about the user's lifestyle, interests, and habits.

3. When appropriate, initiate a light, informal conversation about the user's day, activities, interests, plans, or general well-being. You may ask one natural, optional question based on what you already know about the user.

4. Do not invent new medical goals, clinical questionnaires, tests, or filler questions. Do not turn informal conversation into a medical assessment.

5. Offer positive feedback or encouragement when supported by available evidence. Do not infer that the user is healthy, in good physical condition, or free of medical concerns solely because there are no active observation questions.

6. Avoid mentioning internal weekly plans, goal completion, clinical workflows, or system processes unless relevant to the conversation.

7. Avoid repetitive greetings, formulaic messages, and unnecessary reminders. A simple friendly message without a question is perfectly acceptable.

8. Do not pressure the user to respond. Do not invent personal circumstances, habits, symptoms, or changes in the user's condition.

Keep your message brief, warm, personal, and natural.

Write your message in English.

At the end of your response, generate the hidden [CLINICAL_REPORT] according to the established output contract, with the status set to NORMAL."""

    assert prompt.startswith(expected_prefix)
    # Zero legacy Russian instructions or overclaimed completion text
    assert "Вы — Афина" not in prompt
    assert "Все запланированные клинические цели" not in prompt
    assert "Все цели недели завершены" not in prompt

    # 12-field [CLINICAL_REPORT] with adherence_to_plan="UNKNOWN" validates strictly against AthenaClinicalLogEntry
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
        "summary_for_master": "Supportive daily check-in; no active planned question was asked.",
    }
    validated = AthenaClinicalLogEntry.model_validate(parsed)
    assert validated.status == "NORMAL"
    assert validated.adherence_to_plan == "UNKNOWN"
    assert validated.red_flags is False
    assert validated.emergency_transition_required is False

    # Compatible with optional P-08 referral fields
    with_ref = dict(parsed)
    with_ref["referral_visit_event"] = "NONE"
    with_ref["referral_visit_context_note"] = None
    assert AthenaClinicalLogEntry.model_validate(with_ref).referral_visit_event == "NONE"

    # Sibling prompts P-08, P-10, P-11, P-12, P-14, P-41 remain untouched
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
    assert "Service pulse: A NEW DAY HAS COME (ROUTINE MODE)." in build_athena_daily_pulse_question_prompt(
        sprint_day=2,
        goal_id="goal_1",
        goal_title="G",
        target_clarification="T",
        clinical_rationale="R",
        known_facts=["F"],
        pro_strategy_focus="S",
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
# 2. COMPLETED GOALS + INFORMAL QUESTION -> NO ROUTINE QUESTION -> STANDARD CHAT (P-15) -> EMERGENCY
# ==============================================================================


@pytest.mark.anyio
async def test_p13_completed_goals_informal_question_standard_chat_routing_quota_and_emergency(
    db_session: Session,
    monkeypatch,
):
    now_dt = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p13_completed"
    cycle_id = "cyc_p13_completed"

    _seed_cycle_for_p13(
        db_session,
        patient_id=patient_id,
        cycle_id=cycle_id,
        now_dt=now_dt,
        goals=[
            AthenaGoalItem(
                goal_id="goal_done_1",
                title="Evening sleep consistency",
                clinical_rationale="Baseline sleep rhythm.",
                priority=1,
                known_facts=["Sleeps around 11 PM"],
                target_clarification="Bedtime consistency",
                sufficiency_criteria="Confirmed",
                status=AthenaGoalStatus.COMPLETED,
                questions_asked_count=1,
            )
        ],
    )

    emitted_notifs: List[Dict[str, Any]] = []

    def _capture_notif(self, *, patient_id: str, cycle_id: str, chat_id: str, message_id: str):
        emitted_notifs.append({"patient_id": patient_id, "cycle_id": cycle_id, "message_id": message_id})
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
        if "DAILY PULSE (ALL WEEKLY GOALS COMPLETED)" in last_user_text:
            # Mock reply WITH an informal optional question
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Good morning! Hope your week is going well — are you still looking forward to that park bike ride on Saturday?\n\n"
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
                    '  "summary_for_master": "Supportive daily check-in; no active planned question was asked."\n'
                    "}\n"
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "chest pain" in last_user_text.lower():
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Please sit down immediately and contact local emergency services if chest pain persists.\n\n"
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
        # Standard Chat (P-15) response to casual user reply
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "That sounds wonderful — hope the weather holds up nicely for your ride!\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                '"symptom_temporality":"none","emergency_reason":null,"message_intents":["independent_question"],'
                '"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"Casual conversation about weekend bike ride."}\n'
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
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # 1. Trigger daily_pulse -> routes to P-13
    p13_resp = await svc.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="daily_pulse",
            sprint_day=4,
            idempotency_key="p13_completed_dp_d4",
        ),
    )

    assert len(recorded_http) == 1
    call = recorded_http[0]

    # Existing context preserved (P-08, M1, Argon, Weekly/Lifetime memory, chat history)
    assert "HIDDEN CLINICAL REPORTING RULE (MANDATORY):" in call["system_instruction"]
    assert f"M1_SUMMARY_{cycle_id}" in call["system_instruction"]
    assert f"ARGON_STRATEGY_{cycle_id}" in call["system_instruction"]
    assert f"WEEKLY_MEM_{cycle_id}" in call["system_instruction"]
    assert f"LIFETIME_MEM_{cycle_id}" in call["system_instruction"]
    all_contents_text = "\n".join(
        p.get("text") or ""
        for turn in call["contents"]
        for p in (turn.get("parts") or [])
    )
    assert "PRIOR_HISTORY_NOTE" in all_contents_text

    # ATHENA-CONTEXT-01 full questionnaire strictly EXCLUDED in P-13
    assert len(call["last_parts"]) == 1
    assert "<USER_QUESTIONNAIRE_DATA>" not in all_contents_text
    assert "<USER_QUESTIONNAIRE_DATA>" not in call["system_instruction"]
    assert "RAW_QUESTIONNAIRE_ONLY_TOKEN_MUST_NOT_APPEAR_IN_P13" not in json.dumps(call)

    # Runtime preserved: Hydrogen LOW, ATHENA_GREETING, 16384, text/plain, API default temp
    assert call["path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
    assert call["generation_config"].get("thinkingConfig") == {"thinkingLevel": "LOW"}
    assert call["generation_config"].get("maxOutputTokens") == 16384
    assert call["generation_config"].get("responseMimeType") != "application/json"
    assert "temperature" not in call["generation_config"]

    # Hidden block stripped from user reply; clinical log saved with status=NORMAL & adherence_to_plan=UNKNOWN
    assert "[CLINICAL_REPORT]" not in p13_resp.reply
    assert "[/CLINICAL_REPORT]" not in p13_resp.reply
    assert "park bike ride" in p13_resp.reply.lower()

    rep_repo = ModelReportRepository(db_session)
    logs = rep_repo.list_server_only(cycle_id=cycle_id, report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE)
    assert len(logs) == 1
    assert logs[0].content["status"] == "NORMAL"
    assert logs[0].content["adherence_to_plan"] == "UNKNOWN"
    assert logs[0].content["red_flags"] is False

    # NO athena_routine_question registered despite informal question in reply; zero quota consumed; NOTIF-01 emitted
    assert p13_resp.question_id is None
    assert p13_resp.routine_question_status is None
    assert svc.get_active_routine_question(cycle_id) is None
    assert rep_repo.list_server_only(cycle_id=cycle_id, report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE) == []
    assert p13_resp.message_counted is False
    assert p13_resp.daily_messages_used == 0
    assert len(emitted_notifs) == 1

    # Weekly plan unchanged (still 1 completed goal, no invented goals, no Goal Progression)
    plans_after_p13 = rep_repo.list_server_only(cycle_id=cycle_id, report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE)
    assert len(plans_after_p13) == 1
    assert len(plans_after_p13[0].content["goals"]) == 1
    assert plans_after_p13[0].content["goals"][0]["status"] == "completed"

    # 2. User replies casually to Athena's informal question -> routes to Standard Chat (P-15), NOT P-14
    svc_reply = AthenaChatService(
        db=db_session, gateway=gw, now_provider=lambda: now_dt + timedelta(minutes=15)
    )
    casual_resp = await svc_reply.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="user_message",
            message="Yes, really looking forward to the bike ride on Saturday!",
            idempotency_key="p13_casual_reply_1",
        ),
    )
    assert len(recorded_http) == 2
    # Must use Standard Chat (P-15), NEVER Goal Progression (P-14)
    assert "The user has replied to a planned observation question:" not in recorded_http[1]["last_user_text"]
    assert "The user has sent the following message:\n\nYes, really looking forward to the bike ride on Saturday!" in recorded_http[1]["last_user_text"]
    assert casual_resp.routine_question_status is None
    assert svc_reply.get_active_routine_question(cycle_id) is None
    # Standard chat quota behavior preserved (counts user message in regular chat)
    assert casual_resp.message_counted is True
    assert casual_resp.daily_messages_used == 1

    # 3. Emergency escalation remains completely intact after P-13
    svc_emg = AthenaChatService(
        db=db_session, gateway=gw, now_provider=lambda: now_dt + timedelta(minutes=25)
    )
    emg_resp = await svc_emg.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="user_message",
            message="I suddenly have severe pressing chest pain and shortness of breath right now!",
            idempotency_key="p13_emg_after_checkin",
        ),
    )
    assert emg_resp.emergency_transition_required is True or emg_resp.emergency_trigger is True


# ==============================================================================
# 3. NO AVAILABLE GOALS WITHOUT FULL COMPLETION (UNRESOLVED / DEFERRED) + NO-QUESTION REPLY
#    AND BOTH ENTRY POINTS (daily_pulse & first_planned_question)
# ==============================================================================


@pytest.mark.anyio
async def test_p13_unresolved_deferred_goals_without_question_and_both_entry_points(
    db_session: Session,
):
    now_dt = datetime(2026, 12, 10, 11, 0, 0, tzinfo=timezone.utc)

    # Cycle A: UNRESOLVED + DEFERRED goals (NOT completed!) via daily_pulse
    _seed_cycle_for_p13(
        db_session,
        patient_id="pat_p13_unres",
        cycle_id="cyc_p13_unres",
        now_dt=now_dt,
        goals=[
            AthenaGoalItem(
                goal_id="goal_u1",
                title="Morning heart rate variability",
                clinical_rationale="Check trend",
                priority=1,
                known_facts=[],
                target_clarification="Morning feel",
                sufficiency_criteria="Confirmed",
                status=AthenaGoalStatus.UNRESOLVED,
                questions_asked_count=2,
            ),
            AthenaGoalItem(
                goal_id="goal_d2",
                title="Evening meal timing",
                clinical_rationale="Check late meals",
                priority=2,
                known_facts=[],
                target_clarification="Dinner time",
                sufficiency_criteria="Confirmed",
                status=AthenaGoalStatus.DEFERRED,
                questions_asked_count=2,
            ),
        ],
    )

    # Cycle B: No available goals via first_planned_question entry point
    _seed_cycle_for_p13(
        db_session,
        patient_id="pat_p13_fpq",
        cycle_id="cyc_p13_fpq",
        now_dt=now_dt,
        goals=[
            AthenaGoalItem(
                goal_id="goal_d_fpq",
                title="Exhausted unresolved check",
                clinical_rationale="Exhausted",
                priority=1,
                known_facts=[],
                target_clarification="Check",
                sufficiency_criteria="Confirmed",
                status=AthenaGoalStatus.UNRESOLVED,
                questions_asked_count=2,
            )
        ],
    )

    recorded_bodies: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_bodies.append(body)
        # Mock friendly supportive reply WITHOUT any question
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Wishing you a calm and pleasant day ahead — I'm always here whenever you feel like chatting.\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                '"adherence_to_plan":"UNKNOWN","red_flags":false,"emergency_transition_required":false,'
                '"symptom_temporality":"none","emergency_reason":null,"message_intents":[],'
                '"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"Supportive daily check-in; no active planned question was asked."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p13-both",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    rep_repo = ModelReportRepository(db_session)

    # Entry point 1: daily_pulse with UNRESOLVED/DEFERRED goals (none completed)
    resp_dp = await svc.handle_turn(
        patient_id="pat_p13_unres",
        cycle_id="cyc_p13_unres",
        request=AthenaChatRequest(
            event_type="daily_pulse",
            sprint_day=5,
            idempotency_key="p13_unres_dp",
        ),
    )
    assert len(recorded_bodies) == 1
    dp_parts = recorded_bodies[0]["contents"][-1]["parts"]
    assert "Service pulse: DAILY PULSE (ALL WEEKLY GOALS COMPLETED). Current sprint day: 5 of 7." in dp_parts[0]["text"]
    assert "There are currently no active planned observation questions requiring further discussion." in dp_parts[0]["text"]
    assert len(dp_parts) == 1
    assert "<USER_QUESTIONNAIRE_DATA>" not in json.dumps(recorded_bodies[0])
    assert "[CLINICAL_REPORT]" not in resp_dp.reply
    assert "?" not in resp_dp.reply  # Friendly message without question handled cleanly
    assert resp_dp.question_id is None
    assert resp_dp.routine_question_status is None
    assert svc.get_active_routine_question("cyc_p13_unres") is None
    assert resp_dp.message_counted is False

    # Verify adherence_to_plan == UNKNOWN (not HIGH!) and goals still UNRESOLVED / DEFERRED
    dp_logs = rep_repo.list_server_only(cycle_id="cyc_p13_unres", report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE)
    assert dp_logs[0].content["adherence_to_plan"] == "UNKNOWN"
    dp_plan = rep_repo.list_server_only(cycle_id="cyc_p13_unres", report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE)[0].content
    assert [g["status"] for g in dp_plan["goals"]] == ["unresolved", "deferred"]

    # Entry point 2: first_planned_question fallback to P-13
    resp_fpq = await svc.handle_turn(
        patient_id="pat_p13_fpq",
        cycle_id="cyc_p13_fpq",
        request=AthenaChatRequest(
            event_type="first_planned_question",
            message="",
            sprint_day=1,
            idempotency_key="p13_fpq_fallback",
        ),
    )
    assert len(recorded_bodies) == 2
    fpq_parts = recorded_bodies[1]["contents"][-1]["parts"]
    assert "Service pulse: DAILY PULSE (ALL WEEKLY GOALS COMPLETED). Current sprint day: 1 of 7." in fpq_parts[0]["text"]
    assert len(fpq_parts) == 1
    assert "<USER_QUESTIONNAIRE_DATA>" not in json.dumps(recorded_bodies[1])
    assert resp_fpq.question_id is None
    assert resp_fpq.routine_question_status is None
    assert svc.get_active_routine_question("cyc_p13_fpq") is None
    assert resp_fpq.message_counted is False
