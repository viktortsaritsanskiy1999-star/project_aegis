import asyncio
from datetime import datetime, timedelta, timezone
import json
from typing import Any, Dict, List, Optional
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_cascade import (
    _ACTIVE_PRIMARY_CONSILIUM_TASKS,
    get_gemini_gateway,
    get_server_now_provider,
    shutdown_active_primary_consilium_tasks,
)
from app.schemas.consilium import (
    AegisAgentRole,
    ConsiliumMode,
    FlashMasterOutput,
    NeoFlashMasterOutput,
    NeoProMasterOutput,
    NeoSystemAgentOutput,
    ProMasterOutput,
    SYSTEM_KEYS,
    SystemAgentOutput,
)
from app.schemas.privacy import PrivacyLevel
from app.security.auth import DeviceSession, require_device_session
from app.services.gemini_gateway import (
    GeminiGateway,
    GeminiGatewayError,
    GeminiModelRole,
)
from app.services.primary_consilium_service import (
    CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE,
    NEO_CYCLE_LINEAGE_REPORT_TYPE,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PREPARATORY_ECG_REPORT_TYPE,
    PREPARATORY_OCR_REPORT_TYPE,
    PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
    PrimaryConsiliumService,
)
from tests.test_client_cascade_isolation import (
    TEST_API_SECRET,
    TEST_JWT_SECRET,
    TEST_PAIRING_SECRET,
    _get_device_jwt_with_scopes,
)
from tests.test_primary_consilium import (
    _build_consilium_mock_gateway,
    _gemini_envelope,
    _sample_flash_output,
    _sample_pro_output,
    _sample_system_agent_output,
    _seed_preparatory_cycle_context,
)
from tests.test_stage_8b2b_neo_orchestration import (
    _sample_neo_flash_output,
    _sample_neo_pro_output,
    _sample_neo_specialist_output,
    _seed_neo_cycle_setup,
)


def _extract_system_key_from_prompt(prompt_text: str) -> str:
    for candidate_key in SYSTEM_KEYS:
        if f'"system_key": "{candidate_key}"' in prompt_text:
            return candidate_key
        if f"SYSTEM KEY: {candidate_key}" in prompt_text:
            return candidate_key
    for candidate_key in SYSTEM_KEYS:
        if candidate_key in prompt_text:
            return candidate_key
    return SYSTEM_KEYS[0]


def _assert_zero_server_only_leakage(status_payload: Dict[str, Any]) -> None:
    serialized = json.dumps(status_payload)
    forbidden_substrings = [
        "system_general_shelf",
        "system_training_shelf",
        "flash_general_shelf",
        "flash_training_shelf",
        "pro_general_shelf",
        "pro_training_shelf",
        "internal_comment",
        "chief_physician_internal",
        "deputy_chief_physician_internal",
        "preparatory_anamnesis_m1",
        "Academic pathophysiological conclusion",
    ]
    for marker in forbidden_substrings:
        assert marker not in serialized, f"Leaked server_only marker '{marker}' in status response"


# ==============================================================================
# 1 & 2. REAL-TIME TRANSITIONS ACROSS 3 STAGES + 8 SPECIALISTS IN ARBITRARY ORDER
# ==============================================================================


@pytest.mark.anyio
async def test_c4d1_01_02_three_stage_transitions_and_arbitrary_specialist_order(
    tmp_path,
):
    """
    Verifies:
    1. Real-time stage progression:
       idle -> specialists_running -> deputy_running -> chief_running -> finalizing -> completed.
    2. Out-of-order completion of the 8 Organ Specialists is tracked individually
       in `primary_consilium_completed_specialists` as each specialist completes.
    3. Zero server_only data is ever present in the status payload.
    """
    db_file = tmp_path / "test_c4d1_stages.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    cycle_id = "cycle_c4d1_stages_01"
    with SessionLocal() as seed_db:
        _seed_preparatory_cycle_context(seed_db, cycle_id=cycle_id, seed_ledger=True)

    # Custom arbitrary specialist completion order (interleaved reverse/forward)
    arbitrary_order = [
        "endocrine",
        "nervous",
        "immune",
        "cvs",
        "musculoskeletal",
        "respiratory",
        "gi_tract",
        "kidneys",
    ]
    assert set(arbitrary_order) == set(SYSTEM_KEYS)

    specialist_gates = {k: asyncio.Event() for k in SYSTEM_KEYS}
    specialist_started = {k: asyncio.Event() for k in SYSTEM_KEYS}
    deputy_started = asyncio.Event()
    deputy_gate = asyncio.Event()
    chief_started = asyncio.Event()
    chief_gate = asyncio.Event()

    recorded_calls: List[str] = []

    class ControlledProgressGateway(GeminiGateway):
        def __init__(self) -> None:
            super().__init__(api_key="mock-c4d1-key")

        async def generate_structured(
            self,
            prompt: str,
            response_schema: Any,
            model: str = GeminiModelRole.FLASH_LITE,
            temperature: float = 0.1,
        ) -> Any:
            if response_schema is SystemAgentOutput:
                sys_key = _extract_system_key_from_prompt(prompt)
                recorded_calls.append(f"specialist:{sys_key}")
                specialist_started[sys_key].set()
                await asyncio.wait_for(specialist_gates[sys_key].wait(), timeout=3.0)
                return SystemAgentOutput.model_validate(_sample_system_agent_output(sys_key))
            if response_schema is FlashMasterOutput:
                recorded_calls.append("deputy")
                deputy_started.set()
                await asyncio.wait_for(deputy_gate.wait(), timeout=3.0)
                return FlashMasterOutput.model_validate(_sample_flash_output())
            if response_schema is ProMasterOutput:
                recorded_calls.append("chief")
                chief_started.set()
                await asyncio.wait_for(chief_gate.wait(), timeout=3.0)
                return ProMasterOutput.model_validate(_sample_pro_output())
            raise AssertionError(f"Unexpected schema {response_schema}")

    def _read_status() -> Dict[str, Any]:
        with SessionLocal() as status_db:
            svc = PrimaryConsiliumService(db=status_db)
            st = svc.get_primary_consilium_runtime_status(cycle_id)
            _assert_zero_server_only_leakage(st)
            return st

    # Initial status before launch: idle
    st_idle = _read_status()
    assert st_idle["is_primary_consilium_in_flight"] is False
    assert st_idle["primary_consilium_status"] == "idle"
    assert st_idle["primary_consilium_stage"] == "idle"
    assert st_idle["primary_consilium_completed_specialists"] == []
    assert st_idle["primary_consilium_deputy_completed"] is False
    assert st_idle["primary_consilium_chief_completed"] is False

    exec_db = SessionLocal()
    exec_service = PrimaryConsiliumService(
        db=exec_db,
        gateway=ControlledProgressGateway(),
        lease_ttl_seconds=300,
        lease_heartbeat_interval_seconds=0.05,
    )

    finalizing_observed: List[Dict[str, Any]] = []
    orig_verify = exec_service._verify_and_delete_cross_process_lease_uncommitted

    def _spy_verify_uncommitted(c_id: str, owner_id: str) -> None:
        finalizing_observed.append(_read_status())
        return orig_verify(c_id, owner_id)

    exec_service._verify_and_delete_cross_process_lease_uncommitted = _spy_verify_uncommitted  # type: ignore[method-assign]

    run_task = asyncio.create_task(
        exec_service.run_primary_consilium(
            cycle_id=cycle_id,
            idempotency_key="idem-stages-01",
        )
    )

    try:
        # Wait for all 8 specialists to start in parallel
        for k in SYSTEM_KEYS:
            await asyncio.wait_for(specialist_started[k].wait(), timeout=3.0)

        st_specs_0 = _read_status()
        assert st_specs_0["is_primary_consilium_in_flight"] is True
        assert st_specs_0["primary_consilium_status"] == "in_flight"
        assert st_specs_0["primary_consilium_stage"] == "specialists_running"
        assert st_specs_0["primary_consilium_completed_specialists"] == []
        assert st_specs_0["primary_consilium_deputy_completed"] is False
        assert st_specs_0["primary_consilium_chief_completed"] is False
        assert st_specs_0["primary_consilium_in_flight_idempotency_key"] == "idem-stages-01"

        # Release specialists one by one in arbitrary_order and verify progressive tracking
        expected_completed: List[str] = []
        for idx, sys_key in enumerate(arbitrary_order):
            specialist_gates[sys_key].set()
            expected_completed.append(sys_key)
            if idx < len(arbitrary_order) - 1:
                # Poll briefly until this specialist completion is persisted
                for _ in range(40):
                    st_curr = _read_status()
                    if len(st_curr["primary_consilium_completed_specialists"]) == len(expected_completed):
                        break
                    await asyncio.sleep(0.01)
                assert st_curr["primary_consilium_stage"] == "specialists_running"
                assert st_curr["primary_consilium_completed_specialists"] == expected_completed
                assert st_curr["primary_consilium_deputy_completed"] is False
                assert st_curr["primary_consilium_chief_completed"] is False

        # Once the 8th specialist completes, Deputy starts
        await asyncio.wait_for(deputy_started.wait(), timeout=3.0)
        st_deputy = _read_status()
        assert st_deputy["is_primary_consilium_in_flight"] is True
        assert st_deputy["primary_consilium_status"] == "in_flight"
        assert st_deputy["primary_consilium_stage"] == "deputy_running"
        assert st_deputy["primary_consilium_completed_specialists"] == arbitrary_order
        assert len(st_deputy["primary_consilium_completed_specialists"]) == 8
        assert st_deputy["primary_consilium_deputy_completed"] is False
        assert st_deputy["primary_consilium_chief_completed"] is False

        # Release Deputy -> Chief starts
        deputy_gate.set()
        await asyncio.wait_for(chief_started.wait(), timeout=3.0)
        st_chief = _read_status()
        assert st_chief["is_primary_consilium_in_flight"] is True
        assert st_chief["primary_consilium_status"] == "in_flight"
        assert st_chief["primary_consilium_stage"] == "chief_running"
        assert len(st_chief["primary_consilium_completed_specialists"]) == 8
        assert st_chief["primary_consilium_deputy_completed"] is True
        assert st_chief["primary_consilium_chief_completed"] is False

        # Release Chief -> transitions through finalizing -> completed
        chief_gate.set()
        result = await asyncio.wait_for(run_task, timeout=3.0)
        assert result.cycle_id == cycle_id

        # Verify finalizing stage was observed right after Chief Quality Gate
        assert len(finalizing_observed) == 1
        assert finalizing_observed[0]["primary_consilium_stage"] == "finalizing"
        assert finalizing_observed[0]["primary_consilium_deputy_completed"] is True
        assert finalizing_observed[0]["primary_consilium_chief_completed"] is True

        # Verify final completed state
        st_done = _read_status()
        assert st_done["is_primary_consilium_in_flight"] is False
        assert st_done["primary_consilium_status"] == "completed"
        assert st_done["primary_consilium_stage"] == "completed"
        assert set(st_done["primary_consilium_completed_specialists"]) == set(SYSTEM_KEYS)
        assert st_done["primary_consilium_deputy_completed"] is True
        assert st_done["primary_consilium_chief_completed"] is True
        assert st_done["primary_consilium_error_code"] is None
        assert st_done["primary_consilium_failed_stage"] is None
        assert st_done["primary_consilium_last_idempotency_key"] == "idem-stages-01"
        assert len(recorded_calls) == 10
    finally:
        if not run_task.done():
            run_task.cancel()
            await asyncio.gather(run_task, return_exceptions=True)
        exec_db.close()
        eng.dispose()


# ==============================================================================
# 3 & 4. PATIENT / CYCLE ATTRIBUTION ISOLATION & ZERO SERVER_ONLY LEAKAGE
# ==============================================================================


def test_c4d1_03_04_patient_cycle_attribution_and_zero_leakage(tmp_path, monkeypatch):
    """
    Verifies that live progress and failure states in GET /api/v1/client/cascade/status
    are strictly isolated per authenticated patient_id / active_cycle_id with zero cross-patient
    leakage and zero server_only content exposure.
    """
    monkeypatch.setattr(settings, "api_secret", TEST_API_SECRET)
    monkeypatch.setattr(settings, "pairing_secret", TEST_PAIRING_SECRET)
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET)
    monkeypatch.setattr(settings, "jwt_issuer", "aegis-backend")
    monkeypatch.setattr(settings, "jwt_audience", "aegis-mobile-client")

    db_file = tmp_path / "test_c4d1_patient_isolation.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = SessionLocal()

    def _override_get_db():
        with SessionLocal() as req_session:
            yield req_session

    app.dependency_overrides[get_db] = _override_get_db

    try:
        with TestClient(app) as client:
            _, jwt_a = _get_device_jwt_with_scopes(
                client,
                session,
                patient_id="pat-c4d1-A",
                device_id="dev-c4d1-A",
                raw_code="510001",
                scope="cascade:run cycle:read",
            )
            _, jwt_b = _get_device_jwt_with_scopes(
                client,
                session,
                patient_id="pat-c4d1-B",
                device_id="dev-c4d1-B",
                raw_code="510002",
                scope="cascade:run cycle:read",
            )

            cycle_repo = MedicalCycleRepository(session)
            cycle_a = cycle_repo.create(cycle_id="cycle-c4d1-A", patient_id="pat-c4d1-A", status="active")
            cycle_b = cycle_repo.create(cycle_id="cycle-c4d1-B", patient_id="pat-c4d1-B", status="active")
            _seed_preparatory_cycle_context(session, cycle_id=cycle_a.cycle_id, seed_ledger=True)
            _seed_preparatory_cycle_context(session, cycle_id=cycle_b.cycle_id, seed_ledger=True)

            # Seed an active in-flight lock on Patient A's cycle at deputy_running
            now_dt = datetime.now(timezone.utc)
            lock_a = ModelReport(
                report_id=f"lock_primary_{cycle_a.cycle_id}"[:64],
                cycle_id=cycle_a.cycle_id,
                model="aegis-concurrency-guard",
                report_type=PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "lease_owner_id": "lease_primary_pat_A",
                    "consilium_type": "primary",
                    "patient_id": "pat-c4d1-A",
                    "cycle_id": cycle_a.cycle_id,
                    "idempotency_key": "idem-pat-A",
                    "stage": "deputy_running",
                    "completed_specialists": list(SYSTEM_KEYS),
                    "deputy_completed": False,
                    "chief_completed": False,
                    "acquired_at_utc": now_dt.isoformat(),
                    "renewed_at_utc": now_dt.isoformat(),
                    "expires_at_utc": (now_dt + timedelta(seconds=300)).isoformat(),
                },
                created_at=now_dt,
            )
            session.add(lock_a)
            session.commit()

            resp_a = client.get(
                "/api/v1/client/cascade/status",
                headers={"Authorization": f"Bearer {jwt_a}"},
            )
            assert resp_a.status_code == 200
            data_a = resp_a.json()
            _assert_zero_server_only_leakage(data_a)
            assert data_a["patient_id"] == "pat-c4d1-A"
            assert data_a["active_cycle_id"] == cycle_a.cycle_id
            assert data_a["is_primary_consilium_in_flight"] is True
            assert data_a["primary_consilium_status"] == "in_flight"
            assert data_a["primary_consilium_stage"] == "deputy_running"
            assert len(data_a["primary_consilium_completed_specialists"]) == 8
            assert data_a["primary_consilium_in_flight_idempotency_key"] == "idem-pat-A"

            resp_b = client.get(
                "/api/v1/client/cascade/status",
                headers={"Authorization": f"Bearer {jwt_b}"},
            )
            assert resp_b.status_code == 200
            data_b = resp_b.json()
            _assert_zero_server_only_leakage(data_b)
            assert data_b["patient_id"] == "pat-c4d1-B"
            assert data_b["active_cycle_id"] == cycle_b.cycle_id
            assert data_b["is_primary_consilium_in_flight"] is False
            assert data_b["primary_consilium_status"] == "idle"
            assert data_b["primary_consilium_stage"] == "idle"
            assert data_b["primary_consilium_completed_specialists"] == []
            assert data_b["primary_consilium_in_flight_idempotency_key"] is None
    finally:
        app.dependency_overrides.clear()
        session.close()
        eng.dispose()


# ==============================================================================
# 5 & 6. HTTP DISCONNECT CONTINUATION & REPEATED REQUEST DEDUPLICATION
# ==============================================================================


@pytest.mark.anyio
async def test_c4d1_05_06_http_disconnect_continues_in_background_and_repeated_request_protection(
    tmp_path, monkeypatch
):
    """
    Verifies:
    1. When a mobile client calls POST /api/v1/client/cascade/run-primary and the HTTP request
       disconnects (is cancelled) mid-flight after 2 specialists have completed, the server
       background task continues running on its own independent SQLAlchemy Session until completion.
    2. While the background task is running:
       - A repeated POST /run-primary with a DIFFERENT or missing Idempotency-Key returns 409 Conflict
         without starting a second 10-model cascade.
       - A repeated POST /run-primary with the SAME Idempotency-Key joins the running background task
         without starting a second 10-model cascade and returns 200 OK with X-Aegis-Idempotent-Replay: true.
    3. Reopening the app and polling GET /api/v1/client/cascade/status recovers the completed status,
       and subsequent POST /run-primary replays the persisted result with 0 new Gemini calls.
    """
    monkeypatch.setattr(settings, "api_secret", TEST_API_SECRET)
    monkeypatch.setattr(settings, "pairing_secret", TEST_PAIRING_SECRET)
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET)
    monkeypatch.setattr(settings, "jwt_issuer", "aegis-backend")
    monkeypatch.setattr(settings, "jwt_audience", "aegis-mobile-client")

    db_file = tmp_path / "test_c4d1_bg_disconnect.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    setup_session = SessionLocal()

    def _override_get_db():
        with SessionLocal() as req_session:
            yield req_session

    two_specialists_done = asyncio.Event()
    release_remaining_specialists = asyncio.Event()
    completed_spec_count = {"count": 0}
    recorded_calls: List[str] = []

    class DisconnectTestGateway(GeminiGateway):
        def __init__(self) -> None:
            super().__init__(api_key="mock-disconnect-key")

        async def generate_structured(
            self,
            prompt: str,
            response_schema: Any,
            model: str = GeminiModelRole.FLASH_LITE,
            temperature: float = 0.1,
        ) -> Any:
            if response_schema is SystemAgentOutput:
                sys_key = _extract_system_key_from_prompt(prompt)
                recorded_calls.append(f"specialist:{sys_key}")
                if sys_key in ("cvs", "nervous"):
                    completed_spec_count["count"] += 1
                    if completed_spec_count["count"] >= 2:
                        two_specialists_done.set()
                    return SystemAgentOutput.model_validate(_sample_system_agent_output(sys_key))
                await asyncio.wait_for(release_remaining_specialists.wait(), timeout=3.0)
                return SystemAgentOutput.model_validate(_sample_system_agent_output(sys_key))
            if response_schema is FlashMasterOutput:
                recorded_calls.append("deputy")
                return FlashMasterOutput.model_validate(_sample_flash_output())
            if response_schema is ProMasterOutput:
                recorded_calls.append("chief")
                return ProMasterOutput.model_validate(_sample_pro_output())
            raise AssertionError(f"Unexpected schema {response_schema}")

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: DisconnectTestGateway()

    try:
        with TestClient(app) as sync_client:
            _, jwt_token = _get_device_jwt_with_scopes(
                sync_client,
                setup_session,
                patient_id="pat-bg-disconnect",
                device_id="dev-bg-disconnect",
                raw_code="610001",
                scope="cascade:run cycle:read",
            )
            cycle_repo = MedicalCycleRepository(setup_session)
            cycle = cycle_repo.create(
                cycle_id="cycle-bg-disconnect-01",
                patient_id="pat-bg-disconnect",
                status="active",
            )
            _seed_preparatory_cycle_context(setup_session, cycle_id=cycle.cycle_id, seed_ledger=True)

        headers = {"Authorization": f"Bearer {jwt_token}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
        ) as async_client:
            # 1. Start POST /run-primary and simulate HTTP client disconnect after 2 specialists finish
            first_req_task = asyncio.create_task(
                async_client.post(
                    "/api/v1/client/cascade/run-primary",
                    headers={**headers, "Idempotency-Key": "idem-bg-run-01"},
                )
            )

            await asyncio.wait_for(two_specialists_done.wait(), timeout=3.0)
            # Poll until both completed specialists are visible in status
            for _ in range(40):
                st_resp = await async_client.get("/api/v1/client/cascade/status", headers=headers)
                st_data = st_resp.json()
                if len(st_data["primary_consilium_completed_specialists"]) >= 2:
                    break
                await asyncio.sleep(0.01)

            assert st_data["is_primary_consilium_in_flight"] is True
            assert st_data["primary_consilium_status"] == "in_flight"
            assert st_data["primary_consilium_stage"] == "specialists_running"
            assert set(st_data["primary_consilium_completed_specialists"]) == {
                "cvs",
                "nervous",
            }

            # Simulate HTTP drop by cancelling the client request task
            first_req_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first_req_task

            # Verify server background task is STILL alive and in-flight
            assert cycle.cycle_id in _ACTIVE_PRIMARY_CONSILIUM_TASKS
            bg_entry = _ACTIVE_PRIMARY_CONSILIUM_TASKS[cycle.cycle_id]
            assert not bg_entry.task.done()

            # 2. Repeated POST /run-primary with a DIFFERENT Idempotency-Key returns 409 Conflict
            conflict_resp = await async_client.post(
                "/api/v1/client/cascade/run-primary",
                headers={**headers, "Idempotency-Key": "idem-conflicting-key"},
            )
            assert conflict_resp.status_code == 409
            assert "currently in progress" in conflict_resp.json()["detail"]

            # 3. Repeated POST /run-primary with the SAME Idempotency-Key joins the active background task
            join_req_task = asyncio.create_task(
                async_client.post(
                    "/api/v1/client/cascade/run-primary",
                    headers={**headers, "Idempotency-Key": "idem-bg-run-01"},
                )
            )
            await asyncio.sleep(0.02)
            release_remaining_specialists.set()

            join_resp = await asyncio.wait_for(join_req_task, timeout=3.0)
            assert join_resp.status_code == 200
            assert join_resp.headers.get("x-aegis-idempotent-replay") == "true"
            assert join_resp.json()["cycle_id"] == cycle.cycle_id

            # Total Gemini calls across initial disconnected request + conflicting request + joined request = 10
            assert len(recorded_calls) == 10

            # 4. Reopen app -> GET /cascade/status shows completed
            final_status_resp = await async_client.get(
                "/api/v1/client/cascade/status", headers=headers
            )
            assert final_status_resp.status_code == 200
            final_st = final_status_resp.json()
            _assert_zero_server_only_leakage(final_st)
            assert final_st["is_primary_consilium_completed"] is True
            assert final_st["is_primary_consilium_in_flight"] is False
            assert final_st["primary_consilium_status"] == "completed"
            assert final_st["primary_consilium_stage"] == "completed"
            assert len(final_st["primary_consilium_completed_specialists"]) == 8
            assert final_st["primary_consilium_deputy_completed"] is True
            assert final_st["primary_consilium_chief_completed"] is True

            # 5. Post-completion replay makes 0 new Gemini calls
            replay_resp = await async_client.post(
                "/api/v1/client/cascade/run-primary",
                headers={**headers, "Idempotency-Key": "idem-bg-run-01"},
            )
            assert replay_resp.status_code == 200
            assert replay_resp.headers.get("x-aegis-idempotent-replay") == "true"
            assert len(recorded_calls) == 10
    finally:
        await shutdown_active_primary_consilium_tasks()
        app.dependency_overrides.clear()
        setup_session.close()
        eng.dispose()


# ==============================================================================
# 7, 8, 9. DURABLE FAILURE AFTER 3/8 SPECIALISTS, DEPUTY FAILURE, CHIEF QUALITY GATE
# ==============================================================================


@pytest.mark.anyio
async def test_c4d1_07_08_09_durable_failure_states_specialists_deputy_and_chief_quality_gate(
    tmp_path,
):
    """
    Verifies durable technical failure state (surviving after lock row deletion) for:
    1. Failure after 3/8 specialists complete -> status='failed', failed_stage='specialists_running',
       error_code='specialist_gateway_error', completed_specialists has exact 3 keys,
       deputy_completed=False, chief_completed=False, 0 partial reports in model_reports.
    2. Deputy failure -> status='failed', failed_stage='deputy_running',
       error_code='deputy_gateway_error', completed_specialists has all 8 keys,
       deputy_completed=False, chief_completed=False.
    3. Chief Quality Gate rejection -> status='failed', failed_stage='chief_running',
       error_code='chief_quality_gate_rejected', completed_specialists has all 8 keys,
       deputy_completed=True, chief_completed=False, 0 client_facing reports published.
    """
    db_file = tmp_path / "test_c4d1_failures.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    cycle_id = "cycle_c4d1_failures_01"
    with SessionLocal() as seed_db:
        _seed_preparatory_cycle_context(seed_db, cycle_id=cycle_id, seed_ledger=False)

    # --- Scenario 7: Failure after 3/8 specialists complete ---
    three_succeeded = {"cvs", "nervous", "respiratory"}
    three_done_event = asyncio.Event()
    done_counter = {"n": 0}

    class FailAfterThreeSpecialistsGateway(GeminiGateway):
        def __init__(self) -> None:
            super().__init__(api_key="mock-fail-3-specs")

        async def generate_structured(
            self,
            prompt: str,
            response_schema: Any,
            model: str = GeminiModelRole.FLASH_LITE,
            temperature: float = 0.1,
        ) -> Any:
            assert response_schema is SystemAgentOutput
            sys_key = _extract_system_key_from_prompt(prompt)
            if sys_key in three_succeeded:
                done_counter["n"] += 1
                if done_counter["n"] == 3:
                    three_done_event.set()
                return SystemAgentOutput.model_validate(_sample_system_agent_output(sys_key))
            await asyncio.wait_for(three_done_event.wait(), timeout=3.0)
            # Ensure the 3 successful specialists have updated progress before raising
            await asyncio.sleep(0.03)
            if sys_key == "gi_tract":
                raise GeminiGatewayError("Simulated specialist gateway timeout on gi_tract")
            await asyncio.sleep(2.0)
            return SystemAgentOutput.model_validate(_sample_system_agent_output(sys_key))

    with SessionLocal() as db1:
        svc1 = PrimaryConsiliumService(
            db=db1,
            gateway=FailAfterThreeSpecialistsGateway(),
        )
        with pytest.raises(GeminiGatewayError):
            await asyncio.wait_for(
                svc1.run_primary_consilium(
                    cycle_id=cycle_id,
                    idempotency_key="idem-fail-3-specs",
                ),
                timeout=3.0,
            )

    with SessionLocal() as check_db:
        # Lock row must be deleted
        assert (
            check_db.query(ModelReport)
            .filter(ModelReport.report_id == f"lock_primary_{cycle_id}")
            .first()
            is None
        )
        # Zero partial reports in model_reports
        rep_repo = ModelReportRepository(check_db)
        assert rep_repo.list_client_facing(cycle_id=cycle_id) == []
        assert {r.report_type for r in rep_repo.list_server_only(cycle_id=cycle_id)} == {
            PREPARATORY_ANAMNESIS_REPORT_TYPE,
            PREPARATORY_OCR_REPORT_TYPE,
            PREPARATORY_ECG_REPORT_TYPE,
        }
        st1 = PrimaryConsiliumService(db=check_db).get_primary_consilium_runtime_status(cycle_id)
        _assert_zero_server_only_leakage(st1)
        assert st1["is_primary_consilium_in_flight"] is False
        assert st1["primary_consilium_status"] == "failed"
        assert st1["primary_consilium_stage"] == "failed"
        assert st1["primary_consilium_failed_stage"] == "specialists_running"
        assert st1["primary_consilium_error_code"] == "specialist_gateway_error"
        assert set(st1["primary_consilium_completed_specialists"]) == three_succeeded
        assert st1["primary_consilium_deputy_completed"] is False
        assert st1["primary_consilium_chief_completed"] is False
        assert st1["primary_consilium_last_idempotency_key"] == "idem-fail-3-specs"

    # --- Scenario 8: Deputy Failure ---
    recorded_deputy_fail: List[Dict[str, Any]] = []
    gw_deputy_fail = _build_consilium_mock_gateway(
        recorded_deputy_fail,
        fail_on_call_index=8,  # Call indices 0..7 are 8 specialists; index 8 is Deputy
    )
    with SessionLocal() as db2:
        svc2 = PrimaryConsiliumService(db=db2, gateway=gw_deputy_fail)
        with pytest.raises(GeminiGatewayError):
            await svc2.run_primary_consilium(
                cycle_id=cycle_id,
                idempotency_key="idem-fail-deputy",
            )

    with SessionLocal() as check_db2:
        st2 = PrimaryConsiliumService(db=check_db2).get_primary_consilium_runtime_status(cycle_id)
        _assert_zero_server_only_leakage(st2)
        assert st2["is_primary_consilium_in_flight"] is False
        assert st2["primary_consilium_status"] == "failed"
        assert st2["primary_consilium_stage"] == "failed"
        assert st2["primary_consilium_failed_stage"] == "deputy_running"
        assert st2["primary_consilium_error_code"] == "deputy_gateway_error"
        assert set(st2["primary_consilium_completed_specialists"]) == set(SYSTEM_KEYS)
        assert st2["primary_consilium_deputy_completed"] is False
        assert st2["primary_consilium_chief_completed"] is False
        assert st2["primary_consilium_last_idempotency_key"] == "idem-fail-deputy"

    # --- Scenario 9: Chief Quality Gate Rejection ---
    recorded_qg_fail: List[Dict[str, Any]] = []
    pro_rejected = _sample_pro_output(
        approved=False,
        rejection_reason="Quality Gate rejection: unsupported clinical claim in draft",
    )
    gw_qg_fail = _build_consilium_mock_gateway(recorded_qg_fail, pro_override=pro_rejected)
    with SessionLocal() as db3:
        svc3 = PrimaryConsiliumService(db=db3, gateway=gw_qg_fail)
        with pytest.raises( Exception ):
            await svc3.run_primary_consilium(
                cycle_id=cycle_id,
                idempotency_key="idem-fail-chief-qg",
            )

    with SessionLocal() as check_db3:
        rep_repo3 = ModelReportRepository(check_db3)
        assert rep_repo3.list_client_facing(cycle_id=cycle_id) == []
        st3 = PrimaryConsiliumService(db=check_db3).get_primary_consilium_runtime_status(cycle_id)
        _assert_zero_server_only_leakage(st3)
        assert st3["is_primary_consilium_in_flight"] is False
        assert st3["primary_consilium_status"] == "failed"
        assert st3["primary_consilium_stage"] == "failed"
        assert st3["primary_consilium_failed_stage"] == "chief_running"
        assert st3["primary_consilium_error_code"] == "chief_quality_gate_rejected"
        assert set(st3["primary_consilium_completed_specialists"]) == set(SYSTEM_KEYS)
        assert st3["primary_consilium_deputy_completed"] is True
        assert st3["primary_consilium_chief_completed"] is False
        assert st3["primary_consilium_last_idempotency_key"] == "idem-fail-chief-qg"

    eng.dispose()


# ==============================================================================
# 10. BACKEND RESTART / STALE LEASE -> INTERRUPTED & SAFE SHUTDOWN LEASE PRESERVATION
# ==============================================================================


@pytest.mark.anyio
async def test_c4d1_10_restart_stale_lease_interrupted_and_safe_shutdown_preserves_other_leases(
    tmp_path,
):
    """
    Verifies:
    1. When a worker crashes or restarts leaving a stale expired lease in SQLite,
       querying status cleans up the expired lock and transitions durable state to
       `interrupted` (`error_code='execution_interrupted_or_expired'`), preserving
       the stage and completed specialists from before the interruption.
       It NEVER falsely reports `completed`.
    2. When `shutdown_active_primary_consilium_tasks()` runs on server shutdown,
       it cancels in-process background tasks (transitioning their cycle to `interrupted`
       and releasing their own lease), while NEVER deleting active leases owned by
       other worker processes.
    """
    db_file = tmp_path / "test_c4d1_restart_interrupted.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    clock = {"now": datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)}
    cycle_stale = "cycle_c4d1_stale_expired"
    cycle_other_worker = "cycle_c4d1_other_worker_active"

    with SessionLocal() as seed_db:
        _seed_preparatory_cycle_context(seed_db, cycle_id=cycle_stale, seed_ledger=True)
        _seed_preparatory_cycle_context(seed_db, cycle_id=cycle_other_worker, seed_ledger=True)

        # 1. Insert an expired lock on cycle_stale (expired 60s ago at stage='chief_running')
        expired_at = clock["now"] - timedelta(seconds=60)
        acquired_at = clock["now"] - timedelta(seconds=360)
        stale_lock_content = {
            "lease_owner_id": "lease_primary_crashed_worker_01",
            "consilium_type": "primary",
            "patient_id": "pat-stale-01",
            "cycle_id": cycle_stale,
            "consilium_mode": "initial",
            "idempotency_key": "idem-stale-crashed",
            "stage": "chief_running",
            "completed_specialists": list(SYSTEM_KEYS),
            "deputy_completed": True,
            "chief_completed": False,
            "acquired_at_utc": acquired_at.isoformat(),
            "renewed_at_utc": expired_at.isoformat(),
            "expires_at_utc": expired_at.isoformat(),
            "renewal_count": 3,
        }
        seed_db.add(
            ModelReport(
                report_id=f"lock_consilium_coord_{cycle_stale}"[:64],
                cycle_id=cycle_stale,
                model="aegis-concurrency-guard",
                report_type=CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=dict(stale_lock_content),
                created_at=acquired_at,
            )
        )
        seed_db.add(
            ModelReport(
                report_id=f"lock_primary_{cycle_stale}"[:64],
                cycle_id=cycle_stale,
                model="aegis-concurrency-guard",
                report_type=PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=dict(stale_lock_content),
                created_at=acquired_at,
            )
        )

        # 2. Insert an ACTIVE lock on cycle_other_worker owned by another process
        active_expires = clock["now"] + timedelta(seconds=240)
        other_worker_content = {
            "lease_owner_id": "lease_primary_external_process_777",
            "consilium_type": "primary",
            "patient_id": "pat-other-777",
            "cycle_id": cycle_other_worker,
            "consilium_mode": "initial",
            "idempotency_key": "idem-other-777",
            "stage": "specialists_running",
            "completed_specialists": ["cvs"],
            "deputy_completed": False,
            "chief_completed": False,
            "acquired_at_utc": clock["now"].isoformat(),
            "renewed_at_utc": clock["now"].isoformat(),
            "expires_at_utc": active_expires.isoformat(),
            "renewal_count": 1,
        }
        seed_db.add(
            ModelReport(
                report_id=f"lock_primary_{cycle_other_worker}"[:64],
                cycle_id=cycle_other_worker,
                model="aegis-concurrency-guard",
                report_type=PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content=dict(other_worker_content),
                created_at=clock["now"],
            )
        )
        seed_db.commit()

    # Dispose and recreate engine to simulate a fresh Backend process after restart
    eng.dispose()
    eng2 = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SessionLocal2 = sessionmaker(autocommit=False, autoflush=False, bind=eng2)

    try:
        with SessionLocal2() as post_restart_db:
            svc = PrimaryConsiliumService(
                db=post_restart_db,
                now_provider=lambda: clock["now"],
            )
            assert svc.is_primary_consilium_completed(cycle_stale) is False
            st_interrupted = svc.get_primary_consilium_runtime_status(cycle_stale)
            _assert_zero_server_only_leakage(st_interrupted)
            assert st_interrupted["is_primary_consilium_in_flight"] is False
            assert st_interrupted["primary_consilium_status"] == "interrupted"
            assert st_interrupted["primary_consilium_stage"] == "interrupted"
            assert st_interrupted["primary_consilium_failed_stage"] == "chief_running"
            assert st_interrupted["primary_consilium_error_code"] == "execution_interrupted_or_expired"
            assert set(st_interrupted["primary_consilium_completed_specialists"]) == set(SYSTEM_KEYS)
            assert st_interrupted["primary_consilium_deputy_completed"] is True
            assert st_interrupted["primary_consilium_chief_completed"] is False
            assert st_interrupted["primary_consilium_last_idempotency_key"] == "idem-stale-crashed"

            # Run shutdown hook while an in-process background task is actively executing on cycle_in_proc_shutdown
            # and verify:
            # (a) cycle_in_proc_shutdown is cancelled cleanly, releases its own lease, and records status='interrupted'
            # (b) other worker's active lease on cycle_other_worker is untouched
            cycle_in_proc = "cycle_c4d1_in_proc_shutdown"
            _seed_preparatory_cycle_context(post_restart_db, cycle_id=cycle_in_proc, seed_ledger=True)
            in_proc_started = asyncio.Event()
            in_proc_hold = asyncio.Event()

            class HoldSpecialistsGateway(GeminiGateway):
                def __init__(self) -> None:
                    super().__init__(api_key="mock-shutdown-hold")

                async def generate_structured(
                    self,
                    prompt: str,
                    response_schema: Any,
                    model: str = GeminiModelRole.FLASH_LITE,
                    temperature: float = 0.1,
                ) -> Any:
                    in_proc_started.set()
                    await in_proc_hold.wait()
                    return SystemAgentOutput.model_validate(_sample_system_agent_output("cvs"))

            async def _in_proc_runner():
                with SessionLocal2() as bg_sess:
                    bg_svc = PrimaryConsiliumService(
                        db=bg_sess,
                        gateway=HoldSpecialistsGateway(),
                        now_provider=lambda: clock["now"],
                    )
                    return await bg_svc.run_primary_consilium(
                        cycle_id=cycle_in_proc,
                        idempotency_key="idem-in-proc-shutdown",
                    )

            from app.routers.client_cascade import _PrimaryBackgroundTaskEntry

            in_proc_task = asyncio.create_task(_in_proc_runner())
            _ACTIVE_PRIMARY_CONSILIUM_TASKS[cycle_in_proc] = _PrimaryBackgroundTaskEntry(
                cycle_id=cycle_in_proc,
                patient_id="pat-in-proc",
                idempotency_key="idem-in-proc-shutdown",
                task=in_proc_task,
            )
            await asyncio.wait_for(in_proc_started.wait(), timeout=3.0)

            await shutdown_active_primary_consilium_tasks()

            st_in_proc = svc.get_primary_consilium_runtime_status(cycle_in_proc)
            assert st_in_proc["is_primary_consilium_in_flight"] is False
            assert st_in_proc["primary_consilium_status"] == "interrupted"
            assert st_in_proc["primary_consilium_stage"] == "interrupted"
            assert st_in_proc["primary_consilium_failed_stage"] == "specialists_running"
            assert st_in_proc["primary_consilium_error_code"] == "execution_interrupted_or_shutdown"

            st_other = svc.get_primary_consilium_runtime_status(cycle_other_worker)
            assert st_other["is_primary_consilium_in_flight"] is True
            assert st_other["primary_consilium_status"] == "in_flight"
            assert st_other["primary_consilium_stage"] == "specialists_running"
            assert st_other["primary_consilium_completed_specialists"] == ["cvs"]

            # Recovery retry on cycle_stale succeeds cleanly and transitions interrupted -> completed
            recorded_recovery_calls: List[Dict[str, Any]] = []
            svc_retry = PrimaryConsiliumService(
                db=post_restart_db,
                gateway=_build_consilium_mock_gateway(recorded_recovery_calls),
                now_provider=lambda: clock["now"],
            )
            recovered_res = await svc_retry.run_primary_consilium(
                cycle_id=cycle_stale,
                idempotency_key="idem-stale-retry-02",
            )
            assert recovered_res.cycle_id == cycle_stale
            assert len(recorded_recovery_calls) == 10
            st_recovered = svc_retry.get_primary_consilium_runtime_status(cycle_stale)
            assert st_recovered["primary_consilium_status"] == "completed"
            assert st_recovered["primary_consilium_stage"] == "completed"
            assert st_recovered["primary_consilium_error_code"] is None
    finally:
        eng2.dispose()


# ==============================================================================
# 11 & 12. NEO REASSESSMENT TWO-PHASE (run-primary -> prepared -> activate-neo -> activated)
# ==============================================================================


def test_c4d1_11_12_neo_reassessment_two_phase_prepared_to_activated_zero_duplicate_calls(
    tmp_path, monkeypatch
):
    """
    Verifies Section 5 & Section 7 (11, 12):
    - Two-phase Neo Reassessment lifecycle:
      `run-primary -> prepared -> activate-neo -> activated`.
    - `prepared` is NOT equal to `completed` (`is_primary_consilium_completed == False`,
      `primary_consilium_status == 'prepared'`, `reassessment_status == 'prepared'`).
    - Repeating `POST /run-primary` while `prepared` recovers the prepared reports
      with 0 additional Gemini calls.
    - Calling `POST /activate-neo` activates the Neo cycle (`reassessment_status == 'activated'`,
      `is_primary_consilium_completed == True`, `primary_consilium_status == 'completed'`)
      without re-running the 8 specialists, Deputy, or Chief (exact 10 consilium calls total).
    """
    monkeypatch.setattr(settings, "api_secret", TEST_API_SECRET)
    monkeypatch.setattr(settings, "pairing_secret", TEST_PAIRING_SECRET)
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET)
    monkeypatch.setattr(settings, "jwt_issuer", "aegis-backend")
    monkeypatch.setattr(settings, "jwt_audience", "aegis-mobile-client")

    db_file = tmp_path / "test_c4d1_neo_two_phase.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = SessionLocal()

    def _override_get_db():
        with SessionLocal() as req_session:
            yield req_session

    consilium_calls: List[str] = []

    class NeoMockGateway(GeminiGateway):
        def __init__(self) -> None:
            super().__init__(api_key="mock-neo-c4d1-key")

        async def generate_structured(
            self,
            prompt: str,
            response_schema: Any,
            model: str = GeminiModelRole.FLASH_LITE,
            temperature: float = 0.1,
        ) -> Any:
            if response_schema is NeoSystemAgentOutput:
                sys_key = _extract_system_key_from_prompt(prompt)
                consilium_calls.append(f"neo_specialist:{sys_key}")
                return NeoSystemAgentOutput.model_validate(_sample_neo_specialist_output(sys_key))
            if response_schema is NeoFlashMasterOutput:
                consilium_calls.append("neo_deputy")
                return NeoFlashMasterOutput.model_validate(_sample_neo_flash_output())
            if response_schema is NeoProMasterOutput:
                consilium_calls.append("neo_chief")
                return NeoProMasterOutput.model_validate(_sample_neo_pro_output())
            raise AssertionError(f"Unexpected consilium schema {response_schema}")

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: NeoMockGateway()

    try:
        with TestClient(app) as client:
            _cycle_1_id, cycle_2_id = _seed_neo_cycle_setup(
                session,
                patient_id="patient_neo_8b2b",
            )
            _, jwt_token = _get_device_jwt_with_scopes(
                client,
                session,
                patient_id="patient_neo_8b2b",
                device_id="dev-neo-c4d1",
                raw_code="710001",
                scope="cascade:run cycle:read",
            )
            headers = {"Authorization": f"Bearer {jwt_token}"}

            # 1. Status before run-primary: pending_reassessment, idle
            st_before = client.get("/api/v1/client/cascade/status", headers=headers).json()
            _assert_zero_server_only_leakage(st_before)
            assert st_before["active_cycle_id"] == cycle_2_id
            assert st_before["is_neo_reassessment"] is True
            assert st_before["reassessment_status"] == "pending_reassessment"
            assert st_before["is_primary_consilium_completed"] is False
            assert st_before["primary_consilium_status"] == "idle"
            assert st_before["primary_consilium_stage"] == "idle"

            # 2. Run Primary Consilium for Neo cycle -> transitions to prepared (10 calls)
            run_resp = client.post(
                "/api/v1/client/cascade/run-primary",
                headers={**headers, "Idempotency-Key": "idem-neo-c4d1-01"},
            )
            assert run_resp.status_code == 200
            assert run_resp.json()["mode"] == ConsiliumMode.NEO_REASSESSMENT.value
            assert len(consilium_calls) == 10

            # 3. Verify status in prepared phase: prepared != completed!
            st_prepared = client.get("/api/v1/client/cascade/status", headers=headers).json()
            _assert_zero_server_only_leakage(st_prepared)
            assert st_prepared["is_neo_reassessment"] is True
            assert st_prepared["reassessment_status"] == "prepared"
            assert st_prepared["is_primary_consilium_completed"] is False
            assert st_prepared["is_primary_consilium_in_flight"] is False
            assert st_prepared["primary_consilium_status"] == "prepared"
            assert st_prepared["primary_consilium_stage"] == "prepared"
            assert set(st_prepared["primary_consilium_completed_specialists"]) == set(SYSTEM_KEYS)
            assert st_prepared["primary_consilium_deputy_completed"] is True
            assert st_prepared["primary_consilium_chief_completed"] is True
            assert st_prepared["primary_consilium_last_idempotency_key"] == "idem-neo-c4d1-01"

            # 4. Recovery call to POST /run-primary while prepared makes 0 new model calls
            replay_resp = client.post(
                "/api/v1/client/cascade/run-primary",
                headers={**headers, "Idempotency-Key": "idem-neo-c4d1-01"},
            )
            assert replay_resp.status_code == 200
            assert replay_resp.headers.get("x-aegis-idempotent-replay") == "true"
            assert len(consilium_calls) == 10

            # 5. Activate Neo via POST /activate-neo -> transitions prepared -> activated with 0 consilium calls
            act_resp = client.post(
                "/api/v1/client/cascade/activate-neo",
                headers={**headers, "Idempotency-Key": "idem-neo-act-01"},
                json={"cycle_id": cycle_2_id},
            )
            assert act_resp.status_code == 200
            assert act_resp.json()["status"] == "active"
            assert len(consilium_calls) == 10

            # 6. Status after activation: completed & activated
            st_activated = client.get("/api/v1/client/cascade/status", headers=headers).json()
            _assert_zero_server_only_leakage(st_activated)
            assert st_activated["is_neo_reassessment"] is True
            assert st_activated["reassessment_status"] == "activated"
            assert st_activated["active_cycle_status"] == "active"
            assert st_activated["is_primary_consilium_completed"] is True
            assert st_activated["is_primary_consilium_in_flight"] is False
            assert st_activated["primary_consilium_status"] == "completed"
            assert st_activated["primary_consilium_stage"] == "completed"
            assert set(st_activated["primary_consilium_completed_specialists"]) == set(SYSTEM_KEYS)
            assert st_activated["primary_consilium_deputy_completed"] is True
            assert st_activated["primary_consilium_chief_completed"] is True
    finally:
        app.dependency_overrides.clear()
        session.close()
        eng.dispose()
