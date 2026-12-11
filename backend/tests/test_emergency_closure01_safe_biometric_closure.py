"""
EMERGENCY-CLOSURE-01 — Safe Biometric Episode Closure:
Targeted Mock & Integration Verification Suite.

Covers all 13 mandatory Section 7 verification requirements:
1. Standard sustained normalization without active danger -> clean closure (CLOSED, ARCHIVED_READ_ONLY, mode=normal).
2. Normalization with active CRITICAL + EMERGENCY_TRIGGER (and CRITICAL/red_flags/immediate_life_threat without
   [EMERGENCY_TRIGGER]) -> episode remains ACTIVE.
3. Emergency Chat stays ACTIVE (writable) for user follow-up replies.
4. Watch Monitoring Directive retains emergency mode (`mode="mode2"`, `emergency_trigger=True`).
5. Medical recommendation and `[CLINICAL_REPORT]` are preserved.
6. Subsequent normal measurements after deferred closure do NOT trigger repeated P-18 AI calls or duplicate events.
7. Redelivery of the same normalization measurement creates zero duplicates and zero extra AI calls.
8. Subsequent clinical reassessment and standard Emergency Exit (`emergency_exit` / `close_emergency_episode`) work cleanly.
9. Historical CRITICAL earlier in the episode does NOT permanently block automatic closure when current assessment is safe.
10. Scheduled batch — normalization without ongoing danger (non-critical 0-AI-call AND completed critical safe evaluation).
11. Scheduled batch — normalization with ongoing danger (both completed critical P-17 AND pre-existing ACTIVE P-18, plus
    subsequent normal batch with 0 repeated AI calls).
12. Server fail-safe when Gemini is unavailable during normalization is NEVER bypassed by automatic closure.
13. Zero regressions in P-17/P-18, Manual SOS, and existing Mode 2 flows (verified in regression run).

Real Gemini generation calls: strictly 0.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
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
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaChatThreadStatus,
    AthenaEmergencyEpisodeCloseRequest,
)
from app.schemas.mode2 import Mode2EpisodeStatus
from app.schemas.privacy import PrivacyLevel
from app.services.athena_weekly_plan_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.questionnaire_context_service import RAW_USER_ANAMNESIS_REPORT_TYPE
from app.services.weekly_consilium_service import ATHENA_CLINICAL_LOG_REPORT_TYPE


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
            "candidatesTokenCount": 115,
            "totalTokenCount": 625,
        },
    }


def _build_reply(
    *,
    visible_text: str,
    status: str,
    red_flags: bool,
    immediate_life_threat: bool = False,
    danger_signs_persist: Optional[bool] = None,
    patient_requested_emergency_exit: Optional[bool] = None,
    symptoms: Optional[List[str]] = None,
    summary: str = "Emergency Athena clinical assessment.",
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
    if danger_signs_persist is not None:
        report["danger_signs_persist"] = danger_signs_persist
    if patient_requested_emergency_exit is not None:
        report["patient_requested_emergency_exit"] = patient_requested_emergency_exit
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
                "age": 46,
                "biological_sex": "Male",
                "height": 180,
                "weight": 85,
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
            "user_view": {"summary": "46yo male with hypertension."},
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
            "pro_general_shelf": "Track cardiovascular exertion and HR anomalies.",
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
            "active_strategy_text": "Monitor HR trends and exertion symptoms.",
            "clinical_background_text": "Internal chief analysis.",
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
        api_key="test-key-closure01",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        initial_backoff_seconds=0.0,
    )


def _batch_pt(dt: datetime, *, pulse: Optional[int], spo2: Optional[int] = None) -> Any:
    return SimpleNamespace(
        measured_at=dt,
        pulse=pulse,
        spo2=spo2,
        systolic=None,
        diastolic=None,
        source="watch_sensor",
        is_simulated=False,
        is_historical=False,
        raw_metadata={"ingestion_mode": "scheduled_batch"},
        note=None,
        phase=None,
        session_id=None,
    )


@pytest.mark.anyio
async def test_01_and_09_standard_normalization_and_historical_critical_do_not_block_closure(
    db_session: Session,
) -> None:
    """
    Tests 1 & 9:
    - Earlier historical CRITICAL turn during the episode does NOT permanently block automatic closure.
    - When sustained_normalization arrives and Emergency Athena currently assesses NORMAL (no active danger),
      episode closes cleanly (CLOSED, ARCHIVED_READ_ONLY, mode=normal, biometric_normalized_not_cured).
    """
    clock = _MockClock(datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_ec_01", cycle_id="cyc_ec_01", now_dt=clock.now())

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read().decode("utf-8"))
        turn = body["contents"][-1]["parts"][0]["text"]
        if "ТРЕВОЖНЫЙ СИГНАЛ" in turn:
            # Historical CRITICAL earlier in the episode
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(
                        visible_text="Please sit down and rest immediately; seek care if symptoms worsen.",
                        status="CRITICAL",
                        red_flags=True,
                        symptoms=["brief chest tightness"],
                        trigger_banner=True,
                    )
                ),
            )
        if "Стойкая нормализация показателей" in turn:
            # Current evaluation confirms symptoms resolved and no ongoing danger
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(
                        visible_text="Your heart rate has stabilized in your normal range and symptoms have subsided. Biometric monitoring for this episode is closing; continue observing how you feel.",
                        status="NORMAL",
                        red_flags=False,
                        danger_signs_persist=False,
                        trigger_banner=False,
                    )
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                _build_reply(
                    visible_text="Monitoring your heart rate.",
                    status="ALERT",
                    red_flags=False,
                    trigger_banner=False,
                )
            ),
        )

    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(handler), now_provider=clock.now)

    ep = await mode2.process_measurement(cycle_id="cyc_ec_01", pulse=146, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE
    emg_chat_id = ep.emergency_chat_id

    # Historical CRITICAL earlier in episode (explicit red-flag complaint)
    clock.advance(20)
    ep = await mode2.handle_user_statement(
        cycle_id="cyc_ec_01",
        user_text="Сильная боль в груди и одышка",
        is_workout=False,
        symptoms="chest pain, shortness of breath",
        as_of=clock.now(),
    )
    assert ep.athena_events[-1].emergency_trigger is True

    # Two consecutive normal readings -> current Athena assessment is NORMAL/no danger -> closes cleanly!
    clock.advance(105)
    ep = await mode2.process_measurement(cycle_id="cyc_ec_01", pulse=84, measured_at=clock.now())
    assert ep.status == Mode2EpisodeStatus.ACTIVE
    clock.advance(30)
    ep_closed = await mode2.process_measurement(cycle_id="cyc_ec_01", pulse=78, measured_at=clock.now())

    assert ep_closed is not None
    assert ep_closed.status == Mode2EpisodeStatus.CLOSED
    assert ep_closed.closure_initiator == "system_biometric"
    assert ep_closed.closure_reason == "biometric_sustained_normalization"
    assert ep_closed.medical_resolution_status == "biometric_normalized_not_cured"

    thread = mode2.athena_chat_service.weekly_service.get_chat_thread("cyc_ec_01", emg_chat_id)
    assert thread is not None and thread.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY

    directive = mode2.build_watch_monitoring_directive("cyc_ec_01", as_of=clock.now())
    assert directive["mode"] == "normal"
    assert directive["active_episode_id"] is None
    assert directive["emergency_trigger"] is False


@pytest.mark.anyio
async def test_02_to_08_active_danger_prevents_closure_stops_repeat_ai_calls_and_allows_exit(
    db_session: Session,
) -> None:
    """
    Tests 2, 3, 4, 5, 6, 7, 8:
    - Normalization while Emergency Athena returns CRITICAL + red_flags=true (tested both WITH and WITHOUT
      [EMERGENCY_TRIGGER] tag!) keeps episode ACTIVE, chat writable, directive in mode2 with emergency_trigger=True.
    - Subsequent normal measurements (3rd, 4th, 5th) and duplicate timestamp redelivery produce ZERO extra AI calls
      and ZERO duplicate sustained_normalization events.
    - Patient can continue chatting in Emergency Chat (reassessment) and exit via standard Emergency Exit ->
      cleanly closes episode, archives chat, and returns Watch Monitoring Directive to normal.
    """
    clock = _MockClock(datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_ec_02", cycle_id="cyc_ec_02", now_dt=clock.now())

    gemini_calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read().decode("utf-8"))
        turn = body["contents"][-1]["parts"][0]["text"]
        gemini_calls.append(turn)
        if "Стойкая нормализация показателей" in turn:
            # Structured CRITICAL + red_flags=true + immediate_life_threat=true WITHOUT [EMERGENCY_TRIGGER] tag
            # to also prove absence of [EMERGENCY_TRIGGER] alone never allows premature closure!
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(
                        visible_text="Your pulse normalized, but persistent chest pain and dizziness require urgent emergency medical evaluation (call 112).",
                        status="CRITICAL",
                        red_flags=True,
                        immediate_life_threat=True,
                        danger_signs_persist=True,
                        symptoms=["persistent chest pain", "dizziness"],
                        trigger_banner=False,
                    )
                ),
            )
        if "Я хочу выйти из экстренного чата" in turn:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(
                        visible_text="Understood. Closing this emergency chat at your request. Please seek medical care if symptoms return.",
                        status="NORMAL",
                        red_flags=False,
                        danger_signs_persist=False,
                        patient_requested_emergency_exit=True,
                        trigger_banner=False,
                    )
                ),
            )
        if "Мне уже значительно лучше" in turn:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(
                        visible_text="I am glad to hear the chest discomfort has subsided. Continue resting and let me know if you want to close the emergency chat.",
                        status="NORMAL",
                        red_flags=False,
                        danger_signs_persist=False,
                        trigger_banner=False,
                    )
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                _build_reply(
                    visible_text="Monitoring your episode.",
                    status="ALERT",
                    red_flags=False,
                    trigger_banner=False,
                )
            ),
        )

    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(handler), now_provider=clock.now)

    # Start episode (call 1: P-17)
    ep = await mode2.process_measurement(cycle_id="cyc_ec_02", pulse=148, measured_at=clock.now())
    assert ep is not None and ep.status == Mode2EpisodeStatus.ACTIVE
    emg_chat_id = ep.emergency_chat_id
    assert len(gemini_calls) == 1

    # 2-minute summary with 1st normal reading (call 2: P-18 2-min summary)
    clock.advance(120)
    ep = await mode2.process_measurement(cycle_id="cyc_ec_02", pulse=84, measured_at=clock.now())
    assert ep.status == Mode2EpisodeStatus.ACTIVE
    assert len(gemini_calls) == 2

    # 2nd normal reading triggers sustained_normalization (call 3: P-18 sustained_normalization -> CRITICAL)
    clock.advance(30)
    norm_ts = clock.now()
    ep = await mode2.process_measurement(cycle_id="cyc_ec_02", pulse=78, measured_at=norm_ts)
    assert len(gemini_calls) == 3
    assert ep.status == Mode2EpisodeStatus.ACTIVE
    assert ep.closed_at_utc is None
    assert ep.medical_resolution_status == "unresolved_active"
    assert ep.athena_events[-1].event_type == "sustained_normalization"
    assert ep.athena_events[-1].emergency_trigger is True
    assert "call 112" in ep.athena_events[-1].athena_reply

    # Clinical log preserved
    rep_repo = ModelReportRepository(db_session)
    latest_log = rep_repo.list_server_only(
        cycle_id="cyc_ec_02", report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE
    )[0].content
    assert latest_log["status"] == "CRITICAL"
    assert latest_log["red_flags"] is True
    assert latest_log["immediate_life_threat"] is True

    # Watch Monitoring Directive preserves emergency state
    directive = mode2.build_watch_monitoring_directive("cyc_ec_02", as_of=clock.now())
    assert directive["mode"] == "mode2"
    assert directive["active_episode_id"] == ep.episode_id
    assert directive["active_emergency_chat_id"] == emg_chat_id
    assert directive["emergency_trigger"] is True

    # Test 7: Redelivery of the exact same normalization timestamp -> 0 extra AI calls, 0 duplicate events
    events_before = len(ep.athena_events)
    ep_dup = await mode2.process_measurement(cycle_id="cyc_ec_02", pulse=78, measured_at=norm_ts)
    assert len(gemini_calls) == 3
    assert len(ep_dup.athena_events) == events_before

    # Test 6: Subsequent normal readings (3rd, 4th, 5th) -> 0 extra AI calls, 0 duplicate normalization events
    for next_hr in (76, 75, 74):
        clock.advance(30)
        ep_next = await mode2.process_measurement(cycle_id="cyc_ec_02", pulse=next_hr, measured_at=clock.now())
        assert ep_next.status == Mode2EpisodeStatus.ACTIVE
    assert len(gemini_calls) == 3
    norm_events = [ev for ev in ep_next.athena_events if ev.event_type == "sustained_normalization"]
    assert len(norm_events) == 1
    assert len(mode2.get_episode_history("cyc_ec_02")) == 1

    # Test 3 & 8a: Patient replies in open Emergency Chat (reassessment works without creating a new episode/chat)
    clock.advance(20)
    reassess_resp = await mode2.athena_chat_service.handle_turn(
        patient_id="pat_ec_02",
        cycle_id="cyc_ec_02",
        request=AthenaChatRequest(
            event_type="user_message",
            chat_id=emg_chat_id,
            message="Мне уже значительно лучше, боль полностью прошла",
            idempotency_key="ec_02_reassess",
        ),
    )
    assert len(gemini_calls) == 4
    assert reassess_resp.chat_id == emg_chat_id
    assert reassess_resp.episode_id == ep.episode_id

    # Test 8b: Standard Emergency Exit closes episode, archives chat, returns Watch Directive to normal
    clock.advance(20)
    exit_resp = await mode2.athena_chat_service.handle_turn(
        patient_id="pat_ec_02",
        cycle_id="cyc_ec_02",
        request=AthenaChatRequest(
            event_type="emergency_exit",
            chat_id=emg_chat_id,
            message="Я хочу выйти из экстренного чата",
            idempotency_key="ec_02_exit",
        ),
    )
    assert len(gemini_calls) == 5
    assert exit_resp.episode_status == Mode2EpisodeStatus.CLOSED.value

    thread_after_exit = mode2.athena_chat_service.weekly_service.get_chat_thread("cyc_ec_02", emg_chat_id)
    assert thread_after_exit is not None
    assert thread_after_exit.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY

    directive_after_exit = mode2.build_watch_monitoring_directive("cyc_ec_02", as_of=clock.now())
    assert directive_after_exit["mode"] == "normal"
    assert directive_after_exit["active_episode_id"] is None
    assert directive_after_exit["emergency_trigger"] is False


@pytest.mark.anyio
async def test_10_scheduled_batch_normalization_without_danger_closes_cleanly(db_session: Session) -> None:
    """
    Test 10: Scheduled batch — normalization without ongoing danger:
    - (a) Non-critical episode closes with 0 AI calls.
    - (b) Completed critical episode evaluated as ALERT/no active danger closes cleanly after 1 P-17 call.
    """
    clock = _MockClock(datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_ec_10a", cycle_id="cyc_ec_10a", now_dt=clock.now())
    _seed_cycle(db_session, patient_id="pat_ec_10b", cycle_id="cyc_ec_10b", now_dt=clock.now())

    calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read().decode("utf-8"))
        calls.append(body["contents"][-1]["parts"][0]["text"])
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                _build_reply(
                    visible_text="Your earlier heart rate spike has normalized. Let me know how you are feeling now.",
                    status="ALERT",
                    red_flags=False,
                    trigger_banner=False,
                )
            ),
        )

    gw = _make_gateway(handler)
    mode2 = Mode2VitalsMonitoringService(db=db_session, gateway=gw, now_provider=clock.now)

    # (a) Non-critical spike (118 bpm) then 2 normal points -> 0 AI calls, CLOSED
    t0 = clock.now()
    ep_noncrit = await mode2.process_scheduled_batch(
        cycle_id="cyc_ec_10a",
        measurements=[
            _batch_pt(t0, pulse=118),
            _batch_pt(t0 + timedelta(seconds=60), pulse=80),
            _batch_pt(t0 + timedelta(seconds=120), pulse=76),
        ],
        server_now=t0 + timedelta(seconds=130),
    )
    assert len(calls) == 0
    assert ep_noncrit is not None and ep_noncrit.status == Mode2EpisodeStatus.CLOSED
    assert ep_noncrit.medical_resolution_status == "biometric_normalized_not_cured"

    # (b) Critical spike (152 bpm) normalized inside batch -> 1 P-17 call (safe ALERT) -> CLOSED
    ep_crit = await mode2.process_scheduled_batch(
        cycle_id="cyc_ec_10b",
        measurements=[
            _batch_pt(t0, pulse=152),
            _batch_pt(t0 + timedelta(seconds=60), pulse=82),
            _batch_pt(t0 + timedelta(seconds=120), pulse=76),
        ],
        server_now=t0 + timedelta(seconds=130),
    )
    assert len(calls) == 1
    assert "ЗАВЕРШИВШИЙСЯ КРИТИЧЕСКИЙ ЭПИЗОД" in calls[0]
    assert ep_crit is not None and ep_crit.status == Mode2EpisodeStatus.CLOSED
    assert ep_crit.medical_resolution_status == "biometric_normalized_not_cured"
    assert mode2.build_watch_monitoring_directive("cyc_ec_10b", as_of=t0 + timedelta(seconds=130))["mode"] == "normal"


@pytest.mark.anyio
async def test_11_scheduled_batch_normalization_with_active_danger_stays_open_without_extra_ai_calls(
    db_session: Session,
) -> None:
    """
    Test 11: Scheduled batch — normalization with ongoing danger:
    - (a) Completed critical batch episode where P-17 returns CRITICAL + [EMERGENCY_TRIGGER]:
          stays ACTIVE, Emergency Chat stays ACTIVE, Watch Directive stays mode2 + emergency_trigger=True,
          no bogus significant_change at end of batch, and subsequent normal batch produces 0 extra AI calls.
    - (b) Pre-existing ACTIVE episode normalized inside a scheduled batch where P-18 returns CRITICAL +
          [EMERGENCY_TRIGGER]: stays ACTIVE, chat writable, 0 extra AI calls on following normal batch,
          and explicit `close_emergency_episode` cleanly closes it afterward.
    """
    clock = _MockClock(datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_ec_11a", cycle_id="cyc_ec_11a", now_dt=clock.now())
    _seed_cycle(db_session, patient_id="pat_ec_11b", cycle_id="cyc_ec_11b", now_dt=clock.now())

    calls_a: List[str] = []

    def handler_a(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read().decode("utf-8"))
        calls_a.append(body["contents"][-1]["parts"][0]["text"])
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                _build_reply(
                    visible_text="Even though the recorded heart rate has come down, a spike to 176 bpm in your risk profile warrants urgent medical attention.",
                    status="CRITICAL",
                    red_flags=True,
                    immediate_life_threat=True,
                    symptoms=["severe tachycardia episode"],
                    trigger_banner=True,
                )
            ),
        )

    mode2_a = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(handler_a), now_provider=clock.now)
    t0 = clock.now()
    ep_a = await mode2_a.process_scheduled_batch(
        cycle_id="cyc_ec_11a",
        measurements=[
            _batch_pt(t0, pulse=176),
            _batch_pt(t0 + timedelta(seconds=60), pulse=84),
            _batch_pt(t0 + timedelta(seconds=120), pulse=78),
            _batch_pt(t0 + timedelta(seconds=150), pulse=76),
        ],
        server_now=t0 + timedelta(seconds=160),
    )
    assert len(calls_a) == 1
    assert "ЗАВЕРШИВШИЙСЯ КРИТИЧЕСКИЙ ЭПИЗОД" in calls_a[0]
    assert ep_a is not None
    assert ep_a.status == Mode2EpisodeStatus.ACTIVE
    assert ep_a.closed_at_utc is None
    assert ep_a.medical_resolution_status == "unresolved_active"
    assert ep_a.athena_events[-1].event_type == "completed_critical_episode_assessment"
    assert ep_a.athena_events[-1].emergency_trigger is True

    thread_a = mode2_a.athena_chat_service.weekly_service.get_chat_thread("cyc_ec_11a", ep_a.emergency_chat_id)
    assert thread_a is not None and thread_a.status == AthenaChatThreadStatus.ACTIVE

    dir_a = mode2_a.build_watch_monitoring_directive("cyc_ec_11a", as_of=t0 + timedelta(seconds=160))
    assert dir_a["mode"] == "mode2"
    assert dir_a["active_emergency_chat_id"] == ep_a.emergency_chat_id
    assert dir_a["emergency_trigger"] is True

    # Follow-up normal batch -> 0 extra AI calls, still ACTIVE, same episode
    ep_a2 = await mode2_a.process_scheduled_batch(
        cycle_id="cyc_ec_11a",
        measurements=[
            _batch_pt(t0 + timedelta(seconds=210), pulse=75),
            _batch_pt(t0 + timedelta(seconds=240), pulse=74),
        ],
        server_now=t0 + timedelta(seconds=250),
    )
    assert len(calls_a) == 1
    assert ep_a2 is not None and ep_a2.episode_id == ep_a.episode_id
    assert ep_a2.status == Mode2EpisodeStatus.ACTIVE

    # --- (b) Pre-existing ACTIVE episode normalized in scheduled batch with CRITICAL P-18 ---
    calls_b: List[str] = []

    def handler_b(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.read().decode("utf-8"))
        turn = body["contents"][-1]["parts"][0]["text"]
        calls_b.append(turn)
        if "Стойкая нормализация показателей" in turn:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(
                        visible_text="Heart rate normalized, but ongoing chest symptoms remain critical. Call 112 immediately.",
                        status="CRITICAL",
                        red_flags=True,
                        immediate_life_threat=True,
                        trigger_banner=True,
                    )
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                _build_reply(
                    visible_text="Spike detected. How do you feel?",
                    status="ALERT",
                    red_flags=False,
                    trigger_banner=False,
                )
            ),
        )

    mode2_b = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(handler_b), now_provider=clock.now)
    ep_b = await mode2_b.process_measurement(cycle_id="cyc_ec_11b", pulse=148, measured_at=t0)
    assert ep_b is not None and ep_b.status == Mode2EpisodeStatus.ACTIVE
    assert len(calls_b) == 1

    # Batch brings 2 normal readings -> P-18 sustained_normalization returns CRITICAL -> stays ACTIVE!
    ep_b2 = await mode2_b.process_scheduled_batch(
        cycle_id="cyc_ec_11b",
        measurements=[
            _batch_pt(t0 + timedelta(seconds=120), pulse=82),
            _batch_pt(t0 + timedelta(seconds=150), pulse=78),
            _batch_pt(t0 + timedelta(seconds=180), pulse=76),
        ],
        server_now=t0 + timedelta(seconds=190),
    )
    assert len(calls_b) == 2
    assert ep_b2 is not None and ep_b2.status == Mode2EpisodeStatus.ACTIVE
    assert ep_b2.athena_events[-1].event_type == "sustained_normalization"
    assert ep_b2.athena_events[-1].emergency_trigger is True

    # Next normal batch -> 0 extra AI calls
    ep_b3 = await mode2_b.process_scheduled_batch(
        cycle_id="cyc_ec_11b",
        measurements=[
            _batch_pt(t0 + timedelta(seconds=240), pulse=75),
            _batch_pt(t0 + timedelta(seconds=270), pulse=74),
        ],
        server_now=t0 + timedelta(seconds=280),
    )
    assert len(calls_b) == 2
    assert ep_b3 is not None and ep_b3.status == Mode2EpisodeStatus.ACTIVE

    # Explicit close_emergency_episode resolves it cleanly
    close_resp = mode2_b.athena_chat_service.close_emergency_episode(
        patient_id="pat_ec_11b",
        cycle_id="cyc_ec_11b",
        request=AthenaEmergencyEpisodeCloseRequest(
            episode_id=ep_b.episode_id,
            chat_id=ep_b.emergency_chat_id,
            closure_initiator="patient",
            closure_reason="patient_requested_exit",
            danger_signs_persist=False,
        ),
    )
    assert close_resp.episode_status == Mode2EpisodeStatus.CLOSED.value
    assert mode2_b.build_watch_monitoring_directive("cyc_ec_11b", as_of=t0 + timedelta(seconds=300))["mode"] == "normal"


@pytest.mark.anyio
async def test_12_server_failsafe_on_gemini_outage_is_not_bypassed_by_auto_closure(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Test 12: When Gemini is unreachable during normalization:
    - (a) Deterministic Server Fail-Safe fires (returns CRITICAL + red_flags=True + [EMERGENCY_TRIGGER]) ->
          automatic closure MUST NOT bypass fail-safe: episode stays ACTIVE, Emergency Chat stays ACTIVE,
          and Watch Monitoring Directive keeps emergency_trigger=True.
    - (b) Scheduled batch / regular telemetry when Gemini returns 503/ConnectError without pre_emergency ->
          HTTP 502 propagates BEFORE closure, leaving the episode ACTIVE in DB (never silently closed).
    """
    clock = _MockClock(datetime(2026, 12, 11, 14, 0, tzinfo=timezone.utc))
    _seed_cycle(db_session, patient_id="pat_ec_12a", cycle_id="cyc_ec_12a", now_dt=clock.now())
    _seed_cycle(db_session, patient_id="pat_ec_12b", cycle_id="cyc_ec_12b", now_dt=clock.now())
    _seed_cycle(db_session, patient_id="pat_ec_12c", cycle_id="cyc_ec_12c", now_dt=clock.now())

    def offline_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Simulated Gemini outage")

    # (a) Deterministic Server Fail-Safe engaged on normalization during Gemini outage -> episode MUST stay ACTIVE
    req_num_a = 0

    def fail_on_norm_a(_request: httpx.Request) -> httpx.Response:
        nonlocal req_num_a
        req_num_a += 1
        if req_num_a <= 2:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(visible_text="Monitoring active.", status="ALERT", red_flags=False)
                ),
            )
        raise httpx.ConnectError("Simulated Gemini outage during normalization")

    mode2_a = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(fail_on_norm_a), now_provider=clock.now)
    t0 = clock.now()
    ep_a = await mode2_a.process_measurement(cycle_id="cyc_ec_12a", pulse=148, measured_at=t0)
    assert ep_a is not None and ep_a.status == Mode2EpisodeStatus.ACTIVE
    clock.advance(120)
    await mode2_a.process_measurement(cycle_id="cyc_ec_12a", pulse=84, measured_at=clock.now())

    # Simulate pre_emergency=True when Gemini is offline so deterministic Server Fail-Safe fires on P-18 normalization
    monkeypatch.setattr(
        mode2_a.athena_chat_service,
        "_evaluate_pre_emergency",
        lambda *_args, **_kwargs: (True, "Server fail-safe emergency preflight"),
    )
    clock.advance(30)
    ep_a_after = await mode2_a.process_measurement(cycle_id="cyc_ec_12a", pulse=78, measured_at=clock.now())
    assert ep_a_after is not None
    assert ep_a_after.status == Mode2EpisodeStatus.ACTIVE
    assert ep_a_after.closed_at_utc is None
    assert ep_a_after.athena_events[-1].event_type == "sustained_normalization"
    assert ep_a_after.athena_events[-1].emergency_trigger is True
    assert "112" in ep_a_after.athena_events[-1].athena_reply
    assert mode2_a.build_watch_monitoring_directive("cyc_ec_12a", as_of=clock.now())["emergency_trigger"] is True
    thread_a = mode2_a.athena_chat_service.weekly_service.get_chat_thread("cyc_ec_12a", ep_a_after.emergency_chat_id)
    assert thread_a is not None and thread_a.status == AthenaChatThreadStatus.ACTIVE

    # (b) Scheduled batch critical episode with Gemini offline (no fail-safe -> HTTP 502 before closure)
    mode2_b = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(offline_handler), now_provider=clock.now)
    with pytest.raises(HTTPException) as exc_b:
        await mode2_b.process_scheduled_batch(
            cycle_id="cyc_ec_12b",
            measurements=[
                _batch_pt(t0, pulse=168),
                _batch_pt(t0 + timedelta(seconds=60), pulse=84),
                _batch_pt(t0 + timedelta(seconds=120), pulse=78),
            ],
            server_now=t0 + timedelta(seconds=130),
        )
    assert exc_b.value.status_code == 502
    persisted_ep_b = mode2_b.get_active_episode("cyc_ec_12b")
    assert persisted_ep_b is not None and persisted_ep_b.status == Mode2EpisodeStatus.ACTIVE

    # (c) Regular telemetry sustained_normalization hitting HTTP 503 (no fail-safe -> HTTP 502 before closure)
    req_num_c = 0

    def fail_on_norm_c(_request: httpx.Request) -> httpx.Response:
        nonlocal req_num_c
        req_num_c += 1
        if req_num_c <= 2:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    _build_reply(visible_text="Monitoring active.", status="ALERT", red_flags=False)
                ),
            )
        return httpx.Response(503, json={"error": {"message": "Unavailable"}})

    clock_c = _MockClock(datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc))
    mode2_c = Mode2VitalsMonitoringService(db=db_session, gateway=_make_gateway(fail_on_norm_c), now_provider=clock_c.now)
    ep_c = await mode2_c.process_measurement(cycle_id="cyc_ec_12c", pulse=146, measured_at=clock_c.now())
    assert ep_c is not None and ep_c.status == Mode2EpisodeStatus.ACTIVE
    clock_c.advance(120)
    await mode2_c.process_measurement(cycle_id="cyc_ec_12c", pulse=84, measured_at=clock_c.now())
    clock_c.advance(30)
    with pytest.raises(HTTPException) as exc_c:
        await mode2_c.process_measurement(cycle_id="cyc_ec_12c", pulse=78, measured_at=clock_c.now())
    assert exc_c.value.status_code == 502

    persisted_ep_c = mode2_c.get_active_episode("cyc_ec_12c")
    assert persisted_ep_c is not None and persisted_ep_c.status == Mode2EpisodeStatus.ACTIVE
