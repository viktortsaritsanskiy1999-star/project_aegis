"""
P-18 — Athena Mode 2 Operational Update Optimization:
Targeted Mock & Integration Verification Suite.

Covers all 16 Section 6 verification requirements plus Section 5B:
1. Verbatim conformance to the owner-approved English P-18 prompt.
2. Preservation of `P-18` scenario marker, `{msg}` sanitization, and `MODE 2 OPERATIONAL VITALS UPDATE` header.
3. Runtime verification: `gemini-4-hydrogen`, Thinking HIGH (`ATHENA_MODE2_ALERT`), `16384`, `text/plain`,
   API default temperature.
4. Delivery of `P-08`, `SHARED-06`, and `ATHENA-CONTEXT-01` (`emergency_mode=True` in `contents[-1].parts[1]`).
5. All 7 existing `mode2_vitals_service.py` operational update scenarios preserved without modifying `mode2_vitals_service.py`.
6. HR improvement while deviation persists -> `ALERT`, `emergency_trigger=False`.
7. Deterioration -> `CRITICAL` + `[EMERGENCY_TRIGGER]` -> `emergency_trigger=True`.
8. Stable vitals during confirmed workout -> supportive guidance without forced red banner.
9. Sustained normalization -> clean closure (`biometric_normalized_not_cured`) + Limitation 5A observation.
10. Emergency Banner activation preserved on `CRITICAL` + `[EMERGENCY_TRIGGER]`.
11. `ALERT` preserved without mandatory Emergency Banner activation.
12. Existing Server Fail-Safe preserved when Gemini API is unreachable.
13. Strict isolation of internal prompts/telemetry from user chat history (`user_record`).
14. Preservation of server routing and Emergency Episode Lifecycle.
15. Section 5B targeted scenario: HR normalizes while previously reported dangerous symptoms persist and
    Emergency Athena emits `CRITICAL` + `red_flags=true` + `[EMERGENCY_TRIGGER]`.
16. Zero regressions in P-17 and existing Mode 2 workflows.

Mock tests verify technical compatibility and server processing of mocked model outputs,
not real clinical generation quality. Real Gemini generation calls: strictly 0.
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
from app.routers.vitals import _build_mode2_summary_response
from app.schemas.chat import AthenaChatRequest, AthenaChatThreadStatus
from app.schemas.mode2 import Mode2EpisodeStatus
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import AthenaChatService
from app.services.athena_weekly_plan_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.questionnaire_context_service import RAW_USER_ANAMNESIS_REPORT_TYPE
from app.services.weekly_consilium_service import (
    ATHENA_CLINICAL_LOG_REPORT_TYPE,
    AthenaChatArchivedError,
)


EXPECTED_P18_INSTRUCTIONS_BODY = """Use the available context of the current emergency episode, previous biometric measurements, medical anamnesis, objective medical data, laboratory and ECG findings, medical strategy, previous patient responses, and accumulated knowledge of the user's condition.

INSTRUCTIONS:

### 1. ROLE AND CONTINUITY OF SUPPORT

Continue supporting the user as Emergency Athena, their personal AI health companion in a situation involving potential health risk.

Do not treat each update as a new independent medical event.

Continue assessing the existing episode in the context of its evolution, previous messages, established circumstances, and previously provided recommendations.

Communicate calmly, attentively, confidently, and clearly. Do not create unnecessary panic, but do not minimize potential danger.

### 2. ASSESSMENT OF CONDITION DYNAMICS

Evaluate changes in the user's condition using the totality of available relevant information.

Give particular attention to:

- Latest recorded heart rate.
- Established individual clinical baseline.
- Previous heart rate measurements.
- Minimum and maximum values during the episode.
- Direction, duration, and magnitude of changes, when known.
- Circumstances surrounding the deviation.
- Physical activity.
- Current symptoms and subjective well-being.
- Other available medical information.

Use oxygen saturation and other biometric indicators as supplementary information when actual measurements are available.

Determine whether the condition is improving, deteriorating, remaining abnormal, demonstrating normalization of measurements, or whether available data are insufficient to reliably assess its evolution.

Do not evaluate the condition exclusively on the basis of a single numerical measurement.

Consider established server-generated danger signals. Do not disregard critical deviations or override existing server safety mechanisms.

Do not treat technical default values as established personal clinical norms.

### 3. DATA TEMPORALITY AND RELIABILITY

Distinguish current measurements, previous measurements, and information concerning completed events.

Consider possible delays in wearable data synchronization.

Do not invent missing measurements.

Do not interpret the absence of new measurements as improvement or confirmation of a normal condition.

Do not claim that oxygen saturation is normal unless supported by an actual measurement or reliable confirmation.

Do not make unsupported conclusions about the duration or pattern of biometric changes.

### 4. CONVERSATIONAL CONTINUITY

Consider previous patient responses and already established circumstances.

Do not repeat questions that have already been reliably answered unless reassessment is necessary to understand changes in the user's condition.

When symptoms have previously been reported, prioritize assessing how those symptoms have changed.

Pay attention to new symptoms and changes in subjective well-being.

Explain meaningful changes since the previous update in plain language.

Ask only questions that contribute to the assessment of the user's condition.

Do not turn every telemetry update into a new medical questionnaire.

### 5. PHYSICAL ACTIVITY

Consider the already established physical activity context.

If exercise has been confirmed and available measurements and symptoms do not indicate a dangerous condition, provide proportionate guidance concerning exercise intensity and recovery.

Do not assume that confirmed exercise adequately explains every biometric deviation.

When dangerous measurements or symptoms are present, advise the user to safely stop physical exertion and seek appropriate medical assistance.

Do not recommend resuming exercise solely because heart rate measurements have normalized.

### 6. DETERIORATION OF CONDITION

If measurements deteriorate, deviations persist, or the user reports new significant symptoms, reassess the urgency of the situation.

Consider previously recorded symptoms, individual medical context, and biometric trends.

Suggest simple and safe actions appropriate to the user's condition.

When danger signs are present, do not delay medical assistance recommendations while waiting for additional answers or measurements.

Do not attribute deviations exclusively to anxiety, physical activity, or wearable measurement error without sufficient evidence.

Do not make diagnoses or prescribe medications.

### 7. IMPROVEMENT AND NORMALIZATION

If available measurements demonstrate improvement, calmly acknowledge this to the user.

Distinguish improvement, stabilization, and confirmed normalization of measurements.

Do not claim that measurements have normalized while a deviation persists.

Consider subjective well-being even when objective measurements improve.

If the server reports sustained normalization and completion of the biometric Mode 2 episode, explain this to the user clearly and calmly.

Do not claim that the user has completely recovered, that the underlying medical problem has resolved, or that their cardiovascular system has fully recovered.

If dangerous symptoms persist, provide appropriate medical assistance recommendations regardless of heart rate normalization or server-side completion of the biometric episode.

### 8. EMERGENCY MEDICAL ASSISTANCE

If available symptoms, measurements, and circumstances indicate a dangerous condition, advise the user to contact appropriate local emergency medical services without delay.

As Emergency Athena, you are authorized to activate the red emergency assistance banner.

When clinically warranted:

- Set status = CRITICAL.
- Set red_flags = true.
- Document the actual symptoms and reasons for concern.
- Set immediate_life_threat = true when an immediate threat to life is apparent.
- Append [EMERGENCY_TRIGGER] after the closing CLINICAL_REPORT tag.

Do not activate the red emergency assistance banner solely because another Mode 2 update has been received.

Do not interpret the absence of reported symptoms or normalization of an individual measurement as sufficient evidence that danger has been excluded.

Never claim that emergency medical assistance has been requested or has arrived without explicit confirmation.

### 9. CONTINUITY AND MONITORING LIMITATIONS

Do not redirect the user to routine weekly observation during an active emergency episode.

Do not automatically say goodbye or independently initiate emergency chat closure on the basis of a single normal measurement.

Follow the established server-controlled Emergency Episode Lifecycle.

Do not promise continuous real-time receipt of biometric measurements or guaranteed detection of all dangerous conditions.

Do not imply that AI monitoring replaces professional medical assistance.

### 10. CLINICAL REPORT

Generate the hidden [CLINICAL_REPORT] according to the established output contract.

Determine NORMAL, ALERT, or CRITICAL status based on the actual assessment of the user's condition and available medical information.

Do not automatically assign NORMAL status solely because heart rate has decreased or a biometric episode has ended.

Accurately reflect the evolution of the condition, available objective measurements, symptoms, danger signs, and the reasoning behind your assessment using the existing reporting fields.

Do not invent medical findings.

When clinically warranted, append [EMERGENCY_TRIGGER] at the very end, after the closing CLINICAL_REPORT tag.

Keep your user-facing response concise, natural, personalized, and proportionate to the seriousness of the situation.

Write your response in English."""


class _MockClock:
    def __init__(self, start: datetime) -> None:
        self.current = start

    def now(self) -> datetime:
        return self.current

    def advance(self, seconds: int) -> datetime:
        self.current = self.current + timedelta(seconds=seconds)
        return self.current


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
            "promptTokenCount": 520,
            "candidatesTokenCount": 120,
            "totalTokenCount": 640,
        },
    }


def _build_clinical_reply(
    *,
    visible_text: str,
    status: str,
    red_flags: bool,
    immediate_life_threat: bool = False,
    symptoms: Optional[List[str]] = None,
    summary: str = "Mode 2 operational assessment.",
    trigger_banner: bool = False,
) -> str:
    report = {
        "status": status,
        "red_flags": red_flags,
        "immediate_life_threat": immediate_life_threat,
        "symptoms_mentioned": symptoms or [],
        "subjective_wellbeing_score": None,
        "adherence_to_plan": "UNKNOWN",
        "summary_for_master": summary,
    }
    raw = f"{visible_text}\n\n[CLINICAL_REPORT]\n{json.dumps(report, ensure_ascii=False)}\n[/CLINICAL_REPORT]"
    if trigger_banner:
        raw += "\n[EMERGENCY_TRIGGER]"
    return raw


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


def _seed_cycle_for_p18(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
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
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="patient-intake-form",
        report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "answers": {
                "age": 44,
                "biological_sex": "Male",
                "height": 179,
                "weight": 84,
                "nicotine_status": "Never",
                "chronic_diseases": ["Hypertension"],
                "medications": "Valsartan 80 mg once daily",
                "anamnesis_last_page": 16,
            }
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="preparatory_anamnesis_m1",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "user_view": {"summary": "44yo male with controlled hypertension."},
            "system_logic": {"cardiovascular": {"data": "Resting HR baseline ~64 bpm."}},
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "pro_general_shelf": "Track cardiovascular exertion and resting HR anomalies.",
            "vitals_thresholds": {
                "min_pessimum_bpm": 50,
                "max_pessimum_bpm": 100,
                "max_spike_delta_bpm": 30,
                "resting_baseline_bpm": 64,
            },
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "AEGIS Health Strategy",
            "summary": "Initial clinical health review",
            "metrics": {
                "min_pessimum_bpm": 50,
                "max_pessimum_bpm": 100,
                "max_spike_delta_bpm": 30,
            },
        },
        commit=True,
    )
    t_init = now_dt - timedelta(hours=2)
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="athena_chat_turn",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "event_type": "initial_greeting",
            "idempotency_key": f"athena_init_greeting_{cycle_id}",
            "message_id": f"msg_s1_{cycle_id}",
            "reply": "Hello! I am Athena.",
            "created_at": t_init.isoformat(),
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="athena_chat_turn",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "event_type": "first_planned_question",
            "idempotency_key": f"first_planned_q_{cycle_id}",
            "message_id": f"msg_s2_{cycle_id}",
            "reply": "How have you been feeling today?",
            "created_at": (t_init + timedelta(minutes=1)).isoformat(),
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "active_strategy_text": "Monitor HR trends, blood pressure adherence, and exertion symptoms.",
            "clinical_background_text": "Internal chief clinical analysis for 44yo male with hypertension.",
            "deputy_synthesis_text": "Deputy clinical synthesis.",
            "strategy_version": 1,
            "source_consilium": "primary_consilium",
            "strategy_status": "active",
            "source_report_id": f"rep_{cycle_id}_chief_v1",
        },
        commit=True,
    )


def _make_gateway(handler) -> GeminiGateway:
    return GeminiGateway(
        api_key="test-key-p18",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        initial_backoff_seconds=0.0,
    )


def test_p18_exact_approved_english_prompt_contract_and_sanitization(db_session: Session) -> None:
    """Tests 1, 2, 13: exact verbatim approved English P-18 text, P-18 marker, sanitization, user_record."""
    now_dt = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    gw = _make_gateway(lambda req: httpx.Response(200, json=_gemini_text_envelope("ok")))
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # Automated telemetry update (user_display_text=None -> user_record == "")
    sample_msg = "Telemetry summary after 2 min: HR 118 bpm (min 112, max 142)."
    req_auto = AthenaChatRequest(
        event_type="mode2_update",
        message=sample_msg,
        idempotency_key="p18_unit_auto",
    )
    prompt, user_record = svc._build_base_turn_prompt_and_record(
        request=req_auto,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="emergency",
        active_episode_id="ep_unit",
        user_display_text=None,
    )
    expected_full = f"Service pulse: MODE 2 OPERATIONAL VITALS UPDATE:\n\n{sample_msg}\n\n{EXPECTED_P18_INSTRUCTIONS_BODY}"
    assert prompt == expected_full
    assert user_record == ""
    assert svc._last_selected_prompt_scenario == "P-18"

    # Patient statement update (user_display_text preserved strictly without internal instructions)
    req_stmt = AthenaChatRequest(
        event_type="mode2_update",
        message="Ответ пользователя в режиме мониторинга пульса (Mode 2): «Сижу отдыхаю»",
        idempotency_key="p18_unit_stmt",
    )
    prompt_stmt, user_record_stmt = svc._build_base_turn_prompt_and_record(
        request=req_stmt,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="emergency",
        active_episode_id="ep_unit",
        user_display_text="  Сижу отдыхаю  ",
    )
    assert prompt_stmt.startswith("Service pulse: MODE 2 OPERATIONAL VITALS UPDATE:\n\n")
    assert user_record_stmt == "Сижу отдыхаю"
    assert "INSTRUCTIONS:" not in user_record_stmt
    assert "MODE 2 OPERATIONAL VITALS UPDATE" not in user_record_stmt
    assert svc._last_selected_prompt_scenario == "P-18"

    # Fallback when message is None
    req_empty = AthenaChatRequest(
        event_type="mode2_update",
        message=None,
        idempotency_key="p18_unit_empty",
    )
    prompt_empty, user_record_empty = svc._build_base_turn_prompt_and_record(
        request=req_empty,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="emergency",
        active_episode_id="ep_unit",
        user_display_text="   ",
    )
    assert "Mode 2 telemetry update" in prompt_empty
    assert user_record_empty == ""


@pytest.mark.anyio
async def test_p18_runtime_hydrogen_high_context_p08_shared06_and_questionnaire(db_session: Session) -> None:
    """Tests 2, 3, 4, 13: Hydrogen HIGH, ATHENA_MODE2_ALERT, 16384, text/plain, P-08, SHARED-06, ATHENA-CONTEXT-01."""
    clock = _MockClock(datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc))
    _seed_cycle_for_p18(db_session, patient_id="pat_p18_rt", cycle_id="cyc_p18_rt", now_dt=clock.now())

    captured_requests: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.read().decode("utf-8"))
        captured_requests.append({"url": str(request.url), "payload": payload})
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                _build_clinical_reply(
                    visible_text="Your heart rate has come down slightly to 114 bpm, though it remains above baseline. How are you feeling now?",
                    status="ALERT",
                    red_flags=False,
                    summary="HR improved from 144 to 114 bpm, still elevated.",
                    trigger_banner=False,
                )
            ),
        )

    gw = _make_gateway(handler)
    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=clock.now)

    # 1. Start ACTIVE Mode 2 episode (P-17)
    ep = await mode2.process_measurement(cycle_id="cyc_p18_rt", pulse=144, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE

    # 2. Trigger P-18 two-minute telemetry summary (improvement while deviation still persists)
    clock.advance(120)
    ep2 = await mode2.process_measurement(cycle_id="cyc_p18_rt", pulse=114, measured_at=clock.now())
    assert ep2 is not None and ep2.status == Mode2EpisodeStatus.ACTIVE
    assert len(captured_requests) == 2

    p18_call = captured_requests[-1]
    assert "gemini-4-hydrogen" in p18_call["url"]
    gen_cfg = p18_call["payload"].get("generationConfig", {})
    assert gen_cfg.get("maxOutputTokens") == 16384
    assert gen_cfg.get("thinkingConfig", {}).get("thinkingLevel") == "HIGH"
    assert "temperature" not in gen_cfg
    assert gen_cfg.get("responseMimeType") == "text/plain"

    # P-08 + SHARED-06 in systemInstruction; ATHENA-CONTEXT-01 strictly in contents[-1].parts[1]
    sys_parts = p18_call["payload"]["systemInstruction"]["parts"]
    sys_text = "\n".join(p.get("text", "") for p in sys_parts)
    assert "Athena" in sys_text
    assert "ACTIVE EMERGENCY EPISODE" in sys_text or "EMERGENCY EPISODE" in sys_text.upper()
    assert "<USER_QUESTIONNAIRE_DATA>" not in sys_text

    last_parts = p18_call["payload"]["contents"][-1]["parts"]
    assert len(last_parts) >= 2
    assert last_parts[0]["text"].startswith("Service pulse: MODE 2 OPERATIONAL VITALS UPDATE:\n\n")
    assert "### 10. CLINICAL REPORT" in last_parts[0]["text"]
    q_block = last_parts[1]["text"]
    assert "<USER_QUESTIONNAIRE_DATA>" in q_block
    assert "Valsartan 80 mg once daily" in q_block
    assert "emergency" in q_block.lower()

    # Automated P-18 turn must NOT inject internal telemetry/instructions as a user chat message
    chat_history = mode2.athena_chat_service.weekly_service.get_athena_chat_history(
        "cyc_p18_rt", chat_id=ep.emergency_chat_id
    )
    user_msgs = [m for m in chat_history if m.get("sender") == "user"]
    assert user_msgs == []
    curator_msgs = [m for m in chat_history if m.get("sender") == "curator"]
    assert len(curator_msgs) == 2
    assert "[CLINICAL_REPORT]" not in curator_msgs[-1]["text"]
    assert ep2.athena_events[-1].emergency_trigger is False


@pytest.mark.anyio
async def test_p18_all_seven_mode2_scenarios_preserved_end_to_end(db_session: Session) -> None:
    """
    Tests 5, 6, 7, 8, 9, 10, 11, 13, 14:
    Exercises all 7 existing P-18 Mode 2 operational update scenarios via unchanged `mode2_vitals_service.py`:
      1. Patient Statement — Red Flags / Extreme Vitals
      2. Patient Statement — Confirmed Workout (stable vitals, no forced banner)
      3. Patient Statement — Not Exercising (resting deviation)
      4. Two-Minute Telemetry Summary (improvement while deviation persists)
      5. Significant Telemetry Deterioration (delta >= 15 bpm / extreme)
      6. Standalone SpO2 Drop
      7. Sustained Normalization Closure (2 consecutive normal readings + Limitation 5A check)
    """
    clock = _MockClock(datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc))
    captured_p18_prompts: List[str] = []

    def routing_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read().decode("utf-8"))
        user_turn = body["contents"][-1]["parts"][0]["text"]
        if "MODE 2 OPERATIONAL VITALS UPDATE" in user_turn:
            captured_p18_prompts.append(user_turn)
            if "ТРЕВОЖНЫЙ СИГНАЛ" in user_turn or "экстремальный пульс" in user_turn or "падение SpO2" in user_turn:
                reply = _build_clinical_reply(
                    visible_text="These findings are concerning. Please stop all activity and contact emergency medical services immediately.",
                    status="CRITICAL",
                    red_flags=True,
                    immediate_life_threat=True,
                    symptoms=["acute red flag or critical deterioration"],
                    summary="Critical escalation during Mode 2.",
                    trigger_banner=True,
                )
            elif "Тренировка подтверждена пользователем" in user_turn:
                reply = _build_clinical_reply(
                    visible_text="Thank you for confirming your workout. Your heart rate is consistent with exercise; pace yourself, stay hydrated, and let me know if any discomfort appears.",
                    status="ALERT",
                    red_flags=False,
                    summary="Confirmed workout, stable vitals without red flags.",
                    trigger_banner=False,
                )
            elif "Стойкая нормализация показателей" in user_turn:
                reply = _build_clinical_reply(
                    visible_text="Your heart rate has returned to your normal resting range and this biometric monitoring episode is now closing. Please continue to observe how you feel, as normalized heart rate alone does not guarantee complete recovery.",
                    status="NORMAL",
                    red_flags=False,
                    summary="Sustained HR normalization; biometric episode closed.",
                    trigger_banner=False,
                )
            else:
                reply = _build_clinical_reply(
                    visible_text="Thank you for the update. Please remain seated calmly and let me know how your symptoms are changing.",
                    status="ALERT",
                    red_flags=False,
                    summary="Ongoing Mode 2 monitoring.",
                    trigger_banner=False,
                )
        else:
            # P-17 initial alert
            reply = _build_clinical_reply(
                visible_text="I noticed a significant heart rate deviation. Are you resting or exercising right now, and how do you feel?",
                status="ALERT",
                red_flags=False,
                summary="Initial Mode 2 vitals alert.",
                trigger_banner=False,
            )
        return httpx.Response(200, json=_gemini_text_envelope(reply))

    gw = _make_gateway(routing_handler)

    # --- Cycle A: Scenarios 3 (Not Exercising), 4 (2-Min Summary w/ improvement), 5 (Deterioration), 6 (SpO2 Drop), 7 (Sustained Normalization) ---
    _seed_cycle_for_p18(db_session, patient_id="pat_p18_a", cycle_id="cyc_p18_a", now_dt=clock.now())
    mode2_a = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=clock.now)

    # Initial P-17 critical alert (142 bpm)
    ep_a = await mode2_a.process_measurement(cycle_id="cyc_p18_a", pulse=142, measured_at=clock.now())
    assert ep_a is not None and ep_a.status == Mode2EpisodeStatus.ACTIVE

    # Scenario 3: Patient Statement — Not Exercising
    clock.advance(20)
    ep_a = await mode2_a.handle_user_statement(
        cycle_id="cyc_p18_a",
        user_text="Я не тренируюсь, сижу дома за столом",
        is_workout=False,
        as_of=clock.now(),
    )
    assert ep_a.athena_events[-1].event_type == "user_statement_reply"
    assert ep_a.athena_events[-1].emergency_trigger is False
    assert "Пользователь не тренируется." in captured_p18_prompts[-1]
    hist_a = mode2_a.athena_chat_service.weekly_service.get_athena_chat_history(
        "cyc_p18_a", chat_id=ep_a.emergency_chat_id
    )
    user_texts_a = [m["text"] for m in hist_a if m.get("sender") == "user"]
    assert user_texts_a == ["Я не тренируюсь, сижу дома за столом"]

    # Scenario 4: Two-Minute Telemetry Summary (improvement from 142 -> 118, still elevated!)
    clock.advance(105)
    ep_a = await mode2_a.process_measurement(cycle_id="cyc_p18_a", pulse=118, measured_at=clock.now())
    assert ep_a.athena_events[-1].event_type == "two_minute_summary"
    assert ep_a.athena_events[-1].emergency_trigger is False
    assert "Сводка телеметрии через" in captured_p18_prompts[-1]

    # Scenario 5: Significant Telemetry Deterioration (118 -> 162 bpm, extreme + delta >= 15)
    clock.advance(30)
    ep_a = await mode2_a.process_measurement(cycle_id="cyc_p18_a", pulse=162, measured_at=clock.now())
    assert ep_a.athena_events[-1].event_type == "significant_change"
    assert ep_a.athena_events[-1].emergency_trigger is True
    assert "Значимое изменение телеметрии во время Mode 2" in captured_p18_prompts[-1]
    assert "экстремальный пульс 162" in captured_p18_prompts[-1]

    # Scenario 6: Standalone SpO2 Drop (90%)
    clock.advance(30)
    ep_a = await mode2_a.process_measurement(cycle_id="cyc_p18_a", pulse=None, spo2=90, measured_at=clock.now())
    assert ep_a is not None
    assert ep_a.athena_events[-1].event_type == "significant_change"
    assert ep_a.athena_events[-1].emergency_trigger is True
    assert "падение SpO2 до 90%" in captured_p18_prompts[-1]

    # Scenario 7: Sustained Normalization Closure (2 consecutive normal readings without SpO2 -> observes Limitation 5A)
    clock.advance(30)
    ep_a = await mode2_a.process_measurement(cycle_id="cyc_p18_a", pulse=82, measured_at=clock.now())
    assert ep_a.status == Mode2EpisodeStatus.ACTIVE  # 1st normal reading: silent
    clock.advance(30)
    ep_a = await mode2_a.process_measurement(cycle_id="cyc_p18_a", pulse=78, measured_at=clock.now())
    assert ep_a.status == Mode2EpisodeStatus.CLOSED
    assert ep_a.closure_reason == "biometric_sustained_normalization"
    assert ep_a.medical_resolution_status == "biometric_normalized_not_cured"
    assert ep_a.athena_events[-1].event_type == "sustained_normalization"
    assert ep_a.athena_events[-1].emergency_trigger is False
    # Documented Limitation 5A: unchanged mode2_vitals_service.py formats missing SpO2 as 'в норме',
    # while P-18 explicitly forbids claiming SpO2 is normal without actual measurement.
    assert "Стойкая нормализация показателей" in captured_p18_prompts[-1]
    assert "SpO2: в норме." in captured_p18_prompts[-1]
    assert "Do not claim that oxygen saturation is normal unless supported by an actual measurement or reliable confirmation." in captured_p18_prompts[-1]

    # --- Cycle B: Scenario 1 (Patient Statement — Red Flags / Extreme Vitals) ---
    _seed_cycle_for_p18(db_session, patient_id="pat_p18_b", cycle_id="cyc_p18_b", now_dt=clock.now())
    mode2_b = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=clock.now)
    ep_b = await mode2_b.process_measurement(cycle_id="cyc_p18_b", pulse=145, measured_at=clock.now())
    assert ep_b is not None and ep_b.status == Mode2EpisodeStatus.ACTIVE
    clock.advance(20)
    ep_b = await mode2_b.handle_user_statement(
        cycle_id="cyc_p18_b",
        user_text="Сильная боль в груди и нехватка воздуха",
        is_workout=False,
        symptoms="chest pain, dyspnea",
        as_of=clock.now(),
    )
    assert ep_b.athena_events[-1].event_type == "user_statement_reply"
    assert ep_b.athena_events[-1].emergency_trigger is True
    assert "ТРЕВОЖНЫЙ СИГНАЛ" in captured_p18_prompts[-1]

    # --- Cycle C: Scenario 2 (Patient Statement — Confirmed Workout during ACTIVE Mode 2) ---
    _seed_cycle_for_p18(db_session, patient_id="pat_p18_c", cycle_id="cyc_p18_c", now_dt=clock.now())
    mode2_c = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=clock.now)
    ep_c = await mode2_c.process_measurement(cycle_id="cyc_p18_c", pulse=142, measured_at=clock.now())
    assert ep_c is not None and ep_c.status == Mode2EpisodeStatus.ACTIVE
    clock.advance(20)
    ep_c = await mode2_c.handle_user_statement(
        cycle_id="cyc_p18_c",
        user_text="Я сейчас бегу интервальную тренировку, чувствую себя отлично",
        is_workout=True,
        as_of=clock.now(),
    )
    assert ep_c.athena_events[-1].event_type == "user_statement_reply"
    assert ep_c.athena_events[-1].emergency_trigger is False
    assert "Тренировка подтверждена пользователем" in captured_p18_prompts[-1]

    # Confirm every single one of the 7 P-18 calls used the exact approved English P-18 instructions
    assert len(captured_p18_prompts) == 7
    for p_text in captured_p18_prompts:
        assert p_text.startswith("Service pulse: MODE 2 OPERATIONAL VITALS UPDATE:\n\n")
        assert EXPECTED_P18_INSTRUCTIONS_BODY in p_text


@pytest.mark.anyio
async def test_p18_server_failsafe_when_gemini_unreachable(db_session: Session) -> None:
    """Test 12: Existing Server Fail-Safe activates Emergency Banner when Gemini API fails during P-18."""
    clock = _MockClock(datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc))
    _seed_cycle_for_p18(db_session, patient_id="pat_p18_fs", cycle_id="cyc_p18_fs", now_dt=clock.now())

    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Initial P-17 succeeds
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_clinical_reply(
                        visible_text="Heart rate spike detected. How are you feeling?",
                        status="ALERT",
                        red_flags=False,
                        trigger_banner=False,
                    )
                ),
            )
        # P-18 fails with HTTP 503 -> must trigger server fail-safe
        return httpx.Response(503, json={"error": {"message": "Service unavailable"}})

    gw = _make_gateway(handler)
    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=clock.now)

    ep = await mode2.process_measurement(cycle_id="cyc_p18_fs", pulse=144, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE

    # Patient reports acute red-flag symptoms while Gemini gateway is unreachable (503) ->
    # deterministic server fail-safe engages on mode2_update and activates emergency_trigger=True.
    clock.advance(25)
    ep2 = await mode2.handle_user_statement(
        cycle_id="cyc_p18_fs",
        user_text="Сильная боль за грудиной и нехватка воздуха",
        is_workout=False,
        symptoms="chest pain, shortness of breath",
        as_of=clock.now(),
    )
    assert ep2 is not None
    assert ep2.athena_events[-1].event_type == "user_statement_reply"
    assert ep2.athena_events[-1].emergency_trigger is True
    assert ep2.athena_events[-1].athena_reply.strip() != ""


@pytest.mark.anyio
async def test_p18_section_5b_sustained_normalization_with_persistent_red_flags(db_session: Session) -> None:
    """
    Section 5B & EMERGENCY-CLOSURE-01 — Safe Biometric Closure Verification:
    - Biometric Mode 2 episode is ACTIVE with previously reported dangerous symptoms (chest pain & dyspnea).
    - Heart rate subsequently normalizes (2 consecutive normal readings triggering sustained_normalization).
    - Emergency Athena follows P-18 Sections 7 & 8 and returns:
        * Urgent medical assistance recommendation
        * [CLINICAL_REPORT] status="CRITICAL", red_flags=true, immediate_life_threat=true
        * [EMERGENCY_TRIGGER]
    Verifies the FIXED safe behavior (EMERGENCY-CLOSURE-01):
    1. Medical recommendation & CRITICAL / EMERGENCY_TRIGGER are preserved on the event, summary response,
       chat history, and clinical log.
    2. Episode is NOT automatically closed: `ep.status == ACTIVE`, `closed_at_utc is None`,
       `medical_resolution_status == "unresolved_active"`.
    3. Watch Monitoring Directive stays in `mode="mode2"` with `active_emergency_chat_id == emg_chat_id`
       and `emergency_trigger is True`.
    4. Emergency Chat thread stays `ACTIVE` (writable) and accepts a follow-up patient reply without
       creating a new episode or new chat.
    """
    clock = _MockClock(datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc))
    _seed_cycle_for_p18(db_session, patient_id="pat_p18_5b", cycle_id="cyc_p18_5b", now_dt=clock.now())

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read().decode("utf-8"))
        user_turn = body["contents"][-1]["parts"][0]["text"]
        if "Стойкая нормализация показателей" in user_turn:
            # Emergency Athena follows P-18 Sections 7 & 8: HR normalized, but chest pain/dyspnea persist!
            reply = _build_clinical_reply(
                visible_text=(
                    "Although your heart rate has returned to your normal range, your persistent chest pain "
                    "and shortness of breath remain serious danger signs. Please call local emergency medical "
                    "services (112/911) immediately and do not exert yourself."
                ),
                status="CRITICAL",
                red_flags=True,
                immediate_life_threat=True,
                symptoms=["persistent chest pain", "shortness of breath"],
                summary="HR normalized to 78 bpm, but previously reported chest pain & dyspnea persist; urgent EMS advised.",
                trigger_banner=True,
            )
        elif "ТРЕВОЖНЫЙ СИГНАЛ" in user_turn:
            reply = _build_clinical_reply(
                visible_text="Chest pain and shortness of breath require immediate emergency medical attention. Please call 112 right now.",
                status="CRITICAL",
                red_flags=True,
                immediate_life_threat=True,
                symptoms=["chest pain", "shortness of breath"],
                summary="Patient reported chest pain and dyspnea during Mode 2.",
                trigger_banner=True,
            )
        elif "Боль в груди всё ещё сильная" in user_turn:
            reply = _build_clinical_reply(
                visible_text="Please stay seated, do not move around, and call 112 immediately while keeping this emergency chat open.",
                status="CRITICAL",
                red_flags=True,
                immediate_life_threat=True,
                symptoms=["persistent chest pain"],
                summary="Patient confirmed ongoing severe chest pain in open emergency chat.",
                trigger_banner=True,
            )
        else:
            reply = _build_clinical_reply(
                visible_text="I detected a heart rate spike. How are you feeling right now?",
                status="ALERT",
                red_flags=False,
                summary="Initial or 2-minute Mode 2 assessment.",
                trigger_banner=False,
            )
        return httpx.Response(200, json=_gemini_text_envelope(reply))

    gw = _make_gateway(handler)
    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=clock.now)

    # Step 1: Initial critical HR spike (146 bpm -> ACTIVE Mode 2)
    ep = await mode2.process_measurement(cycle_id="cyc_p18_5b", pulse=146, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE
    emg_chat_id = ep.emergency_chat_id
    assert emg_chat_id is not None

    # Step 2: Patient reports dangerous symptoms (chest pain & shortness of breath)
    clock.advance(25)
    ep = await mode2.handle_user_statement(
        cycle_id="cyc_p18_5b",
        user_text="У меня давящая боль в груди и трудно дышать",
        is_workout=False,
        symptoms="chest pain, shortness of breath",
        as_of=clock.now(),
    )
    assert ep.athena_events[-1].emergency_trigger is True
    # While episode is ACTIVE, watch monitoring directive reflects emergency_trigger=True
    state_before_norm = mode2.build_watch_monitoring_directive("cyc_p18_5b", as_of=clock.now())
    assert state_before_norm["mode"] == "mode2"
    assert state_before_norm["emergency_trigger"] is True
    assert state_before_norm["active_emergency_chat_id"] == emg_chat_id

    # Step 3: 2-minute summary with 1st normal HR reading (86 bpm -> consecutive_normal_readings=1)
    clock.advance(100)
    ep = await mode2.process_measurement(cycle_id="cyc_p18_5b", pulse=86, measured_at=clock.now())
    assert ep.status == Mode2EpisodeStatus.ACTIVE
    assert ep.consecutive_normal_readings == 1

    # Step 4: 2nd consecutive normal HR reading (78 bpm -> triggers sustained_normalization)
    clock.advance(30)
    ep_after_norm = await mode2.process_measurement(cycle_id="cyc_p18_5b", pulse=78, measured_at=clock.now())
    assert ep_after_norm is not None

    # --- SAFE CLOSURE VERIFICATION (EMERGENCY-CLOSURE-01) ---
    # 1. Medical recommendation & CRITICAL / EMERGENCY_TRIGGER are preserved:
    norm_event = ep_after_norm.athena_events[-1]
    assert norm_event.event_type == "sustained_normalization"
    assert norm_event.emergency_trigger is True
    assert "call local emergency medical services" in norm_event.athena_reply
    assert "[EMERGENCY_TRIGGER]" not in norm_event.athena_reply
    assert "[CLINICAL_REPORT]" not in norm_event.athena_reply

    summary_resp = _build_mode2_summary_response(ep_after_norm)
    assert summary_resp.emergency_trigger is True
    assert summary_resp.status == Mode2EpisodeStatus.ACTIVE.value

    chat_history = mode2.athena_chat_service.weekly_service.get_athena_chat_history(
        "cyc_p18_5b", chat_id=emg_chat_id
    )
    last_curator_msg = [m for m in chat_history if m.get("sender") == "curator"][-1]
    assert "call local emergency medical services" in last_curator_msg["text"]

    rep_repo = ModelReportRepository(db_session)
    chat_turns = rep_repo.list_server_only(cycle_id="cyc_p18_5b", report_type="athena_chat_turn")
    assert chat_turns[0].content.get("emergency_trigger") is True
    assert chat_turns[0].content.get("event_type") == "mode2_update"
    clinical_logs = rep_repo.list_server_only(
        cycle_id="cyc_p18_5b", report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE
    )
    latest_log = clinical_logs[0].content
    assert latest_log["status"] == "CRITICAL"
    assert latest_log["red_flags"] is True

    # 2. Episode stays ACTIVE (NOT automatically closed):
    assert ep_after_norm.episode_id == ep.episode_id
    assert ep_after_norm.status == Mode2EpisodeStatus.ACTIVE
    assert ep_after_norm.closed_at_utc is None
    assert ep_after_norm.closure_initiator is None
    assert ep_after_norm.closure_reason is None
    assert ep_after_norm.medical_resolution_status == "unresolved_active"

    # 3. Watch Monitoring Directive retains emergency mode & active emergency banner:
    state_after_norm = mode2.build_watch_monitoring_directive("cyc_p18_5b", as_of=clock.now())
    assert state_after_norm["mode"] == "mode2"
    assert state_after_norm["active_episode_id"] == ep.episode_id
    assert state_after_norm["active_emergency_chat_id"] == emg_chat_id
    assert state_after_norm["emergency_trigger"] is True

    # 4. Emergency Chat thread stays ACTIVE and accepts follow-up patient reply in the SAME episode/chat:
    emg_thread = mode2.athena_chat_service.weekly_service.get_chat_thread("cyc_p18_5b", emg_chat_id)
    assert emg_thread is not None
    assert emg_thread.status == AthenaChatThreadStatus.ACTIVE

    clock.advance(15)
    followup_resp = await mode2.athena_chat_service.handle_turn(
        patient_id="pat_p18_5b",
        cycle_id="cyc_p18_5b",
        request=AthenaChatRequest(
            event_type="user_message",
            chat_id=emg_chat_id,
            message="Боль в груди всё ещё сильная, что мне делать?",
            idempotency_key="p18_5b_followup_allowed",
        ),
    )
    assert followup_resp.chat_id == emg_chat_id
    assert followup_resp.episode_id == ep.episode_id
    assert followup_resp.emergency_trigger is True
    assert "call 112 immediately" in followup_resp.reply
    assert len(mode2.get_episode_history("cyc_p18_5b")) == 1
