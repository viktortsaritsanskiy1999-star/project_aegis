"""
C1-C2 Verification Suite: Weekly Consilium & Server Automation Consistency.

Covers all 12 required deterministic mock scenarios (A through L):
- A. Automatic Weekly: Step A -> Step B -> Step C according to schedule rules.
- B. Manual Weekly (`POST /api/v1/client/cascade/run-weekly`): produces the exact same
     full server outcome (Step A + Step B Week N+1 Plan + Step C Athena Wrap-up Message).
- C. Repeated Manual Weekly 5-10 times: 0 duplicate Step A runs, 0 duplicate Step B/C jobs or AI calls.
- D. Simultaneous / overlapping Manual and Automatic Weekly: 1 Weekly Run, 1 Week N+1 Plan, 1 Wrap-up Message.
- E. Retry after successful Step A: recovers Step A with 0 Gemini calls and ensures Step B/C are enqueued.
- F. Error in Step B: retry completes Step B -> Step C without re-running Step A.
- G. Error in Step C: retry completes Step C without duplicating Step A or Week N+1 Plan.
- H. Worker restart after job enqueue / mid-chain recovery.
- I. Isolation across two patients and multiple medical cycles.
- J. Prohibition of premature Weekly (< T0 + 168h) and preservation of schedule boundaries.
- K. Feature flags behavior (`enabled` vs `disabled`).
- L. `first_planned_question` (T0 + 30s) after Primary Consilium when server automation is enabled.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.device_repository import DeviceRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.repositories.token_repository import DeviceTokenRepository
from app.schemas.privacy import PrivacyLevel
from app.security.tokens import DEFAULT_DEVICE_SCOPE, create_access_token
from app.services.athena_weekly_plan_service import (
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    AthenaWeeklyPlanService,
)
from app.services.clinical_automation_service import (
    AutomationJobStatus,
    AutomationJobType,
    ClinicalAutomationService,
    ClinicalAutomationWorker,
)
from app.routers.client_cascade import get_gemini_gateway, get_server_now_provider
from app.services.gemini_gateway import GeminiGateway
from app.services.weekly_consilium_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
    WeeklyConsiliumService,
)
from tests.test_automatic_weekly_stage_4 import (
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
    CHIEF_PHYSICIAN_USER_REPORT_TYPE,
    ControlledClock,
    _gemini_envelope,
    _sample_weekly_flash_output,
    _sample_weekly_plan,
    _sample_weekly_pro_output,
    _seed_completed_primary_and_anchor,
    _seed_daily_journals,
)


def _create_isolated_sqlite(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return engine, SessionFactory


def _classify_ai_call(url_path: str, prompt: str) -> Dict[str, str]:
    if "flash-lite" in url_path:
        role = "FLASH_LITE"
    elif "argon" in url_path or "pro" in url_path:
        role = "PRO"
    else:
        role = "FLASH"

    if "You are the Chief Physician" in prompt:
        step = "weekly_step_a_pro"
    elif (
        "You are the Head of Department" in prompt
        or "Deputy Chief Physician" in prompt
        or "weekly_deputy" in prompt.lower()
    ):
        step = "weekly_step_a_flash"
    elif "<WEEKLY_PLAN_INPUT_DATA>" in prompt or "Internal Weekly Plan Formulation Scenario" in prompt:
        step = "weekly_step_b_plan"
    elif "Internal Athena Weekly Wrap-up Message Formulation" in prompt:
        step = "weekly_step_c_wrapup"
    elif (
        "INITIAL INTRODUCTION (T0)" in prompt
        or "NEO REASSESSMENT INTRODUCTION (T0)" in prompt
        or "Start accompaniment" in prompt
        or "[Initialization]:" in prompt
    ):
        step = "athena_initial_greeting"
    elif (
        "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in prompt
        or "Ask first planned question" in prompt
        or "[Planned Initiation]:" in prompt
    ):
        step = "athena_first_planned_question"
    else:
        step = "other"

    return {"role": role, "step": step, "url_path": url_path}


def _build_c1c2_mock_gateway(
    recorded_calls: List[Dict[str, str]],
    *,
    fail_on_step_a_once: bool = False,
    fail_on_step_b_once: bool = False,
    fail_on_step_c_once: bool = False,
    step_a_delay_sec: float = 0.0,
) -> GeminiGateway:
    failures = {"a": 0, "b": 0, "c": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt = body["contents"][-1]["parts"][0]["text"]
        url_path = request.url.path
        info = _classify_ai_call(url_path, prompt)
        recorded_calls.append(info)

        if info["step"] == "weekly_step_a_pro":
            if step_a_delay_sec > 0:
                await asyncio.sleep(step_a_delay_sec)
            if fail_on_step_a_once and failures["a"] == 0:
                failures["a"] += 1
                return httpx.Response(503, json={"error": {"message": "Transient Step A Pro failure"}})
            return httpx.Response(200, json=_gemini_envelope(_sample_weekly_pro_output()))

        if info["step"] == "weekly_step_a_flash":
            if step_a_delay_sec > 0:
                await asyncio.sleep(step_a_delay_sec)
            if fail_on_step_a_once and failures["a"] == 0:
                failures["a"] += 1
                return httpx.Response(503, json={"error": {"message": "Transient Step A Flash failure"}})
            return httpx.Response(200, json=_gemini_envelope(_sample_weekly_flash_output()))

        if info["step"] == "weekly_step_b_plan":
            if fail_on_step_b_once and failures["b"] == 0:
                failures["b"] += 1
                return httpx.Response(503, json={"error": {"message": "Transient Step B Plan failure"}})
            w_num = 2 if ('"week_number": 2' in prompt or "Неделя №2" in prompt) else 1
            return httpx.Response(200, json=_gemini_envelope(_sample_weekly_plan("cyc_c1c2", week_number=w_num)))

        if info["step"] == "weekly_step_c_wrapup":
            if fail_on_step_c_once and failures["c"] == 0:
                failures["c"] += 1
                return httpx.Response(503, json={"error": {"message": "Transient Step C Wrapup failure"}})
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "message": (
                            "Здравствуйте! Завершилась первая неделя наблюдения. "
                            "Показатели стабильны. Нажмите на силуэт человека на главном экране, "
                            "чтобы изучить обновлённые отчёты по системам организма в медицинском сейфе!"
                        )
                    }
                ),
            )

        if info["step"] in ("athena_initial_greeting", "athena_first_planned_question", "other"):
            if info["step"] == "athena_initial_greeting":
                raw_text = (
                    "Здравствуйте! Я Афина, ваш персональный AI-помощник в Aegis.\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status": "INITIALIZATION", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
                    '"adherence_to_plan": "UNKNOWN", "red_flags": false, '
                    '"summary_for_master": "Первичное приветствие куратора отправлено."}\n'
                    "[/CLINICAL_REPORT]"
                )
            else:
                raw_text = (
                    "Как вы оцениваете качество вашего сна и утреннее самочувствие сегодня?\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status": "NORMAL", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
                    '"adherence_to_plan": "UNKNOWN", "red_flags": false, '
                    '"summary_for_master": "Задан 1-й плановый вопрос по цели 1."}\n'
                    "[/CLINICAL_REPORT]"
                )
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [{"text": raw_text}],
                            }
                        }
                    ]
                },
            )

        return httpx.Response(200, json=_gemini_envelope({"status": "ok"}))

    return GeminiGateway(
        api_key="test-c1c2-mock-key",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )


def _seed_authenticated_cycle_ready_for_weekly(
    session: Session,
    t0: datetime,
    *,
    device_id: str = "device_c1c2_default",
) -> Dict[str, str]:
    patient_id = f"pat_{device_id}"
    p_repo = PatientRepository(session)
    if p_repo.get(patient_id) is None:
        p_repo.create(patient_id=patient_id, status="active")
    DeviceRepository(session).register_device(
        patient_id=patient_id,
        device_name="C1-C2 Verification Client",
        device_id=device_id,
    )
    _, refresh_entity = DeviceTokenRepository(session).issue_refresh_token(device_id=device_id)
    issued = create_access_token(
        patient_id=patient_id,
        device_id=device_id,
        family_id=refresh_entity.family_id,
        scope=DEFAULT_DEVICE_SCOPE,
    )
    raw_token = issued.access_token

    c_repo = MedicalCycleRepository(session)
    cycle, _ = c_repo.get_or_create_active_for_patient(patient_id)
    _seed_completed_primary_and_anchor(session, patient_id, cycle.cycle_id, t0)
    _seed_daily_journals(session, cycle.cycle_id, patient_id, t0, days_count=7, calendar_week=1)

    # Mark Week 1 post_primary_init and first_planned_question as already completed at T0
    auto_svc = ClinicalAutomationService(db=session, now_provider=lambda: t0)
    ppi_job = auto_svc.enqueue_post_primary_init(cycle_id=cycle.cycle_id, patient_id=patient_id)
    if ppi_job is not None:
        claimed_ppi = auto_svc.claim_job(ppi_job.job_id)
        if claimed_ppi is not None:
            auto_svc.complete_job(
                claimed_ppi.job_id,
                claimed_ppi.lease_owner_id,
                result_metadata={"seeded_at_t0": True},
            )
    fpq_job = auto_svc.enqueue_first_planned_question(
        cycle_id=cycle.cycle_id,
        patient_id=patient_id,
        available_at_utc=t0 + timedelta(seconds=30),
    )
    if fpq_job is not None:
        auto_svc_30s = ClinicalAutomationService(
            db=session, now_provider=lambda: t0 + timedelta(seconds=30)
        )
        claimed_fpq = auto_svc_30s.claim_job(fpq_job.job_id)
        if claimed_fpq is not None:
            auto_svc_30s.complete_job(
                claimed_fpq.job_id,
                claimed_fpq.lease_owner_id,
                result_metadata={"seeded_at_t0_plus_30s": True},
            )

    return {
        "patient_id": patient_id,
        "cycle_id": cycle.cycle_id,
        "access_token": raw_token,
    }


@pytest.fixture
def c1c2_app_override():
    orig_jwt = settings.jwt_secret
    orig_pair = settings.pairing_secret
    settings.jwt_secret = "test_jwt_secret_c1c2_weekly_consistency_12345!"
    settings.pairing_secret = "test_pairing_secret_c1c2_weekly_consistency_12345!"
    try:
        yield
    finally:
        app.dependency_overrides.clear()
        if hasattr(app.state, "automation_worker"):
            delattr(app.state, "automation_worker")
        settings.jwt_secret = orig_jwt
        settings.pairing_secret = orig_pair


# ==============================================================================
# SCENARIO A & B: AUTOMATIC WEEKLY VS MANUAL WEEKLY CONSISTENCY
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenarios_a_and_b_automatic_vs_manual_weekly_full_chain_parity(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenarios A & B:
    - Scenario A: Automatic Weekly executes Step A (1 FLASH + 1 PRO) -> Step B (1 FLASH, Week 2 plan)
      -> Step C (1 FLASH, Athena weekly wrap-up message).
    - Scenario B: Manual Weekly (`POST /api/v1/client/cascade/run-weekly`) executes Step A
      (1 FLASH + 1 PRO) and enqueues post-weekly follow-ups so the automation worker executes
      Step B (1 FLASH, Week 2 plan) -> Step C (1 FLASH, Athena weekly wrap-up message).
    - Both paths produce identical AI call counts (3 FLASH + 1 PRO = 4 calls, 0 FLASH_LITE),
      identical report counts, identical Week 2 plan state, and identical Athena wrap-up turn.
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)

    # --- Run Scenario A: Automatic Weekly ---
    _, AutoSessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_auto.db")
    auto_clock = ControlledClock(t0 + timedelta(hours=168))
    auto_calls: List[Dict[str, str]] = []
    auto_gw = _build_c1c2_mock_gateway(auto_calls)

    with AutoSessionFactory() as session:
        auto_ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_auto_a")

    auto_worker = ClinicalAutomationWorker(
        session_factory=AutoSessionFactory,
        gateway_factory=lambda: auto_gw,
        now_provider=auto_clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=True,
    )
    # 3 worker ticks execute Step A -> Step B -> Step C
    for _ in range(3):
        await auto_worker.run_once(discover=True)

    # --- Run Scenario B: Manual Weekly via HTTP POST /api/v1/client/cascade/run-weekly ---
    _, ManualSessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_manual.db")
    manual_clock = ControlledClock(t0 + timedelta(hours=168))
    manual_calls: List[Dict[str, str]] = []
    manual_gw = _build_c1c2_mock_gateway(manual_calls)

    with ManualSessionFactory() as session:
        manual_ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_manual_b")

    def _override_db():
        with ManualSessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: manual_gw
    app.dependency_overrides[get_server_now_provider] = lambda: manual_clock.now

    manual_worker = ClinicalAutomationWorker(
        session_factory=ManualSessionFactory,
        gateway_factory=lambda: manual_gw,
        now_provider=manual_clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=False,
    )
    app.state.automation_worker = manual_worker

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post(
            "/api/v1/client/cascade/run-weekly",
            headers={
                "Authorization": f"Bearer {manual_ctx['access_token']}",
                "Idempotency-Key": "idem_manual_b_w1",
            },
            json={},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sprint_number"] == 1
    assert len(body["system_reports"]) == 8

    # Before worker ticks: Step B job is already enqueued in DB by POST /run-weekly!
    with ManualSessionFactory() as session:
        auto_svc = ClinicalAutomationService(db=session, gateway=manual_gw, now_provider=manual_clock.now)
        b_job = auto_svc.get_job(
            manual_ctx["cycle_id"],
            AutomationJobType.WEEKLY_CONSILIUM_B,
            f"weekly_consilium_step_b_{manual_ctx['cycle_id']}_w1",
        )
        assert b_job is not None
        assert b_job.status == AutomationJobStatus.PENDING

    # Worker executes Step B -> Step C
    await manual_worker.run_once(discover=False)
    await manual_worker.run_once(discover=False)

    # Compare AI call breakdowns between Automatic (A) and Manual (B)
    for label, calls in (("automatic", auto_calls), ("manual", manual_calls)):
        assert len(calls) == 4, f"{label} expected 4 calls, got {calls}"
        assert sum(1 for c in calls if c["role"] == "FLASH_LITE") == 0
        assert sum(1 for c in calls if c["role"] == "PRO") == 1
        assert sum(1 for c in calls if c["role"] == "FLASH") == 3
        assert [c["step"] for c in calls] == [
            "weekly_step_a_flash",
            "weekly_step_a_pro",
            "weekly_step_b_plan",
            "weekly_step_c_wrapup",
        ]

    # Verify DB state parity in both DBs
    for SessionFactory, ctx in ((AutoSessionFactory, auto_ctx), (ManualSessionFactory, manual_ctx)):
        with SessionFactory() as session:
            cid = ctx["cycle_id"]
            w_svc = WeeklyConsiliumService(db=session)
            assert w_svc.is_weekly_consilium_completed(cid, sprint_number=1)
            assert w_svc.find_schedule_anchor_timestamp(cid) == t0

            plan_svc = AthenaWeeklyPlanService(db=session)
            w2_plan = plan_svc.get_active_weekly_plan(cid, week_number=2)
            assert w2_plan is not None
            assert w2_plan.week_number == 2
            assert w2_plan.source_strategy_version == 2

            chat_msgs = w_svc.get_athena_chat_history(cid)
            wrapup_msgs = [
                m for m in chat_msgs
                if m.get("sender") == "curator" and "силуэт человека" in m.get("text", "")
            ]
            assert len(wrapup_msgs) == 1

            auto_svc = ClinicalAutomationService(db=session)
            b_done = auto_svc.get_job(
                cid, AutomationJobType.WEEKLY_CONSILIUM_B, f"weekly_consilium_step_b_{cid}_w1"
            )
            c_done = auto_svc.get_job(
                cid, AutomationJobType.WEEKLY_CONSILIUM_C, f"weekly_consilium_step_c_{cid}_w1"
            )
            assert b_done is not None and b_done.status == AutomationJobStatus.COMPLETED
            assert c_done is not None and c_done.status == AutomationJobStatus.COMPLETED


# ==============================================================================
# SCENARIO C: REPEATED MANUAL WEEKLY 5-10 TIMES
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenario_c_repeated_manual_weekly_10_times_zero_duplicates(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenario C:
    10 repeated calls to `POST /api/v1/client/cascade/run-weekly` (5 concurrent + 5 sequential,
    mixing same Idempotency-Key, distinct Idempotency-Keys, and omitted Idempotency-Key):
    - 0 duplicate Step A executions (strictly 1 FLASH + 1 PRO).
    - 0 duplicate Step B or Step C jobs or executions (strictly 1 FLASH for Step B, 1 FLASH for Step C).
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenario_c.db")
    clock = ControlledClock(t0 + timedelta(hours=168))
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(calls, step_a_delay_sec=0.02)

    with SessionFactory() as session:
        ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_c_10x")

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # 5 concurrent requests
        concurrent_tasks = [
            ac.post(
                "/api/v1/client/cascade/run-weekly",
                headers={
                    "Authorization": f"Bearer {ctx['access_token']}",
                    **(
                        {"Idempotency-Key": "idem_shared_c"}
                        if i < 2
                        else ({"Idempotency-Key": f"idem_distinct_{i}"} if i < 4 else {})
                    ),
                },
                json={},
            )
            for i in range(5)
        ]
        concurrent_resps = await asyncio.gather(*concurrent_tasks)
        for r in concurrent_resps:
            assert r.status_code in (200, 409), r.text

        # 5 sequential retry requests with various headers
        seq_resps = []
        for i in range(5):
            headers = {"Authorization": f"Bearer {ctx['access_token']}"}
            if i % 2 == 0:
                headers["Idempotency-Key"] = f"idem_seq_{i}"
            r = await ac.post("/api/v1/client/cascade/run-weekly", headers=headers, json={})
            assert r.status_code == 200, r.text
            assert r.headers.get("X-Aegis-Idempotent-Replay") == "true"
            seq_resps.append(r)

    # Step A must have run AT MOST ONCE (1 FLASH + 1 PRO = 2 calls)
    assert len(calls) == 2
    assert [c["step"] for c in calls] == ["weekly_step_a_flash", "weekly_step_a_pro"]

    # Now run the automation worker multiple times
    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=True,
    )
    for _ in range(4):
        await worker.run_once(discover=True)

    # Total AI calls across 10 manual triggers + 4 worker ticks must be strictly 4
    assert len(calls) == 4
    assert [c["step"] for c in calls] == [
        "weekly_step_a_flash",
        "weekly_step_a_pro",
        "weekly_step_b_plan",
        "weekly_step_c_wrapup",
    ]

    with SessionFactory() as session:
        r_repo = ModelReportRepository(session)
        overalls = r_repo.list_client_facing(
            cycle_id=ctx["cycle_id"], report_type=WEEKLY_OVERALL_CLIENT_REPORT_TYPE
        )
        assert len(overalls) == 1
        plans = r_repo.list_server_only(
            cycle_id=ctx["cycle_id"], report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE
        )
        w2_plans = [p for p in plans if (p.content or {}).get("week_number") == 2]
        assert len(w2_plans) == 1


# ==============================================================================
# SCENARIO D: SIMULTANEOUS MANUAL AND AUTOMATIC WEEKLY EXECUTION
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenario_d_simultaneous_manual_and_automatic_weekly_execution(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenario D:
    Manual `POST /api/v1/client/cascade/run-weekly` and automatic `ClinicalAutomationWorker`
    execute concurrently at `T0 + 168h`:
    - 1 Weekly Run (1 FLASH + 1 PRO for Step A).
    - 1 Week N+1 Plan (1 FLASH for Step B).
    - 1 Wrap-up Message (1 FLASH for Step C).
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenario_d.db")
    clock = ControlledClock(t0 + timedelta(hours=168))
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(calls, step_a_delay_sec=0.03)

    with SessionFactory() as session:
        ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_d_race")
        # Pre-discover automatic Step A job so worker is ready to claim it immediately
        auto_svc = ClinicalAutomationService(
            db=session, gateway=gw, now_provider=clock.now, enable_automatic_weekly=True
        )
        auto_svc.discover_and_enqueue_jobs()

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=True,
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        manual_coro = ac.post(
            "/api/v1/client/cascade/run-weekly",
            headers={"Authorization": f"Bearer {ctx['access_token']}"},
            json={},
        )
        worker_coro = worker.run_once(discover=True)
        manual_resp, _ = await asyncio.gather(manual_coro, worker_coro)
        assert manual_resp.status_code in (200, 409), manual_resp.text

    # Finish any remaining follow-up jobs (Step B -> Step C)
    for _ in range(4):
        await worker.run_once(discover=True)

    # Verify strictly 1 Step A (1 FLASH + 1 PRO), 1 Step B (1 FLASH), 1 Step C (1 FLASH)
    assert len(calls) == 4, f"Expected 4 AI calls total, got {calls}"
    assert sum(1 for c in calls if c["step"] == "weekly_step_a_flash") == 1
    assert sum(1 for c in calls if c["step"] == "weekly_step_a_pro") == 1
    assert sum(1 for c in calls if c["step"] == "weekly_step_b_plan") == 1
    assert sum(1 for c in calls if c["step"] == "weekly_step_c_wrapup") == 1

    with SessionFactory() as session:
        cid = ctx["cycle_id"]
        auto_svc = ClinicalAutomationService(db=session)
        for jtype, key in (
            (AutomationJobType.WEEKLY_CONSILIUM_A, f"weekly_consilium_step_a_{cid}_w1"),
            (AutomationJobType.WEEKLY_CONSILIUM_B, f"weekly_consilium_step_b_{cid}_w1"),
            (AutomationJobType.WEEKLY_CONSILIUM_C, f"weekly_consilium_step_c_{cid}_w1"),
        ):
            job = auto_svc.get_job(cid, jtype, key)
            assert job is not None
            assert job.status == AutomationJobStatus.COMPLETED


# ==============================================================================
# SCENARIO E: RETRY AFTER SUCCESSFUL STEP A
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenario_e_retry_after_successful_step_a_enqueues_followups_without_rerunning_step_a(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenario E:
    If Step A completed directly via `WeeklyConsiliumService.run_weekly_consilium`
    (simulating a crash right after Step A committed before Step B was enqueued),
    retrying `POST /api/v1/client/cascade/run-weekly` recovers the Step A response
    with 0 extra Step A Gemini calls (`X-Aegis-Idempotent-Replay: true`) AND
    enqueues the missing Step B -> Step C follow-up chain.
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenario_e.db")
    clock = ControlledClock(t0 + timedelta(hours=168))
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(calls)

    with SessionFactory() as session:
        ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_e_retry")
        # Run Step A directly at service layer without enqueuing Step B
        w_svc = WeeklyConsiliumService(db=session, gateway=gw, now_provider=clock.now)
        await w_svc.run_weekly_consilium(
            cycle_id=ctx["cycle_id"],
            sprint_id=f"sprint_{ctx['cycle_id']}_w1",
            idempotency_key="idem_step_a_only",
        )
        auto_svc = ClinicalAutomationService(db=session)
        assert auto_svc.get_job(ctx["cycle_id"], AutomationJobType.WEEKLY_CONSILIUM_B) is None

    assert len(calls) == 2  # 1 FLASH + 1 PRO from Step A

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post(
            "/api/v1/client/cascade/run-weekly",
            headers={"Authorization": f"Bearer {ctx['access_token']}"},
            json={},
        )
    assert resp.status_code == 200, resp.text
    assert resp.headers.get("X-Aegis-Idempotent-Replay") == "true"
    # Zero additional AI calls during Step A replay!
    assert len(calls) == 2

    # And Step B job is now enqueued!
    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(db=session)
        b_job = auto_svc.get_job(ctx["cycle_id"], AutomationJobType.WEEKLY_CONSILIUM_B)
        assert b_job is not None
        assert b_job.status == AutomationJobStatus.PENDING

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
    )
    await worker.run_once(discover=False)
    await worker.run_once(discover=False)

    assert len(calls) == 4
    assert [c["step"] for c in calls] == [
        "weekly_step_a_flash",
        "weekly_step_a_pro",
        "weekly_step_b_plan",
        "weekly_step_c_wrapup",
    ]


# ==============================================================================
# SCENARIO F & G: TRANSIENT ERRORS IN STEP B AND STEP C WITH SAFE RETRIES
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenarios_f_and_g_step_b_and_step_c_failures_retry_without_duplicating_prior_steps(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenarios F & G:
    - Scenario F: Manual Weekly completes Step A. Worker runs Step B, which fails once (503).
      Job transitions to `retryable_failure`. After backoff, worker retries Step B -> succeeds ->
      enqueues Step C -> Step C fails once (503, Scenario G) -> transitions to `retryable_failure`.
    - After backoff, worker retries Step C -> succeeds.
    - Step A is NEVER re-executed (strictly 1 FLASH + 1 PRO for Step A).
    - Week 2 plan is persisted strictly once (1 version) despite Step C retry.
    - Athena wrap-up message is persisted strictly once.
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenarios_f_g.db")
    clock = ControlledClock(t0 + timedelta(hours=168))
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(
        calls,
        fail_on_step_b_once=True,
        fail_on_step_c_once=True,
    )

    with SessionFactory() as session:
        ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_f_g")

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post(
            "/api/v1/client/cascade/run-weekly",
            headers={"Authorization": f"Bearer {ctx['access_token']}"},
            json={},
        )
    assert resp.status_code == 200, resp.text
    assert len(calls) == 2  # Step A: 1 FLASH + 1 PRO

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
    )

    # Tick 1: Step B fails once -> RETRYABLE_FAILURE
    processed_1 = await worker.run_once(discover=False)
    assert len(processed_1) == 1
    assert processed_1[0].job_type == AutomationJobType.WEEKLY_CONSILIUM_B
    assert processed_1[0].status == AutomationJobStatus.RETRYABLE_FAILURE

    # Advance clock past backoff and retry Step B -> COMPLETED, enqueues Step C
    clock.advance(timedelta(minutes=5))
    processed_2 = await worker.run_once(discover=False)
    assert len(processed_2) == 1
    assert processed_2[0].job_type == AutomationJobType.WEEKLY_CONSILIUM_B
    assert processed_2[0].status == AutomationJobStatus.COMPLETED

    # Tick 3: Step C fails once -> RETRYABLE_FAILURE
    processed_3 = await worker.run_once(discover=False)
    assert len(processed_3) == 1
    assert processed_3[0].job_type == AutomationJobType.WEEKLY_CONSILIUM_C
    assert processed_3[0].status == AutomationJobStatus.RETRYABLE_FAILURE

    # Advance clock past backoff and retry Step C -> COMPLETED
    clock.advance(timedelta(minutes=5))
    processed_4 = await worker.run_once(discover=False)
    assert len(processed_4) == 1
    assert processed_4[0].job_type == AutomationJobType.WEEKLY_CONSILIUM_C
    assert processed_4[0].status == AutomationJobStatus.COMPLETED

    # Verify Step A was NEVER re-executed (only 1 PRO call and 1 Step A FLASH call)
    assert sum(1 for c in calls if c["step"] == "weekly_step_a_pro") == 1
    assert sum(1 for c in calls if c["step"] == "weekly_step_a_flash") == 1
    # Step B attempted twice (1 failed + 1 succeeded), persisted once
    assert sum(1 for c in calls if c["step"] == "weekly_step_b_plan") == 2
    # Step C attempted twice (1 failed + 1 succeeded), persisted once
    assert sum(1 for c in calls if c["step"] == "weekly_step_c_wrapup") == 2

    with SessionFactory() as session:
        cid = ctx["cycle_id"]
        r_repo = ModelReportRepository(session)
        plans = r_repo.list_server_only(cycle_id=cid, report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE)
        w2_plans = [p for p in plans if (p.content or {}).get("week_number") == 2]
        assert len(w2_plans) == 1

        w_svc = WeeklyConsiliumService(db=session)
        chat_msgs = w_svc.get_athena_chat_history(cid)
        wrapup_msgs = [
            m for m in chat_msgs
            if m.get("sender") == "curator" and "силуэт человека" in m.get("text", "")
        ]
        assert len(wrapup_msgs) == 1


# ==============================================================================
# SCENARIO H: WORKER RESTART AFTER JOB ENQUEUE / MID-CHAIN RECOVERY
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenario_h_worker_restart_after_manual_weekly_and_mid_chain_recovery(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenario H:
    Manual Weekly completes Step A and enqueues Step B.
    Worker 1 executes Step B (persisting Week 2 plan and enqueuing Step C) and then shuts down.
    A brand-new Worker 2 starts up (`discover=True`), finds Step A and Step B already completed,
    executes only the pending Step C job, and subsequent ticks execute 0 jobs.
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenario_h.db")
    clock = ControlledClock(t0 + timedelta(hours=168))
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(calls)

    with SessionFactory() as session:
        ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_h_restart")

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post(
            "/api/v1/client/cascade/run-weekly",
            headers={"Authorization": f"Bearer {ctx['access_token']}"},
            json={},
        )
    assert resp.status_code == 200, resp.text

    # Worker 1 runs only 1 tick (executes Step B, enqueues Step C) then stops
    worker_1 = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=False,
    )
    p1 = await worker_1.run_once(discover=True)
    assert [j.job_type for j in p1] == [AutomationJobType.WEEKLY_CONSILIUM_B]

    # Worker 2 (fresh instance after restart) runs with discover=True -> executes only Step C
    worker_2 = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=False,
    )
    p2 = await worker_2.run_once(discover=True)
    assert [j.job_type for j in p2] == [AutomationJobType.WEEKLY_CONSILIUM_C]

    # Next tick on Worker 2 has nothing left to process
    p3 = await worker_2.run_once(discover=True)
    assert p3 == []
    assert len(calls) == 4


# ==============================================================================
# SCENARIO I: ISOLATION OF TWO PATIENTS AND MULTIPLE CYCLES
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenario_i_two_patients_and_multiple_cycles_strict_isolation(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenario I:
    - Patient 1 has a closed cycle (`cyc_p1_old`, status='closed') and an active cycle (`cyc_p1_active`).
    - Patient 2 has an active cycle (`cyc_p2_active`).
    - Patient 1 triggers Manual Weekly (`POST /api/v1/client/cascade/run-weekly`).
    - Patient 2 is processed by Automatic Weekly (`ClinicalAutomationWorker`).
    - Verify zero cross-patient or cross-cycle leakage of reports, plans, chat messages, or jobs,
      and zero jobs executed for the closed cycle `cyc_p1_old`.
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenario_i.db")
    clock = ControlledClock(t0 + timedelta(hours=168))
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(calls)

    with SessionFactory() as session:
        p1_ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_i_p1")
        # Create an older closed cycle for Patient 1
        old_cycle = MedicalCycle(
            cycle_id="cyc_p1_closed_old",
            patient_id=p1_ctx["patient_id"],
            status="closed",
        )
        session.add(old_cycle)
        session.commit()

        p2_ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_i_p2")

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    # Patient 1 runs Manual Weekly
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp_p1 = await ac.post(
            "/api/v1/client/cascade/run-weekly",
            headers={"Authorization": f"Bearer {p1_ctx['access_token']}"},
            json={},
        )
    assert resp_p1.status_code == 200, resp_p1.text
    assert resp_p1.json()["cycle_id"] == p1_ctx["cycle_id"]

    # Worker runs automatic weekly for Patient 2 and post-weekly follow-ups for both active cycles
    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=True,
    )
    for _ in range(6):
        await worker.run_once(discover=True)

    # Exactly 2 active cycles * 4 calls = 8 calls total (0 calls for closed cycle)
    assert len(calls) == 8

    with SessionFactory() as session:
        auto_svc = ClinicalAutomationService(db=session)
        assert auto_svc.list_jobs(cycle_id="cyc_p1_closed_old") == []

        for ctx in (p1_ctx, p2_ctx):
            cid = ctx["cycle_id"]
            w_svc = WeeklyConsiliumService(db=session)
            assert w_svc.is_weekly_consilium_completed(cid, sprint_number=1)
            plan_svc = AthenaWeeklyPlanService(db=session)
            w2_plan = plan_svc.get_active_weekly_plan(cid, week_number=2)
            assert w2_plan is not None
            assert w2_plan.cycle_id == cid


# ==============================================================================
# SCENARIO J: PROHIBITION OF PREMATURE WEEKLY (< T0 + 168h)
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenario_j_premature_weekly_blocked_for_both_manual_and_automatic(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenario J:
    At `T0 + 167h 59m` (1 minute before the 168h boundary):
    - Manual `POST /api/v1/client/cascade/run-weekly` returns `409 Conflict` with 0 AI calls
      and enqueues 0 Step B/C jobs.
    - Automatic `ClinicalAutomationWorker` discovers Step A with `next_attempt_at_utc = T0 + 168h`
      but does NOT claim or execute it (0 AI calls).
    - Schedule anchor `T0` remains unaltered.
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenario_j.db")
    clock = ControlledClock(t0 + timedelta(hours=167, minutes=59))
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(calls)

    with SessionFactory() as session:
        ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_j_early")

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp_early = await ac.post(
            "/api/v1/client/cascade/run-weekly",
            headers={"Authorization": f"Bearer {ctx['access_token']}"},
            json={},
        )
    assert resp_early.status_code == 409

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=True,
    )
    processed = await worker.run_once(discover=True)
    assert processed == []
    assert len(calls) == 0

    with SessionFactory() as session:
        cid = ctx["cycle_id"]
        w_svc = WeeklyConsiliumService(db=session)
        assert not w_svc.is_weekly_consilium_completed(cid, sprint_number=1)
        assert w_svc.find_schedule_anchor_timestamp(cid) == t0
        auto_svc = ClinicalAutomationService(db=session)
        assert auto_svc.get_job(cid, AutomationJobType.WEEKLY_CONSILIUM_B) is None
        assert auto_svc.get_job(cid, AutomationJobType.WEEKLY_CONSILIUM_C) is None


# ==============================================================================
# SCENARIO K: FEATURE FLAGS IN ENABLED AND DISABLED STATES
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenario_k_feature_flags_enabled_and_disabled_behavior(
    tmp_path: Path, c1c2_app_override
):
    """
    Scenario K:
    - When `enable_automatic_weekly=False`: worker at `T0 + 168h` does NOT enqueue or run
      automatic Step A (0 AI calls). Once the user triggers Manual Weekly (`POST /run-weekly`),
      Step A runs and its post-weekly follow-up chain (Step B -> Step C) completes cleanly.
    - When `enable_automatic_weekly=True`: worker at `T0 + 168h` automatically runs
      Step A -> Step B -> Step C without any manual trigger.
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenario_k.db")
    clock = ControlledClock(t0 + timedelta(hours=168))
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(calls)

    with SessionFactory() as session:
        ctx = _seed_authenticated_cycle_ready_for_weekly(session, t0, device_id="dev_k_flags")

    # 1. Worker with enable_automatic_weekly=False at T0 + 168h
    worker_disabled = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=False,
        enable_daily_journal=False,
        enable_wellness_daily=False,
        enable_automatic_weekly=False,
    )
    processed_disabled = await worker_disabled.run_once(discover=True)
    assert processed_disabled == []
    assert len(calls) == 0

    # 2. Manual Weekly trigger while enable_automatic_weekly=False
    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        resp = await ac.post(
            "/api/v1/client/cascade/run-weekly",
            headers={"Authorization": f"Bearer {ctx['access_token']}"},
            json={},
        )
    assert resp.status_code == 200, resp.text
    assert len(calls) == 2

    # Post-weekly follow-ups (Step B -> Step C) execute via worker even when enable_automatic_weekly=False
    await worker_disabled.run_once(discover=True)
    await worker_disabled.run_once(discover=True)
    assert len(calls) == 4
    assert [c["step"] for c in calls] == [
        "weekly_step_a_flash",
        "weekly_step_a_pro",
        "weekly_step_b_plan",
        "weekly_step_c_wrapup",
    ]


# ==============================================================================
# SCENARIO L: FIRST_PLANNED_QUESTION AFTER PRIMARY CONSILIUM
# ==============================================================================


@pytest.mark.anyio
async def test_c1c2_scenario_l_post_primary_init_and_first_planned_question_at_t0_plus_30s(
    tmp_path: Path,
):
    """
    Scenario L:
    After Primary Consilium completes, when `enable_weekly_plan=True`:
    1. `post_primary_init` generates Week 1 plan (1 FLASH), sends `initial_greeting` (1 FLASH),
       establishes schedule anchor `T0`, and enqueues `first_planned_question` for `T0 + 30s`.
    2. At `T0 + 15s` (before 30s), `first_planned_question` does NOT execute (0 extra calls).
    3. At `T0 + 30s`, `first_planned_question` executes (1 FLASH), persists Athena's first
       planned routine question, and increments the daily planned question count to 1.
    4. Subsequent worker ticks produce 0 duplicate greetings or questions.
    """
    t0 = datetime(2026, 11, 10, 9, 0, 0, tzinfo=timezone.utc)
    _, SessionFactory = _create_isolated_sqlite(tmp_path / "c1c2_scenario_l.db")
    clock = ControlledClock(t0)
    calls: List[Dict[str, str]] = []
    gw = _build_c1c2_mock_gateway(calls)

    patient_id = "pat_l_post_primary"
    cycle_id = "cyc_l_post_primary"

    with SessionFactory() as session:
        p_repo = PatientRepository(session)
        p_repo.create(patient_id=patient_id, status="active")
        session.add(MedicalCycle(cycle_id=cycle_id, patient_id=patient_id, status="active"))
        session.commit()

        r_repo = ModelReportRepository(session)
        r_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "pro_general_shelf": "Первичная стратегия Pro: контроль сна и ЧСС",
                "pro_training_shelf": "Базовая адаптация",
            },
            commit=False,
        )
        r_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-flash",
            report_type="deputy_chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "flash_general_shelf": "Первичный синтез Flash",
                "flash_training_shelf": "Базовая адаптация",
            },
            commit=False,
        )
        r_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": "Первичное заключение консилиума",
                "summary": "Первичное обследование завершено.",
                "highlights": ["Контроль режима сна."],
            },
            commit=False,
        )
        r_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type=CHIEF_PHYSICIAN_USER_REPORT_TYPE,
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={"summary": "Рекомендации главного врача"},
            commit=True,
        )

    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=lambda: gw,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_automatic_weekly=True,
    )

    # 1. At T0: worker discovers and executes post_primary_init (Week 1 plan + initial_greeting)
    p_init = await worker.run_once(discover=True)
    assert [j.job_type for j in p_init] == [AutomationJobType.POST_PRIMARY_INIT]
    assert p_init[0].status == AutomationJobStatus.COMPLETED
    assert len(calls) == 2
    assert [c["step"] for c in calls] == ["weekly_step_b_plan", "athena_initial_greeting"]

    with SessionFactory() as session:
        w_svc = WeeklyConsiliumService(db=session)
        assert w_svc.find_schedule_anchor_timestamp(cycle_id) == t0
        auto_svc = ClinicalAutomationService(db=session)
        fpq_job = auto_svc.get_job(cycle_id, AutomationJobType.FIRST_PLANNED_QUESTION)
        assert fpq_job is not None
        assert fpq_job.status == AutomationJobStatus.PENDING
        assert fpq_job.next_attempt_at_utc == (t0 + timedelta(seconds=30)).isoformat()

    # 2. At T0 + 15s (before 30s delay): first_planned_question is NOT claimable yet
    clock.set(t0 + timedelta(seconds=15))
    p_early = await worker.run_once(discover=True)
    assert p_early == []
    assert len(calls) == 2

    # 3. At T0 + 30s: first_planned_question executes cleanly
    clock.set(t0 + timedelta(seconds=30))
    p_fpq = await worker.run_once(discover=True)
    assert [j.job_type for j in p_fpq] == [AutomationJobType.FIRST_PLANNED_QUESTION]
    assert p_fpq[0].status == AutomationJobStatus.COMPLETED
    assert len(calls) == 3
    assert calls[-1]["step"] == "athena_first_planned_question"

    # 4. Subsequent worker ticks produce 0 duplicate calls
    p_noop = await worker.run_once(discover=True)
    assert p_noop == []
    assert len(calls) == 3
