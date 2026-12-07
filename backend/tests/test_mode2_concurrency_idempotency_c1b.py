import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.mode2 import (
    Mode2EpisodeStatus,
    Mode2WorkoutContext,
)
from app.schemas.privacy import PrivacyLevel
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    ATHENA_MODE2_EPISODE_REPORT_TYPE,
    MODE2_VITALS_IN_FLIGHT_LOCK_REPORT_TYPE,
    Mode2VitalsMonitoringService,
)


class MockClock:
    def __init__(self, start: datetime):
        self._current = start

    def now(self) -> datetime:
        return self._current

    def advance(self, **kwargs: Any) -> None:
        self._current += timedelta(**kwargs)


def _build_athena_reply_json(reply_text: str, status_str: str = "ALERT", red_flags: bool = False) -> Dict[str, Any]:
    full_text = (
        f"{reply_text}\n\n"
        "[CLINICAL_REPORT]\n"
        f'{{"status": "{status_str}", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
        f'"adherence_to_plan": "UNKNOWN", "red_flags": {str(red_flags).lower()}, "summary_for_master": "Mode 2 C1-B test"}}\n'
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
    t_init = datetime(2026, 11, 18, 9, 0, tzinfo=timezone.utc)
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
# SCENARIO A: 3, 5, AND 10 CONCURRENT SPIKE MEASUREMENTS OF ONE LOGICAL EVENT
# ==============================================================================

@pytest.mark.anyio
@pytest.mark.parametrize("concurrency_n", [3, 5, 10])
async def test_c1b_scenario_a_concurrent_spike_measurements_single_episode_and_single_ai_call(
    isolated_db: Session,
    concurrency_n: int,
):
    clock = MockClock(datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc))
    cycle_id = f"cycle_c1b_a_{concurrency_n}"
    patient_id = f"pat_c1b_a_{concurrency_n}"
    _seed_patient_cycle(isolated_db, cycle_id=cycle_id, patient_id=patient_id)

    ai_calls = 0

    async def async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.03)
        return httpx.Response(
            200,
            json=_build_athena_reply_json(
                "Зафиксирован скачок пульса. Пожалуйста, присядьте. Вы тренируетесь или отдыхаете?"
            ),
        )

    gw = GeminiGateway(
        api_key="test-api-key-c1b",
        transport=httpx.MockTransport(async_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    service = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # Launch N concurrent critical elevated HR measurements (145..147 bpm >= 140 critical)
    tasks = [
        service.process_measurement(
            cycle_id=cycle_id,
            pulse=145 + (i % 3),
            spo2=98,
            source="watch_sensor",
            measured_at=clock.now() + timedelta(seconds=i),
        )
        for i in range(concurrency_n)
    ]
    results = await asyncio.gather(*tasks)

    assert all(r is not None for r in results)
    episode_ids = {r.episode_id for r in results if r is not None}
    assert len(episode_ids) == 1, f"Expected 1 episode_id across {concurrency_n} calls, got {episode_ids}"
    assert ai_calls == 1, f"Expected 1 AI call for {concurrency_n} concurrent spikes, got {ai_calls}"

    history = service.get_episode_history(cycle_id)
    assert len(history) == 1
    active_ep = service.get_active_episode(cycle_id)
    assert active_ep is not None
    assert active_ep.status == Mode2EpisodeStatus.ACTIVE
    assert len(active_ep.athena_events) == 1
    assert active_ep.athena_events[0].event_type == "initial_alert"
    assert len(active_ep.telemetry_samples) == concurrency_n


# ==============================================================================
# SCENARIO B: 5 AND 10 CONCURRENT / REPEATED WORKOUT-RESPONSE SUBMISSIONS
# ==============================================================================

@pytest.mark.anyio
@pytest.mark.parametrize("concurrency_n", [5, 10])
async def test_c1b_scenario_b_concurrent_workout_responses_single_ai_call_and_single_statement(
    isolated_db: Session,
    concurrency_n: int,
):
    clock = MockClock(datetime(2026, 11, 18, 12, 10, tzinfo=timezone.utc))
    cycle_id = f"cycle_c1b_b_{concurrency_n}"
    patient_id = f"pat_c1b_b_{concurrency_n}"
    _seed_patient_cycle(isolated_db, cycle_id=cycle_id, patient_id=patient_id)

    ai_calls = 0

    async def async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.03)
        return httpx.Response(
            200,
            json=_build_athena_reply_json("Отлично, контролируйте пульс и пейте воду.", status_str="NORMAL"),
        )

    gw = GeminiGateway(
        api_key="test-api-key-c1b",
        transport=httpx.MockTransport(async_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    service = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # 1. Start non-critical PENDING_CONFIRMATION (0 AI calls!)
    ep = await service.process_measurement(cycle_id=cycle_id, pulse=136, spo2=98, measured_at=clock.now())
    assert ep is not None
    assert ep.status == Mode2EpisodeStatus.PENDING_CONFIRMATION
    assert ai_calls == 0

    # 2. Send N identical concurrent YES workout-response calls (without idempotency_key)
    clock.advance(seconds=20)
    stmt_tasks = [
        service.handle_user_statement(
            cycle_id=cycle_id,
            user_text="Да, бегу интервальный кросс на дорожке",
            is_workout=True,
            symptoms=None,
            as_of=clock.now(),
        )
        for _ in range(concurrency_n)
    ]
    stmt_results = await asyncio.gather(*stmt_tasks)

    assert all(r is not None for r in stmt_results)
    # Step 1: Non-critical YES completes with 0 AI calls and exactly 1 user statement!
    assert ai_calls == 0, f"Expected 0 AI calls for non-critical YES, got {ai_calls}"

    history = service.get_episode_history(cycle_id)
    assert len(history) == 1
    ep_done = history[0]
    assert ep_done.status == Mode2EpisodeStatus.CLOSED
    assert ep_done.workout_context == Mode2WorkoutContext.CONFIRMED_WORKOUT
    assert len(ep_done.user_statements) == 1
    assert ep_done.user_statements[0].text == "Да, бегу интервальный кросс на дорожке"
    assert len(ep_done.athena_events) == 0


# ==============================================================================
# SCENARIO C: CROSS-PROCESS CONCURRENCY (TWO INDEPENDENT ENGINES/SESSIONS/LOCKS)
# ==============================================================================

@pytest.mark.anyio
async def test_c1b_scenario_c_cross_process_workers_coordination_and_stale_lease_recovery(tmp_path):
    db_file = tmp_path / "mode2_cross_process_c1b.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    engine_1 = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15.0})
    engine_2 = create_engine(db_url, connect_args={"check_same_thread": False, "timeout": 15.0})
    Base.metadata.create_all(bind=engine_1)

    Session1 = sessionmaker(autocommit=False, autoflush=False, bind=engine_1)
    Session2 = sessionmaker(autocommit=False, autoflush=False, bind=engine_2)

    s1 = Session1()
    s2 = Session2()

    try:
        clock = MockClock(datetime(2026, 11, 18, 13, 0, tzinfo=timezone.utc))
        cycle_id = "cycle_c1b_cross_proc"
        patient_id = "pat_c1b_cross_proc"
        _seed_patient_cycle(s1, cycle_id=cycle_id, patient_id=patient_id)

        ai_calls = 0

        async def async_handler(request: httpx.Request) -> httpx.Response:
            nonlocal ai_calls
            ai_calls += 1
            await asyncio.sleep(0.05)
            return httpx.Response(
                200,
                json=_build_athena_reply_json("Cross-process Athena Mode 2 response."),
            )

        gw = GeminiGateway(
            api_key="test-api-key-c1b",
            transport=httpx.MockTransport(async_handler),
            max_retries=1,
            sleep_func=lambda _: asyncio.sleep(0),
        )

        # Separate lock_registry dicts simulate 2 separate OS worker processes!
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

        # 1. Both workers process the initial spike concurrently across separate DB engines/sessions
        ep_w1, ep_w2 = await asyncio.gather(
            worker_1.process_measurement(cycle_id=cycle_id, pulse=140, spo2=97, measured_at=clock.now()),
            worker_2.process_measurement(cycle_id=cycle_id, pulse=140, spo2=97, measured_at=clock.now()),
        )

        assert ep_w1 is not None and ep_w2 is not None
        assert ep_w1.episode_id == ep_w2.episode_id
        assert ai_calls == 1

        # 2. Both workers process identical workout-response concurrently
        clock.advance(seconds=25)
        stmt_w1, stmt_w2 = await asyncio.gather(
            worker_1.handle_user_statement(
                cycle_id=cycle_id,
                user_text="Нет, я отдыхаю дома на диване",
                is_workout=False,
                as_of=clock.now(),
            ),
            worker_2.handle_user_statement(
                cycle_id=cycle_id,
                user_text="Нет, я отдыхаю дома на диване",
                is_workout=False,
                as_of=clock.now(),
            ),
        )

        assert stmt_w1 is not None and stmt_w2 is not None
        assert ai_calls == 2  # 1 initial_alert + 1 user_statement_reply
        assert len(stmt_w1.user_statements) == 1
        assert len(stmt_w2.user_statements) == 1

        # 3. Simulate stale cross-process lease from a crashed process and verify automatic recovery
        stale_lock = ModelReport(
            report_id=worker_1._lock_report_id(cycle_id),
            cycle_id=cycle_id,
            session_id=None,
            model="aegis-concurrency-guard",
            report_type=MODE2_VITALS_IN_FLIGHT_LOCK_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "lease_owner_id": "crashed_worker_owner",
                "acquired_at_utc": (clock.now() - timedelta(minutes=5)).isoformat(),
                "expires_at_utc": (clock.now() - timedelta(minutes=4)).isoformat(),
                "expires_at_wall_ts": 1.0,  # Expired in the past
            },
            created_at=clock.now() - timedelta(minutes=5),
        )
        s1.add(stale_lock)
        s1.commit()

        # Advance 2 minutes and let worker_2 deliver 2-minute summary after cleaning up stale lock
        clock.advance(seconds=120)
        ep_after_2m = await worker_2.process_measurement(
            cycle_id=cycle_id, pulse=138, spo2=97, measured_at=clock.now()
        )
        assert ep_after_2m is not None
        assert ep_after_2m.initial_two_minute_update_sent is True
        assert ai_calls == 3
    finally:
        s1.close()
        s2.close()
        engine_1.dispose()
        engine_2.dispose()


# ==============================================================================
# SCENARIO D & E: IN-FLIGHT RETRY AND POST-COMPLETION RETRY
# ==============================================================================

@pytest.mark.anyio
async def test_c1b_scenarios_d_and_e_in_flight_retry_and_post_completion_retry(isolated_db: Session):
    clock = MockClock(datetime(2026, 11, 18, 14, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c1b_de"
    patient_id = "pat_c1b_de"
    _seed_patient_cycle(isolated_db, cycle_id=cycle_id, patient_id=patient_id)

    entered_gemini = asyncio.Event()
    release_gemini = asyncio.Event()
    ai_calls = 0

    async def controlled_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        entered_gemini.set()
        await release_gemini.wait()
        return httpx.Response(
            200,
            json=_build_athena_reply_json("Controlled Mode 2 Athena reply."),
        )

    gw = GeminiGateway(
        api_key="test-api-key-c1b",
        transport=httpx.MockTransport(controlled_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    service = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # --- D.1: In-flight retry of process_measurement (critical 142 bpm enters Gemini immediately) ---
    t0 = clock.now()
    task_1 = asyncio.create_task(
        service.process_measurement(cycle_id=cycle_id, pulse=142, spo2=97, measured_at=t0)
    )
    await entered_gemini.wait()

    # While task_1 is inside Gemini, launch retry task_2
    task_2 = asyncio.create_task(
        service.process_measurement(cycle_id=cycle_id, pulse=142, spo2=97, measured_at=t0)
    )
    await asyncio.sleep(0.02)
    release_gemini.set()

    ep1, ep2 = await asyncio.gather(task_1, task_2)
    assert ep1 is not None and ep2 is not None
    assert ep1.episode_id == ep2.episode_id
    assert ai_calls == 1
    assert len(ep1.telemetry_samples) == 1

    # --- E.1: Post-completion retries of process_measurement ---
    for _ in range(3):
        ep_retry = await service.process_measurement(cycle_id=cycle_id, pulse=142, spo2=97, measured_at=t0)
        assert ep_retry is not None
        assert ep_retry.episode_id == ep1.episode_id
    assert ai_calls == 1
    assert len(service.get_active_episode(cycle_id).telemetry_samples) == 1

    # --- D.2 & E.2: In-flight retry and post-completion retry of handle_user_statement ---
    entered_gemini.clear()
    release_gemini.clear()
    clock.advance(seconds=15)
    t_stmt = clock.now()

    stmt_task_1 = asyncio.create_task(
        service.handle_user_statement(
            cycle_id=cycle_id,
            user_text="Сижу за рабочим столом, пью кофе",
            is_workout=False,
            as_of=t_stmt,
            idempotency_key="idem_stmt_01",
        )
    )
    await entered_gemini.wait()

    stmt_task_2 = asyncio.create_task(
        service.handle_user_statement(
            cycle_id=cycle_id,
            user_text="Сижу за рабочим столом, пью кофе",
            is_workout=False,
            as_of=t_stmt,
            idempotency_key="idem_stmt_01",
        )
    )
    await asyncio.sleep(0.02)
    release_gemini.set()

    s1_res, s2_res = await asyncio.gather(stmt_task_1, stmt_task_2)
    assert s1_res is not None and s2_res is not None
    assert ai_calls == 2  # 1 spike + 1 statement
    assert len(s1_res.user_statements) == 1

    # Post-completion retries (both with same idempotency_key and without idempotency_key)
    for key in ("idem_stmt_01", None):
        s_retry = await service.handle_user_statement(
            cycle_id=cycle_id,
            user_text="Сижу за рабочим столом, пью кофе",
            is_workout=False,
            as_of=t_stmt,
            idempotency_key=key,
        )
        assert s_retry is not None
        assert len(s_retry.user_statements) == 1
    assert ai_calls == 2


# ==============================================================================
# SCENARIO F: GEMINI FAILURE BEFORE RESPONSE + SUBSEQUENT SAFE RETRY
# ==============================================================================

@pytest.mark.anyio
async def test_c1b_scenario_f_gemini_error_recovery_and_clean_retry(isolated_db: Session):
    clock = MockClock(datetime(2026, 11, 18, 15, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c1b_f"
    patient_id = "pat_c1b_f"
    _seed_patient_cycle(isolated_db, cycle_id=cycle_id, patient_id=patient_id)

    should_fail = True
    ai_attempts = 0

    async def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_attempts
        ai_attempts += 1
        if should_fail:
            return httpx.Response(503, json={"error": {"message": "Service temporarily unavailable"}})
        return httpx.Response(
            200,
            json=_build_athena_reply_json("Успешный ответ после восстановления Gemini."),
        )

    gw = GeminiGateway(
        api_key="test-api-key-c1b",
        transport=httpx.MockTransport(flaky_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    service = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # 1. First attempt fails (pulse=142 >= 140 critical, < 150 extreme so pre_emergency fallback is False -> raises 502)
    with pytest.raises(HTTPException) as exc_info:
        await service.process_measurement(cycle_id=cycle_id, pulse=142, spo2=98, measured_at=clock.now())
    assert exc_info.value.status_code == 502
    assert ai_attempts == 1

    # Verify NO broken/empty episode was left in SQLite and NO lock row remains
    assert service.get_active_episode(cycle_id) is None
    assert len(service.get_episode_history(cycle_id)) == 0

    # 2. Retry after Gemini recovers -> succeeds cleanly!
    should_fail = False
    ep = await service.process_measurement(cycle_id=cycle_id, pulse=142, spo2=98, measured_at=clock.now())
    assert ep is not None
    assert ep.status == Mode2EpisodeStatus.ACTIVE
    assert len(ep.athena_events) == 1
    assert ep.athena_events[0].event_type == "initial_alert"
    assert ai_attempts == 2

    # 3. Now test Gemini failure on handle_user_statement followed by safe retry
    should_fail = True
    clock.advance(seconds=20)
    with pytest.raises(HTTPException) as stmt_exc:
        await service.handle_user_statement(
            cycle_id=cycle_id,
            user_text="Нет, просто поднялся по лестнице",
            is_workout=False,
            as_of=clock.now(),
        )
    assert stmt_exc.value.status_code == 502
    assert ai_attempts == 3

    # Verify failed statement did NOT leave an orphaned user_statement without reply
    ep_after_err = service.get_active_episode(cycle_id)
    assert ep_after_err is not None
    assert len(ep_after_err.user_statements) == 0

    # 4. Retry handle_user_statement when Gemini recovers -> succeeds cleanly!
    should_fail = False
    ep_recovered = await service.handle_user_statement(
        cycle_id=cycle_id,
        user_text="Нет, просто поднялся по лестнице",
        is_workout=False,
        as_of=clock.now(),
    )
    assert ep_recovered is not None
    assert len(ep_recovered.user_statements) == 1
    assert len(ep_recovered.athena_events) == 2
    assert ep_recovered.athena_events[-1].event_type == "user_statement_reply"
    assert ai_attempts == 4


# ==============================================================================
# SCENARIO G: CLIENT TIMEOUT WHILE SERVER CONTINUES + SUBSEQUENT CLIENT RETRY
# ==============================================================================

@pytest.mark.anyio
async def test_c1b_scenario_g_client_timeout_with_continuing_server_execution_and_retry(
    isolated_db: Session,
):
    clock = MockClock(datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c1b_g"
    patient_id = "pat_c1b_g"
    _seed_patient_cycle(isolated_db, cycle_id=cycle_id, patient_id=patient_id)

    ai_calls = 0

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.08)
        return httpx.Response(
            200,
            json=_build_athena_reply_json("Ответ после длительного ожидания."),
        )

    gw = GeminiGateway(
        api_key="test-api-key-c1b",
        transport=httpx.MockTransport(slow_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    service = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # 1. Client times out at 0.02s while server continues executing the 0.08s Gemini call (critical 142 bpm)
    t0 = clock.now()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            service.process_measurement(cycle_id=cycle_id, pulse=142, spo2=98, measured_at=t0),
            timeout=0.02,
        )

    # 2. Client immediately retries the same measurement -> waits for server completion, 0 extra AI calls!
    ep = await service.process_measurement(cycle_id=cycle_id, pulse=142, spo2=98, measured_at=t0)
    assert ep is not None
    assert ep.status == Mode2EpisodeStatus.ACTIVE
    assert ai_calls == 1
    assert len(service.get_episode_history(cycle_id)) == 1
    assert len(ep.telemetry_samples) == 1

    # 3. Same client-timeout + retry test for handle_user_statement
    clock.advance(seconds=15)
    t1 = clock.now()
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(
            service.handle_user_statement(
                cycle_id=cycle_id,
                user_text="Да, делаю кардио дома",
                is_workout=True,
                as_of=t1,
            ),
            timeout=0.02,
        )

    ep_stmt = await service.handle_user_statement(
        cycle_id=cycle_id,
        user_text="Да, делаю кардио дома",
        is_workout=True,
        as_of=t1,
    )
    assert ep_stmt is not None
    assert ai_calls == 2  # 1 spike + 1 statement
    assert len(ep_stmt.user_statements) == 1


# ==============================================================================
# SCENARIO H: PARALLEL ISOLATION ACROSS DIFFERENT PATIENTS AND MEDICAL CYCLES
# ==============================================================================

@pytest.mark.anyio
async def test_c1b_scenario_h_multi_patient_and_multi_cycle_parallel_isolation(tmp_path):
    db_file = tmp_path / "mode2_multi_patient_c1b.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 15.0},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    patients = [
        ("pat_h_1", "cycle_h_1", 132, "Бегу в парке", True),
        ("pat_h_2", "cycle_h_2", 138, "Сижу в офисе", False),
        ("pat_h_3", "cycle_h_3", 144, "Кручу велотренажер", True),
    ]

    seed_db = SessionLocal()
    for pat_id, cyc_id, _, _, _ in patients:
        _seed_patient_cycle(seed_db, cycle_id=cyc_id, patient_id=pat_id)
    seed_db.close()

    clock = MockClock(datetime(2026, 11, 18, 17, 0, tzinfo=timezone.utc))
    ai_calls = 0

    async def parallel_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.03)
        return httpx.Response(200, json=_build_athena_reply_json("Isolated patient response."))

    gw = GeminiGateway(
        api_key="test-api-key-c1b",
        transport=httpx.MockTransport(parallel_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    async def _run_patient_flow(pat_id: str, cyc_id: str, hr: int, msg: str, is_w: bool):
        with SessionLocal() as s:
            svc = Mode2VitalsMonitoringService(db=s, gateway=gw, now_provider=clock.now)
            ep = await svc.process_measurement(cycle_id=cyc_id, pulse=hr, spo2=98, measured_at=clock.now())
            assert ep is not None
            assert ep.patient_id == pat_id
            assert ep.cycle_id == cyc_id
            assert ep.trigger_pulse == hr
            ep_updated = await svc.handle_user_statement(
                cycle_id=cyc_id,
                user_text=msg,
                is_workout=is_w,
                as_of=clock.now() + timedelta(seconds=10),
            )
            assert ep_updated is not None
            return ep_updated

    try:
        results = await asyncio.gather(
            *[_run_patient_flow(p, c, hr, m, w) for p, c, hr, m, w in patients]
        )
        assert len(results) == 3
        assert len({r.episode_id for r in results}) == 3
        # Step 1: pat_h_1 (132, YES -> 0 AI), pat_h_2 (138, NO -> 1 AI), pat_h_3 (144 critical + YES -> 2 AI) = 3 AI calls
        assert ai_calls == 3
        for res, (pat_id, cyc_id, hr, msg, is_w) in zip(results, patients):
            assert res.patient_id == pat_id
            assert res.cycle_id == cyc_id
            assert res.trigger_pulse == hr
            assert len(res.user_statements) == 1
            assert res.user_statements[0].text == msg
            assert res.workout_context == (
                Mode2WorkoutContext.CONFIRMED_WORKOUT if is_w else Mode2WorkoutContext.NOT_WORKING_OUT
            )
    finally:
        engine.dispose()


# ==============================================================================
# SCENARIO I & J: DISTINCT MEDICAL EVENTS NOT SUPPRESSED + FULL DB STATE AUDIT
# ==============================================================================

@pytest.mark.anyio
async def test_c1b_scenarios_i_and_j_distinct_events_processed_and_full_db_state_audit(
    isolated_db: Session,
):
    clock = MockClock(datetime(2026, 11, 18, 18, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c1b_ij"
    patient_id = "pat_c1b_ij"
    _seed_patient_cycle(isolated_db, cycle_id=cycle_id, patient_id=patient_id)

    ai_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        body = request.read().decode("utf-8")
        is_red_flag = "ТРЕВОЖНЫЙ СИГНАЛ" in body
        return httpx.Response(
            200,
            json=_build_athena_reply_json(
                "Срочно прекратите нагрузку!" if is_red_flag else "Принято, наблюдаю.",
                status_str="CRITICAL" if is_red_flag else "ALERT",
                red_flags=is_red_flag,
            ),
        )

    gw = GeminiGateway(
        api_key="test-api-key-c1b",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    service = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # 1. Event 1: Initial critical spike (AI call #1 -> ACTIVE Mode 2)
    ep1 = await service.process_measurement(cycle_id=cycle_id, pulse=142, spo2=98, measured_at=clock.now())
    assert ep1 is not None
    assert ai_calls == 1

    # 2. Distinct Statement 1: User confirms workout (AI call #2)
    clock.advance(seconds=20)
    ep1 = await service.handle_user_statement(
        cycle_id=cycle_id,
        user_text="Да, бегу по стадиону",
        is_workout=True,
        as_of=clock.now(),
    )
    assert ai_calls == 2
    assert len(ep1.user_statements) == 1

    # 3. Distinct Statement 2: User reports new chest pain symptom during workout (MUST NOT be suppressed! AI call #3)
    clock.advance(seconds=30)
    ep1 = await service.handle_user_statement(
        cycle_id=cycle_id,
        user_text="Появилась боль в груди и головокружение",
        is_workout=True,
        symptoms="боль в груди, головокружение",
        as_of=clock.now(),
    )
    assert ai_calls == 3
    assert len(ep1.user_statements) == 2
    assert ep1.athena_events[-1].emergency_trigger is True

    # 4. 2-minute summary (AI call #4)
    clock.advance(seconds=90)
    ep1 = await service.process_measurement(cycle_id=cycle_id, pulse=128, spo2=97, measured_at=clock.now())
    assert ai_calls == 4
    assert ep1.initial_two_minute_update_sent is True

    # 5. Sustained normalization over 2 normal readings -> closes Episode 1 (AI call #5)
    clock.advance(seconds=120)
    await service.process_measurement(cycle_id=cycle_id, pulse=86, spo2=98, measured_at=clock.now())
    clock.advance(seconds=120)
    ep1_closed = await service.process_measurement(cycle_id=cycle_id, pulse=80, spo2=99, measured_at=clock.now())
    assert ep1_closed.status == Mode2EpisodeStatus.CLOSED
    assert ai_calls == 5

    # 6. Distinct Event 2: New HR spike 30 minutes later -> opens brand new Episode 2 (AI call #6)
    clock.advance(minutes=30)
    ep2 = await service.process_measurement(cycle_id=cycle_id, pulse=146, spo2=96, measured_at=clock.now())
    assert ep2 is not None
    assert ep2.status == Mode2EpisodeStatus.ACTIVE
    assert ep2.episode_id != ep1.episode_id
    assert ai_calls == 6

    # --- J. Full DB & Episode State Verification ---
    history = service.get_episode_history(cycle_id)
    assert len(history) == 2
    assert history[0].episode_id == ep1.episode_id
    assert history[0].status == Mode2EpisodeStatus.CLOSED
    assert len(history[0].telemetry_samples) == 4
    assert len(history[0].user_statements) == 2
    assert [ev.event_type for ev in history[0].athena_events] == [
        "initial_alert",
        "user_statement_reply",
        "user_statement_reply",
        "two_minute_summary",
        "sustained_normalization",
    ]
    assert history[1].episode_id == ep2.episode_id
    assert history[1].status == Mode2EpisodeStatus.ACTIVE
    assert len(history[1].telemetry_samples) == 1
    assert len(history[1].athena_events) == 1

    # Verify zero leftover cross-process lock rows in model_reports
    dangling_locks = (
        isolated_db.query(ModelReport)
        .filter(ModelReport.report_type == MODE2_VITALS_IN_FLIGHT_LOCK_REPORT_TYPE)
        .all()
    )
    assert len(dangling_locks) == 0

    # Verify zero client-facing leakage of Mode 2 episode reports
    client_reports = ModelReportRepository(isolated_db).list_client_facing(cycle_id)
    assert all(r.report_type != ATHENA_MODE2_EPISODE_REPORT_TYPE for r in client_reports)


# ==============================================================================
# SCENARIO K: FASTAPI ROUTER CONCURRENT POST /mode2/workout-response & CRASH RECOVERY
# ==============================================================================

@pytest.mark.anyio
async def test_c1b_router_concurrent_workout_response_and_crash_recovery(
    isolated_db: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    from app.config import settings as app_settings
    monkeypatch.setattr(app_settings, "enable_mode2_monitoring", True)
    from app.main import app
    from app.database import get_db
    from app.routers.vitals import get_gemini_gateway, get_server_now_provider
    from app.security.auth import verify_client_token, ServiceAdminSession
    from app.schemas.mode2 import Mode2EpisodeRecord, Mode2TelemetryPoint

    clock = MockClock(datetime(2026, 11, 18, 19, 0, tzinfo=timezone.utc))
    cycle_id = "cycle_c1b_router"
    patient_id = "pat_c1b_router"
    _seed_patient_cycle(isolated_db, cycle_id=cycle_id, patient_id=patient_id)

    ai_calls = 0

    async def async_handler(request: httpx.Request) -> httpx.Response:
        nonlocal ai_calls
        ai_calls += 1
        await asyncio.sleep(0.03)
        return httpx.Response(
            200,
            json=_build_athena_reply_json("Ответ маршрутизатора Mode 2."),
        )

    gw = GeminiGateway(
        api_key="test-api-key-c1b",
        transport=httpx.MockTransport(async_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    service = Mode2VitalsMonitoringService(db=isolated_db, gateway=gw, now_provider=clock.now)

    # 1. Simulate server crash right after persisting active episode before initial_alert completed
    unnotified_ep = Mode2EpisodeRecord(
        episode_id=f"ep_mode2_{cycle_id}_crash01",
        cycle_id=cycle_id,
        patient_id=patient_id,
        status=Mode2EpisodeStatus.ACTIVE,
        started_at_utc=clock.now().isoformat(),
        baseline_pulse=70,
        trigger_pulse=138,
        trigger_spo2=98,
        trigger_source="watch_sensor",
        trigger_reason="Скачок пульса",
        min_pulse=138,
        max_pulse=138,
        latest_pulse=138,
        latest_spo2=98,
        thresholds_applied=service.resolve_thresholds(cycle_id),
        workout_context=Mode2WorkoutContext.UNKNOWN,
        telemetry_samples=[
            Mode2TelemetryPoint(
                timestamp_utc=clock.now().isoformat(),
                pulse=138,
                spo2=98,
                source="watch_sensor",
            )
        ],
        athena_events=[],
    )
    service.save_episode(unnotified_ep, commit=True)

    # Next measurement recovers the unnotified episode and sends its initial_alert without creating a 2nd episode
    recovered_ep = await service.process_measurement(
        cycle_id=cycle_id, pulse=138, spo2=98, measured_at=clock.now()
    )
    assert recovered_ep is not None
    assert recovered_ep.episode_id == unnotified_ep.episode_id
    assert len(recovered_ep.athena_events) == 1
    assert recovered_ep.athena_events[0].event_type == "initial_alert"
    assert len(service.get_episode_history(cycle_id)) == 1
    assert ai_calls == 1

    # 2. Test 10 concurrent HTTP POST /api/v1/vitals/mode2/workout-response requests via ASGI client
    app.dependency_overrides[get_db] = lambda: isolated_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: ServiceAdminSession()

    try:
        clock.advance(seconds=15)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as ac:
            http_tasks = [
                ac.post(
                    "/api/v1/vitals/mode2/workout-response",
                    json={
                        "cycle_id": cycle_id,
                        "is_workout": True,
                        "user_message": "Да, занимаюсь в тренажерном зале",
                        "idempotency_key": "idem_http_workout_01" if i % 2 == 0 else None,
                    },
                    headers={"Authorization": "Bearer test-secret"},
                )
                for i in range(10)
            ]
            responses = await asyncio.gather(*http_tasks)

        assert all(r.status_code == 200 for r in responses)
        for r in responses:
            body = r.json()
            assert body["episode_id"] == unnotified_ep.episode_id
            assert body["workout_context"] == "confirmed_workout"
            assert body["user_statements_count"] == 1
            assert body["events_count"] == 2
        assert ai_calls == 2  # 1 initial_alert + 1 workout-response across all 10 HTTP requests!
    finally:
        app.dependency_overrides.clear()
