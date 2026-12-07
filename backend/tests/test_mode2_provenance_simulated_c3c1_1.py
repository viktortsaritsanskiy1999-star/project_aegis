import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.repositories.workout_repository import WorkoutSessionRepository
from app.routers.vitals import get_gemini_gateway, get_server_now_provider
from app.schemas.privacy import PrivacyLevel
from app.security.auth import DeviceSession, verify_client_token
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    Mode2LeaseLostError,
    Mode2VitalsMonitoringService,
)


class MockClock:
    def __init__(self, start: datetime):
        self._current = start

    def now(self) -> datetime:
        return self._current

    def advance(self, **kwargs: Any) -> None:
        self._current += timedelta(**kwargs)


def _build_athena_reply_json(
    reply_text: str,
    status_str: str = "ALERT",
    red_flags: bool = False,
) -> Dict[str, Any]:
    full_text = (
        f"{reply_text}\n\n"
        "[CLINICAL_REPORT]\n"
        f'{{"status": "{status_str}", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
        f'"adherence_to_plan": "UNKNOWN", "red_flags": {str(red_flags).lower()}, '
        '"summary_for_master": "Mode 2 C3-C1.1 provenance test"}}\n'
        "[/CLINICAL_REPORT]"
    )
    if red_flags:
        full_text += "\n[EMERGENCY_TRIGGER]"
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": full_text}],
                    "role": "model",
                },
                "finishReason": "STOP",
            }
        ]
    }


def _seed_patient_cycle(
    db: Session,
    cycle_id: str,
    patient_id: str,
    status: str = "active",
    min_pessimum_bpm: int = 50,
    max_pessimum_bpm: int = 115,
    max_spike_delta_bpm: int = 25,
) -> None:
    patient_repo = PatientRepository(db)
    if not patient_repo.get(patient_id):
        patient_repo.create(patient_id=patient_id, status="active")

    cycle_repo = MedicalCycleRepository(db)
    if not cycle_repo.get(cycle_id):
        cycle_repo.create(cycle_id=cycle_id, patient_id=patient_id, status=status)

    report_repo = ModelReportRepository(db)
    report_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-3.1-pro-preview",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Aegis Health Strategy",
            "summary": "Baseline health strategy",
            "metrics": {
                "min_pessimum_bpm": min_pessimum_bpm,
                "max_pessimum_bpm": max_pessimum_bpm,
                "max_spike_delta_bpm": max_spike_delta_bpm,
            },
        },
        commit=True,
    )
    # HR-03A: Seed completed ATHENA Stage 1 + Stage 2 for active monitoring cycle
    t_init = datetime(2026, 11, 19, 9, 0, tzinfo=timezone.utc)
    report_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-athena-mock",
        report_type="athena_chat_turn",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "event_type": "initial_greeting",
            "idempotency_key": f"athena_init_greeting_{cycle_id}",
            "message_id": f"msg_s1_{cycle_id}",
            "reply": "Здравствуйте! Это ATHENA.",
            "created_at": t_init.isoformat(),
        },
        commit=True,
    )
    report_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-athena-mock",
        report_type="athena_chat_turn",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "event_type": "first_planned_question",
            "idempotency_key": f"first_planned_q_{cycle_id}",
            "message_id": f"msg_s2_{cycle_id}",
            "reply": "Как вы себя чувствуете сегодня?",
            "created_at": (t_init + timedelta(minutes=1)).isoformat(),
        },
        commit=True,
    )


def _make_device_session(patient_id: str, device_id: str = "dev_c3c1_1_01") -> DeviceSession:
    now_dt = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
    scope_list = ["vitals:write", "vitals:read", "chat:read", "chat:write", "cycle:read"]
    return DeviceSession(
        patient_id=patient_id,
        device_id=device_id,
        jti=f"jti_{patient_id}_{device_id}",
        family_id=f"fam_{patient_id}",
        scope=" ".join(scope_list),
        scopes=frozenset(scope_list),
        issued_at=now_dt,
        expires_at=now_dt + timedelta(hours=2),
    )


@pytest.fixture
def isolated_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


# ==============================================================================
# A & B. EXPLICIT SIMULATED TRIGGER & TEST_CHIP / SIMULATED SOURCE -> 0 GEMINI, 0 EPISODES
# ==============================================================================

@pytest.fixture(autouse=True)
def _enable_mode2_for_provenance_tests(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)


@pytest.mark.anyio
async def test_c3c1_1_a_b_simulated_and_test_chip_triggers_rejected_with_zero_gemini_calls(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    clock = MockClock(datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3c1_1_ab"
    patient_id = "pat_c3c1_1_ab"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(200, json=_build_athena_reply_json("Must never be called!", red_flags=True))

    gw = GeminiGateway(
        api_key="test-key-c3c1-1",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        t_spike = clock.now()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # A. Explicitly simulated trigger (is_simulated=True) with extreme pulse & red flag symptoms
            r_sim = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "user_message": "Нет, сильная боль в груди и головокружение",
                    "symptoms": "боль в груди",
                    "trigger_pulse": 188,
                    "baseline_pulse": 68,
                    "spo2": 87,
                    "measured_at": t_spike.isoformat(),
                    "source": "watch_sensor",
                    "is_simulated": True,
                    "idempotency_key": "idem_sim_a_01",
                },
            )
            assert r_sim.status_code == 422
            assert r_sim.headers.get("X-Aegis-Error-Code") == "mode2_simulated_measurement_not_allowed"
            detail_a = r_sim.json()["detail"]
            assert detail_a["code"] == "mode2_simulated_measurement_not_allowed"
            assert detail_a["is_simulated"] is True

            # B1. source="test_chip" (even without explicit is_simulated field) on Yes (workout)
            r_chip = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": True,
                    "session_id": "ws_sim_should_not_create",
                    "trigger_pulse": 175,
                    "baseline_pulse": 70,
                    "measured_at": t_spike.isoformat(),
                    "source": "test_chip",
                    "idempotency_key": "idem_sim_b_01",
                },
            )
            assert r_chip.status_code == 422
            assert r_chip.headers.get("X-Aegis-Error-Code") == "mode2_simulated_measurement_not_allowed"
            assert r_chip.json()["detail"]["code"] == "mode2_simulated_measurement_not_allowed"

            # B2. source="simulated" on No
            r_src_sim = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "trigger_pulse": 165,
                    "baseline_pulse": 70,
                    "measured_at": t_spike.isoformat(),
                    "source": "simulated",
                },
            )
            assert r_src_sim.status_code == 422
            assert r_src_sim.json()["detail"]["code"] == "mode2_simulated_measurement_not_allowed"

            # B3. Even with enable_mode2_monitoring=True, ingesting test_chip / simulated via /vitals/batch
            # stores the raw measurement with is_simulated=True but creates 0 Mode 2 episodes and 0 Gemini calls!
            monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
            r_batch = await ac.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_id,
                    "measurements": [
                        {
                            "measured_at": t_spike.isoformat(),
                            "source": "test_chip",
                            "pulse": 182,
                            "spo2": 88,
                            "is_simulated": True,
                        },
                        {
                            "measured_at": (t_spike + timedelta(seconds=30)).isoformat(),
                            "source": "simulated",
                            "pulse": 176,
                        },
                    ],
                },
            )
            assert r_batch.status_code == 201
            assert all(item["is_simulated"] is True for item in r_batch.json()["items"])

            # Verify 0 Gemini calls, 0 Mode 2 episodes, and 0 WorkoutSessions were created!
            assert ai_calls == 0
            mode2_svc = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)
            assert mode2_svc.get_active_episode(cycle_id) is None
            assert len(mode2_svc.get_episode_history(cycle_id)) == 0
            assert WorkoutSessionRepository(isolated_db).get("ws_sim_should_not_create") is None
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# C & D. REAL MEASUREMENT SOURCES (watch_sensor, manual_input) vs LEGACY UNKNOWN
# ==============================================================================

@pytest.mark.anyio
async def test_c3c1_1_c_d_real_measurement_sources_and_legacy_omitted_source_unknown(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    clock = MockClock(datetime(2026, 11, 19, 12, 30, tzinfo=timezone.utc))
    cycle_watch = "cycle_c3c1_1_watch"
    cycle_manual = "cycle_c3c1_1_manual"
    cycle_legacy = "cycle_c3c1_1_legacy"
    patient_id = "pat_c3c1_1_cd"

    _seed_patient_cycle(isolated_db, cycle_watch, patient_id)
    _seed_patient_cycle(isolated_db, cycle_manual, patient_id)
    _seed_patient_cycle(isolated_db, cycle_legacy, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(
            200,
            json=_build_athena_reply_json("Принято, продолжаю наблюдение за пульсом."),
        )

    gw = GeminiGateway(
        api_key="test-key-c3c1-1",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        t_spike = clock.now()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # C1. Real watch_sensor measurement
            r_watch = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_watch,
                    "is_workout": True,
                    "session_id": "ws_real_watch_01",
                    "trigger_pulse": 146,
                    "baseline_pulse": 68,
                    "spo2": 98,
                    "measured_at": t_spike.isoformat(),
                    "source": "watch_sensor",
                    "is_simulated": False,
                },
            )
            assert r_watch.status_code == 200
            d_watch = r_watch.json()
            assert d_watch["trigger_source"] == "watch_sensor"
            assert d_watch["workout_context"] == "confirmed_workout"
            assert d_watch["session_id"] == "ws_real_watch_01"
            assert ai_calls == 1

            # C2. Real manual_input measurement (is_simulated=False)
            r_manual = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_manual,
                    "is_workout": False,
                    "trigger_pulse": 142,
                    "baseline_pulse": 70,
                    "measured_at": t_spike.isoformat(),
                    "source": "manual_input",
                    "is_simulated": False,
                },
            )
            assert r_manual.status_code == 200
            assert r_manual.json()["trigger_source"] == "manual_input"
            assert ai_calls == 2

            # D. Legacy request without source and without is_simulated (before /vitals/batch arrives)
            # Must succeed (backward-compatible) and record trigger_source="unknown" (NOT fabricated "watch_sensor"!)
            r_legacy = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_legacy,
                    "is_workout": False,
                    "trigger_pulse": 144,
                    "baseline_pulse": 68,
                    "measured_at": t_spike.isoformat(),
                },
            )
            assert r_legacy.status_code == 200
            d_legacy = r_legacy.json()
            assert d_legacy["trigger_source"] == "unknown"
            assert ai_calls == 3

            mode2_svc = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)
            ep_legacy = mode2_svc.get_active_episode(cycle_legacy)
            assert ep_legacy is not None
            assert ep_legacy.trigger_source == "unknown"
            assert ep_legacy.telemetry_samples[0].source == "unknown"

            # When delayed real /vitals/batch later arrives with exact timestamp & pulse and source="watch_sensor",
            # it reconciles trigger_source to "watch_sensor" without creating a second episode or extra AI call!
            monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
            r_delayed_batch = await ac.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_legacy,
                    "measurements": [
                        {
                            "measured_at": t_spike.isoformat(),
                            "source": "watch_sensor",
                            "pulse": 144,
                            "is_simulated": False,
                        }
                    ],
                },
            )
            assert r_delayed_batch.status_code == 201
            assert ai_calls == 3
            ep_reconciled = mode2_svc.get_active_episode(cycle_legacy)
            assert ep_reconciled is not None
            assert ep_reconciled.episode_id == ep_legacy.episode_id
            assert ep_reconciled.trigger_source == "watch_sensor"
            assert len(mode2_svc.get_episode_history(cycle_legacy)) == 1
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# E. CONTRADICTORY PROVENANCE & DB-INGESTED SIMULATED MEASUREMENT DISGUISED AS REAL
# ==============================================================================

@pytest.mark.anyio
async def test_c3c1_1_e_contradictory_source_and_is_simulated_and_db_cross_check(
    isolated_db: Session,
):
    clock = MockClock(datetime(2026, 11, 19, 13, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3c1_1_e"
    patient_id = "pat_c3c1_1_e"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(200, json=_build_athena_reply_json("Must not be called"))

    gw = GeminiGateway(
        api_key="test-key-c3c1-1",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        t_spike = clock.now()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # E1. Contradictory: source="test_chip" with is_simulated=False -> 422 rejected
            r_contra_1 = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "trigger_pulse": 155,
                    "baseline_pulse": 70,
                    "measured_at": t_spike.isoformat(),
                    "source": "test_chip",
                    "is_simulated": False,
                },
            )
            assert r_contra_1.status_code == 422
            d1 = r_contra_1.json()["detail"]
            assert d1["code"] == "mode2_simulated_measurement_not_allowed"
            assert d1["contradictory_provenance"] is True

            # E2. Contradictory: source="simulated" with is_simulated=False -> 422 rejected
            r_contra_2 = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": True,
                    "trigger_pulse": 155,
                    "baseline_pulse": 70,
                    "measured_at": t_spike.isoformat(),
                    "source": "simulated",
                    "is_simulated": False,
                },
            )
            assert r_contra_2.status_code == 422
            assert r_contra_2.json()["detail"]["contradictory_provenance"] is True

            # E3. Measurement already exists in HealthMeasurementRepository as simulated (e.g. from test_chip),
            # and client sends POST /mode2/workout-response claiming is_simulated=False (or omitting source/is_simulated).
            # Server cross-checks DB and rejects it!
            t_db_sim = t_spike - timedelta(minutes=1)
            HealthMeasurementRepository(isolated_db).create(
                cycle_id=cycle_id,
                measured_at=t_db_sim,
                source="test_chip",
                pulse=162,
                spo2=97,
                is_simulated=True,
                is_historical=False,
            )

            r_disguised = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "trigger_pulse": 162,
                    "baseline_pulse": 70,
                    "measured_at": t_db_sim.isoformat(),
                    "source": "watch_sensor",
                    "is_simulated": False,
                },
            )
            assert r_disguised.status_code == 422
            assert r_disguised.json()["detail"]["code"] == "mode2_simulated_measurement_not_allowed"

            # E4. Legacy call without trigger_pulse when the ONLY unprocessed deviating DB record is simulated -> 422
            r_no_tp_sim = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                },
            )
            assert r_no_tp_sim.status_code == 422
            assert r_no_tp_sim.json()["detail"]["code"] == "mode2_simulated_measurement_not_allowed"

            assert ai_calls == 0
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# F & G. SIMULATED REQUEST OR SIMULATED BATCH WHILE CLINICAL EPISODE IS ACTIVE
# ==============================================================================

@pytest.mark.anyio
async def test_c3c1_1_f_g_active_episode_not_polluted_by_simulated_response_or_simulated_batch(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    clock = MockClock(datetime(2026, 11, 19, 13, 30, tzinfo=timezone.utc))
    cycle_id = "cycle_c3c1_1_fg"
    patient_id = "pat_c3c1_1_fg"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(200, json=_build_athena_reply_json("Реальный клинический ответ Афины."))

    gw = GeminiGateway(
        api_key="test-key-c3c1-1",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        t0 = clock.now()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # 1. Start a real clinical Mode 2 episode via explicit patient response
            r_real = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": True,
                    "session_id": "ws_real_fg_01",
                    "trigger_pulse": 145,
                    "baseline_pulse": 68,
                    "spo2": 98,
                    "measured_at": t0.isoformat(),
                    "source": "watch_sensor",
                    "is_simulated": False,
                    "idempotency_key": "idem_real_fg_01",
                },
            )
            assert r_real.status_code == 200
            ep_id = r_real.json()["episode_id"]
            assert ai_calls == 1

            # F. While clinical episode is active, send a simulated POST /mode2/workout-response
            clock.advance(minutes=1)
            r_sim_during_active = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "user_message": "Simulated red flag боль в груди",
                    "symptoms": "боль в груди",
                    "trigger_pulse": 195,
                    "spo2": 85,
                    "measured_at": clock.now().isoformat(),
                    "source": "test_chip",
                    "is_simulated": True,
                },
            )
            assert r_sim_during_active.status_code == 422
            assert r_sim_during_active.json()["detail"]["code"] == "mode2_simulated_measurement_not_allowed"
            assert ai_calls == 1  # Zero extra Gemini calls!

            # G. Simulated /vitals/batch arrives after explicit user response (with enable_mode2_monitoring=True)
            monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
            clock.advance(minutes=2)
            r_sim_batch = await ac.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_id,
                    "session_id": "ws_real_fg_01",
                    "measurements": [
                        {
                            "measured_at": clock.now().isoformat(),
                            "source": "test_chip",
                            "pulse": 199,
                            "spo2": 82,
                            "is_simulated": True,
                            "phase": "workout",
                        },
                        {
                            "measured_at": (clock.now() + timedelta(seconds=30)).isoformat(),
                            "source": "watch_sensor",
                            "pulse": 72,
                            "spo2": 99,
                            "is_simulated": True,
                            "phase": "workout",
                        },
                    ],
                },
            )
            assert r_sim_batch.status_code == 201
            assert ai_calls == 1  # Zero Gemini calls from simulated batch!

            # Verify active clinical episode was NOT polluted by any simulated data!
            mode2_svc = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)
            active_ep = mode2_svc.get_active_episode(cycle_id)
            assert active_ep is not None
            assert active_ep.episode_id == ep_id
            assert active_ep.workout_context.value == "confirmed_workout"
            assert active_ep.max_pulse == 145
            assert active_ep.min_pulse == 145
            assert active_ep.latest_pulse == 145
            assert active_ep.latest_spo2 == 98
            assert len(active_ep.telemetry_samples) == 1
            assert len(active_ep.user_statements) == 1
            assert len(active_ep.athena_events) == 1
            assert len(mode2_svc.get_episode_history(cycle_id)) == 1
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# H. TWO INDEPENDENT OS PROCESSES (SUBPROCESS) & CROSS-PROCESS LEASE PROTECTION
# ==============================================================================

_SUBPROCESS_WORKER_SCRIPT = """
import asyncio
from datetime import datetime, timezone
import json
import sys
import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    Mode2TriggerValidationError,
    Mode2VitalsMonitoringService,
)

async def main():
    db_url = sys.argv[1]
    cycle_id = sys.argv[2]
    mode = sys.argv[3]  # "real" or "simulated"
    idem_key = sys.argv[4]

    engine = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15.0})
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = SessionLocal()
    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.05)
        reply = (
            "Межпроцессный ответ Афины.\\n\\n"
            "[CLINICAL_REPORT]\\n"
            '{"status": "ALERT", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
            '"adherence_to_plan": "UNKNOWN", "red_flags": false, "summary_for_master": "MP"}\\n'
            "[/CLINICAL_REPORT]"
        )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": reply}], "role": "model"}, "finishReason": "STOP"}]},
        )

    gw = GeminiGateway(
        api_key="test-mp-key",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    t_now = datetime(2026, 11, 19, 14, 0, tzinfo=timezone.utc)
    svc = Mode2VitalsMonitoringService(
        db=db,
        gateway=gw,
        now_provider=lambda: t_now,
        lease_ttl_seconds=5.0,
        lease_heartbeat_interval_seconds=0.05,
    )
    try:
        if mode == "simulated":
            try:
                await svc.handle_user_statement(
                    cycle_id=cycle_id,
                    user_text="Simulated process call",
                    is_workout=False,
                    idempotency_key=idem_key,
                    trigger_pulse=180,
                    baseline_pulse=70,
                    measured_at=t_now,
                    source="test_chip",
                    is_simulated=True,
                )
                print(json.dumps({"status": "unexpected_success", "ai_calls": ai_calls}))
            except Mode2TriggerValidationError as exc:
                print(json.dumps({"status": "rejected", "code": exc.code, "ai_calls": ai_calls}))
        else:
            ep = await svc.handle_user_statement(
                cycle_id=cycle_id,
                user_text="Нет, нахожусь в покое",
                is_workout=False,
                idempotency_key=idem_key,
                trigger_pulse=146,
                baseline_pulse=68,
                spo2=97,
                measured_at=t_now,
                source="watch_sensor",
                is_simulated=False,
            )
            print(json.dumps({
                "status": "ok",
                "episode_id": ep.episode_id,
                "trigger_source": ep.trigger_source,
                "replay": bool(getattr(ep, "_idempotent_replay", False)),
                "ai_calls": ai_calls,
            }))
    finally:
        db.close()
        engine.dispose()

if __name__ == "__main__":
    asyncio.run(main())
"""


def test_c3c1_1_h_two_independent_os_processes_provenance_and_lease_coordination(tmp_path):
    db_file = tmp_path / "c3c1_1_os_multiprocess.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    backend_dir = str(Path(__file__).resolve().parents[1])

    engine = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15.0})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    seed_db = SessionLocal()
    cycle_id = "cycle_c3c1_1_os_mp"
    patient_id = "pat_c3c1_1_os_mp"
    _seed_patient_cycle(seed_db, cycle_id, patient_id)
    seed_db.close()

    # Launch 2 real OS processes for the same idempotent real request + 1 OS process with a simulated request
    p_real_1 = subprocess.Popen(
        [sys.executable, "-c", _SUBPROCESS_WORKER_SCRIPT, db_url, cycle_id, "real", "idem_os_mp_real_1"],
        cwd=backend_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p_real_2 = subprocess.Popen(
        [sys.executable, "-c", _SUBPROCESS_WORKER_SCRIPT, db_url, cycle_id, "real", "idem_os_mp_real_1"],
        cwd=backend_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    p_sim = subprocess.Popen(
        [sys.executable, "-c", _SUBPROCESS_WORKER_SCRIPT, db_url, cycle_id, "simulated", "idem_os_mp_sim_1"],
        cwd=backend_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    out_1, err_1 = p_real_1.communicate(timeout=20)
    out_2, err_2 = p_real_2.communicate(timeout=20)
    out_sim, err_sim = p_sim.communicate(timeout=20)

    assert p_real_1.returncode == 0, f"Process 1 failed: {err_1}"
    assert p_real_2.returncode == 0, f"Process 2 failed: {err_2}"
    assert p_sim.returncode == 0, f"Simulated process failed: {err_sim}"

    res_1 = json.loads(out_1.strip().splitlines()[-1])
    res_2 = json.loads(out_2.strip().splitlines()[-1])
    res_sim = json.loads(out_sim.strip().splitlines()[-1])

    # Simulated OS process rejected with 0 AI calls
    assert res_sim["status"] == "rejected"
    assert res_sim["code"] == "mode2_simulated_measurement_not_allowed"
    assert res_sim["ai_calls"] == 0

    # Two real OS processes coordinated via SQLite lease: 1 episode, 1 total AI call, 1 replay
    assert res_1["status"] == "ok" and res_2["status"] == "ok"
    assert res_1["episode_id"] == res_2["episode_id"]
    assert res_1["trigger_source"] == "watch_sensor"
    assert (res_1["ai_calls"] + res_2["ai_calls"]) == 1
    assert {res_1["replay"], res_2["replay"]} == {False, True}

    # Verify stale worker lease fencing on shared SQLite DB
    verify_db = SessionLocal()
    try:
        svc_verify = Mode2VitalsMonitoringService(db=verify_db)
        active_ep = svc_verify.get_active_episode(cycle_id)
        assert active_ep is not None
        assert len(svc_verify.get_episode_history(cycle_id)) == 1
        with pytest.raises(Mode2LeaseLostError):
            svc_verify.save_episode(active_ep, commit=True, lease_owner_id="superseded_stale_worker")
    finally:
        verify_db.close()
        engine.dispose()


# ==============================================================================
# I, J, K. 10 CONCURRENT REQUESTS + SOURCE CONFLICT, PATIENT/CYCLE ISOLATION, EMERGENCY
# ==============================================================================

@pytest.mark.anyio
async def test_c3c1_1_i_j_k_ten_concurrent_replays_patient_neo_cycle_isolation_and_real_emergency(
    isolated_db: Session,
):
    clock = MockClock(datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc))
    patient_a = "pat_c3c1_1_A"
    patient_b = "pat_c3c1_1_B"
    cycle_a1_closed = "cycle_c3c1_1_A1_closed"
    cycle_a2_neo = "cycle_c3c1_1_A2_neo"
    cycle_b1 = "cycle_c3c1_1_B1"

    _seed_patient_cycle(isolated_db, cycle_a1_closed, patient_a, status="completed")
    _seed_patient_cycle(isolated_db, cycle_a2_neo, patient_a, status="active")
    _seed_patient_cycle(isolated_db, cycle_b1, patient_b, status="active")

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.02)
        return httpx.Response(
            200,
            json=_build_athena_reply_json(
                "Экстренное предупреждение: немедленно прекратите нагрузку и обратитесь за помощью!",
                status_str="CRITICAL",
                red_flags=True,
            ),
        )

    gw = GeminiGateway(
        api_key="test-key-c3c1-1",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    current_patient = patient_a
    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(current_patient)

    try:
        t_spike = clock.now()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # I & K. 10 concurrent identical requests on Neo Cycle 2 with real emergency trigger -> 1 AI call, 9 replays, emergency_trigger=True
            tasks = [
                ac.post(
                    "/api/v1/vitals/mode2/workout-response",
                    headers={"Idempotency-Key": "idem_10x_c3c1_1"},
                    json={
                        "cycle_id": cycle_a2_neo,
                        "is_workout": False,
                        "user_message": "Нет, сильная боль в груди",
                        "symptoms": "боль в груди",
                        "trigger_pulse": 172,
                        "baseline_pulse": 68,
                        "spo2": 89,
                        "measured_at": t_spike.isoformat(),
                        "source": "watch_sensor",
                        "is_simulated": False,
                    },
                )
                for _ in range(10)
            ]
            responses = await asyncio.gather(*tasks)
            assert all(r.status_code == 200 for r in responses)
            assert ai_calls == 1
            assert all(r.json()["emergency_trigger"] is True for r in responses)
            assert all(r.json()["trigger_source"] == "watch_sensor" for r in responses)
            assert sum(1 for r in responses if r.json()["idempotent_replay"] is True) == 9

            # Reusing the same Idempotency-Key with a conflicting source ("manual_input" vs "watch_sensor") -> 409 conflict
            r_src_conflict = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                headers={"Idempotency-Key": "idem_10x_c3c1_1"},
                json={
                    "cycle_id": cycle_a2_neo,
                    "is_workout": False,
                    "user_message": "Нет, сильная боль в груди",
                    "symptoms": "боль в груди",
                    "trigger_pulse": 172,
                    "baseline_pulse": 68,
                    "spo2": 89,
                    "measured_at": t_spike.isoformat(),
                    "source": "manual_input",
                    "is_simulated": False,
                },
            )
            assert r_src_conflict.status_code == 409
            assert r_src_conflict.json()["detail"]["code"] == "mode2_idempotency_conflict"

            # J1. Completed Cycle 1 cannot accept Mode 2 responses -> 409
            r_closed_cycle = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_a1_closed,
                    "is_workout": False,
                    "trigger_pulse": 150,
                    "baseline_pulse": 70,
                    "measured_at": t_spike.isoformat(),
                    "source": "watch_sensor",
                    "is_simulated": False,
                },
            )
            assert r_closed_cycle.status_code == 409

            # J2. Patient A attempting to access Patient B's cycle -> 403/404 forbidden
            r_cross_patient = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_b1,
                    "is_workout": False,
                    "trigger_pulse": 150,
                    "baseline_pulse": 70,
                    "measured_at": t_spike.isoformat(),
                    "source": "watch_sensor",
                    "is_simulated": False,
                },
            )
            assert r_cross_patient.status_code in (403, 404)

            # K2. Non-deviated real pulse on Patient B -> 422 mode2_trigger_not_deviated (thresholds intact)
            current_patient = patient_b
            r_not_dev = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_b1,
                    "is_workout": False,
                    "trigger_pulse": 76,
                    "baseline_pulse": 70,
                    "measured_at": t_spike.isoformat(),
                    "source": "watch_sensor",
                    "is_simulated": False,
                },
            )
            assert r_not_dev.status_code == 422
            assert r_not_dev.json()["detail"]["code"] == "mode2_trigger_not_deviated"
            assert ai_calls == 1
    finally:
        app.dependency_overrides.clear()
