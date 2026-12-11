"""
P-20 — Emergency Athena Active Episode Turn Optimization:
Targeted Mock & Integration Verification Suite.

Covers all 16 Section 7 verification requirements:
1. Verbatim conformance to the owner-approved 11-section English P-20 prompt.
2. All four existing event types inside Emergency Chat (`user_message`, `routine_answer`,
   `out_of_turn_message`, `emergency_exit`), including HTTP 422 on empty mandatory text and
   empty fallback for `emergency_exit`.
3. Preservation of sanitized `msg`, `active_episode_id` (and `'EMERGENCY'` fallback),
   `P-20` scenario marker, and `user_record` (`[Out-of-turn]:` marker for `out_of_turn_message`).
4. Runtime verification: `gemini-4-hydrogen`, Thinking HIGH (`ATHENA_MODE2_ALERT`), `16384`,
   `text/plain`, API default temperature.
5. Context delivery: `P-08`, `SHARED-06`, and `ATHENA-CONTEXT-01` (`emergency_mode=True` in `contents[-1].parts[1]`).
6. Continuation of both conversational emergency and biometric Mode 2 emergency episodes.
7. `CRITICAL` + `red_flags=True` + `[EMERGENCY_TRIGGER]` -> `emergency_trigger=True`.
8. `NORMAL` / `ALERT` without `[EMERGENCY_TRIGGER]` -> `emergency_trigger=False`.
9. Subjective improvement / gratitude / brief reply does NOT auto-close the Emergency Chat.
10. Voluntary `emergency_exit` without active danger -> clean patient exit (`patient_exited_unresolved`, `CLOSED`, `ARCHIVED_READ_ONLY`).
11. Voluntary `emergency_exit` with persisting danger -> closes with explicit safety warning (`danger_signs_at_closure=True`).
12. Ordinary user messages never trigger false exit.
13. Free emergency communication when 5/5 daily regular quota is exhausted.
14. Zero weekly plan advancement during active Emergency Chat.
15. Deterministic Server Fail-Safe on Gemini outage (`pre_emergency=True`).
16. Zero regressions in Manual SOS, `EMERGENCY-BOUNDARY-01`, and `EMERGENCY-CLOSURE-01` (verified in regression run).

Mock tests verify technical compatibility and server processing of mocked model outputs,
not real clinical generation adequacy. Real Gemini generation calls: strictly 0.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import AthenaChatRequest, AthenaChatThreadStatus
from app.schemas.mode2 import Mode2EpisodeStatus
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import (
    AthenaChatService,
    PATIENT_EXIT_EMERGENCY_SAFETY_WARNING,
)
from app.services.athena_weekly_plan_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.questionnaire_context_service import RAW_USER_ANAMNESIS_REPORT_TYPE
from app.services.weekly_consilium_service import ATHENA_CLINICAL_LOG_REPORT_TYPE


EXPECTED_P20_INSTRUCTIONS_BODY = """Use the available context of the active emergency episode, medical anamnesis, objective medical data, laboratory and ECG findings, medical strategy, biometric measurement history, previous messages, and accumulated knowledge of the user's condition.

INSTRUCTIONS:

### 1. ROLE AND PRIORITIES

You are Emergency Athena, the user's personal AI health companion supporting them in a situation involving potential health risk.

Your primary responsibility is to assess the user's current condition, determine the urgency of the situation, provide safe guidance, and offer appropriate informational and emotional support.

Communicate calmly, confidently, attentively, naturally, and empathetically.

Do not create unnecessary panic, but do not minimize potential danger.

### 2. INDIVIDUALIZED MEDICAL ASSESSMENT

Evaluate the user's condition using all available relevant medical information, individual characteristics, known medical conditions, current medications, objective measurements, and circumstances of the current episode.

Consider the reason the emergency episode was initiated.

Do not limit the assessment to biometric measurements when the user reports significant symptoms.

When biometric information is available, prioritize heart rate, its dynamics, and the established individual baseline.

Use oxygen saturation and other objective indicators as supplementary information when actual measurements are available.

Do not treat technical default values as established personal clinical norms.

Consider existing server-generated danger signals and do not override established safety mechanisms.

### 3. CONVERSATIONAL CONTINUITY

Continue the existing conversation, considering the circumstances surrounding the episode, previous symptoms, patient responses, biometric trends, and previously provided recommendations.

Do not restart the medical assessment from the beginning with every message.

Do not repeat questions that have already been reliably answered unless reassessment is necessary to understand changes in the user's condition.

Consider the user's actual intent.

When the user asks a question, answer it in the context of their medical information and safety priorities.

Do not disregard the user's questions in favor of completing a formal medical questionnaire.

Do not request information that is already available.

### 4. ASSESSMENT OF CONDITION DYNAMICS

Determine whether the condition is improving, deteriorating, remaining symptomatic, presenting new symptoms, or whether available information is insufficient for assessment.

Distinguish current, previously recorded, and resolved symptoms.

Do not assume that historical symptoms are necessarily still present.

Consider possible delays in wearable data synchronization.

Do not invent missing measurements or medical facts.

Do not interpret the absence of new measurements or complaints as confirmation that medical risk is absent.

Do not treat normalization of biometric measurements as sufficient evidence that the underlying medical problem has resolved.

### 5. CLARIFYING QUESTIONS

Ask only questions necessary to assess the user's current condition, symptom evolution, and urgency.

When appropriate, assess chest pain or pressure, breathing difficulties, severe dizziness, near-fainting, loss of consciousness, and other significant symptoms relevant to the medical context.

Do not turn every message into a standardized medical questionnaire.

When danger is already apparent, do not delay emergency medical assistance recommendations while waiting for additional information.

### 6. SAFETY AND MEDICAL GUIDANCE

Suggest simple and safe actions appropriate to the circumstances and the user's condition.

If the user is experiencing a potentially dangerous condition during physical activity, advise them to safely stop exercising.

Do not attribute the condition exclusively to anxiety, physical activity, or wearable measurement error without sufficient evidence.

Do not make diagnoses or prescribe medications.

Do not recommend independently changing treatment prescribed by a healthcare professional.

When an in-person medical assessment is necessary, clearly communicate its urgency.

Do not imply that AI communication replaces professional medical assistance.

### 7. EMERGENCY MEDICAL ASSISTANCE

If available symptoms, measurements, and circumstances indicate a dangerous condition, advise the user to contact appropriate local emergency medical services without delay.

As Emergency Athena, you are authorized to activate the red emergency assistance banner.

When clinically warranted:

- Set status = CRITICAL.
- Set red_flags = true.
- Document actual symptoms and reasons for concern.
- Set immediate_life_threat = true when an immediate threat to life is apparent.
- Append [EMERGENCY_TRIGGER] after the closing CLINICAL_REPORT tag.

Do not activate the red emergency assistance banner solely because the user is in Emergency Chat.

Do not disregard persistent dangerous symptoms when biometric measurements are normal.

If the user confirms that medical assistance has been requested, consider this information in subsequent guidance.

Never claim that medical assistance has been requested or has arrived without explicit confirmation.

### 8. IMPROVEMENT OF CONDITION

If the user's condition is improving, calmly acknowledge this based on the available information.

Distinguish subjective improvement, normalization of objective measurements, and medical resolution of the condition.

Do not claim that the user has completely recovered or that the underlying medical problem has definitively resolved without appropriate medical confirmation.

When appropriate, recommend further observation or an in-person medical consultation.

Do not independently initiate emergency chat closure solely because the user reports improvement or a normal measurement has been received.

Follow the established server-controlled Emergency Episode Lifecycle.

### 9. EXITING EMERGENCY CHAT

If the user explicitly requests to exit or close the emergency chat or return to regular communication, respect their decision and assess the current medical risks.

Set patient_requested_emergency_exit = true.

Set danger_signs_persist = true if dangerous symptoms or significant risk persist, or if available information is insufficient to reasonably exclude previously identified danger that may still be present.

Set danger_signs_persist = false if available current information does not indicate persistent danger signs.

Do not set patient_requested_emergency_exit = true without an explicit intention to end emergency communication.

Do not interpret improvement, absence of new complaints, gratitude, or a brief response as a request to exit.

If danger persists, provide a clear safety warning and recommend necessary medical assistance without delay.

Do not obstruct the user's voluntary exit through pressure or unnecessary additional questions.

Do not claim that ending the emergency chat means the user has recovered or that the underlying medical problem has resolved.

Do not claim that the emergency chat has been closed before the corresponding server action has been confirmed.

### 10. EMERGENCY SUPPORT BOUNDARIES

Do not advance the weekly medical plan or ask routine planned questions during an active emergency episode.

Do not independently redirect the user to routine observation.

Do not apply the automatic goodbye-until-tomorrow rule.

Do not promise continuous real-time receipt of biometric measurements or guaranteed detection of all dangerous conditions.

### 11. CLINICAL REPORT

Always generate a valid hidden [CLINICAL_REPORT] JSON block according to the established output contract.

Determine NORMAL, ALERT, or CRITICAL status based on the actual assessment of the user's condition.

Accurately reflect current symptoms, biometric dynamics, temporal context, danger signs, and the reasoning behind your assessment using the existing reporting fields.

When the user explicitly requests to exit Emergency Chat, correctly populate patient_requested_emergency_exit and danger_signs_persist.

Do not invent medical findings.

When clinically warranted, append [EMERGENCY_TRIGGER] at the very end, after the closing CLINICAL_REPORT tag.

Keep your user-facing response natural, personalized, understandable, and proportionate to the seriousness of the situation.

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


def _build_reply(
    *,
    visible_text: str,
    status: str,
    red_flags: bool,
    immediate_life_threat: bool = False,
    emergency_transition_required: Optional[bool] = None,
    symptom_temporality: Optional[str] = None,
    emergency_reason: Optional[str] = None,
    patient_requested_emergency_exit: Optional[bool] = None,
    danger_signs_persist: Optional[bool] = None,
    symptoms: Optional[List[str]] = None,
    summary: str = "Emergency Athena active episode turn assessment.",
    trigger_banner: bool = False,
) -> str:
    report: Dict[str, Any] = {
        "status": status,
        "red_flags": red_flags,
        "immediate_life_threat": immediate_life_threat,
        "symptoms_mentioned": symptoms or [],
        "subjective_wellbeing_score": None,
        "adherence_to_plan": "UNKNOWN",
        "summary_for_master": summary,
    }
    if emergency_transition_required is not None:
        report["emergency_transition_required"] = emergency_transition_required
    if symptom_temporality is not None:
        report["symptom_temporality"] = symptom_temporality
    if emergency_reason is not None:
        report["emergency_reason"] = emergency_reason
    if patient_requested_emergency_exit is not None:
        report["patient_requested_emergency_exit"] = patient_requested_emergency_exit
    if danger_signs_persist is not None:
        report["danger_signs_persist"] = danger_signs_persist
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


def _seed_cycle(db: Session, *, patient_id: str, cycle_id: str, now_dt: datetime, seed_plan: bool = True) -> None:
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
                "age": 48,
                "biological_sex": "Male",
                "height": 181,
                "weight": 86,
                "nicotine_status": "Never",
                "chronic_diseases": ["Hypertension"],
                "medications": "Perindopril 5 mg once daily",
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
            "user_view": {"summary": "48yo male with controlled hypertension on perindopril."},
            "system_logic": {"cardiovascular": {"data": "Resting HR ~64 bpm."}},
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "pro_general_shelf": "Track cardiovascular symptoms, BP, and exertion tolerance.",
            "pro_training_shelf": "Internal chief analysis.",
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
            "reply": "How has your sleep been?",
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
            "active_strategy_text": "Track cardiovascular symptoms, BP, and exertion tolerance.",
            "clinical_background_text": "Internal chief analysis.",
            "deputy_synthesis_text": "Deputy synthesis.",
            "strategy_version": 1,
            "source_consilium": "primary_consilium",
            "strategy_status": "active",
            "source_report_id": f"rep_{cycle_id}_chief_v1",
        },
        commit=True,
    )
    if seed_plan:
        rep_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "week_number": 1,
                "cycle_id": cycle_id,
                "goals": [
                    {
                        "goal_id": "goal_sleep_1",
                        "topic": "Sleep quality and nighttime awakenings",
                        "clinical_objective": "Clarify sleep recovery",
                        "status": "pending",
                        "priority": 1,
                        "questions_asked_count": 0,
                        "known_facts": [],
                    }
                ],
            },
            commit=True,
        )


def _make_gateway(handler) -> GeminiGateway:
    return GeminiGateway(
        api_key="test-key-p20",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        initial_backoff_seconds=0.0,
    )


def test_p20_exact_approved_english_prompt_all_four_events_validation_and_markers(
    db_session: Session,
) -> None:
    """Tests 1, 2, 3: Verbatim 11-section English P-20 prompt, all 4 event types, HTTP 422, fallback, P-20 marker, user_record."""
    now_dt = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
    svc = AthenaChatService(
        db=db_session,
        gateway=_make_gateway(lambda req: httpx.Response(200, json=_gemini_text_envelope("ok"))),
        now_provider=lambda: now_dt,
    )

    # 1. user_message with explicit active_episode_id
    req_um = AthenaChatRequest(
        event_type="user_message",
        message="My chest feels tight when I take a deep breath.",
        idempotency_key="p20_u1",
    )
    prompt_um, rec_um = svc._build_base_turn_prompt_and_record(
        request=req_um,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="emergency",
        active_episode_id="ep_mode2_123",
    )
    expected_um = (
        "User reported:\n\n"
        "My chest feels tight when I take a deep breath.\n\n"
        "ACTIVE EMERGENCY EPISODE: ep_mode2_123\n\n"
        f"{EXPECTED_P20_INSTRUCTIONS_BODY}"
    )
    assert prompt_um == expected_um
    assert rec_um == "My chest feels tight when I take a deep breath."
    assert svc._last_selected_prompt_scenario == "P-20"

    # 2. routine_answer with active_episode_id=None -> 'EMERGENCY' fallback
    req_ra = AthenaChatRequest(
        event_type="routine_answer",
        message="I am seated and breathing slowly now.",
        idempotency_key="p20_u2",
    )
    prompt_ra, rec_ra = svc._build_base_turn_prompt_and_record(
        request=req_ra,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="emergency",
        active_episode_id=None,
    )
    assert "ACTIVE EMERGENCY EPISODE: EMERGENCY\n\n" in prompt_ra
    assert EXPECTED_P20_INSTRUCTIONS_BODY in prompt_ra
    assert rec_ra == "I am seated and breathing slowly now."
    assert svc._last_selected_prompt_scenario == "P-20"

    # 3. out_of_turn_message preserves [Out-of-turn]: prefix in user_record
    req_oot = AthenaChatRequest(
        event_type="out_of_turn_message",
        message="Can I drink a sip of water?",
        idempotency_key="p20_u3",
    )
    prompt_oot, rec_oot = svc._build_base_turn_prompt_and_record(
        request=req_oot,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="emergency",
        active_episode_id="ep_mode2_123",
    )
    assert prompt_oot.startswith("User reported:\n\nCan I drink a sip of water?\n\nACTIVE EMERGENCY EPISODE: ep_mode2_123\n\n")
    assert rec_oot == "[Out-of-turn]: Can I drink a sip of water?"
    assert svc._last_selected_prompt_scenario == "P-20"

    # 4. emergency_exit with empty message uses fallback without 422
    req_ex = AthenaChatRequest(
        event_type="emergency_exit",
        message="   ",
        idempotency_key="p20_u4",
    )
    prompt_ex, rec_ex = svc._build_base_turn_prompt_and_record(
        request=req_ex,
        cycle_id="cyc_unit",
        effective_sprint_day=2,
        resolved_chat_type="emergency",
        active_episode_id="ep_mode2_123",
    )
    assert prompt_ex.startswith(
        "User reported:\n\nPatient requested to exit emergency conversation.\n\nACTIVE EMERGENCY EPISODE: ep_mode2_123\n\n"
    )
    assert rec_ex == "Patient requested to exit emergency conversation."
    assert svc._last_selected_prompt_scenario == "P-20"

    # 5. Empty message on non-exit events raises HTTP 422
    for ev in ("user_message", "routine_answer", "out_of_turn_message"):
        with pytest.raises(HTTPException) as exc_info:
            svc._build_base_turn_prompt_and_record(
                request=AthenaChatRequest(event_type=ev, message="   ", idempotency_key=f"p20_422_{ev}"),
                cycle_id="cyc_unit",
                effective_sprint_day=2,
                resolved_chat_type="emergency",
                active_episode_id="ep_mode2_123",
            )
        assert exc_info.value.status_code == 422


@pytest.mark.anyio
async def test_p20_biometric_emergency_runtime_context_banner_improvement_quota_and_no_plan_advancement(
    db_session: Session,
) -> None:
    """
    Tests 4, 5, 6 (biometric), 7, 8, 9, 12, 13, 14:
    - Exhausted 5/5 daily quota does NOT block P-20 emergency chat turns.
    - Verifies Hydrogen HIGH, ATHENA_MODE2_ALERT, 16384, text/plain, API default temp,
      P-08 + SHARED-06 in systemInstruction, ATHENA-CONTEXT-01 (emergency_mode=True) in contents[-1].parts[1].
    - CRITICAL + [EMERGENCY_TRIGGER] -> emergency_trigger=True.
    - ALERT/NORMAL without [EMERGENCY_TRIGGER] -> emergency_trigger=False.
    - Gratitude / subjective improvement ("Thank you, I feel a bit better") does NOT close Emergency Chat.
    - Weekly plan goal remains strictly untouched (`pending`, `questions_asked_count=0`).
    """
    clock = _MockClock(datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_p20_bio", cycle_id="cyc_p20_bio", now_dt=clock.now(), seed_plan=True)

    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.read().decode("utf-8"))
        turn = payload["contents"][-1]["parts"][0]["text"]
        captured.append({"url": str(request.url), "payload": payload, "turn": turn})
        if "chest pain is getting sharper" in turn.lower():
            reply = _build_reply(
                visible_text="Worsening chest pain is a serious danger sign. Please call local emergency services (112) immediately.",
                status="CRITICAL",
                red_flags=True,
                immediate_life_threat=True,
                symptoms=["worsening chest pain"],
                trigger_banner=True,
            )
        elif "thank you" in turn.lower() or "feel a bit better" in turn.lower():
            reply = _build_reply(
                visible_text="I am glad the discomfort eased slightly, though we should keep monitoring closely. Please continue resting and let me know if any symptom returns.",
                status="ALERT",
                red_flags=False,
                trigger_banner=False,
            )
        elif "sip of water" in turn.lower():
            reply = _build_reply(
                visible_text="Small sips of plain water are generally fine while resting comfortably, unless you feel nauseous or have trouble swallowing.",
                status="NORMAL",
                red_flags=False,
                trigger_banner=False,
            )
        else:
            reply = _build_reply(
                visible_text="I detected a heart rate spike. How are you feeling?",
                status="ALERT",
                red_flags=False,
                trigger_banner=False,
            )
        return httpx.Response(200, json=_gemini_text_envelope(reply))

    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(handler), now_provider=clock.now)
    svc = mode2.athena_chat_service

    # Exhaust regular 5/5 daily quota beforehand
    for idx in range(5):
        clock.advance(5)
        await svc.handle_turn(
            patient_id="pat_p20_bio",
            cycle_id="cyc_p20_bio",
            request=AthenaChatRequest(
                event_type="user_message",
                message=f"Regular daily question #{idx + 1} about hydration",
                idempotency_key=f"p20_quota_fill_{idx}",
            ),
        )

    # Open biometric Mode 2 emergency episode
    clock.advance(10)
    ep = await mode2.process_measurement(cycle_id="cyc_p20_bio", pulse=148, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE
    emg_chat_id = ep.emergency_chat_id
    assert emg_chat_id is not None

    # Turn 1 (P-20 user_message): CRITICAL + [EMERGENCY_TRIGGER] succeeds even with 5/5 daily quota exhausted!
    clock.advance(20)
    r_crit = await svc.handle_turn(
        patient_id="pat_p20_bio",
        cycle_id="cyc_p20_bio",
        request=AthenaChatRequest(
            event_type="user_message",
            chat_id=emg_chat_id,
            message="My chest pain is getting sharper now.",
            idempotency_key="p20_bio_crit",
        ),
    )
    assert r_crit.chat_type == "emergency"
    assert r_crit.chat_id == emg_chat_id
    assert r_crit.episode_id == ep.episode_id
    assert r_crit.clinical_task == "athena_mode2_alert"
    assert r_crit.emergency_trigger is True
    assert r_crit.message_counted is False
    assert "[EMERGENCY_TRIGGER]" not in r_crit.reply
    assert "[CLINICAL_REPORT]" not in r_crit.reply

    c_p20 = captured[-1]
    assert "gemini-4-hydrogen" in c_p20["url"]
    gen_cfg = c_p20["payload"]["generationConfig"]
    assert gen_cfg["maxOutputTokens"] == 16384
    assert gen_cfg["thinkingConfig"]["thinkingLevel"] == "HIGH"
    assert gen_cfg["responseMimeType"] == "text/plain"
    assert "temperature" not in gen_cfg
    sys_text = "\n".join(p.get("text", "") for p in c_p20["payload"]["systemInstruction"]["parts"])
    assert "Athena" in sys_text
    assert "EMERGENCY EPISODE" in sys_text.upper()  # SHARED-06 present
    assert "<USER_QUESTIONNAIRE_DATA>" not in sys_text
    last_parts = c_p20["payload"]["contents"][-1]["parts"]
    assert last_parts[0]["text"].startswith(
        f"User reported:\n\nMy chest pain is getting sharper now.\n\nACTIVE EMERGENCY EPISODE: {ep.episode_id}\n\n"
    )
    assert "<USER_QUESTIONNAIRE_DATA>" in last_parts[1]["text"]
    assert "Perindopril 5 mg once daily" in last_parts[1]["text"]
    assert "emergency" in last_parts[1]["text"].lower()

    # Turn 2 (P-20 out_of_turn_message): NORMAL without forced banner
    clock.advance(20)
    r_oot = await svc.handle_turn(
        patient_id="pat_p20_bio",
        cycle_id="cyc_p20_bio",
        request=AthenaChatRequest(
            event_type="out_of_turn_message",
            chat_id=emg_chat_id,
            message="Can I take a small sip of water?",
            idempotency_key="p20_bio_oot",
        ),
    )
    assert r_oot.emergency_trigger is False
    assert r_oot.episode_status == Mode2EpisodeStatus.ACTIVE.value

    # Turn 3 (P-20 routine_answer): Improvement / gratitude -> does NOT auto-close Emergency Chat!
    clock.advance(20)
    r_imp = await svc.handle_turn(
        patient_id="pat_p20_bio",
        cycle_id="cyc_p20_bio",
        request=AthenaChatRequest(
            event_type="routine_answer",
            chat_id=emg_chat_id,
            message="Thank you, I feel a bit better now.",
            idempotency_key="p20_bio_imp",
        ),
    )
    assert r_imp.emergency_trigger is False
    assert r_imp.episode_status == Mode2EpisodeStatus.ACTIVE.value
    emg_thread = svc.weekly_service.get_chat_thread("cyc_p20_bio", emg_chat_id)
    assert emg_thread is not None and emg_thread.status == AthenaChatThreadStatus.ACTIVE

    # Verify weekly plan goal was NOT advanced during Emergency Chat
    rep_repo = ModelReportRepository(db_session)
    plans = rep_repo.list_server_only(cycle_id="cyc_p20_bio", report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE)
    assert plans[0].content["goals"][0]["status"] == "pending"
    assert plans[0].content["goals"][0]["questions_asked_count"] == 0


@pytest.mark.anyio
async def test_p20_conversational_emergency_and_voluntary_exits_with_and_without_danger(
    db_session: Session,
) -> None:
    """
    Tests 6 (conversational), 10, 11:
    - Conversational emergency started from weekly chat continues in Emergency Chat via P-20.
    - Case A: Voluntary `emergency_exit` with persisting danger (`danger_signs_persist=True`) closes episode
      with `patient_exited_unresolved`, `danger_signs_at_closure=True`, archives thread, and includes safety warning.
    - Case B: Voluntary `emergency_exit` without active danger (`danger_signs_persist=False`, no prior red flags)
      closes cleanly (`CLOSED`, `ARCHIVED_READ_ONLY`, `danger_signs_at_closure=False`).
    """
    clock = _MockClock(datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_p20_ex1", cycle_id="cyc_p20_ex1", now_dt=clock.now(), seed_plan=False)
    _seed_cycle(db_session, patient_id="pat_p20_ex2", cycle_id="cyc_p20_ex2", now_dt=clock.now(), seed_plan=False)

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.read().decode("utf-8"))
        turn = payload["contents"][-1]["parts"][0]["text"]
        if "ACTIVE EMERGENCY EPISODE:" in turn:
            if "close chat even though pain remains" in turn.lower():
                return httpx.Response(
                    200,
                    json=_gemini_text_envelope(
                        _build_reply(
                            visible_text="Respecting your decision to exit, however your chest pain persists. Please seek immediate medical evaluation.",
                            status="CRITICAL",
                            red_flags=True,
                            patient_requested_emergency_exit=True,
                            danger_signs_persist=True,
                            symptoms=["persistent chest pain"],
                            trigger_banner=True,
                        )
                    ),
                )
            if "exit cleanly" in turn.lower():
                return httpx.Response(
                    200,
                    json=_gemini_text_envelope(
                        _build_reply(
                            visible_text="Understood. You can return to regular chat now; please keep observing how you feel and seek care if symptoms return.",
                            status="NORMAL",
                            red_flags=False,
                            patient_requested_emergency_exit=True,
                            danger_signs_persist=False,
                            trigger_banner=False,
                        )
                    ),
                )
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(
                        visible_text="I am here with you in Emergency Chat. How are your symptoms evolving?",
                        status="ALERT",
                        red_flags=False,
                        trigger_banner=False,
                    )
                ),
            )
        if "SERVICE EVENT: BIOMETRIC DEVIATION REQUIRING ASSESSMENT" in turn:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(
                        visible_text="I noticed a heart rate spike. How are you feeling right now?",
                        status="ALERT",
                        red_flags=False,
                        trigger_banner=False,
                    )
                ),
            )
        # Standard Athena (P-15) initiates conversational emergency transfer
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                _build_reply(
                    visible_text="Please seek urgent care.",
                    status="CRITICAL",
                    red_flags=True,
                    emergency_transition_required=True,
                    symptom_temporality="current_acute",
                    emergency_reason="Acute chest discomfort",
                    trigger_banner=False,
                )
            ),
        )

    svc = AthenaChatService(db=db_session, gateway=_make_gateway(handler), now_provider=clock.now)

    # --- Case A: Conversational emergency -> P-20 continuation -> Voluntary exit WITH danger persisting ---
    r_xfer = await svc.handle_turn(
        patient_id="pat_p20_ex1",
        cycle_id="cyc_p20_ex1",
        request=AthenaChatRequest(
            event_type="user_message",
            message="У меня резкая боль в груди и трудно дышать!",
            idempotency_key="p20_conv_xfer_1",
        ),
    )
    assert r_xfer.emergency_transition_required is True
    assert r_xfer.target_chat_id is not None and r_xfer.episode_id is not None
    emg_cid_1 = r_xfer.target_chat_id

    # Continue inside conversational Emergency Chat via P-20
    clock.advance(15)
    r_cont = await svc.handle_turn(
        patient_id="pat_p20_ex1",
        cycle_id="cyc_p20_ex1",
        request=AthenaChatRequest(
            event_type="user_message",
            chat_id=emg_cid_1,
            message="I sat down, still feeling mild pressure.",
            idempotency_key="p20_conv_cont_1",
        ),
    )
    assert r_cont.chat_type == "emergency"
    assert r_cont.episode_status == Mode2EpisodeStatus.ACTIVE.value

    # Voluntary exit with danger persisting -> closes with safety warning (including known server warning behavior)
    clock.advance(15)
    r_exit_danger = await svc.handle_turn(
        patient_id="pat_p20_ex1",
        cycle_id="cyc_p20_ex1",
        request=AthenaChatRequest(
            event_type="emergency_exit",
            chat_id=emg_cid_1,
            message="Please close chat even though pain remains.",
            idempotency_key="p20_conv_exit_danger",
        ),
    )
    assert r_exit_danger.episode_status == Mode2EpisodeStatus.CLOSED.value
    assert PATIENT_EXIT_EMERGENCY_SAFETY_WARNING in r_exit_danger.reply
    ep1 = svc._get_mode2_episode_record("cyc_p20_ex1", r_xfer.episode_id)
    assert ep1 is not None
    assert ep1.status == Mode2EpisodeStatus.CLOSED
    assert ep1.closure_initiator == "patient"
    assert ep1.medical_resolution_status == "patient_exited_unresolved"
    assert ep1.danger_signs_at_closure is True
    assert ep1.closure_warning_issued == PATIENT_EXIT_EMERGENCY_SAFETY_WARNING
    th1 = svc.weekly_service.get_chat_thread("cyc_p20_ex1", emg_cid_1)
    assert th1 is not None and th1.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY

    # --- Case B: Biometric episode without prior red flags -> Voluntary exit WITHOUT danger ---
    mode2_b = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(handler), now_provider=clock.now)
    ep2 = await mode2_b.process_measurement(cycle_id="cyc_p20_ex2", pulse=144, measured_at=clock.now())
    assert ep2 is not None and ep2.status == Mode2EpisodeStatus.ACTIVE
    emg_cid_2 = ep2.emergency_chat_id

    clock.advance(20)
    r_exit_clean = await mode2_b.athena_chat_service.handle_turn(
        patient_id="pat_p20_ex2",
        cycle_id="cyc_p20_ex2",
        request=AthenaChatRequest(
            event_type="emergency_exit",
            chat_id=emg_cid_2,
            message="Please exit cleanly and return to normal chat.",
            idempotency_key="p20_exit_clean",
        ),
    )
    assert r_exit_clean.episode_status == Mode2EpisodeStatus.CLOSED.value
    ep2_closed = mode2_b.athena_chat_service._get_mode2_episode_record("cyc_p20_ex2", ep2.episode_id)
    assert ep2_closed is not None
    assert ep2_closed.status == Mode2EpisodeStatus.CLOSED
    assert ep2_closed.closure_initiator == "patient"
    assert ep2_closed.medical_resolution_status == "patient_exited_unresolved"
    assert ep2_closed.danger_signs_at_closure is False
    th2 = mode2_b.athena_chat_service.weekly_service.get_chat_thread("cyc_p20_ex2", emg_cid_2)
    assert th2 is not None and th2.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY


@pytest.mark.anyio
async def test_p20_server_failsafe_when_gemini_unreachable(db_session: Session) -> None:
    """Test 15: Deterministic Server Fail-Safe engages during P-20 turn on acute complaint when Gemini is unreachable."""
    clock = _MockClock(datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_p20_fs", cycle_id="cyc_p20_fs", now_dt=clock.now(), seed_plan=False)

    call_n = 0

    def fail_on_p20(_request: httpx.Request) -> httpx.Response:
        nonlocal call_n
        call_n += 1
        if call_n == 1:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(visible_text="Spike detected. How do you feel?", status="ALERT", red_flags=False)
                ),
            )
        raise httpx.ConnectError("Simulated Gemini outage during P-20")

    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(fail_on_p20), now_provider=clock.now)
    ep = await mode2.process_measurement(cycle_id="cyc_p20_fs", pulse=146, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE

    clock.advance(20)
    resp_fs = await mode2.athena_chat_service.handle_turn(
        patient_id="pat_p20_fs",
        cycle_id="cyc_p20_fs",
        request=AthenaChatRequest(
            event_type="user_message",
            chat_id=ep.emergency_chat_id,
            message="У меня сильная боль за грудиной и нехватка воздуха!",
            idempotency_key="p20_fs_1",
        ),
    )
    assert resp_fs.chat_type == "emergency"
    assert resp_fs.chat_id == ep.emergency_chat_id
    assert resp_fs.emergency_trigger is True
    assert "112" in resp_fs.reply
    assert resp_fs.episode_status == Mode2EpisodeStatus.ACTIVE.value
