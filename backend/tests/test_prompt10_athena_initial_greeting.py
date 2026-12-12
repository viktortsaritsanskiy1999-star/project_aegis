"""
P-10 — Athena Initial Greeting (Cycle 1, T0): Targeted Mock & Integration Verification Suite.

Verifies contract, routing, P-08 preservation, [CLINICAL_REPORT] parsing/stripping,
one-time greeting idempotency, HR-03A Activation Gate compatibility, and zero regressions
in related scenarios P-11 (First Planned Question) and P-41 (NEO Greeting).

Real Gemini generation calls: strictly 0 (httpx.MockTransport only).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
from app.services.athena_chat_service import AthenaChatService
from app.services.weekly_consilium_service import (
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CLINICAL_LOG_REPORT_TYPE,
)
from app.services.athena_weekly_plan_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
)
from app.services.consilium_prompts import (
    build_athena_first_question_prompt,
    build_athena_initial_greeting_prompt,
    build_athena_neo_greeting_prompt,
    build_athena_system_prompt,
)
from app.services.gemini_gateway import GeminiClinicalTask, GeminiGateway, GeminiModelRole
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService


APPROVED_P10_CORE_TEXT = """Service pulse: INITIAL INTRODUCTION (T0).

This is your first message to the user following the completion of the initial medical assessment.

- Greet the user warmly and naturally, and introduce yourself as Athena, their personal AI companion in AEGIS.
- Briefly explain your role in long-term health support: helping the user better understand their health, observe changes over time, develop healthy habits, and maintain their wellbeing.
- Emphasize an individualized approach, a comfortable pace of communication, and the absence of pressure.
- Keep your message concise, friendly, sincere, and natural, without unnecessary formality.
- Do not ask questions, discuss medical findings, or provide recommendations in this message.

Write the greeting in English.

At the end of your response, generate the hidden [CLINICAL_REPORT] according to the established output contract, with the status set to INITIALIZATION."""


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
            "promptTokenCount": 900,
            "candidatesTokenCount": 140,
            "thoughtsTokenCount": 60,
            "totalTokenCount": 1100,
        },
    }


@pytest.fixture
def db_session(tmp_path):
    db_file = tmp_path / "p10_test.db"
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


def _seed_completed_primary_cycle(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
    is_neo: bool = False,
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

    # Completed Primary / NEO Consilium artifacts required for Athena T0 & HR-03A Activation Gate
    chief_content: Dict[str, Any] = {
        "pro_general_shelf": "ARGON_STRATEGY_P10_CONTEXT: Gentle preventive sleep and hydration observation.",
        "pro_training_shelf": "Internal chief diagnostic sandbox.",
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
                content={"source_cycle_id": "cyc_p10_neo_1", "target_cycle_id": cycle_id},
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
                "active_strategy_text": "ARGON_STRATEGY_P10_CONTEXT: Gentle preventive sleep and hydration observation.",
                "clinical_background_text": "Internal chief diagnostic sandbox.",
                "deputy_synthesis_text": "Primary deputy clinical synthesis.",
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
                "title": "Health Assessment Summary",
                "summary": "Initial assessment complete.",
                "highlights": ["Balanced baseline profile"],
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
                goal_id="goal_1",
                title="Evening recovery routine",
                clinical_rationale="Observe sleep wind-down habits.",
                priority=1,
                known_facts=["Non-smoker", "Resting HR 62 bpm"],
                target_clarification="Evening wind-down timing and morning energy.",
                sufficiency_criteria="User describes typical evening routine and morning feel.",
                status=AthenaGoalStatus.ACTIVE,
                questions_asked_count=0,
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
# 1 & 3 & 7. APPROVED P-10 PROMPT, TECHNICAL CONTRACT, P-08/P-11/P-41 ISOLATION
# ==============================================================================


def test_p10_prompt_matches_approved_text_and_validates_clinical_report_template():
    prompt = build_athena_initial_greeting_prompt()
    assert prompt.startswith(APPROVED_P10_CORE_TEXT)
    assert "Service pulse: INITIAL INTRODUCTION (T0)." in prompt
    assert "Write the greeting in English." in prompt
    assert "[CLINICAL_REPORT]" in prompt and "[/CLINICAL_REPORT]" in prompt

    # Extract embedded JSON template and validate strictly against AthenaClinicalLogEntry (extra="forbid")
    match = re.search(r"\[CLINICAL_REPORT\]\s*(\{[\s\S]*?\})\s*\[/CLINICAL_REPORT\]", prompt)
    assert match is not None
    template_dict = json.loads(match.group(1))
    entry = AthenaClinicalLogEntry.model_validate(template_dict)
    assert entry.status == "INITIALIZATION"
    assert entry.symptoms_mentioned == []
    assert entry.subjective_wellbeing_score is None
    assert entry.adherence_to_plan == "UNKNOWN"
    assert entry.red_flags is False
    assert entry.emergency_transition_required is False
    assert entry.symptom_temporality == "none"
    assert entry.emergency_reason is None
    assert entry.message_intents == []
    assert entry.answers_pending_question is False
    assert entry.has_independent_question is False
    assert "Initial greeting sent" in entry.summary_for_master

    # Verify gateway task inference routes P-10 to ATHENA_GREETING (Hydrogen LOW)
    assert (
        GeminiGateway.infer_clinical_task(
            model=GeminiModelRole.FLASH,
            contents=[{"role": "user", "parts": [{"text": prompt}]}],
            system_instruction=build_athena_system_prompt("Strategy"),
        )
        == GeminiClinicalTask.ATHENA_GREETING
    )

    # Confirm P-08, P-11, and P-41 remain completely untouched
    p08 = build_athena_system_prompt("Strategy")
    assert "HIDDEN CLINICAL REPORTING RULE (MANDATORY):" in p08
    assert "TWO MODES OF OPERATION:" in p08
    p11 = build_athena_first_question_prompt(
        goal_title="Goal",
        target_clarification="Clarify",
        clinical_rationale="Rationale",
        known_facts=["Fact 1"],
        pro_strategy_focus="Focus",
        goal_id="goal_1",
    )
    assert "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in p11
    p41 = build_athena_neo_greeting_prompt()
    assert "NEO REASSESSMENT INTRODUCTION (T0)" in p41
    assert "Do not introduce yourself again or repeat the explanation of your role." in p41
    assert p41 != build_athena_initial_greeting_prompt()


# ==============================================================================
# 2, 3, 4, 5, 6, 7. END-TO-END P-10 INTEGRATION, ROUTING, PARSING, ONE-TIME GUARD,
#                   ACTIVATION GATE, P-11 FOLLOW-UP & P-41 NEO ISOLATION
# ==============================================================================


@pytest.mark.anyio
async def test_p10_end_to_end_routing_parsing_one_time_guard_activation_gate_and_p11(
    db_session: Session,
):
    now_dt = datetime(2026, 12, 10, 17, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p10_e2e"
    cycle_id = "cyc_p10_e2e"
    _seed_completed_primary_cycle(db_session, patient_id=patient_id, cycle_id=cycle_id, now_dt=now_dt)

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = ((body.get("systemInstruction") or {}).get("parts") or [{}])[0].get("text") or ""
        last_user_text = body["contents"][-1]["parts"][0]["text"]
        gen_cfg = dict(body.get("generationConfig") or {})
        recorded_http.append(
            {
                "path": request.url.path,
                "system_instruction": sys_text,
                "last_user_text": last_user_text,
                "generation_config": gen_cfg,
            }
        )
        if "INITIAL INTRODUCTION (T0)" in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Hello! I'm Athena, your personal AI companion in AEGIS. I'm here to support your health "
                    "long term at a comfortable pace, without any pressure.\n\n"
                    "[CLINICAL_REPORT]\n"
                    "{\n"
                    '  "status": "INITIALIZATION",\n'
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
                    '  "summary_for_master": "Initial greeting sent; no clinical questions were asked."\n'
                    "}\n"
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in last_user_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "How does your typical evening wind-down feel lately?\n"
                    "1. Calm and consistent\n"
                    "2. Sometimes late\n"
                    "3. Varies day to day\n\n"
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
                    '  "summary_for_master": "First planned question delivered for goal_1."\n'
                    "}\n"
                    "[/CLINICAL_REPORT]"
                ),
            )
        raise AssertionError(f"Unexpected Gemini call: {last_user_text[:200]}")

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p10",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    chat_svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    mode2_svc = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # Before T0 greeting, Activation Gate must remain closed
    assert mode2_svc.is_monitoring_activation_permitted(cycle_id) is False

    # 1. Execute Cycle 1 T0 initial_greeting (P-10)
    greeting_resp = await chat_svc.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="initial_greeting",
            message="",
            idempotency_key="p10_greeting_key_1",
        ),
    )

    assert len(recorded_http) == 1
    call = recorded_http[0]

    # 1. Updated English prompt P-10 used verbatim
    assert APPROVED_P10_CORE_TEXT in call["last_user_text"]
    assert "Write the greeting in English." in call["last_user_text"]

    # 2. Runtime routing: Hydrogen LOW, maxOutputTokens=16384, text/plain (no responseMimeType=application/json), default temp
    assert call["path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
    assert call["generation_config"].get("thinkingConfig") == {"thinkingLevel": "LOW"}
    assert call["generation_config"].get("maxOutputTokens") == 16384
    assert call["generation_config"].get("responseMimeType") != "application/json"
    assert "temperature" not in call["generation_config"]

    # 3. Unchanged P-08 attached as systemInstruction with existing Argon strategy context
    assert "HIDDEN CLINICAL REPORTING RULE (MANDATORY):" in call["system_instruction"]
    assert "TWO MODES OF OPERATION:" in call["system_instruction"]
    assert "ARGON_STRATEGY_P10_CONTEXT" in call["system_instruction"]

    # 4 & 5. Clean client-facing reply (no hidden block) + SERVER_ONLY clinical log with status=INITIALIZATION
    assert "[CLINICAL_REPORT]" not in greeting_resp.reply
    assert "[/CLINICAL_REPORT]" not in greeting_resp.reply
    assert "Athena" in greeting_resp.reply

    rep_repo = ModelReportRepository(db_session)
    clinical_logs = rep_repo.list_server_only(
        cycle_id=cycle_id,
        report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
    )
    assert len(clinical_logs) == 1
    log_content = clinical_logs[0].content or {}
    assert log_content["status"] == "INITIALIZATION"
    assert log_content["symptoms_mentioned"] == []
    assert log_content["subjective_wellbeing_score"] is None
    assert log_content["adherence_to_plan"] == "UNKNOWN"
    assert log_content["red_flags"] is False
    assert log_content["emergency_transition_required"] is False
    assert log_content["symptom_temporality"] == "none"
    assert "Initial greeting sent" in log_content["summary_for_master"]

    history_reports = rep_repo.list_server_only(
        cycle_id=cycle_id,
        report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
    )
    assert len(history_reports) >= 1
    curator_msgs = [
        m for m in (history_reports[0].content or {}).get("messages", [])
        if m.get("sender") == "curator"
    ]
    assert len(curator_msgs) == 1
    assert "[CLINICAL_REPORT]" not in curator_msgs[0]["text"]

    # 6a. One-time initial greeting guard: second call with new idempotency key makes ZERO Gemini calls
    existing_greeting = chat_svc.find_existing_post_primary_initial_greeting(cycle_id)
    assert existing_greeting is not None
    greeting_resp_2 = await chat_svc.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="initial_greeting",
            message="",
            idempotency_key="p10_greeting_key_2_duplicate_attempt",
        ),
    )
    assert len(recorded_http) == 1  # ZERO extra Gemini calls
    assert greeting_resp_2.reply == greeting_resp.reply

    # 6b & 7. Stage 2 first_planned_question (P-11) succeeds cleanly and unlocks HR-03A Activation Gate
    assert mode2_svc.is_monitoring_activation_permitted(cycle_id) is False
    chat_svc_t30 = AthenaChatService(
        db=db_session,
        gateway=gw,
        now_provider=lambda: now_dt + timedelta(seconds=35),
    )
    q1_resp = await chat_svc_t30.handle_turn(
        patient_id=patient_id,
        cycle_id=cycle_id,
        request=AthenaChatRequest(
            event_type="first_planned_question",
            message="",
            idempotency_key="p11_first_q_key_1",
        ),
    )
    assert len(recorded_http) == 2
    assert "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in recorded_http[1]["last_user_text"]
    assert "[CLINICAL_REPORT]" not in q1_resp.reply
    assert mode2_svc.is_monitoring_activation_permitted(cycle_id) is True


@pytest.mark.anyio
async def test_p10_does_not_affect_p41_neo_cycle_greeting(db_session: Session):
    now_dt = datetime(2026, 12, 10, 18, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p10_neo"
    old_cycle_id = "cyc_p10_neo_1"
    neo_cycle_id = "cyc_p10_neo_2"

    # Prior closed cycle so _is_neo_cycle(neo_cycle_id) resolves True
    db_session.add(Patient(patient_id=patient_id, status="active", created_at=now_dt - timedelta(days=30)))
    db_session.add(
        MedicalCycle(
            cycle_id=old_cycle_id,
            patient_id=patient_id,
            status="completed",
            started_at=now_dt - timedelta(days=30),
            created_at=now_dt - timedelta(days=30),
        )
    )
    db_session.commit()
    _seed_completed_primary_cycle(
        db_session,
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        now_dt=now_dt,
        is_neo=True,
    )

    recorded_user_prompts: List[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_user_prompts.append(body["contents"][-1]["parts"][0]["text"])
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "С возвращением! Новый этап наблюдения готов.\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "INITIALIZATION", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
                '"adherence_to_plan": "UNKNOWN", "red_flags": false, '
                '"summary_for_master": "Повторное приветствие куратора после консилиума Neo отправлено."}\n'
                "[/CLINICAL_REPORT]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p41",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    chat_svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)
    await chat_svc.handle_turn(
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        request=AthenaChatRequest(
            event_type="initial_greeting",
            message="",
            idempotency_key="p41_neo_greeting_1",
        ),
    )

    assert len(recorded_user_prompts) == 1
    assert "NEO REASSESSMENT INTRODUCTION (T0)" in recorded_user_prompts[0]
    assert "INITIAL INTRODUCTION (T0)" not in recorded_user_prompts[0]
