import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.repositories.workout_repository import WorkoutSessionRepository
from app.routers.vitals import get_gemini_gateway, get_server_now_provider
from app.schemas.mode2 import (
    Mode2EpisodeRecord,
    Mode2EpisodeStatus,
    Mode2WorkoutContext,
)
from app.schemas.privacy import PrivacyLevel
from app.security.auth import (
    DeviceSession,
    ServiceAdminSession,
    verify_client_token,
)
from app.services.athena_chat_service import AthenaChatService
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    ATHENA_MODE2_EPISODE_REPORT_TYPE,
    MODE2_VITALS_IN_FLIGHT_LOCK_REPORT_TYPE,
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
        '"summary_for_master": "Mode 2 C3-B test"}}\n'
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
    min_pessimum_bpm: int = 50,
    max_pessimum_bpm: int = 115,
    max_spike_delta_bpm: int = 25,
) -> None:
    patient_repo = PatientRepository(db)
    if not patient_repo.get(patient_id):
        patient_repo.create(patient_id=patient_id, status="active")

    cycle_repo = MedicalCycleRepository(db)
    if not cycle_repo.get(cycle_id):
        cycle_repo.create(cycle_id=cycle_id, patient_id=patient_id, status="active")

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


def _make_device_session(patient_id: str, device_id: str = "dev_c3b_01") -> DeviceSession:
    now_dt = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
    scope_list = ["vitals:write", "vitals:read", "chat:read", "chat:write", "cycle:read"]
    return DeviceSession(
        patient_id=patient_id,
        device_id=device_id,
        jti="jti_c3b_01",
        family_id="fam_c3b_01",
        scope=" ".join(scope_list),
        scopes=frozenset(scope_list),
        issued_at=now_dt,
        expires_at=now_dt + timedelta(hours=1),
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
        Base.metadata.drop_all(bind=engine)


# ==============================================================================
# 1 & 2. YES AND NO RESPONSES WITH EXISTING ACTIVE MODE2EPISODERECORD
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_01_02_yes_and_no_with_existing_active_episode(isolated_db: Session, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = MockClock(datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc))
    _seed_patient_cycle(isolated_db, "cycle_c3b_1", "pat_c3b_1")
    _seed_patient_cycle(isolated_db, "cycle_c3b_2", "pat_c3b_2")

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(200, json=_build_athena_reply_json("Рекомендация Афины по пульсу."))

    gw = GeminiGateway(
        api_key="test-key-c3b",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    svc = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # Pre-create PENDING_CONFIRMATION episodes for non-critical spikes (0 AI calls until YES/NO!)
    ep1 = await svc.process_measurement(cycle_id="cycle_c3b_1", pulse=136, spo2=98, measured_at=clock.now())
    ep2 = await svc.process_measurement(cycle_id="cycle_c3b_2", pulse=138, spo2=97, measured_at=clock.now())
    assert ep1 is not None and ep2 is not None
    assert ep1.status == Mode2EpisodeStatus.PENDING_CONFIRMATION
    assert ep2.status == Mode2EpisodeStatus.PENDING_CONFIRMATION
    assert ai_calls == 0

    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: ServiceAdminSession()

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # 1. Answer YES on non-critical PENDING_CONFIRMATION -> activates WorkoutSession with 0 AI calls & no Emergency Chat
            r_yes = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": "cycle_c3b_1",
                    "is_workout": True,
                    "user_message": "Да, занимаюсь кардио",
                    "session_id": "ws_c3b_yes_1",
                    "idempotency_key": "idem_c3b_yes_1",
                },
                headers={"Authorization": "Bearer test"},
            )
            assert r_yes.status_code == 200
            d_yes = r_yes.json()
            assert d_yes["episode_id"] == ep1.episode_id
            assert d_yes["workout_context"] == "confirmed_workout"
            assert d_yes["session_id"] == "ws_c3b_yes_1"
            assert d_yes["user_statements_count"] == 1
            assert d_yes["events_count"] == 0
            assert d_yes["emergency_chat_id"] is None
            assert d_yes["idempotent_replay"] is False
            assert ai_calls == 0

            # 2. Answer NO on non-critical PENDING_CONFIRMATION -> promotes to ACTIVE Mode 2 + Emergency Chat + 1 Athena AI call
            r_no = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": "cycle_c3b_2",
                    "is_workout": False,
                    "user_message": "Нет, я в покое",
                    "idempotency_key": "idem_c3b_no_2",
                },
                headers={"Authorization": "Bearer test"},
            )
            assert r_no.status_code == 200
            d_no = r_no.json()
            assert d_no["episode_id"] == ep2.episode_id
            assert d_no["workout_context"] == "not_working_out"
            assert d_no["status"] == "active"
            assert d_no["emergency_chat_id"] is not None
            assert d_no["user_statements_count"] == 1
            assert d_no["events_count"] == 1
            assert d_no["idempotent_replay"] is False

            assert ai_calls == 1  # 0 for YES, 1 for NO!
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 3. EXPLICIT RESPONSE BEFORE TELEMETRY BATCH ARRIVES (DELAYED VITALSSYNCQUEUE)
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_03_response_before_telemetry_batch_no_duplicate_episode_or_ai_call(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = MockClock(datetime(2026, 11, 19, 11, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3b_resp_first"
    patient_id = "pat_c3b_resp_first"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(
            200,
            json=_build_athena_reply_json("Пожалуйста, присядьте и спокойно подышите."),
        )

    gw = GeminiGateway(
        api_key="test-key-c3b",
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
            # 1. User responds "No, I'm at rest" BEFORE /vitals/batch has arrived
            resp = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "is_workout": False,
                    "user_message": "Нет, сижу на диване",
                    "trigger_pulse": 138,
                    "baseline_pulse": 70,
                    "spo2": 97,
                    "measured_at": t_spike.isoformat(),
                    "idempotency_key": "idem_resp_before_batch_01",
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            ep_id = data["episode_id"]
            assert data["cycle_id"] == cycle_id
            assert data["status"] == "active"
            assert data["trigger_pulse"] == 138
            assert data["baseline_pulse"] == 70
            assert data["workout_context"] == "not_working_out"
            assert data["user_statements_count"] == 1
            assert data["events_count"] == 1
            assert data["last_athena_reply"] is not None
            assert ai_calls == 1

            # 2. Delayed /vitals/batch arrives 5 seconds later with pre-spike resting readings + the 138 bpm trigger reading
            clock.advance(seconds=5)
            batch_resp = await ac.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_id,
                    "measurements": [
                        {
                            "pulse": 69,
                            "spo2": 98,
                            "source": "watch_sensor",
                            "measured_at": (t_spike - timedelta(minutes=2)).isoformat(),
                            "phase": "standby",
                        },
                        {
                            "pulse": 71,
                            "spo2": 98,
                            "source": "watch_sensor",
                            "measured_at": (t_spike - timedelta(minutes=1)).isoformat(),
                            "phase": "standby",
                        },
                        {
                            "pulse": 138,
                            "spo2": 97,
                            "source": "watch_sensor",
                            "measured_at": t_spike.isoformat(),
                            "phase": "standby",
                        },
                    ],
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert batch_resp.status_code == 201

            # Verify: ZERO extra AI calls, ZERO duplicate episodes, episode remains ACTIVE!
            assert ai_calls == 1
            svc = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)
            history = svc.get_episode_history(cycle_id)
            assert len(history) == 1
            active_ep = svc.get_active_episode(cycle_id)
            assert active_ep is not None
            assert active_ep.episode_id == ep_id
            assert active_ep.status == Mode2EpisodeStatus.ACTIVE
            assert active_ep.consecutive_normal_readings == 0
            assert len(active_ep.telemetry_samples) == 1
            assert len(active_ep.athena_events) == 1
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 4. TELEMETRY BATCH BEFORE RESPONSE
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_04_telemetry_batch_before_response_reuses_same_episode(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = MockClock(datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3b_batch_first"
    patient_id = "pat_c3b_batch_first"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(200, json=_build_athena_reply_json("Ответ Афины."))

    gw = GeminiGateway(
        api_key="test-key-c3b",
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
            # 1. Batch arrives first with non-critical 135 bpm -> enters PENDING_CONFIRMATION (0 AI calls!)
            b_resp = await ac.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_id,
                    "measurements": [
                        {
                            "pulse": 135,
                            "spo2": 98,
                            "source": "watch_sensor",
                            "measured_at": t_spike.isoformat(),
                        }
                    ],
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert b_resp.status_code == 201
            assert ai_calls == 0

            # 2. Explicit YES arrives with trigger_pulse & session_id -> reuses same episode, 0 AI calls, activates workout!
            clock.advance(seconds=10)
            w_resp = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": True,
                    "user_message": "Да, бегу на дорожке",
                    "session_id": "ws_batch_first_01",
                    "trigger_pulse": 135,
                    "baseline_pulse": 70,
                    "spo2": 98,
                    "measured_at": t_spike.isoformat(),
                    "idempotency_key": "idem_batch_first_01",
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert w_resp.status_code == 200
            w_data = w_resp.json()
            assert w_data["workout_context"] == "confirmed_workout"
            assert w_data["session_id"] == "ws_batch_first_01"
            assert w_data["events_count"] == 0
            assert w_data["emergency_chat_id"] is None
            assert ai_calls == 0

            svc = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)
            assert len(svc.get_episode_history(cycle_id)) == 1
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 5. SIMULTANEOUS / CONCURRENT ARRIVAL OF TELEMETRY BATCH AND EXPLICIT RESPONSE
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_05_concurrent_batch_and_workout_response_single_episode(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    db_file = tmp_path / "c3b_concurrent_batch_resp.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 15.0},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    clock = MockClock(datetime(2026, 11, 19, 13, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3b_race"
    patient_id = "pat_c3b_race"
    with SessionLocal() as seed_s:
        _seed_patient_cycle(seed_s, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.03)
        return httpx.Response(200, json=_build_athena_reply_json("Координированный ответ Афины."))

    gw = GeminiGateway(
        api_key="test-key-c3b",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    def _override_get_db():
        with SessionLocal() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        t_spike = clock.now()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            batch_coro = ac.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_id,
                    "measurements": [
                        {
                            "pulse": 139,
                            "spo2": 97,
                            "source": "watch_sensor",
                            "measured_at": t_spike.isoformat(),
                        }
                    ],
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            resp_coro = ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "user_message": "Нет, я отдыхаю",
                    "trigger_pulse": 139,
                    "baseline_pulse": 70,
                    "spo2": 97,
                    "measured_at": t_spike.isoformat(),
                    "idempotency_key": "idem_race_01",
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            r_batch, r_workout = await asyncio.gather(batch_coro, resp_coro)

        assert r_batch.status_code == 201
        assert r_workout.status_code == 200
        with SessionLocal() as check_s:
            svc = Mode2VitalsMonitoringService(db=check_s, gateway=gw, now_provider=clock.now)
            history = svc.get_episode_history(cycle_id)
            assert len(history) == 1, f"Must create exactly 1 episode on concurrent arrival, got {len(history)}"
            ep = history[0]
            assert ep.workout_context == Mode2WorkoutContext.NOT_WORKING_OUT
            assert len(ep.user_statements) == 1
            # AI calls: either 1 (if response won lease first) or 2 (initial_alert + user_statement_reply if batch won lease first)
            assert ai_calls in (1, 2)
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ==============================================================================
# 6. TEN RETRIES OF ONE USER RESPONSE (WITHOUT PRE-EXISTING EPISODE)
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_06_ten_retries_of_explicit_response_without_preexisting_episode(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = MockClock(datetime(2026, 11, 19, 14, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3b_10retries"
    patient_id = "pat_c3b_10retries"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.02)
        return httpx.Response(200, json=_build_athena_reply_json("Ответ на 10 повторов."))

    gw = GeminiGateway(
        api_key="test-key-c3b",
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
            tasks = [
                ac.post(
                    "/api/v1/vitals/mode2/workout-response",
                    json={
                        "is_workout": True,
                        "user_message": "Да, занимаюсь на эллипсе",
                        "session_id": "ws_10retries_01",
                        "trigger_pulse": 137,
                        "baseline_pulse": 68,
                        "spo2": 98,
                        "measured_at": t_spike.isoformat(),
                        "idempotency_key": "idem_10retries_key",
                    },
                    headers={"Authorization": "Bearer jwt-pat"},
                )
                for _ in range(10)
            ]
            responses = await asyncio.gather(*tasks)

        assert all(r.status_code == 200 for r in responses)
        # Step 1: Non-critical HR + YES executes with 0 AI calls across all 10 concurrent requests!
        assert ai_calls == 0, f"Expected 0 AI calls for non-critical YES across 10 concurrent requests, got {ai_calls}"
        ep_ids = {r.json()["episode_id"] for r in responses}
        assert len(ep_ids) == 1
        replay_count = sum(1 for r in responses if r.json()["idempotent_replay"] is True)
        assert replay_count == 9
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 7. TWO INDEPENDENT SERVER PROCESSES WITH SHARED SQLITE + STALE WORKER FENCING
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_07_two_independent_server_processes_and_stale_worker_fencing(tmp_path):
    db_file = tmp_path / "c3b_two_processes.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    engine_1 = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15.0})
    engine_2 = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15.0})
    Base.metadata.create_all(bind=engine_1)

    Session1 = sessionmaker(autocommit=False, autoflush=False, bind=engine_1)
    Session2 = sessionmaker(autocommit=False, autoflush=False, bind=engine_2)

    s1 = Session1()
    s2 = Session2()

    try:
        clock = MockClock(datetime(2026, 11, 19, 15, 0, tzinfo=timezone.utc))
        cycle_id = "cycle_c3b_multiprocess"
        patient_id = "pat_c3b_multiprocess"
        _seed_patient_cycle(s1, cycle_id, patient_id)

        ai_calls = 0

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal ai_calls
            ai_calls += 1
            await asyncio.sleep(0.04)
            return httpx.Response(200, json=_build_athena_reply_json("Межпроцессный ответ Афины."))

        gw = GeminiGateway(
            api_key="test-key-c3b",
            transport=httpx.MockTransport(handler),
            max_retries=1,
            sleep_func=lambda _: asyncio.sleep(0),
        )

        # Two separate lock_registry dicts simulate two separate OS processes
        worker_1 = Mode2VitalsMonitoringService(
            db=s1,
            gateway=gw,
            now_provider=clock.now,
            lock_registry={},
            lease_ttl_seconds=5.0,
            lease_heartbeat_interval_seconds=0.05,
        )
        worker_2 = Mode2VitalsMonitoringService(
            db=s2,
            gateway=gw,
            now_provider=clock.now,
            lock_registry={},
            lease_ttl_seconds=5.0,
            lease_heartbeat_interval_seconds=0.05,
        )

        # 1. Both workers receive explicit user response BEFORE any episode exists
        t_spike = clock.now()
        res_1, res_2 = await asyncio.gather(
            worker_1.handle_user_statement(
                cycle_id=cycle_id,
                user_text="Нет, отдыхаю после обеда",
                is_workout=False,
                as_of=t_spike,
                idempotency_key="idem_mp_01",
                trigger_pulse=138,
                baseline_pulse=70,
                spo2=97,
                measured_at=t_spike,
            ),
            worker_2.handle_user_statement(
                cycle_id=cycle_id,
                user_text="Нет, отдыхаю после обеда",
                is_workout=False,
                as_of=t_spike,
                idempotency_key="idem_mp_01",
                trigger_pulse=138,
                baseline_pulse=70,
                spo2=97,
                measured_at=t_spike,
            ),
        )

        assert res_1 is not None and res_2 is not None
        assert res_1.episode_id == res_2.episode_id
        assert ai_calls == 1
        assert len(worker_1.get_episode_history(cycle_id)) == 1

        # 2. Verify Stale Worker Fencing: a worker with a superseded lease_owner_id is rejected
        active_ep = worker_1.get_active_episode(cycle_id)
        assert active_ep is not None
        with pytest.raises(Mode2LeaseLostError):
            worker_1.save_episode(active_ep, commit=True, lease_owner_id="stale_lost_owner_id")
    finally:
        s1.close()
        s2.close()
        engine_1.dispose()
        engine_2.dispose()


# ==============================================================================
# 8 & 9. RETRY AFTER TIMEOUT, RETRY AFTER COMMIT, AND IDEMPOTENCY CONFLICT (409)
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_08_09_retry_after_timeout_and_commit_and_payload_conflict(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = MockClock(datetime(2026, 11, 19, 16, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3b_timeout_commit"
    patient_id = "pat_c3b_timeout_commit"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.08)
        return httpx.Response(200, json=_build_athena_reply_json("Ответ после таймаута клиента."))

    gw = GeminiGateway(
        api_key="test-key-c3b",
        transport=httpx.MockTransport(slow_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    svc = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # 8. Client times out at 0.02s while server shielded task finishes creating the episode
    t_spike = clock.now()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            svc.handle_user_statement(
                cycle_id=cycle_id,
                user_text="Нет, не тренируюсь",
                is_workout=False,
                as_of=t_spike,
                idempotency_key="idem_timeout_c3b_01",
                trigger_pulse=140,
                baseline_pulse=70,
                spo2=97,
                measured_at=t_spike,
            ),
            timeout=0.02,
        )

    # Retry after timeout -> waits for shielded completion and returns same episode with 0 extra AI calls
    recovered = await svc.handle_user_statement(
        cycle_id=cycle_id,
        user_text="Нет, не тренируюсь",
        is_workout=False,
        as_of=t_spike,
        idempotency_key="idem_timeout_c3b_01",
        trigger_pulse=140,
        baseline_pulse=70,
        spo2=97,
        measured_at=t_spike,
    )
    assert recovered is not None
    assert getattr(recovered, "_idempotent_replay", False) is True
    assert ai_calls == 1

    # 9. HTTP retry after commit + HTTP 409 on conflicting payload with same idempotency_key
    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # Exact replay after commit -> 200 OK with X-Aegis-Idempotent-Replay: true
            r_replay = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "user_message": "Нет, не тренируюсь",
                    "trigger_pulse": 140,
                    "idempotency_key": "idem_timeout_c3b_01",
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert r_replay.status_code == 200
            assert r_replay.headers.get("X-Aegis-Idempotent-Replay") == "true"
            assert r_replay.json()["idempotent_replay"] is True
            assert ai_calls == 1

            # Conflicting payload (is_workout=True instead of False) with SAME idempotency_key -> 409 Conflict
            r_conflict = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": True,
                    "user_message": "Да, тренируюсь",
                    "idempotency_key": "idem_timeout_c3b_01",
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert r_conflict.status_code == 409
            assert r_conflict.json()["detail"]["code"] == "mode2_idempotency_conflict"
            assert ai_calls == 1
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 10. SESSION_ID CONSISTENCY BETWEEN WORKOUT-RESPONSE AND WORKOUT-FINISH
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_10_session_id_consistency_workout_response_and_workout_finish(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = MockClock(datetime(2026, 11, 19, 17, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3b_ws"
    patient_id = "pat_c3b_ws"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)
    _seed_patient_cycle(isolated_db, "cycle_c3b_other", "pat_c3b_other")

    gw = GeminiGateway(
        api_key="test-key-c3b",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=_build_athena_reply_json("Хорошей тренировки!"))
        ),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        client_session_id = "ws_flutter_session_777"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # 1. Confirm workout with client_session_id when no episode existed yet
            r_start = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "is_workout": True,
                    "user_message": "Да, силовая тренировка",
                    "session_id": client_session_id,
                    "trigger_pulse": 134,
                    "baseline_pulse": 68,
                    "spo2": 98,
                    "measured_at": clock.now().isoformat(),
                    "idempotency_key": "idem_ws_start_777",
                },
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert r_start.status_code == 200
            assert r_start.json()["session_id"] == client_session_id
            assert r_start.json()["workout_context"] == "confirmed_workout"

            # Step 1: Non-critical YES activates WorkoutSession without opening an emergency Mode 2 episode!
            r_active = await ac.get(
                "/api/v1/vitals/mode2/active",
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert r_active.status_code == 200
            assert r_active.json() is None

            r_dir = await ac.get(
                "/api/v1/vitals/monitoring/directive",
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert r_dir.status_code == 200
            assert r_dir.json()["mode"] == "workout"
            assert r_dir.json()["active_session_id"] == client_session_id

            # Verify exactly 1 WorkoutSession row exists in DB with status='active'
            ws_rows = WorkoutSessionRepository(isolated_db).list_by_cycle(cycle_id)
            assert len(ws_rows) == 1
            assert ws_rows[0].session_id == client_session_id
            assert ws_rows[0].status == "active"

            # 2. Finish workout using the same session_id
            clock.advance(minutes=30)
            r_finish = await ac.post(
                "/api/v1/vitals/mode2/workout-finish",
                json={"session_id": client_session_id},
                headers={"Authorization": "Bearer jwt-pat"},
            )
            assert r_finish.status_code == 200
            fin_data = r_finish.json()
            assert fin_data["status"] == "success"
            assert fin_data["session_id"] == client_session_id
            assert fin_data["workout_status"] == "recovering"

            ws_after = WorkoutSessionRepository(isolated_db).get(client_session_id)
            assert ws_after is not None
            assert ws_after.status == "recovering"
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 11. PATIENT & CYCLE ISOLATION (AUTHORITATIVE SESSION RESOLUTION)
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_11_patient_and_cycle_isolation(isolated_db: Session, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = MockClock(datetime(2026, 11, 19, 18, 0, tzinfo=timezone.utc))
    _seed_patient_cycle(isolated_db, "cycle_pat_alpha", "pat_alpha")
    _seed_patient_cycle(isolated_db, "cycle_pat_beta", "pat_beta")

    gw = GeminiGateway(
        api_key="test-key-c3b",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json=_build_athena_reply_json("Изолированный ответ."))
        ),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    current_patient = "pat_alpha"
    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(current_patient)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # 1. Patient Alpha cannot submit workout-response for Patient Beta's cycle
            r_forged = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": "cycle_pat_beta",
                    "is_workout": False,
                    "trigger_pulse": 140,
                },
                headers={"Authorization": "Bearer jwt-alpha"},
            )
            assert r_forged.status_code in (403, 404)

            # 2. Patient Alpha submits for own session (omitting cycle_id) -> resolves cycle_pat_alpha
            r_alpha = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "is_workout": True,
                    "session_id": "ws_alpha_only",
                    "trigger_pulse": 140,
                    "baseline_pulse": 70,
                },
                headers={"Authorization": "Bearer jwt-alpha"},
            )
            assert r_alpha.status_code == 200
            assert r_alpha.json()["cycle_id"] == "cycle_pat_alpha"

            # 3. Switch authenticated session to Patient Beta: active episode is None for Beta,
            #    and Beta cannot reuse Alpha's workout session_id ("ws_alpha_only")
            current_patient = "pat_beta"
            r_beta_active = await ac.get(
                "/api/v1/vitals/mode2/active",
                headers={"Authorization": "Bearer jwt-beta"},
            )
            assert r_beta_active.status_code == 200
            assert r_beta_active.json() is None

            r_beta_steal_ws = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "is_workout": True,
                    "session_id": "ws_alpha_only",
                    "trigger_pulse": 142,
                    "baseline_pulse": 70,
                },
                headers={"Authorization": "Bearer jwt-beta"},
            )
            assert r_beta_steal_ws.status_code == 409
            assert r_beta_steal_ws.json()["detail"]["code"] == "mode2_idempotency_conflict"
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 12. LEGACY REQUEST FORMAT & CLINICAL TRIGGER VALIDATION
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_12_legacy_request_format_and_non_deviated_pulse_rejection(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = MockClock(datetime(2026, 11, 19, 19, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3b_legacy"
    patient_id = "pat_c3b_legacy"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(200, json=_build_athena_reply_json("Ответ legacy-клиенту."))

    gw = GeminiGateway(
        api_key="test-key-c3b",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # 1. Legacy request when NO active episode and NO deviating measurement exist -> 404 Not Found
            r_404 = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "user_message": "Нет, не тренируюсь",
                },
                headers={"Authorization": "Bearer jwt"},
            )
            assert r_404.status_code == 404
            assert ai_calls == 0

            # 2. Request with normal non-deviated pulse (e.g. 72 bpm, baseline 70, spo2 98) -> 422 rejected, 0 AI calls!
            r_normal = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "trigger_pulse": 72,
                    "baseline_pulse": 70,
                    "spo2": 98,
                },
                headers={"Authorization": "Bearer jwt"},
            )
            assert r_normal.status_code == 422
            assert r_normal.json()["detail"]["code"] == "mode2_trigger_not_deviated"
            assert ai_calls == 0
    finally:
        app.dependency_overrides.clear()


# ==============================================================================
# 13, 14 & 15. FEATURE FLAG SEMANTICS (ENABLED VS DISABLED) & ZERO DUPLICATE ATHENA
# ==============================================================================

@pytest.mark.anyio
async def test_c3b_13_14_15_feature_flag_disabled_by_default_and_no_duplicate_athena(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    # Verify default production setting is False
    assert settings.enable_mode2_monitoring is False

    clock = MockClock(datetime(2026, 11, 19, 17, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c3b_flags"
    patient_id = "pat_c3b_flags"
    _seed_patient_cycle(isolated_db, cycle_id, patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        return httpx.Response(200, json=_build_athena_reply_json("Единственный ответ Афины."))

    gw = GeminiGateway(
        api_key="test-key-c3b",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            # 14. With enable_mode2_monitoring=False (default), /vitals/batch does NOT auto-trigger Mode 2 or AI
            r_batch_off = await ac.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_id,
                    "measurements": [
                        {
                            "pulse": 70,
                            "spo2": 98,
                            "source": "watch_sensor",
                            "measured_at": (clock.now() - timedelta(minutes=1)).isoformat(),
                        },
                        {
                            "pulse": 138,
                            "spo2": 97,
                            "source": "watch_sensor",
                            "measured_at": clock.now().isoformat(),
                        },
                    ],
                },
                headers={"Authorization": "Bearer jwt"},
            )
            assert r_batch_off.status_code == 201
            assert ai_calls == 0
            svc = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)
            assert svc.get_active_episode(cycle_id) is None

            # SEC-02: With enable_mode2_monitoring=False, /mode2/workout-response is strictly blocked (403, 0 AI calls)
            r_explicit_off = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "user_message": "Нет, сижу дома",
                    "trigger_pulse": 138,
                    "baseline_pulse": 70,
                    "spo2": 97,
                    "measured_at": clock.now().isoformat(),
                    "idempotency_key": "idem_flag_off_blocked_01",
                },
                headers={"Authorization": "Bearer jwt"},
            )
            assert r_explicit_off.status_code == 403
            assert r_explicit_off.json()["detail"]["code"] == "mode2_monitoring_disabled"
            assert ai_calls == 0
            assert svc.get_active_episode(cycle_id) is None

            # When enable_mode2_monitoring=True, explicit user response initializes episode cleanly (1 AI call)
            monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
            r_explicit = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                json={
                    "cycle_id": cycle_id,
                    "is_workout": False,
                    "user_message": "Нет, сижу дома",
                    "trigger_pulse": 138,
                    "baseline_pulse": 70,
                    "spo2": 97,
                    "measured_at": clock.now().isoformat(),
                    "idempotency_key": "idem_flag_off_explicit_01",
                },
                headers={"Authorization": "Bearer jwt"},
            )
            assert r_explicit.status_code == 200
            assert ai_calls == 1

            # Subsequent background /vitals/batch with enable_mode2_monitoring=False STILL makes 0 automatic AI calls
            monkeypatch.setattr(settings, "enable_mode2_monitoring", False)
            clock.advance(minutes=3)
            r_batch_off_2 = await ac.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_id,
                    "measurements": [
                        {
                            "pulse": 136,
                            "spo2": 97,
                            "source": "watch_sensor",
                            "measured_at": clock.now().isoformat(),
                        }
                    ],
                },
                headers={"Authorization": "Bearer jwt"},
            )
            assert r_batch_off_2.status_code == 201
            assert ai_calls == 1  # No automatic 2-minute summary when flag is False!

            # 15. Verify Athena chat history has exactly 1 dialogue turn (user + curator) and 0 duplicates
            chat_svc = AthenaChatService(db=isolated_db, gateway=gw, now_provider=clock.now)
            hist = chat_svc.get_sanitized_history(patient_id=patient_id, cycle_id=cycle_id)
            assert len(hist.messages) == 2
            assert hist.messages[0].sender == "user"
            assert hist.messages[1].sender == "curator"
            assert hist.messages[1].text == "Единственный ответ Афины."
    finally:
        app.dependency_overrides.clear()
