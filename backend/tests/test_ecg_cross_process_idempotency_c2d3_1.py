from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Dict, List, Optional

from cryptography.fernet import Fernet
from fastapi import UploadFile
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event, text as sql_text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.pairing_repository import PairingRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_cascade import get_gemini_gateway, get_server_now_provider
from app.schemas.consilium import VisionEcgModelOutput
from app.security.orm_encryption import (
    NON_MEDICAL_LOCK_REPORT_TYPES,
    register_orm_encryption,
    reset_encryption_service_cache,
)
from app.services.ecg_vision_service import (
    ECG_VISION_IN_FLIGHT_LOCK_REPORT_TYPE,
    EcgIdempotencyKeyConflictError,
    EcgVisionInFlightError,
    EcgVisionService,
)
from app.services.gemini_gateway import GeminiGatewayError
from app.services.neo_cycle_service import NeoCycleService
from app.services.primary_consilium_service import PREPARATORY_ECG_REPORT_TYPE


def _create_jpeg_bytes(seed_byte: int = 0x11, payload_len: int = 512) -> bytes:
    header = bytes([
        0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46,
        0x49, 0x46, 0x00, 0x01, 0x01, 0x01, 0x00, 0x60,
        0x00, 0x60, 0x00, 0x00,
    ])
    body = bytes([(seed_byte + i) % 251 for i in range(payload_len)])
    footer = bytes([0xFF, 0xD9])
    return header + body + footer


def _sample_ecg_output(
    *,
    summary: str = "Sinus rhythm at 72 bpm, normal intervals.",
    hr: int = 72,
    quality: str = "good",
) -> VisionEcgModelOutput:
    return VisionEcgModelOutput(
        is_ecg_image=True,
        ecg_summary=summary,
        recording_type="single_lead_smartwatch",
        recording_quality=quality,
        lead_name="Lead I",
        heart_rate_bpm=hr,
        rhythm_type="Sinus rhythm",
        rhythm_regularity="Regular",
        pr_interval_ms=160,
        qrs_duration_ms=88,
        qt_interval_ms=380,
        qtc_interval_ms=405,
        electrical_axis=None,
        st_segment_findings="Isoelectric ST segment",
        t_wave_findings="Normal upright T waves",
        limitations=["Single-lead smartwatch recording"],
        uncertainties=[],
        potential_urgent_warning=None,
        raw_unresolved_metrics=[],
    )


class _ControllableEcgGateway:
    vision_model = "gemini-3.8-flash"

    def __init__(
        self,
        *,
        delay_sec: float = 0.0,
        fail: bool = False,
        gate_event: Optional[asyncio.Event] = None,
        entered_event: Optional[asyncio.Event] = None,
        output: Optional[VisionEcgModelOutput] = None,
    ) -> None:
        self.delay_sec = delay_sec
        self.fail = fail
        self.gate_event = gate_event
        self.entered_event = entered_event
        self.output = output or _sample_ecg_output()
        self.calls = 0

    def resolve_model_name(self, _role: Any) -> str:
        return self.vision_model

    async def generate_structured(self, **_kwargs: Any) -> VisionEcgModelOutput:
        self.calls += 1
        if self.entered_event is not None:
            self.entered_event.set()
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.fail:
            raise GeminiGatewayError("Simulated Gemini Vision ECG failure")
        return self.output


@pytest.fixture(scope="function")
def c2d3_1_env(tmp_path: Path):
    orig_jwt = settings.jwt_secret
    orig_pair = settings.pairing_secret
    orig_api = settings.api_secret
    settings.jwt_secret = "test_c2d3_1_jwt_signing_secret_at_least_16_chars!"
    settings.pairing_secret = "test_c2d3_1_pairing_secret_deterministic_12345!"
    settings.api_secret = "test_c2d3_1_admin_api_secret_12345!"

    db_file = tmp_path / "test_c2d3_1_ecg_idempotency.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 15},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    def _override_get_db():
        with SessionLocal() as s:
            yield s

    clock = {"now": datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)}
    gateway_holder = {"gw": _ControllableEcgGateway()}

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gateway_holder["gw"]
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: clock["now"])

    orig_engine = getattr(app.state, "engine", None)
    orig_backup = getattr(app.state, "backup_dir", None)

    db_sess = SessionLocal()
    try:
        with TestClient(app) as tc:
            app.state.engine = eng
            app.state.backup_dir = tmp_path / "backups"
            yield {
                "client": tc,
                "db": db_sess,
                "engine": eng,
                "SessionLocal": SessionLocal,
                "clock": clock,
                "gateway_holder": gateway_holder,
            }
    finally:
        app.dependency_overrides.clear()
        app.state.engine = orig_engine
        if orig_backup is not None:
            app.state.backup_dir = orig_backup
        elif hasattr(app.state, "backup_dir"):
            delattr(app.state, "backup_dir")
        db_sess.close()
        eng.dispose()
        settings.jwt_secret = orig_jwt
        settings.pairing_secret = orig_pair
        settings.api_secret = orig_api


def _pair_patient(
    client: TestClient,
    db: Session,
    *,
    patient_id: str,
    device_id: str,
    code: str,
) -> Dict[str, str]:
    PatientRepository(db).create(patient_id=patient_id, status="active")
    PairingRepository(db).create_code(patient_id=patient_id, raw_code_override=code)
    db.commit()
    resp = client.post(
        "/api/v1/auth/pair",
        json={
            "pairing_code": code,
            "device_name": f"Device {device_id}",
            "platform": "android",
            "device_id": device_id,
        },
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ==============================================================================
# 1. 10 CONCURRENT POSTS OF ONE ECG (WITHOUT PRE-EXISTING CYCLE_ID)
# ==============================================================================

@pytest.mark.anyio
async def test_01_10_concurrent_posts_of_same_ecg_single_ai_call(c2d3_1_env):
    env = c2d3_1_env
    headers = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_ecg_10x",
        device_id="dev_ecg_10x",
        code="730001",
    )

    gw = _ControllableEcgGateway(delay_sec=0.06)
    env["gateway_holder"]["gw"] = gw
    ecg_bytes = _create_jpeg_bytes(seed_byte=0x21)
    expected_hash = hashlib.sha256(ecg_bytes).hexdigest()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        responses = await asyncio.gather(
            *[
                ac.post(
                    "/api/v1/client/cascade/intake/ecg",
                    headers={**headers, "Idempotency-Key": "idem_ecg_10x_01"},
                    files={"file": ("ecg_10x.jpg", io.BytesIO(ecg_bytes), "image/jpeg")},
                )
                for _ in range(10)
            ]
        )

    status_codes = [r.status_code for r in responses]
    assert status_codes.count(200) >= 1
    assert 409 in status_codes
    assert set(status_codes).issubset({200, 409})
    # Crucially: Gemini Vision was invoked STRICTLY ONCE across all 10 concurrent requests!
    assert gw.calls == 1

    for r in responses:
        if r.status_code == 409:
            body = r.json()
            assert body["detail"]["code"] == "ecg_in_flight"
            assert body["detail"]["in_flight"] is True
            assert body["detail"]["same_image"] is True
            assert body["detail"]["in_flight_image_hash"] == expected_hash
            assert r.headers.get("Retry-After") == "3"
            assert r.headers.get("X-Aegis-Error-Code") == "ecg_in_flight"
        elif r.status_code == 200:
            body = r.json()
            assert body["intake_version"] == 1
            assert body["image_hash"] == expected_hash
            assert body["idempotency_key"] == "idem_ecg_10x_01"

    env["db"].expire_all()
    cycles = MedicalCycleRepository(env["db"]).list_by_patient("pat_ecg_10x")
    assert len(cycles) == 1
    cycle_id = cycles[0].cycle_id

    rep_repo = ModelReportRepository(env["db"])
    ecg_reps = rep_repo.list_server_only(cycle_id=cycle_id, report_type=PREPARATORY_ECG_REPORT_TYPE)
    lock_reps = rep_repo.list_server_only(
        cycle_id=cycle_id, report_type=ECG_VISION_IN_FLIGHT_LOCK_REPORT_TYPE
    )
    assert len(ecg_reps) == 1
    assert len(lock_reps) == 0


# ==============================================================================
# 2. TWO SEPARATE OS PROCESSES WITH ONE SHARED SQLITE DB
# ==============================================================================

def test_02_two_separate_os_processes_shared_sqlite_db_single_ai_call(tmp_path: Path):
    db_path = tmp_path / "c2d3_1_multiprocess_ecg.db"
    calls_dir = tmp_path / "gemini_calls"
    ready_dir = tmp_path / "ready_barrier"
    calls_dir.mkdir(parents=True, exist_ok=True)
    ready_dir.mkdir(parents=True, exist_ok=True)

    patient_id = "pat_ecg_mp_os"
    cycle_id = "cycle_ecg_mp_os"

    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15.0},
    )

    @event.listens_for(engine, "connect")
    def _set_pragma(dbapi_conn, _):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    with SessionFactory() as seed_db:
        seed_db.add(Patient(patient_id=patient_id, status="active"))
        seed_db.add(MedicalCycle(cycle_id=cycle_id, patient_id=patient_id, status="active"))
        seed_db.commit()
    engine.dispose()

    worker_script = tmp_path / "ecg_mp_worker.py"
    worker_script.write_text(
        """
import asyncio
import io
import json
from pathlib import Path
import sys
import time
from fastapi import UploadFile
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.schemas.consilium import VisionEcgModelOutput
from app.services.ecg_vision_service import EcgVisionInFlightError, EcgVisionService

db_path = Path(sys.argv[1])
calls_dir = Path(sys.argv[2])
ready_dir = Path(sys.argv[3])
proc_name = sys.argv[4]
cycle_id = sys.argv[5]
idem_key = sys.argv[6]

engine = create_engine(
    f"sqlite:///{db_path}",
    connect_args={"check_same_thread": False, "timeout": 15.0},
)

@event.listens_for(engine, "connect")
def _set_pragma(dbapi_conn, _):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA busy_timeout=15000")
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

class SubprocessMockGateway:
    def resolve_model_name(self, _role):
        return "gemini-3.8-flash"

    async def generate_structured(self, **_kwargs):
        marker = calls_dir / f"call_{proc_name}_{time.time_ns()}.txt"
        marker.write_text(proc_name, encoding="utf-8")
        await asyncio.sleep(0.35)
        return VisionEcgModelOutput(
            is_ecg_image=True,
            ecg_summary="Multi-process ECG synthesis",
            recording_type="single_lead_smartwatch",
            recording_quality="good",
            lead_name="Lead I",
            heart_rate_bpm=70,
            rhythm_type="Sinus",
            rhythm_regularity="Regular",
            pr_interval_ms=155,
            qrs_duration_ms=86,
            qt_interval_ms=375,
            qtc_interval_ms=398,
            electrical_axis=None,
            st_segment_findings="Isoelectric",
            t_wave_findings="Normal",
            limitations=[],
            uncertainties=[],
            potential_urgent_warning=None,
            raw_unresolved_metrics=[],
        )

async def main():
    (ready_dir / f"{proc_name}.ready").write_text("1", encoding="utf-8")
    deadline = time.time() + 10.0
    while len(list(ready_dir.glob("*.ready"))) < 2 and time.time() < deadline:
        await asyncio.sleep(0.01)

    jpeg = bytes([
        0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46,
        0x49, 0x46, 0x00, 0x01, 0x01, 0x01, 0x00, 0x60,
        0x00, 0x60, 0x00, 0x00, 0x42, 0x43, 0xFF, 0xD9,
    ])
    with SessionLocal() as db:
        svc = EcgVisionService(db=db, gateway=SubprocessMockGateway(), lock_registry={})
        uf = UploadFile(filename="mp_ecg.jpg", file=io.BytesIO(jpeg))
        try:
            res = await svc.process_ecg_image(
                cycle_id=cycle_id,
                file=uf,
                idempotency_key=idem_key,
            )
            print(json.dumps({
                "outcome": "completed",
                "version": res.intake_version,
                "image_hash": res.image_hash,
                "replay": res.idempotent_replay,
            }))
        except EcgVisionInFlightError as exc:
            print(json.dumps({
                "outcome": "in_flight_409",
                "code": exc.code,
                "same_image": exc.same_image,
            }))

try:
    asyncio.run(main())
finally:
    engine.dispose()
""",
        encoding="utf-8",
    )

    backend_root = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ)
    env["PYTHONPATH"] = backend_root

    p1 = subprocess.Popen(
        [
            sys.executable,
            str(worker_script),
            str(db_path),
            str(calls_dir),
            str(ready_dir),
            "proc_1",
            cycle_id,
            "idem_mp_ecg_001",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )
    p2 = subprocess.Popen(
        [
            sys.executable,
            str(worker_script),
            str(db_path),
            str(calls_dir),
            str(ready_dir),
            "proc_2",
            cycle_id,
            "idem_mp_ecg_001",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
    )

    out1, err1 = p1.communicate(timeout=20.0)
    out2, err2 = p2.communicate(timeout=20.0)

    assert p1.returncode == 0, f"proc_1 failed: {err1}"
    assert p2.returncode == 0, f"proc_2 failed: {err2}"

    d1 = json.loads(out1.strip().splitlines()[-1])
    d2 = json.loads(out2.strip().splitlines()[-1])

    # Strictly ONE Gemini Vision call across both OS processes (was 2 before C2-D3.1 fix!)
    call_markers = list(calls_dir.glob("call_*.txt"))
    assert len(call_markers) == 1, f"Expected 1 Gemini call across 2 OS processes, got {len(call_markers)}"

    outcomes = {d1["outcome"], d2["outcome"]}
    assert "completed" in outcomes
    assert outcomes.issubset({"completed", "in_flight_409"})

    v_engine = create_engine(f"sqlite:///{db_path}")
    VSession = sessionmaker(bind=v_engine)
    try:
        with VSession() as vdb:
            rep_repo = ModelReportRepository(vdb)
            ecg_reps = rep_repo.list_server_only(cycle_id=cycle_id, report_type=PREPARATORY_ECG_REPORT_TYPE)
            lock_reps = rep_repo.list_server_only(
                cycle_id=cycle_id, report_type=ECG_VISION_IN_FLIGHT_LOCK_REPORT_TYPE
            )
            assert len(ecg_reps) == 1
            assert ecg_reps[0].version == 1
            assert len(lock_reps) == 0
    finally:
        v_engine.dispose()


# ==============================================================================
# 3, 4, 5, 11: RETRY DURING GENERATION (409), CLIENT TIMEOUT RECOVERY,
#              SPECIFIC DOCUMENT STATUS, AND REPLAY AFTER COMMIT (0 NEW AI CALLS)
# ==============================================================================

@pytest.mark.anyio
async def test_03_04_05_11_in_flight_409_timeout_status_specific_document_and_replay(c2d3_1_env):
    env = c2d3_1_env
    headers = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_ecg_flow",
        device_id="dev_ecg_flow",
        code="730003",
    )

    entered = asyncio.Event()
    release_gate = asyncio.Event()
    gw = _ControllableEcgGateway(gate_event=release_gate, entered_event=entered)
    env["gateway_holder"]["gw"] = gw

    ecg_bytes_1 = _create_jpeg_bytes(seed_byte=0x33)
    expected_hash_1 = hashlib.sha256(ecg_bytes_1).hexdigest()
    ecg_bytes_other = _create_jpeg_bytes(seed_byte=0x77)
    other_hash = hashlib.sha256(ecg_bytes_other).hexdigest()

    s1 = env["SessionLocal"]()
    s2 = env["SessionLocal"]()
    try:
        cycle, _ = MedicalCycleRepository(s1).get_or_create_active_for_patient("pat_ecg_flow")
        cycle_id = cycle.cycle_id

        w1 = EcgVisionService(
            db=s1,
            gateway=gw,
            now_provider=lambda: env["clock"]["now"],
            lock_registry={},
        )
        w2 = EcgVisionService(
            db=s2,
            gateway=gw,
            now_provider=lambda: env["clock"]["now"],
            lock_registry={},
        )

        uf1 = UploadFile(filename="ecg_flow_1.jpg", file=io.BytesIO(ecg_bytes_1))
        w1_task = asyncio.create_task(
            w1.process_ecg_image(
                cycle_id=cycle_id,
                file=uf1,
                idempotency_key="idem_ecg_flow_01",
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        # Scenario 5: Client timed out while Worker 1 is still generating; client checks GET /cascade/status
        st_in_flight = env["client"].get("/api/v1/client/cascade/status", headers=headers)
        assert st_in_flight.status_code == 200
        st_data = st_in_flight.json()
        assert st_data["active_cycle_id"] == cycle_id
        assert st_data["has_preparatory_ecg"] is False
        assert st_data["is_ecg_in_flight"] is True
        assert st_data["in_flight_ecg_image_hash"] == expected_hash_1
        assert st_data["in_flight_ecg_idempotency_key"] == "idem_ecg_flow_01"
        assert st_data["ecg_lease_expires_at_utc"] is not None

        # Scenario 11 (in-flight): GET /cascade/ecg/latest?image_hash=... returns 409 ecg_in_flight
        latest_in_flight = env["client"].get(
            f"/api/v1/client/cascade/ecg/latest?image_hash={expected_hash_1}",
            headers=headers,
        )
        assert latest_in_flight.status_code == 409
        assert latest_in_flight.json()["detail"]["code"] == "ecg_in_flight"
        assert latest_in_flight.json()["detail"]["same_image"] is True
        assert latest_in_flight.headers.get("X-Aegis-Error-Code") == "ecg_in_flight"

        # Scenario 3: Retry during generation (via service w2 AND via HTTP POST) -> 409 ecg_in_flight, 0 extra AI calls
        with pytest.raises(EcgVisionInFlightError) as exc_w2:
            await w2.process_ecg_image(
                cycle_id=cycle_id,
                file=UploadFile(filename="ecg_flow_1.jpg", file=io.BytesIO(ecg_bytes_1)),
                idempotency_key="idem_ecg_flow_01",
            )
        assert exc_w2.value.code == "ecg_in_flight"
        assert exc_w2.value.same_image is True

        http_retry_in_flight = env["client"].post(
            "/api/v1/client/cascade/intake/ecg",
            headers={**headers, "Idempotency-Key": "idem_ecg_flow_01"},
            files={"file": ("ecg_flow_1.jpg", io.BytesIO(ecg_bytes_1), "image/jpeg")},
        )
        assert http_retry_in_flight.status_code == 409
        assert http_retry_in_flight.json()["detail"]["code"] == "ecg_in_flight"
        assert http_retry_in_flight.json()["detail"]["same_image"] is True
        assert http_retry_in_flight.headers.get("Retry-After") == "3"
        assert gw.calls == 1

        # Release Worker 1 to complete and commit
        release_gate.set()
        w1_res = await w1_task
        assert w1_res.cycle_id == cycle_id
        assert w1_res.intake_version == 1
        assert w1_res.image_hash == expected_hash_1
        assert w1_res.idempotency_key == "idem_ecg_flow_01"
        assert w1_res.idempotent_replay is False
        assert w1_res.report_id is not None

        # Scenario 5 (after completion): GET /cascade/status reflects completed ECG
        st_done = env["client"].get("/api/v1/client/cascade/status", headers=headers)
        assert st_done.status_code == 200
        done_data = st_done.json()
        assert done_data["has_preparatory_ecg"] is True
        assert done_data["is_ecg_in_flight"] is False
        assert done_data["preparatory_ecg_version"] == 1
        assert done_data["preparatory_ecg_report_id"] == w1_res.report_id
        assert done_data["preparatory_ecg_image_hash"] == expected_hash_1
        assert done_data["preparatory_ecg_idempotency_key"] == "idem_ecg_flow_01"

        # Scenario 11 (specific document query):
        # - Querying the uploaded image_hash or idempotency_key returns HTTP 200 with exact metadata
        latest_match = env["client"].get(
            f"/api/v1/client/cascade/ecg/latest?image_hash={expected_hash_1}",
            headers=headers,
        )
        assert latest_match.status_code == 200
        assert latest_match.json()["image_hash"] == expected_hash_1
        assert latest_match.json()["report_id"] == w1_res.report_id

        latest_by_idem = env["client"].get(
            "/api/v1/client/cascade/ecg/latest?idempotency_key=idem_ecg_flow_01",
            headers=headers,
        )
        assert latest_by_idem.status_code == 200
        assert latest_by_idem.json()["idempotency_key"] == "idem_ecg_flow_01"

        # - Querying a DIFFERENT unuploaded document's image_hash MUST return 404
        #   (NEVER returning another document's ECG report as proof of a new upload!)
        latest_other = env["client"].get(
            f"/api/v1/client/cascade/ecg/latest?image_hash={other_hash}",
            headers=headers,
        )
        assert latest_other.status_code == 404
        assert "matching requested document identity" in latest_other.text

        # Scenario 4: Retry after successful commit -> HTTP 200 idempotent_replay=True, 0 new AI calls!
        replay_resp = env["client"].post(
            "/api/v1/client/cascade/intake/ecg",
            headers={**headers, "Idempotency-Key": "idem_ecg_flow_01"},
            files={"file": ("ecg_flow_1.jpg", io.BytesIO(ecg_bytes_1), "image/jpeg")},
        )
        assert replay_resp.status_code == 200
        assert replay_resp.headers.get("X-Aegis-Idempotent-Replay") == "true"
        replay_data = replay_resp.json()
        assert replay_data["idempotent_replay"] is True
        assert replay_data["intake_version"] == 1
        assert replay_data["report_id"] == w1_res.report_id
        assert gw.calls == 1
    finally:
        s1.close()
        s2.close()


# ==============================================================================
# 6. GEMINI ERROR RELEASES LEASE AND ALLOWS CONTROLLED RETRY
# ==============================================================================

def test_06_gemini_failure_releases_lease_and_allows_controlled_retry(c2d3_1_env):
    env = c2d3_1_env
    headers = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_ecg_fail_retry",
        device_id="dev_ecg_fail_retry",
        code="730006",
    )

    fail_gw = _ControllableEcgGateway(fail=True)
    env["gateway_holder"]["gw"] = fail_gw
    ecg_bytes = _create_jpeg_bytes(seed_byte=0x44)

    resp_fail = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers={**headers, "Idempotency-Key": "idem_ecg_fail_01"},
        files={"file": ("ecg_fail.jpg", io.BytesIO(ecg_bytes), "image/jpeg")},
    )
    assert resp_fail.status_code == 502
    assert fail_gw.calls == 1

    # Verify lease was released and 0 reports committed
    st_after_fail = env["client"].get("/api/v1/client/cascade/status", headers=headers).json()
    assert st_after_fail["is_ecg_in_flight"] is False
    assert st_after_fail["has_preparatory_ecg"] is False

    # Controlled retry with healthy gateway succeeds and creates version 1
    ok_gw = _ControllableEcgGateway(fail=False)
    env["gateway_holder"]["gw"] = ok_gw
    resp_ok = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers={**headers, "Idempotency-Key": "idem_ecg_fail_01"},
        files={"file": ("ecg_fail.jpg", io.BytesIO(ecg_bytes), "image/jpeg")},
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()["intake_version"] == 1
    assert ok_gw.calls == 1


# ==============================================================================
# 7. LEASE EXPIRATION AND FENCING (STALE WORKER CANNOT OVERWRITE NEWER WORKER)
# ==============================================================================

@pytest.mark.anyio
async def test_07_lease_expiration_and_fencing_blocks_stale_worker_commit(c2d3_1_env):
    env = c2d3_1_env
    s1 = env["SessionLocal"]()
    s2 = env["SessionLocal"]()
    try:
        PatientRepository(s1).create(patient_id="pat_ecg_fence", status="active")
        cycle, _ = MedicalCycleRepository(s1).get_or_create_active_for_patient("pat_ecg_fence")
        s1.commit()
        cycle_id = cycle.cycle_id

        entered_w1 = asyncio.Event()
        release_w1 = asyncio.Event()
        gw1 = _ControllableEcgGateway(
            gate_event=release_w1,
            entered_event=entered_w1,
            output=_sample_ecg_output(summary="Stale Worker 1 output", hr=61),
        )
        gw2 = _ControllableEcgGateway(
            output=_sample_ecg_output(summary="Fresh Worker 2 output", hr=84),
        )

        # Worker 1 has TTL=10s and a long heartbeat (60s) so it won't renew before clock advances
        w1 = EcgVisionService(
            db=s1,
            gateway=gw1,
            now_provider=lambda: env["clock"]["now"],
            lock_registry={},
            lease_ttl_seconds=10,
            lease_heartbeat_interval_seconds=60.0,
        )
        w2 = EcgVisionService(
            db=s2,
            gateway=gw2,
            now_provider=lambda: env["clock"]["now"],
            lock_registry={},
            lease_ttl_seconds=120,
        )

        ecg_w1 = _create_jpeg_bytes(seed_byte=0x51)
        ecg_w2 = _create_jpeg_bytes(seed_byte=0x52)

        w1_task = asyncio.create_task(
            w1.process_ecg_image(
                cycle_id=cycle_id,
                file=UploadFile(filename="w1.jpg", file=io.BytesIO(ecg_w1)),
                idempotency_key="idem_w1_stale",
            )
        )
        await asyncio.wait_for(entered_w1.wait(), timeout=2.0)

        # Advance server clock past Worker 1's 10s lease TTL
        env["clock"]["now"] = env["clock"]["now"] + timedelta(seconds=15)

        # Worker 2 cleans up expired lease, acquires new lease, and commits version 1
        w2_res = await w2.process_ecg_image(
            cycle_id=cycle_id,
            file=UploadFile(filename="w2.jpg", file=io.BytesIO(ecg_w2)),
            idempotency_key="idem_w2_fresh",
        )
        assert w2_res.intake_version == 1
        assert w2_res.image_hash == hashlib.sha256(ecg_w2).hexdigest()

        # Now stalled Worker 1 finishes Gemini and attempts to commit -> MUST fail fencing!
        release_w1.set()
        with pytest.raises( Exception ) as exc_info:
            await w1_task
        assert "was lost or superseded" in str(exc_info.value)

        # Verify DB contains ONLY Worker 2's report (version 1, hr=84)
        env["db"].expire_all()
        reps = ModelReportRepository(env["db"]).list_server_only(
            cycle_id=cycle_id, report_type=PREPARATORY_ECG_REPORT_TYPE
        )
        assert len(reps) == 1
        assert reps[0].version == 1
        assert reps[0].content["heart_rate_bpm"] == 84
        assert reps[0].content["ecg_summary"] == "Fresh Worker 2 output"
    finally:
        s1.close()
        s2.close()


# ==============================================================================
# 8. MODIFIED ECG CONTENT WITH SAME IDEMPOTENCY-KEY & INVALID KEY REJECTION
# ==============================================================================

def test_08_modified_ecg_with_same_idempotency_key_rejected_with_409(c2d3_1_env):
    env = c2d3_1_env
    headers = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_ecg_idem_mismatch",
        device_id="dev_ecg_idem_mismatch",
        code="730008",
    )
    gw = _ControllableEcgGateway()
    env["gateway_holder"]["gw"] = gw

    ecg_a = _create_jpeg_bytes(seed_byte=0x61)
    ecg_b = _create_jpeg_bytes(seed_byte=0x62)

    # 1. Invalid whitespace-only Idempotency-Key -> 409 invalid_idempotency_key, 0 AI calls
    resp_invalid_key = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers={**headers, "Idempotency-Key": "   "},
        files={"file": ("ecg_a.jpg", io.BytesIO(ecg_a), "image/jpeg")},
    )
    assert resp_invalid_key.status_code == 409
    assert resp_invalid_key.json()["detail"]["code"] == "invalid_idempotency_key"
    assert gw.calls == 0

    # 2. First upload with key 'idem_fixed_key' and ecg_a succeeds
    resp_a = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers={**headers, "Idempotency-Key": "idem_fixed_key"},
        files={"file": ("ecg_a.jpg", io.BytesIO(ecg_a), "image/jpeg")},
    )
    assert resp_a.status_code == 200
    assert gw.calls == 1

    # 3. Reusing 'idem_fixed_key' with DIFFERENT ECG bytes (ecg_b) -> 409 idempotency_key_payload_mismatch, 0 new AI calls
    resp_b_conflict = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers={**headers, "Idempotency-Key": "idem_fixed_key"},
        files={"file": ("ecg_b.jpg", io.BytesIO(ecg_b), "image/jpeg")},
    )
    assert resp_b_conflict.status_code == 409
    detail = resp_b_conflict.json()["detail"]
    assert detail["code"] == "idempotency_key_payload_mismatch"
    assert detail["expected_image_hash"] == hashlib.sha256(ecg_a).hexdigest()
    assert detail["actual_image_hash"] == hashlib.sha256(ecg_b).hexdigest()
    assert gw.calls == 1


# ==============================================================================
# 9, 10, 12: MULTIPLE ECG DOCUMENTS OF ONE PATIENT, DIFFERENT PATIENTS/NEO CYCLES,
#            AND LEGACY CLIENT COMPATIBILITY WITHOUT IDEMPOTENCY-KEY
# ==============================================================================

def test_09_10_12_multiple_ecgs_patient_and_neo_cycle_isolation_and_legacy_client(c2d3_1_env):
    env = c2d3_1_env
    headers_a = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_ecg_iso_a",
        device_id="dev_ecg_iso_a",
        code="730009",
    )
    headers_b = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_ecg_iso_b",
        device_id="dev_ecg_iso_b",
        code="730010",
    )
    gw = _ControllableEcgGateway()
    env["gateway_holder"]["gw"] = gw

    ecg_doc_1 = _create_jpeg_bytes(seed_byte=0x71)
    ecg_doc_2 = _create_jpeg_bytes(seed_byte=0x72)
    hash_1 = hashlib.sha256(ecg_doc_1).hexdigest()
    hash_2 = hashlib.sha256(ecg_doc_2).hexdigest()

    # Scenario 12: Legacy client WITHOUT Idempotency-Key uploads Doc 1 -> v1
    r1 = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers=headers_a,
        files={"file": ("doc1.jpg", io.BytesIO(ecg_doc_1), "image/jpeg")},
    )
    assert r1.status_code == 200
    assert r1.json()["intake_version"] == 1
    assert r1.json()["image_hash"] == hash_1
    assert r1.json()["idempotency_key"] is None
    assert gw.calls == 1
    cycle_a1 = r1.json()["cycle_id"]

    # Legacy client re-uploads Doc 1 without Idempotency-Key -> idempotent replay of v1, 0 new AI calls
    r1_dup = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers=headers_a,
        files={"file": ("doc1_copy.jpg", io.BytesIO(ecg_doc_1), "image/jpeg")},
    )
    assert r1_dup.status_code == 200
    assert r1_dup.json()["intake_version"] == 1
    assert r1_dup.json()["idempotent_replay"] is True
    assert gw.calls == 1

    # Scenario 9: Same patient uploads distinct Doc 2 -> v2, preserving v1
    r2 = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers={**headers_a, "Idempotency-Key": "idem_doc2"},
        files={"file": ("doc2.jpg", io.BytesIO(ecg_doc_2), "image/jpeg")},
    )
    assert r2.status_code == 200
    assert r2.json()["intake_version"] == 2
    assert r2.json()["image_hash"] == hash_2
    assert gw.calls == 2

    # Specific document lookup returns v1 for hash_1 and v2 for hash_2
    get_doc1 = env["client"].get(
        f"/api/v1/client/cascade/ecg/latest?image_hash={hash_1}",
        headers=headers_a,
    )
    assert get_doc1.status_code == 200
    assert get_doc1.json()["intake_version"] == 1

    get_doc2 = env["client"].get(
        f"/api/v1/client/cascade/ecg/latest?image_hash={hash_2}",
        headers=headers_a,
    )
    assert get_doc2.status_code == 200
    assert get_doc2.json()["intake_version"] == 2

    # Scenario 10a: Patient B uploads identical Doc 1 -> isolated cycle, calls Gemini for Patient B
    rb = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers=headers_b,
        files={"file": ("doc1_b.jpg", io.BytesIO(ecg_doc_1), "image/jpeg")},
    )
    assert rb.status_code == 200
    assert rb.json()["cycle_id"] != cycle_a1
    assert rb.json()["patient_id"] == "pat_ecg_iso_b"
    assert rb.json()["intake_version"] == 1
    assert gw.calls == 3

    # Scenario 10b: Patient A transitions from Cycle 1 to Neo Cycle 2 ->
    # uploading Doc 1 in Neo Cycle 2 creates a fresh v1 for Cycle 2 (not reusing Cycle 1)
    from app.schemas.privacy import PrivacyLevel
    ModelReportRepository(env["db"]).create_next_version(
        cycle_id=cycle_a1,
        model="gemini-3.8-pro",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={"title": "Cycle 1 Done", "summary": "Completed"},
        commit=True,
    )
    neo_res = NeoCycleService(db=env["db"]).start_neo_reassessment(patient_id="pat_ecg_iso_a")
    cycle_a2_neo = neo_res.cycle_id
    assert cycle_a2_neo != cycle_a1

    r_neo = env["client"].post(
        "/api/v1/client/cascade/intake/ecg",
        headers=headers_a,
        files={"file": ("doc1_neo.jpg", io.BytesIO(ecg_doc_1), "image/jpeg")},
    )
    assert r_neo.status_code == 200
    assert r_neo.json()["cycle_id"] == cycle_a2_neo
    assert r_neo.json()["intake_version"] == 1
    assert r_neo.json()["idempotent_replay"] is False
    assert gw.calls == 4


# ==============================================================================
# 13. ZERO PLAINTEXT ECG OR MEDICAL DATA IN LOCK ROWS AND ENCRYPTED DB STORAGE
# ==============================================================================

@pytest.mark.anyio
async def test_13_zero_plaintext_ecg_or_medical_data_in_lock_rows_and_db(c2d3_1_env, caplog):
    assert ECG_VISION_IN_FLIGHT_LOCK_REPORT_TYPE in NON_MEDICAL_LOCK_REPORT_TYPES

    env = c2d3_1_env
    orig_keys = settings.data_encryption_keys
    orig_kid = settings.active_encryption_kid
    orig_req = settings.require_data_encryption
    test_fernet_key = Fernet.generate_key().decode("ascii")
    settings.data_encryption_keys = f"k1:{test_fernet_key}"
    settings.active_encryption_kid = "k1"
    settings.require_data_encryption = True
    reset_encryption_service_cache()
    register_orm_encryption()

    s1 = env["SessionLocal"]()
    s2 = env["SessionLocal"]()
    try:
        PatientRepository(s1).create(patient_id="pat_ecg_enc", status="active")
        cycle, _ = MedicalCycleRepository(s1).get_or_create_active_for_patient("pat_ecg_enc")
        s1.commit()
        cycle_id = cycle.cycle_id

        entered = asyncio.Event()
        release = asyncio.Event()
        secret_summary = "SECRET_VENTRICULAR_ECTOPY_FINDING_998877"
        gw = _ControllableEcgGateway(
            gate_event=release,
            entered_event=entered,
            output=_sample_ecg_output(summary=secret_summary, hr=91),
        )

        w1 = EcgVisionService(
            db=s1,
            gateway=gw,
            now_provider=lambda: env["clock"]["now"],
            lock_registry={},
        )
        ecg_bytes = _create_jpeg_bytes(seed_byte=0x88)
        expected_hash = hashlib.sha256(ecg_bytes).hexdigest()

        with caplog.at_level("INFO"):
            task = asyncio.create_task(
                w1.process_ecg_image(
                    cycle_id=cycle_id,
                    file=UploadFile(filename="secret_ecg.jpg", file=io.BytesIO(ecg_bytes)),
                    idempotency_key="idem_enc_ecg_01",
                )
            )
            await asyncio.wait_for(entered.wait(), timeout=2.0)

            # Inspect raw SQLite row for the active in-flight lock
            raw_lock_row = s2.execute(
                sql_text("SELECT content FROM model_reports WHERE report_id = :rid"),
                {"rid": f"lock_ecg_{cycle_id}"[:64]},
            ).fetchone()
            assert raw_lock_row is not None
            raw_lock_str = str(raw_lock_row[0])
            lock_json = json.loads(raw_lock_str)
            assert lock_json["operation"] == "vision_ecg"
            assert lock_json["image_hash"] == expected_hash
            assert "data_base64" not in raw_lock_str
            assert "heart_rate_bpm" not in raw_lock_str
            assert "ecg_summary" not in raw_lock_str
            assert secret_summary not in raw_lock_str

            release.set()
            res = await task
            assert res.intake_version == 1

        # Inspect raw SQLite row for committed `preparatory_vision_ecg`: must be encrypted (zero plaintext medical findings!)
        raw_ecg_row = s2.execute(
            sql_text(
                "SELECT content FROM model_reports WHERE cycle_id = :cid AND report_type = :rt"
            ),
            {"cid": cycle_id, "rt": PREPARATORY_ECG_REPORT_TYPE},
        ).fetchone()
        assert raw_ecg_row is not None
        raw_ecg_str = str(raw_ecg_row[0])
        assert secret_summary not in raw_ecg_str
        assert "Isoelectric ST segment" not in raw_ecg_str
        assert "__aegis_enc__" in raw_ecg_str

        # And logs contain zero medical findings or base64 image data
        full_logs = caplog.text
        assert secret_summary not in full_logs
        assert base64.b64encode(ecg_bytes).decode("ascii") not in full_logs
    finally:
        s1.close()
        s2.close()
        settings.data_encryption_keys = orig_keys
        settings.active_encryption_kid = orig_kid
        settings.require_data_encryption = orig_req
        reset_encryption_service_cache()
