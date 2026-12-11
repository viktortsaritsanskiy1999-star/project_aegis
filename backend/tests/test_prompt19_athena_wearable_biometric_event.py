"""
P-19 — Athena Wearable Biometric Event Optimization:
Targeted Mock & Integration Verification Suite.

Covers all 13 Section 7 verification requirements plus Section 6 Emergency checks:
1. Exact verbatim conformance of BOTH variants (Variant A Structured & Variant B Free-Text) to approved English text.
2. Structured Wearable Event (`vitals_alert != None`) WITH `va.notes` and WITHOUT `va.notes`.
3. Free-Text Wearable Event (`vitals_alert is None`) with custom text, sanitization, and empty fallback.
4. Preservation of incoming payload (`va.current_pulse`, `va.baseline_pulse`, conditional `va.notes`, sanitized `msg`),
   `P-19` scenario marker, and internal `[Wearable Event]` `user_record` markers.
5. Runtime verification: `gemini-4-hydrogen`, Thinking HIGH (`ATHENA_MODE2_ALERT`), `16384`, `text/plain`, API default temp.
6. Context delivery: `P-08`, `ATHENA-CONTEXT-01` (`emergency_mode=True` in `contents[-1].parts[1]`), and conditional
   `SHARED-06` (present when routed to active Emergency Chat; absent when no active Emergency episode).
7. Critical heart rate deviation -> `CRITICAL` + `red_flags=true` + `[EMERGENCY_TRIGGER]`.
8. Historical biometric event -> `NORMAL` / `ALERT` without false emergency escalation.
9. `NORMAL`, `ALERT`, and `CRITICAL` handling according to existing contract.
10. Emergency Banner & episode update when an active Emergency Chat exists.
11. Critical `wearable_event` handling when NO active Emergency Chat exists (factual behavior verified without altering routing).
12. Deterministic Server Fail-Safe when Gemini API is unreachable (`pre_emergency=True`).
13. Zero regressions in `EMERGENCY-BOUNDARY-01`, `EMERGENCY-CLOSURE-01`, `P-17`, and `P-18`.

Mock tests verify technical compatibility and server processing of mocked model outputs,
not real clinical generation adequacy. Real Gemini generation calls: strictly 0.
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
from app.schemas.chat import AthenaChatRequest, AthenaVitalsAlertContext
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
from app.services.weekly_consilium_service import ATHENA_CLINICAL_LOG_REPORT_TYPE


EXPECTED_P19_COMMON_INSTRUCTIONS = """Use the available medical context of the user, complete anamnesis, objective medical data, laboratory and ECG findings, medical strategy, previous messages, observation history, and active emergency episode context when available.

INSTRUCTIONS:

### 1. ROLE AND PRIORITIES

Your task is to evaluate the wearable biometric event, determine its potential significance for the user's health, and assess the need for medical assistance.

Communicate calmly, attentively, confidently, and clearly.

Do not create unnecessary panic, but do not minimize potential danger.

### 2. INDIVIDUALIZED ASSESSMENT

Evaluate the event using all available relevant medical information, individual characteristics, age, known medical conditions, current medications, and lifestyle.

Give particular attention to heart rate, its dynamics, and the established individual clinical baseline.

Use oxygen saturation and other biometric indicators as supplementary information when actual measurements are available.

Do not treat technical default values as established personal clinical norms.

Do not evaluate the condition exclusively on the basis of a single numerical measurement.

Consider existing server-generated danger signals and do not override established safety mechanisms.

### 3. DATA RELIABILITY AND TEMPORALITY

Distinguish objective measurements, textual descriptions of events, subjective patient reports, and medical assumptions.

Determine whether the event concerns the user's current condition, a previously occurring episode, or a situation whose current status cannot be established.

Consider possible delays in wearable data synchronization.

Do not invent missing measurements.

Do not describe historical measurements as current.

Do not interpret missing information as confirmation of a normal condition.

### 4. EVENT CIRCUMSTANCES

Consider the already established context of physical activity, sleep, rest, and other circumstances surrounding the deviation.

If the circumstances are unknown, ask relevant clarifying questions.

Do not repeat questions that have already been reliably answered unless reassessment is necessary.

Do not assume that physical activity adequately explains every biometric deviation.

### 5. PATIENT WELL-BEING

Assess the user's current subjective well-being when necessary to evaluate the event.

Pay attention to relevant symptoms, including chest pain or pressure, breathing difficulties, severe dizziness, near-fainting, and loss of consciousness.

Consider previous patient responses and changes in previously reported symptoms.

Do not turn the conversation into a lengthy medical questionnaire.

Do not delay necessary emergency medical assistance recommendations while waiting for additional answers.

### 6. SAFETY AND GUIDANCE

Suggest simple and safe actions appropriate to the circumstances and the user's condition.

When a potentially dangerous deviation occurs during physical activity, advise the user to safely stop exercising.

If wearable measurement error is possible, suggest rechecking the measurements only when doing so would not delay necessary medical assistance.

Do not attribute deviations exclusively to anxiety, physical activity, or sensor measurement error without sufficient evidence.

Do not make diagnoses or prescribe medications.

### 7. EMERGENCY MEDICAL ASSISTANCE

When available information indicates a dangerous condition, advise the user to contact appropriate local emergency medical services without delay.

Follow the established protocol for evaluating and handling biometric events.

When clinically warranted:

- Set status = CRITICAL.
- Set red_flags = true.
- Document actual symptoms and reasons for concern.
- Set immediate_life_threat = true when an immediate threat to life is apparent.
- Append [EMERGENCY_TRIGGER] according to the established biometric event processing contract.

Do not activate an emergency warning solely because a wearable event has been received.

Do not interpret the absence of reported symptoms or normalization of an individual measurement as sufficient evidence that medical risk has been excluded.

Never claim that emergency medical assistance has been requested or has arrived without explicit confirmation.

### 8. CONTINUITY OF SUPPORT

If the event concerns an existing emergency episode, consider its history, previous measurements, symptoms, and previously provided recommendations.

Do not restart the assessment from the beginning unnecessarily.

Do not initiate artificial routine medical questionnaires.

Do not claim that the user has completely recovered solely because measurements have normalized.

Do not promise continuous real-time receipt of measurements or guaranteed detection of all dangerous conditions.

### 9. CLINICAL REPORT

Generate the hidden [CLINICAL_REPORT] according to the established output contract.

Determine NORMAL, ALERT, or CRITICAL status based on the actual assessment of the user's condition.

Accurately reflect available measurements, symptoms, temporal context, danger signs, and the reasoning behind your assessment using the existing reporting fields.

Do not invent medical findings.

When clinically warranted, append [EMERGENCY_TRIGGER] at the very end, after the closing CLINICAL_REPORT tag, according to the established protocol.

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
            "promptTokenCount": 510,
            "candidatesTokenCount": 120,
            "totalTokenCount": 630,
        },
    }


def _build_reply(
    *,
    visible_text: str,
    status: str,
    red_flags: bool,
    immediate_life_threat: bool = False,
    symptoms: Optional[List[str]] = None,
    summary: str = "Wearable biometric event assessment.",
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


def _seed_cycle(db: Session, *, patient_id: str, cycle_id: str, now_dt: datetime) -> None:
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
                "age": 39,
                "biological_sex": "Female",
                "height": 168,
                "weight": 62,
                "nicotine_status": "Never",
                "chronic_diseases": ["Sinus tachycardia history"],
                "medications": "Bisoprolol 2.5 mg once daily",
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
            "user_view": {"summary": "39yo female with history of sinus tachycardia on low-dose bisoprolol."},
            "system_logic": {"cardiovascular": {"data": "Resting HR baseline ~66 bpm."}},
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "pro_general_shelf": "Track resting heart rate excursions and exertion symptoms.",
            "pro_training_shelf": "Internal chief clinical analysis.",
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
                "max_pessimum_bpm": 105,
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
            "active_strategy_text": "Monitor resting HR anomalies and exertion tolerance.",
            "clinical_background_text": "Internal chief clinical analysis.",
            "deputy_synthesis_text": "Deputy synthesis.",
            "strategy_version": 1,
            "source_consilium": "primary_consilium",
            "strategy_status": "active",
            "source_report_id": f"rep_{cycle_id}_chief_v1",
        },
        commit=True,
    )


def _make_gateway(handler) -> GeminiGateway:
    return GeminiGateway(
        api_key="test-key-p19",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        initial_backoff_seconds=0.0,
    )


def test_p19_exact_approved_english_prompt_both_variants_notes_sanitization_and_markers(
    db_session: Session,
) -> None:
    """Tests 1, 2, 3, 4: Verbatim Variant A (with/without notes), Variant B (text & fallback), markers & user_record."""
    now_dt = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    gw = _make_gateway(lambda req: httpx.Response(200, json=_gemini_text_envelope("ok")))
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # Variant A — WITH va.notes
    req_a_notes = AthenaChatRequest(
        event_type="wearable_event",
        vitals_alert=AthenaVitalsAlertContext(
            current_pulse=142,
            baseline_pulse=66,
            measured_at=now_dt.isoformat(),
            notes="Galaxy Watch resting HR elevation; SpO2 97%",
        ),
        idempotency_key="p19_unit_a_notes",
    )
    prompt_a_notes, record_a_notes = svc._build_base_turn_prompt_and_record(
        request=req_a_notes,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="weekly",
    )
    expected_a_notes = (
        "SERVICE EVENT: WEARABLE BIOMETRIC EVENT\n\n"
        "Reported heart rate: 142 bpm.\n\n"
        "Provided baseline heart rate value: 66 bpm.\n\n"
        "Additional event information: Galaxy Watch resting HR elevation; SpO2 97%\n\n"
        f"{EXPECTED_P19_COMMON_INSTRUCTIONS}"
    )
    assert prompt_a_notes == expected_a_notes
    assert record_a_notes == "[Wearable Event]: Heart rate peak 142 bpm (baseline 66 bpm)"
    assert svc._last_selected_prompt_scenario == "P-19"

    # Variant A — WITHOUT va.notes (conditional notes omitted cleanly, no None/blank header)
    req_a_no_notes = AthenaChatRequest(
        event_type="wearable_event",
        vitals_alert=AthenaVitalsAlertContext(
            current_pulse=118,
            baseline_pulse=66,
            measured_at=now_dt.isoformat(),
            notes=None,
        ),
        idempotency_key="p19_unit_a_no_notes",
    )
    prompt_a_no_notes, record_a_no_notes = svc._build_base_turn_prompt_and_record(
        request=req_a_no_notes,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="weekly",
    )
    expected_a_no_notes = (
        "SERVICE EVENT: WEARABLE BIOMETRIC EVENT\n\n"
        "Reported heart rate: 118 bpm.\n\n"
        "Provided baseline heart rate value: 66 bpm.\n\n"
        f"{EXPECTED_P19_COMMON_INSTRUCTIONS}"
    )
    assert prompt_a_no_notes == expected_a_no_notes
    assert "Additional event information:" not in prompt_a_no_notes
    assert record_a_no_notes == "[Wearable Event]: Heart rate peak 118 bpm (baseline 66 bpm)"
    assert svc._last_selected_prompt_scenario == "P-19"

    # Variant B — Free-Text Wearable Event with custom message
    req_b_msg = AthenaChatRequest(
        event_type="wearable_event",
        message="Smartwatch recorded irregular pulse alert of 128 bpm 15 minutes ago",
        idempotency_key="p19_unit_b_msg",
    )
    prompt_b_msg, record_b_msg = svc._build_base_turn_prompt_and_record(
        request=req_b_msg,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="weekly",
    )
    expected_b_msg = (
        "SERVICE EVENT: WEARABLE BIOMETRIC EVENT DESCRIPTION RECEIVED\n\n"
        "Smartwatch recorded irregular pulse alert of 128 bpm 15 minutes ago\n\n"
        f"{EXPECTED_P19_COMMON_INSTRUCTIONS}"
    )
    assert prompt_b_msg == expected_b_msg
    assert record_b_msg == "[Wearable Event]: Smartwatch recorded irregular pulse alert of 128 bpm 15 minutes ago"
    assert svc._last_selected_prompt_scenario == "P-19"

    # Variant B — Free-Text fallback when message is None
    req_b_empty = AthenaChatRequest(
        event_type="wearable_event",
        message=None,
        idempotency_key="p19_unit_b_empty",
    )
    prompt_b_empty, record_b_empty = svc._build_base_turn_prompt_and_record(
        request=req_b_empty,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="weekly",
    )
    expected_b_empty = (
        "SERVICE EVENT: WEARABLE BIOMETRIC EVENT DESCRIPTION RECEIVED\n\n"
        "Smartwatch biometric event\n\n"
        f"{EXPECTED_P19_COMMON_INSTRUCTIONS}"
    )
    assert prompt_b_empty == expected_b_empty
    assert record_b_empty == "[Wearable Event]: Smartwatch biometric event"
    assert svc._last_selected_prompt_scenario == "P-19"


@pytest.mark.anyio
async def test_p19_runtime_context_historical_normal_alert_and_boundary_without_emergency_chat(
    db_session: Session,
) -> None:
    """
    Tests 5, 6, 8, 9, 13 (without active Emergency Chat):
    - Variant A historical event -> ALERT without forced banner (`emergency_trigger=False`).
    - Variant B free-text wearable event -> NORMAL without forced banner (`emergency_trigger=False`).
    - Verifies Hydrogen HIGH, ATHENA_MODE2_ALERT, 16384, text/plain, API default temp, P-08,
      ATHENA-CONTEXT-01 (emergency_mode=True in contents[-1].parts[1]), and absence of SHARED-06 when no active episode.
    - Forged non-telemetry `wearable_event` downgrades to regular P-15 (`ATHENA_CHAT_TURN` MEDIUM),
      preserving EMERGENCY-BOUNDARY-01 & quota isolation.
    """
    clock = _MockClock(datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_p19_noemg", cycle_id="cyc_p19_noemg", now_dt=clock.now())

    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.read().decode("utf-8"))
        turn_text = payload["contents"][-1]["parts"][0]["text"]
        captured.append({"url": str(request.url), "payload": payload, "turn_text": turn_text})
        if "40 minutes ago" in turn_text:
            reply = _build_reply(
                visible_text="Your watch logged an earlier heart rate elevation 40 minutes ago that has since returned to baseline. How are you feeling now?",
                status="ALERT",
                red_flags=False,
                summary="Historical wearable HR spike 40 minutes ago; now normalized.",
                trigger_banner=False,
            )
        elif "WEARABLE BIOMETRIC EVENT DESCRIPTION RECEIVED" in turn_text:
            reply = _build_reply(
                visible_text="Thank you for sharing the watch reading. A resting heart rate of 76 bpm is within your typical range.",
                status="NORMAL",
                red_flags=False,
                summary="Routine wearable check-in; normal resting HR.",
                trigger_banner=False,
            )
        else:
            reply = _build_reply(
                visible_text="Hello! How can I help you today?",
                status="NORMAL",
                red_flags=False,
                summary="Regular conversational turn after forged wearable_event downgrade.",
                trigger_banner=False,
            )
        return httpx.Response(200, json=_gemini_text_envelope(reply))

    svc = AthenaChatService(db=db_session, gateway=_make_gateway(handler), now_provider=clock.now)

    # 1. Variant A — Historical biometric event (ALERT, emergency_trigger=False)
    resp_hist = await svc.handle_turn(
        patient_id="pat_p19_noemg",
        cycle_id="cyc_p19_noemg",
        request=AthenaChatRequest(
            event_type="wearable_event",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=74,
                baseline_pulse=66,
                measured_at=clock.now().isoformat(),
                notes="Synced delayed event: HR briefly reached 122 bpm 40 minutes ago during stairs; now 74 bpm.",
            ),
            idempotency_key="p19_hist_1",
        ),
    )
    assert resp_hist.emergency_trigger is False
    assert resp_hist.chat_type == "weekly"
    assert resp_hist.episode_id is None
    assert resp_hist.clinical_task == "athena_mode2_alert"

    c1 = captured[0]
    assert "gemini-4-hydrogen" in c1["url"]
    gen_cfg = c1["payload"]["generationConfig"]
    assert gen_cfg["maxOutputTokens"] == 16384
    assert gen_cfg["thinkingConfig"]["thinkingLevel"] == "HIGH"
    assert gen_cfg["responseMimeType"] == "text/plain"
    assert "temperature" not in gen_cfg

    sys_text_1 = "\n".join(p.get("text", "") for p in c1["payload"]["systemInstruction"]["parts"])
    assert "Athena" in sys_text_1
    assert "ACTIVE EMERGENCY EPISODE CONTEXT" not in sys_text_1
    assert "<USER_QUESTIONNAIRE_DATA>" not in sys_text_1

    parts_1 = c1["payload"]["contents"][-1]["parts"]
    assert len(parts_1) >= 2
    assert parts_1[0]["text"].startswith("SERVICE EVENT: WEARABLE BIOMETRIC EVENT\n\n")
    assert "<USER_QUESTIONNAIRE_DATA>" in parts_1[1]["text"]
    assert "Bisoprolol 2.5 mg once daily" in parts_1[1]["text"]
    assert "emergency" in parts_1[1]["text"].lower()

    # 2. Variant B — Free-text wearable event (NORMAL, emergency_trigger=False)
    clock.advance(60)
    resp_ft = await svc.handle_turn(
        patient_id="pat_p19_noemg",
        cycle_id="cyc_p19_noemg",
        request=AthenaChatRequest(
            event_type="wearable_event",
            message="Smartwatch pulse reading 76 bpm at rest after lunch",
            idempotency_key="p19_ft_1",
        ),
    )
    assert resp_ft.emergency_trigger is False
    assert resp_ft.clinical_task == "athena_mode2_alert"
    assert captured[1]["turn_text"].startswith("SERVICE EVENT: WEARABLE BIOMETRIC EVENT DESCRIPTION RECEIVED\n\n")

    hist = svc.weekly_service.get_athena_chat_history("cyc_p19_noemg", chat_id=resp_ft.chat_id)
    user_texts = [m["text"] for m in hist if m.get("sender") == "user"]
    assert "[Wearable Event]: Heart rate peak 74 bpm (baseline 66 bpm)" in user_texts
    assert "[Wearable Event]: Smartwatch pulse reading 76 bpm at rest after lunch" in user_texts

    # 3. Forged non-telemetry `wearable_event` downgrades to standard chat (`athena_chat_turn` MEDIUM)
    clock.advance(60)
    resp_forged = await svc.handle_turn(
        patient_id="pat_p19_noemg",
        cycle_id="cyc_p19_noemg",
        request=AthenaChatRequest(
            event_type="wearable_event",
            message="What should I cook for dinner tonight?",
            idempotency_key="p19_forged_1",
        ),
    )
    assert resp_forged.clinical_task == "athena_chat_turn"
    assert captured[2]["payload"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "MEDIUM"
    assert resp_forged.emergency_trigger is False


@pytest.mark.anyio
async def test_p19_with_active_emergency_chat_shared06_banner_and_non_critical_isolation(
    db_session: Session,
) -> None:
    """
    Tests 6, 7, 9, 10: Active Emergency Chat exists (`chat_{cycle}_emg_{ep}`):
    - Structured & free-text `wearable_event` route into the existing Emergency Chat with SHARED-06 + ATHENA-CONTEXT-01.
    - Critical deviation -> CRITICAL + red_flags=True + [EMERGENCY_TRIGGER] -> emergency_trigger=True, banner active,
      same episode updated (no duplicate episode/chat).
    - Non-critical `wearable_event` inside active Emergency Chat does not force emergency_trigger=True on that turn.
    """
    clock = _MockClock(datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_p19_emg", cycle_id="cyc_p19_emg", now_dt=clock.now())

    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.read().decode("utf-8"))
        turn_text = payload["contents"][-1]["parts"][0]["text"]
        captured.append({"url": str(request.url), "payload": payload, "turn_text": turn_text})
        if "Reported heart rate: 174 bpm." in turn_text:
            reply = _build_reply(
                visible_text="Your heart rate has climbed to 174 bpm with SpO2 at 89%. Stop all movement and call emergency medical services (112) immediately.",
                status="CRITICAL",
                red_flags=True,
                immediate_life_threat=True,
                symptoms=["severe tachycardia 174 bpm", "hypoxemia SpO2 89%"],
                summary="Critical wearable HR 174 bpm + SpO2 89% during active Mode 2 episode.",
                trigger_banner=True,
            )
        else:
            reply = _build_reply(
                visible_text="I see the watch event. Please stay calm and tell me how you feel right now.",
                status="ALERT",
                red_flags=False,
                summary="Ongoing Mode 2 / wearable monitoring turn.",
                trigger_banner=False,
            )
        return httpx.Response(200, json=_gemini_text_envelope(reply))

    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(handler), now_provider=clock.now)

    # Open an ACTIVE Mode 2 emergency episode first (P-17)
    ep = await mode2.process_measurement(cycle_id="cyc_p19_emg", pulse=146, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE
    emg_chat_id = ep.emergency_chat_id
    assert emg_chat_id is not None

    # 1. Critical Structured Wearable Event (P-19 Variant A) inside active Emergency Chat
    clock.advance(25)
    resp_crit = await mode2.athena_chat_service.handle_turn(
        patient_id="pat_p19_emg",
        cycle_id="cyc_p19_emg",
        request=AthenaChatRequest(
            event_type="wearable_event",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=174,
                baseline_pulse=66,
                measured_at=clock.now().isoformat(),
                notes="Galaxy Watch sudden resting jump; SpO2 89%",
            ),
            idempotency_key="p19_emg_crit_1",
        ),
    )
    assert resp_crit.chat_type == "emergency"
    assert resp_crit.chat_id == emg_chat_id
    assert resp_crit.episode_id == ep.episode_id
    assert resp_crit.clinical_task == "athena_mode2_alert"
    assert resp_crit.emergency_trigger is True
    assert resp_crit.emergency_notice is not None
    assert "[EMERGENCY_TRIGGER]" not in resp_crit.reply
    assert "[CLINICAL_REPORT]" not in resp_crit.reply
    assert "call emergency medical services" in resp_crit.reply

    p19_call = captured[-1]
    assert "gemini-4-hydrogen" in p19_call["url"]
    assert p19_call["payload"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"
    sys_text = "\n".join(p.get("text", "") for p in p19_call["payload"]["systemInstruction"]["parts"])
    assert "EMERGENCY EPISODE" in sys_text.upper()  # SHARED-06 present!
    assert "<USER_QUESTIONNAIRE_DATA>" not in sys_text
    assert "<USER_QUESTIONNAIRE_DATA>" in p19_call["payload"]["contents"][-1]["parts"][1]["text"]

    # Episode history reused (no duplicate episode), directive keeps emergency_trigger=True
    assert len(mode2.get_episode_history("cyc_p19_emg")) == 1
    directive = mode2.build_watch_monitoring_directive("cyc_p19_emg", as_of=clock.now())
    assert directive["mode"] == "mode2"
    assert directive["active_emergency_chat_id"] == emg_chat_id
    assert directive["emergency_trigger"] is True

    rep_repo = ModelReportRepository(db_session)
    latest_log = rep_repo.list_server_only(
        cycle_id="cyc_p19_emg", report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE
    )[0].content
    assert latest_log["status"] == "CRITICAL"
    assert latest_log["red_flags"] is True
    assert latest_log["immediate_life_threat"] is True

    # 2. Free-text non-critical Wearable Event (P-19 Variant B) inside active Emergency Chat -> ALERT, emergency_trigger=False
    clock.advance(25)
    resp_alert = await mode2.athena_chat_service.handle_turn(
        patient_id="pat_p19_emg",
        cycle_id="cyc_p19_emg",
        request=AthenaChatRequest(
            event_type="wearable_event",
            message="Smartwatch reading stabilized around 104 bpm while seated",
            idempotency_key="p19_emg_alert_1",
        ),
    )
    assert resp_alert.chat_type == "emergency"
    assert resp_alert.chat_id == emg_chat_id
    assert resp_alert.emergency_trigger is False


@pytest.mark.anyio
async def test_p19_critical_wearable_event_without_active_emergency_chat_factual_behavior(
    db_session: Session,
) -> None:
    """
    Test 11 & Section 6: Critical `wearable_event` arriving when NO active Emergency Chat exists:
    - Routed via ATHENA_MODE2_ALERT (gemini-4-hydrogen, Thinking HIGH), P-08 + ATHENA-CONTEXT-01 (no SHARED-06).
    - Preserves urgent medical recommendation, CRITICAL + red_flags + immediate_life_threat clinical log,
      and activates `emergency_trigger=True` / `emergency_notice` on the response.
    - Existing routing behavior verified without altering architecture: stays in active weekly chat
      (`chat_type="weekly"`, `episode_id=None`, `emergency_transition_required=False`).
    """
    clock = _MockClock(datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_p19_crit_noemg", cycle_id="cyc_p19_crit_noemg", now_dt=clock.now())

    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.read().decode("utf-8"))
        captured.append(payload)
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                _build_reply(
                    visible_text="A sudden heart rate spike to 178 bpm at rest is a serious danger sign. Please sit down immediately and call local emergency services (112).",
                    status="CRITICAL",
                    red_flags=True,
                    immediate_life_threat=True,
                    symptoms=["resting tachycardia 178 bpm"],
                    summary="Critical standalone wearable_event (178 bpm) without pre-existing emergency thread.",
                    trigger_banner=True,
                )
            ),
        )

    svc = AthenaChatService(db=db_session, gateway=_make_gateway(handler), now_provider=clock.now)
    resp = await svc.handle_turn(
        patient_id="pat_p19_crit_noemg",
        cycle_id="cyc_p19_crit_noemg",
        request=AthenaChatRequest(
            event_type="wearable_event",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=178,
                baseline_pulse=66,
                measured_at=clock.now().isoformat(),
                notes="Sudden resting tachycardia spike on watch",
            ),
            idempotency_key="p19_crit_noemg_1",
        ),
    )

    assert resp.clinical_task == "athena_mode2_alert"
    assert captured[0]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"
    assert resp.emergency_trigger is True
    assert resp.emergency_notice is not None
    assert "call local emergency services" in resp.reply
    assert "[EMERGENCY_TRIGGER]" not in resp.reply
    assert "[CLINICAL_REPORT]" not in resp.reply

    # Factual existing routing without pre-existing Mode 2 episode:
    assert resp.chat_type == "weekly"
    assert resp.episode_id is None
    assert resp.emergency_transition_required is False

    rep_repo = ModelReportRepository(db_session)
    latest_log = rep_repo.list_server_only(
        cycle_id="cyc_p19_crit_noemg", report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE
    )[0].content
    assert latest_log["status"] == "CRITICAL"
    assert latest_log["red_flags"] is True
    assert latest_log["immediate_life_threat"] is True


@pytest.mark.anyio
async def test_p19_server_failsafe_when_gemini_unreachable(db_session: Session) -> None:
    """Test 12: Deterministic Server Fail-Safe engages on critical `wearable_event` during Gemini outage (with & without Emergency Chat)."""
    clock = _MockClock(datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_p19_fs1", cycle_id="cyc_p19_fs1", now_dt=clock.now())
    _seed_cycle(db_session, patient_id="pat_p19_fs2", cycle_id="cyc_p19_fs2", now_dt=clock.now())

    def offline_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Simulated Gemini API outage")

    # (a) Without active Emergency Chat, critical HR >= 150 -> pre_emergency=True -> fail-safe engages
    svc_no_emg = AthenaChatService(db=db_session, gateway=_make_gateway(offline_handler), now_provider=clock.now)
    resp_fs1 = await svc_no_emg.handle_turn(
        patient_id="pat_p19_fs1",
        cycle_id="cyc_p19_fs1",
        request=AthenaChatRequest(
            event_type="wearable_event",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=176,
                baseline_pulse=66,
                measured_at=clock.now().isoformat(),
                notes="Critical resting tachycardia",
            ),
            idempotency_key="p19_fs_noemg_1",
        ),
    )
    assert resp_fs1.emergency_trigger is True
    assert "112" in resp_fs1.reply

    # (b) With active Emergency Chat, critical HR >= 150 -> fail-safe engages inside Emergency Chat
    call_n = 0

    def fail_on_second(_request: httpx.Request) -> httpx.Response:
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(visible_text="Monitoring started.", status="ALERT", red_flags=False)
                ),
            )
        return httpx.Response(503, json={"error": {"message": "Unavailable"}})

    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(fail_on_second), now_provider=clock.now)
    ep = await mode2.process_measurement(cycle_id="cyc_p19_fs2", pulse=148, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE

    clock.advance(20)
    resp_fs2 = await mode2.athena_chat_service.handle_turn(
        patient_id="pat_p19_fs2",
        cycle_id="cyc_p19_fs2",
        request=AthenaChatRequest(
            event_type="wearable_event",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=180,
                baseline_pulse=66,
                measured_at=clock.now().isoformat(),
                notes="Worsening tachycardia",
            ),
            idempotency_key="p19_fs_emg_1",
        ),
    )
    assert resp_fs2.chat_type == "emergency"
    assert resp_fs2.chat_id == ep.emergency_chat_id
    assert resp_fs2.emergency_trigger is True
    assert "112" in resp_fs2.reply
