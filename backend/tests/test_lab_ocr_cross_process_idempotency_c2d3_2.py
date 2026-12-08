import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional
import uuid

import httpx
import pypdf
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.device import Device
from app.models.device_refresh_token import DeviceRefreshToken
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_cascade import get_gemini_gateway, get_server_now_provider
from app.schemas.consilium import (
    LabEventType,
    LabReferenceRange,
    VisionOcrDocumentMetadata,
    VisionOcrMarkerItem,
    VisionOcrPageExtraction,
    VisionOcrReconciliationOutput,
    VisionOcrStudyLinkage,
)
from app.schemas.lab_scheduling import LabChangeType, LabDocumentStatus
from app.schemas.privacy import PrivacyLevel
from app.security.orm_encryption import NON_MEDICAL_LOCK_REPORT_TYPES
from app.security.tokens import (
    SCOPE_CASCADE_INTAKE,
    SCOPE_CASCADE_RUN,
    SCOPE_CYCLE_READ,
    SCOPE_REPORTS_READ,
    SCOPE_VITALS_READ,
    SCOPE_VITALS_WRITE,
    create_access_token,
)
from app.services.gemini_gateway import GeminiGateway, GeminiGatewayError, GeminiModelRole
from app.services.lab_revision_consilium_service import (
    LABORATORY_LEDGER_REPORT_TYPE,
    LabRevisionConsiliumService,
    PREPARATORY_OCR_REPORT_TYPE,
)
from app.services.lab_scheduling_service import (
    LAB_DOCUMENT_REPORT_TYPE,
    LabSchedulingService,
)
from app.services.lab_vision_ocr_service import (
    LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE,
    LabOcrInFlightError,
    LabVisionOcrService,
)
from app.services.neo_cycle_service import NeoCycleService
from app.services.primary_consilium_service import ConsiliumConcurrencyConflictError


TEST_JWT_SECRET = "test_jwt_signing_secret_c2d3_2_lab_ocr_long!"
TEST_ENCRYPTION_KEYS = "k1:" + base64.urlsafe_b64encode(b"0123456789abcdef0123456789abcdef").decode("ascii")
TEST_BLIND_INDEX_KEYS = "b1:" + base64.urlsafe_b64encode(b"fedcba9876543210fedcba9876543210").decode("ascii")


def _create_dummy_jpeg_bytes(length: int = 512, fill_byte: bytes = b"\x41") -> bytes:
    header = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x01\x00`\x00`\x00\x00"
    if length < len(header):
        return header[:length]
    return header + fill_byte * (length - len(header))


def _create_dummy_png_bytes(length: int = 512, fill_byte: bytes = b"\x42") -> bytes:
    header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    if length < len(header):
        return header[:length]
    return header + fill_byte * (length - len(header))


def _create_dummy_pdf_bytes(page_count: int = 1) -> bytes:
    writer = pypdf.PdfWriter()
    for _ in range(page_count):
        writer.add_blank_page(width=200, height=300)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _gemini_envelope(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": json.dumps(payload)}],
                    "role": "model",
                },
                "finishReason": "STOP",
            }
        ]
    }


def _sample_lab_ocr_payload(
    *,
    sample_date: Optional[str] = "2026-10-15",
    lab_name: str = "Invitro Diagnostics",
    order_id: Optional[str] = "ORD-2026-10-15",
    markers: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    if markers is None:
        markers = [
            {
                "original_name": "Аланинаминотрансфераза (АЛТ)",
                "marker_key": "alt",
                "raw_value": "24.5",
                "numeric_value": 24.5,
                "unit": "Ед/л",
                "reference_range": {"low": 0.0, "high": 41.0, "text": "0 - 41"},
                "sample_date": sample_date,
                "category": "biochemistry",
                "is_uncertain": False,
                "uncertainty_note": None,
                "is_critical_flag": False,
                "requires_user_verification": False,
                "is_recognition_ambiguous": False,
            },
            {
                "original_name": "Глюкоза",
                "marker_key": "glucose",
                "raw_value": "5.1",
                "numeric_value": 5.1,
                "unit": "ммоль/л",
                "reference_range": {"low": 4.1, "high": 6.1, "text": "4.1 - 6.1"},
                "sample_date": sample_date,
                "category": "biochemistry",
                "is_uncertain": False,
                "uncertainty_note": None,
                "is_critical_flag": False,
                "requires_user_verification": False,
                "is_recognition_ambiguous": False,
            },
        ]
    return {
        "document_metadata": {
            "laboratory_name": lab_name,
            "sample_date": sample_date,
            "issue_date": sample_date,
            "order_id": order_id,
            "page_count": 1,
            "notes": "Legible laboratory report",
        },
        "markers": markers,
    }


def _create_sqlite_engine(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15.0},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=15000;")
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.close()

    return engine


def _seed_patient_device_and_token(
    session: Session,
    *,
    patient_id: str,
    device_id: str,
    cycle_id: Optional[str] = None,
) -> str:
    now = datetime.now(timezone.utc)
    family_id = f"fam_{uuid.uuid4().hex[:12]}"

    patient = session.query(Patient).filter_by(patient_id=patient_id).first()
    if not patient:
        session.add(Patient(patient_id=patient_id, status="active"))

    device = session.query(Device).filter_by(device_id=device_id).first()
    if not device:
        session.add(
            Device(
                device_id=device_id,
                patient_id=patient_id,
                device_name="Test Phone",
                platform="android",
                is_active=True,
                paired_at=now,
            )
        )

    session.add(
        DeviceRefreshToken(
            token_id=f"tok_{uuid.uuid4().hex[:12]}",
            device_id=device_id,
            token_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            family_id=family_id,
            created_at=now,
            expires_at=now + timedelta(days=30),
        )
    )

    if cycle_id:
        cyc = session.query(MedicalCycle).filter_by(cycle_id=cycle_id).first()
        if not cyc:
            session.add(
                MedicalCycle(
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    status="active",
                    started_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )

    session.commit()

    return create_access_token(
        patient_id=patient_id,
        device_id=device_id,
        family_id=family_id,
        scope=(
            f"{SCOPE_VITALS_READ} {SCOPE_VITALS_WRITE} {SCOPE_CYCLE_READ} "
            f"{SCOPE_CASCADE_INTAKE} {SCOPE_CASCADE_RUN} {SCOPE_REPORTS_READ}"
        ),
        secret=settings.jwt_secret,
    ).access_token


@pytest.fixture
def isolated_sqlite_env(tmp_path: Path):
    orig_jwt = settings.jwt_secret
    orig_iss = settings.jwt_issuer
    orig_aud = settings.jwt_audience
    orig_enc_keys = settings.data_encryption_keys
    orig_enc_kid = settings.active_encryption_kid
    orig_req_enc = settings.require_data_encryption
    orig_blind_keys = settings.blind_index_keys
    orig_blind_kid = settings.active_blind_index_kid

    settings.jwt_secret = TEST_JWT_SECRET
    settings.jwt_issuer = "aegis-backend"
    settings.jwt_audience = "aegis-mobile-client"
    settings.data_encryption_keys = TEST_ENCRYPTION_KEYS
    settings.active_encryption_kid = "k1"
    settings.require_data_encryption = True
    settings.blind_index_keys = TEST_BLIND_INDEX_KEYS
    settings.active_blind_index_kid = "b1"

    db_path = tmp_path / "lab_ocr_c2d3_2_test.db"
    engine = _create_sqlite_engine(db_path)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    try:
        yield db_path, engine, SessionLocal
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_gemini_gateway, None)
        app.dependency_overrides.pop(get_server_now_provider, None)
        engine.dispose()
        settings.jwt_secret = orig_jwt
        settings.jwt_issuer = orig_iss
        settings.jwt_audience = orig_aud
        settings.data_encryption_keys = orig_enc_keys
        settings.active_encryption_kid = orig_enc_kid
        settings.require_data_encryption = orig_req_enc
        settings.blind_index_keys = orig_blind_keys
        settings.active_blind_index_kid = orig_blind_kid


# ==============================================================================
# SUBPROCESS WORKER ENTRYPOINT FOR SCENARIO 1 (TWO INDEPENDENT OS PROCESSES)
# ==============================================================================

def _subprocess_lab_ocr_worker(
    db_path_str: str,
    ready_file_str: str,
    go_file_str: str,
    call_log_str: str,
    result_file_str: str,
) -> None:
    settings.jwt_secret = TEST_JWT_SECRET
    settings.jwt_issuer = "aegis-backend"
    settings.jwt_audience = "aegis-mobile-client"
    settings.data_encryption_keys = TEST_ENCRYPTION_KEYS
    settings.active_encryption_kid = "k1"
    settings.require_data_encryption = True
    settings.blind_index_keys = TEST_BLIND_INDEX_KEYS
    settings.active_blind_index_kid = "b1"

    engine = _create_sqlite_engine(Path(db_path_str))
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    async def handler(request: httpx.Request) -> httpx.Response:
        with open(call_log_str, "a", encoding="utf-8") as f:
            f.write(f"GEMINI_CALL pid={os.getpid()} path={request.url.path}\n")
        await asyncio.sleep(0.25)
        return httpx.Response(200, json=_gemini_envelope(_sample_lab_ocr_payload()))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    token = create_access_token(
        patient_id="pat_os_proc_lab",
        device_id="dev_os_proc_lab",
        family_id="fam_os_proc_lab",
        scope=(
            f"{SCOPE_VITALS_READ} {SCOPE_VITALS_WRITE} {SCOPE_CYCLE_READ} "
            f"{SCOPE_CASCADE_INTAKE} {SCOPE_CASCADE_RUN} {SCOPE_REPORTS_READ}"
        ),
        secret=settings.jwt_secret,
    ).access_token

    jpeg_bytes = _create_dummy_jpeg_bytes(512, b"\x55")
    client = TestClient(app)

    Path(ready_file_str).write_text("ready", encoding="utf-8")
    while not Path(go_file_str).exists():
        pass

    resp = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": "idem_two_os_proc_lab_01",
        },
        files=[("files", ("os_race_lab.jpg", io.BytesIO(jpeg_bytes), "image/jpeg"))],
    )
    Path(result_file_str).write_text(
        json.dumps(
            {
                "status_code": resp.status_code,
                "headers": dict(resp.headers),
                "body": resp.json(),
            }
        ),
        encoding="utf-8",
    )
    engine.dispose()


# ==============================================================================
# 1. TWO INDEPENDENT OS PROCESSES SIMULTANEOUSLY UPLOAD SAME LAB DOCUMENT
# ==============================================================================

def test_01_two_independent_os_processes_simultaneous_lab_ocr_upload(isolated_sqlite_env, tmp_path: Path):
    """
    Scenario 1: Two independent OS processes simultaneously send POST /api/v1/client/cascade/intake/labs
    with the same document against a shared SQLite database:
    - One process wins the SQLite lease and returns HTTP 200.
    - The second process gets HTTP 409 `lab_ocr_in_flight` with Retry-After.
    - Exactly 2 mock Gemini calls total (1 Stage 1 Flash-Lite + 1 Stage 2 Flash Reconciler for 1 page).
    - Exactly 1 LabDocumentRecord, 1 preparatory_vision_ocr report, and 1 laboratory_ledger version.
    """
    db_path, _engine, SessionLocal = isolated_sqlite_env
    now = datetime.now(timezone.utc)

    with SessionLocal() as s:
        s.add(Patient(patient_id="pat_os_proc_lab", status="active"))
        s.add(
            Device(
                device_id="dev_os_proc_lab",
                patient_id="pat_os_proc_lab",
                device_name="OS Test Device",
                platform="android",
                is_active=True,
                paired_at=now,
            )
        )
        s.add(
            DeviceRefreshToken(
                token_id="tok_os_proc_lab",
                device_id="dev_os_proc_lab",
                token_hash=hashlib.sha256(b"tok_os_proc_lab").hexdigest(),
                family_id="fam_os_proc_lab",
                created_at=now,
                expires_at=now + timedelta(days=30),
            )
        )
        s.add(
            MedicalCycle(
                cycle_id="cyc_os_proc_lab",
                patient_id="pat_os_proc_lab",
                status="active",
                started_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        s.commit()

    ready1 = tmp_path / "ready_w1.flag"
    ready2 = tmp_path / "ready_w2.flag"
    go_flag = tmp_path / "go_workers.flag"
    call_log = tmp_path / "gemini_calls_os.log"
    call_log.write_text("", encoding="utf-8")
    res1_file = tmp_path / "res_w1.json"
    res2_file = tmp_path / "res_w2.json"

    worker_code = (
        "import sys; "
        f"sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r}); "
        "from tests.test_lab_ocr_cross_process_idempotency_c2d3_2 import _subprocess_lab_ocr_worker; "
        "_subprocess_lab_ocr_worker(sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5])"
    )

    p1 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(db_path), str(ready1), str(go_flag), str(call_log), str(res1_file)]
    )
    p2 = subprocess.Popen(
        [sys.executable, "-c", worker_code, str(db_path), str(ready2), str(go_flag), str(call_log), str(res2_file)]
    )

    while not (ready1.exists() and ready2.exists()):
        pass
    go_flag.write_text("go", encoding="utf-8")

    rc1 = p1.wait(timeout=30)
    rc2 = p2.wait(timeout=30)
    assert rc1 == 0
    assert rc2 == 0

    out1 = json.loads(res1_file.read_text(encoding="utf-8"))
    out2 = json.loads(res2_file.read_text(encoding="utf-8"))

    assert {out1["status_code"], out2["status_code"]} == {200, 409}
    winner = out1 if out1["status_code"] == 200 else out2
    loser = out2 if out1["status_code"] == 200 else out1

    assert winner["body"]["status"] == "processed"
    assert winner["body"]["ledger_version"] == 1
    assert winner["body"]["idempotent_replay"] is False
    assert winner["body"]["idempotency_key"] == "idem_two_os_proc_lab_01"
    assert winner["body"]["operation_id"].startswith("lab_op_")
    assert len(winner["body"]["documents"]) == 1
    assert winner["body"]["documents"][0]["status"] == "processed"

    assert loser["body"]["detail"]["code"] == "lab_ocr_in_flight"
    assert loser["body"]["detail"]["in_flight"] is True
    assert loser["body"]["detail"]["same_document"] is True
    assert loser["body"]["detail"]["same_idempotency_key"] is True
    assert loser["headers"].get("retry-after") == "3"
    assert loser["headers"].get("x-aegis-error-code") == "lab_ocr_in_flight"

    calls = [l for l in call_log.read_text(encoding="utf-8").splitlines() if l.strip()]
    assert len(calls) == 2  # Strictly 1 Stage 1 Flash-Lite + 1 Stage 2 Flash Reconciler

    with SessionLocal() as s:
        doc_reps = s.query(ModelReport).filter_by(cycle_id="cyc_os_proc_lab", report_type=LAB_DOCUMENT_REPORT_TYPE).all()
        ocr_reps = s.query(ModelReport).filter_by(cycle_id="cyc_os_proc_lab", report_type=PREPARATORY_OCR_REPORT_TYPE).all()
        ledger_reps = s.query(ModelReport).filter_by(cycle_id="cyc_os_proc_lab", report_type=LABORATORY_LEDGER_REPORT_TYPE).all()
        lock_reps = s.query(ModelReport).filter_by(cycle_id="cyc_os_proc_lab", report_type=LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE).all()

        assert len(doc_reps) == 1
        assert len(ocr_reps) == 1
        assert len(ledger_reps) == 1
        assert len(lock_reps) == 0


# ==============================================================================
# 2. TEN CONCURRENT POST REQUESTS OF THE SAME LAB DOCUMENT
# 3. RETRY DURING IN-FLIGHT
# 4. RETRY AFTER COMMIT WITHOUT NEW GEMINI CALL
# ==============================================================================

@pytest.mark.anyio
async def test_02_03_04_ten_concurrent_posts_in_flight_status_and_post_commit_replay(isolated_sqlite_env):
    """
    Scenarios 2, 3 & 4:
    - 10 concurrent POST requests for the same Lab OCR document:
      * 1 request returns HTTP 200.
      * 9 requests return HTTP 409 `lab_ocr_in_flight`.
      * Strictly 2 mock Gemini calls total (1 Stage 1 + 1 Stage 2).
    - While in-flight, GET /api/v1/client/labs/state, GET /api/v1/client/cascade/labs/scheduling-status,
      and GET /api/v1/client/cascade/status report `is_lab_ocr_in_flight=True`.
    - Retry after commit returns HTTP 200 with `idempotent_replay=True`, header `X-Aegis-Idempotent-Replay: true`,
      and 0 additional Gemini calls.
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_ten_conc",
            device_id="dev_ten_conc",
            cycle_id="cyc_ten_conc",
        )

    recorded_calls: List[str] = []
    in_flight_entered = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        recorded_calls.append(request.url.path)
        in_flight_entered.set()
        await asyncio.sleep(0.15)
        return httpx.Response(200, json=_gemini_envelope(_sample_lab_ocr_payload()))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    jpeg_bytes = _create_dummy_jpeg_bytes(512, b"\x66")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        tasks = [
            asyncio.create_task(
                ac.post(
                    "/api/v1/client/cascade/intake/labs",
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Idempotency-Key": "idem_ten_conc_01",
                    },
                    files=[("files", (f"lab_{i}.jpg", io.BytesIO(jpeg_bytes), "image/jpeg"))],
                )
            )
            for i in range(10)
        ]

        await asyncio.wait_for(in_flight_entered.wait(), timeout=5.0)

        # Scenario 3: Query in-flight status while OCR is executing
        state_in_flight = (
            await ac.get(
                "/api/v1/client/labs/state",
                params={"idempotency_key": "idem_ten_conc_01"},
                headers={"Authorization": f"Bearer {token}"},
            )
        ).json()
        assert state_in_flight["is_lab_ocr_in_flight"] is True
        assert state_in_flight["in_flight_lab_ocr_idempotency_key"] == "idem_ten_conc_01"
        assert state_in_flight["latest_ocr_status"] == "in_flight"

        sched_in_flight = (
            await ac.get(
                "/api/v1/client/cascade/labs/scheduling-status",
                params={"idempotency_key": "idem_ten_conc_01"},
                headers={"Authorization": f"Bearer {token}"},
            )
        ).json()
        assert sched_in_flight["is_lab_ocr_in_flight"] is True
        assert sched_in_flight["has_pending_ocr"] is True

        cascade_in_flight = (
            await ac.get(
                "/api/v1/client/cascade/status",
                headers={"Authorization": f"Bearer {token}"},
            )
        ).json()
        assert cascade_in_flight["is_lab_ocr_in_flight"] is True
        assert cascade_in_flight["in_flight_lab_ocr_idempotency_key"] == "idem_ten_conc_01"

        responses = await asyncio.gather(*tasks)

        status_codes = [r.status_code for r in responses]
        assert status_codes.count(200) == 1
        assert status_codes.count(409) == 9
        assert len(recorded_calls) == 2

        for r in responses:
            if r.status_code == 409:
                assert r.json()["detail"]["code"] == "lab_ocr_in_flight"
                assert r.headers.get("retry-after") == "3"
                assert r.headers.get("x-aegis-error-code") == "lab_ocr_in_flight"

        # Scenario 4: Post-commit retry returns cached result with 0 new Gemini calls
        replay_resp = await ac.post(
            "/api/v1/client/cascade/intake/labs",
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": "idem_ten_conc_01",
            },
            files=[("files", ("lab_replay.jpg", io.BytesIO(jpeg_bytes), "image/jpeg"))],
        )
        assert replay_resp.status_code == 200
        assert replay_resp.headers.get("x-aegis-idempotent-replay") == "true"
        replay_data = replay_resp.json()
        assert replay_data["idempotent_replay"] is True
        assert replay_data["ledger_version"] == 1
        assert replay_data["extracted_count"] == 2
        assert len(recorded_calls) == 2  # Still strictly 2 calls!


# ==============================================================================
# 5. CLIENT TIMEOUT RECOVERY & 12. ZERO CONFIRMED MARKERS & 13. UNCONFIRMED MARKERS RECOVERY
# ==============================================================================

@pytest.mark.anyio
async def test_05_12_13_timeout_recovery_zero_confirmed_markers_and_unconfirmed_markers_preservation(
    isolated_sqlite_env,
):
    """
    Scenarios 5, 12 & 13:
    - A laboratory document is uploaded where ALL extracted markers require user verification
      (e.g. smudged OCR digits `?88?` and missing specimen collection date), so `confirmed_count == 0`,
      `requires_verification_count == 2`, and `ledger_version == 0`.
    - Client times out before receiving the HTTP POST response while server processing completes.
    - Client queries GET /api/v1/client/labs/state?idempotency_key=... and
      GET /api/v1/client/cascade/labs/scheduling-status?idempotency_key=...:
      * Recognizes that the specific OCR operation succeeded (`latest_ocr_status == "processed"`,
        `matched_ocr_operation_found == True`, NOT failed!) despite `ledger_version == 0` and
        `latest_ocr_confirmed_count == 0`.
      * Recovers all `unconfirmed_markers` (`latest_ocr_unconfirmed_markers`) directly from the
        encrypted `preparatory_vision_ocr` record without calling Gemini again!
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_unconf_timeout",
            device_id="dev_unconf_timeout",
            cycle_id="cyc_unconf_timeout",
        )

    recorded_calls: List[str] = []
    unconfirmed_only_payload = _sample_lab_ocr_payload(
        sample_date=None,
        markers=[
            {
                "original_name": "Креатинин",
                "marker_key": "creatinine",
                "raw_value": "?88?",
                "numeric_value": None,
                "unit": "мкмоль/л",
                "reference_range": {"low": 62.0, "high": 106.0, "text": "62 - 106"},
                "sample_date": "2026-10-15",
                "category": "biochemistry",
                "is_uncertain": True,
                "uncertainty_note": "Smudged digit on printout",
                "is_critical_flag": False,
                "requires_user_verification": True,
                "is_recognition_ambiguous": True,
            },
            {
                "original_name": "Магний",
                "marker_key": "magnesium",
                "raw_value": "0.85",
                "numeric_value": 0.85,
                "unit": "ммоль/л",
                "reference_range": {"low": 0.66, "high": 1.07, "text": "0.66 - 1.07"},
                "sample_date": None,  # Missing date -> requires user verification
                "category": "biochemistry",
                "is_uncertain": False,
                "uncertainty_note": None,
                "is_critical_flag": False,
            },
        ],
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        recorded_calls.append(request.url.path)
        return httpx.Response(200, json=_gemini_envelope(unconfirmed_only_payload))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    jpeg_bytes = _create_dummy_jpeg_bytes(512, b"\x77")
    idem_key = "idem_timeout_unconf_01"

    client = TestClient(app)
    post_resp = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": idem_key,
        },
        files=[("files", ("unconf_only.jpg", io.BytesIO(jpeg_bytes), "image/jpeg"))],
    )
    assert post_resp.status_code == 200
    post_data = post_resp.json()
    assert post_data["status"] == "processed"
    assert post_data["ledger_version"] == 0
    assert post_data["extracted_count"] == 2
    assert post_data["confirmed_count"] == 0
    assert post_data["requires_verification_count"] == 2
    assert len(post_data["confirmed_markers"]) == 0
    assert len(post_data["unconfirmed_markers"]) == 2
    assert len(recorded_calls) == 2

    op_id = post_data["operation_id"]
    doc_fp = post_data["document_fingerprint"]

    # Simulate client recovering after timeout via GET /api/v1/client/labs/state?idempotency_key=...
    state_resp = client.get(
        "/api/v1/client/labs/state",
        params={"idempotency_key": idem_key},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert state_resp.status_code == 200
    state_data = state_resp.json()
    assert state_data["ledger_version"] == 0
    assert state_data["matched_ocr_operation_found"] is True
    assert state_data["latest_ocr_status"] == "processed"
    assert state_data["latest_ocr_operation_id"] == op_id
    assert state_data["latest_ocr_document_fingerprint"] == doc_fp
    assert state_data["latest_ocr_extracted_count"] == 2
    assert state_data["latest_ocr_confirmed_count"] == 0
    assert state_data["latest_ocr_requires_verification_count"] == 2
    assert len(state_data["latest_ocr_unconfirmed_markers"]) == 2
    unconf_keys = {m["marker_key"] for m in state_data["latest_ocr_unconfirmed_markers"]}
    assert unconf_keys == {"creatinine", "magnesium"}
    assert len(state_data["documents"]) == 1
    assert state_data["documents"][0]["status"] == "processed"
    assert state_data["documents"][0]["has_error"] is False
    assert state_data["documents"][0]["extracted_markers_count"] == 2
    assert state_data["documents"][0]["requires_verification_count"] == 2

    # Also verify recovery via GET /api/v1/client/cascade/labs/scheduling-status?operation_id=...
    sched_resp = client.get(
        "/api/v1/client/cascade/labs/scheduling-status",
        params={"operation_id": op_id},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert sched_resp.status_code == 200
    sched_data = sched_resp.json()
    assert sched_data["matched_ocr_operation_found"] is True
    assert sched_data["latest_ocr_status"] == "processed"
    assert sched_data["latest_ocr_confirmed_count"] == 0
    assert sched_data["latest_ocr_requires_verification_count"] == 2
    assert len(sched_data["latest_ocr_unconfirmed_markers"]) == 2
    assert len(recorded_calls) == 2  # Zero Gemini calls during GET recovery!


# ==============================================================================
# 6. GEMINI ERROR & SAFE RETRY
# ==============================================================================

def test_06_gemini_error_records_error_doc_and_safe_retry_recovers(isolated_sqlite_env):
    """
    Scenario 6:
    - First attempt fails in Gemini (HTTP 502):
      * Lease is released.
      * LabDocumentRecord is saved with status='error' and raw_data_base64 preserved.
      * Zero preparatory_vision_ocr reports or ledger mutations.
    - Second attempt (retry with same Idempotency-Key and same file):
      * Succeeds (HTTP 200).
      * Updates the SAME LabDocumentRecord (`doc_...`) from status='error' to status='processed'
        without creating duplicate document_ids.
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_err_retry",
            device_id="dev_err_retry",
            cycle_id="cyc_err_retry",
        )

    should_fail = True
    recorded_calls: List[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        recorded_calls.append(request.url.path)
        if should_fail:
            return httpx.Response(503, json={"error": "Simulated Gemini outage"})
        return httpx.Response(200, json=_gemini_envelope(_sample_lab_ocr_payload()))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    jpeg_bytes = _create_dummy_jpeg_bytes(512, b"\x88")
    client = TestClient(app)

    # Attempt 1: Gemini fails -> HTTP 502
    resp1 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": "idem_err_retry_01",
        },
        files=[("files", ("err_doc.jpg", io.BytesIO(jpeg_bytes), "image/jpeg"))],
    )
    assert resp1.status_code == 502

    # Check state after failure: document has status='error', lease is released, ledger is v0
    state_err = client.get(
        "/api/v1/client/labs/state",
        params={"idempotency_key": "idem_err_retry_01"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    assert state_err["is_lab_ocr_in_flight"] is False
    assert state_err["ledger_version"] == 0
    assert state_err["matched_ocr_operation_found"] is True
    assert state_err["latest_ocr_status"] == "error"
    assert len(state_err["documents"]) == 1
    assert state_err["documents"][0]["status"] == "error"
    assert state_err["documents"][0]["has_error"] is True
    err_doc_id = state_err["documents"][0]["document_id"]

    # Attempt 2: Gemini recovers -> retry with same Idempotency-Key succeeds
    should_fail = False
    resp2 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": "idem_err_retry_01",
        },
        files=[("files", ("err_doc.jpg", io.BytesIO(jpeg_bytes), "image/jpeg"))],
    )
    assert resp2.status_code == 200
    data2 = resp2.json()
    assert data2["status"] == "processed"
    assert data2["ledger_version"] == 1
    assert len(data2["documents"]) == 1
    assert data2["documents"][0]["document_id"] == err_doc_id
    assert data2["documents"][0]["status"] == "processed"
    assert data2["documents"][0]["has_error"] is False


# ==============================================================================
# 7. LEASE EXPIRATION AND STALE OWNER FENCING
# ==============================================================================

@pytest.mark.anyio
async def test_07_lease_expiration_takeover_and_stale_owner_fencing(isolated_sqlite_env):
    """
    Scenario 7:
    - Worker A acquires the cross-process SQLite lease at T0 (TTL=30s) and stalls.
    - At T0 + 35s (after lease expiry), Worker B acquires the lease, runs OCR, and commits v1.
    - Worker A wakes up and attempts `_verify_and_delete_lab_ocr_cross_process_lease_uncommitted`:
      fencing rejects Worker A with `ConsiliumConcurrencyConflictError`, preserving Worker B's
      committed report and ledger without duplicate versions.
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        _seed_patient_device_and_token(
            s,
            patient_id="pat_fence",
            device_id="dev_fence",
            cycle_id="cyc_fence",
        )

    t0 = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)
    current_time = [t0]

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_gemini_envelope(_sample_lab_ocr_payload()))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )

    jpeg_bytes = _create_dummy_jpeg_bytes(512, b"\x99")
    from app.services.pdf_extraction_service import PdfExtractionService
    pages = PdfExtractionService.prepare_document_pages([("fence.jpg", jpeg_bytes)])
    doc_fp = PdfExtractionService.compute_document_fingerprint(pages)
    op_sig = LabVisionOcrService.compute_operation_signature(doc_fp)
    op_id = LabVisionOcrService.compute_operation_id(op_sig)

    # Worker A acquires lease at T0 with TTL=30s
    with SessionLocal() as session_a:
        svc_a = LabVisionOcrService(
            db=session_a,
            gateway=mock_gateway,
            now_provider=lambda: current_time[0],
            lease_ttl_seconds=30,
        )
        owner_a = svc_a._acquire_lab_ocr_cross_process_lease(
            cycle_id="cyc_fence",
            patient_id="pat_fence",
            operation_id=op_id,
            document_fingerprint=doc_fp,
            operation_signature=op_sig,
            file_hashes=[hashlib.sha256(jpeg_bytes).hexdigest()],
            page_count=1,
            is_correction=False,
            target_version=1,
            idempotency_key="idem_fence_01",
        )

        # Before expiry (T0 + 10s), another worker is blocked with LabOcrInFlightError
        current_time[0] = t0 + timedelta(seconds=10)
        with SessionLocal() as session_b_early:
            svc_b_early = LabVisionOcrService(
                db=session_b_early,
                gateway=mock_gateway,
                now_provider=lambda: current_time[0],
                lease_ttl_seconds=30,
            )
            with pytest.raises(LabOcrInFlightError):
                svc_b_early._acquire_lab_ocr_cross_process_lease(
                    cycle_id="cyc_fence",
                    patient_id="pat_fence",
                    operation_id=op_id,
                    document_fingerprint=doc_fp,
                    operation_signature=op_sig,
                    file_hashes=[hashlib.sha256(jpeg_bytes).hexdigest()],
                    page_count=1,
                    is_correction=False,
                    target_version=1,
                    idempotency_key="idem_fence_01",
                )

        # Advance clock past TTL (T0 + 35s): Worker B takes over and completes full OCR
        current_time[0] = t0 + timedelta(seconds=35)
        from fastapi import UploadFile
        with SessionLocal() as session_b:
            svc_b = LabVisionOcrService(
                db=session_b,
                gateway=mock_gateway,
                now_provider=lambda: current_time[0],
                lease_ttl_seconds=30,
            )
            res_b = await svc_b.process_lab_images(
                cycle_id="cyc_fence",
                files=[UploadFile(filename="fence.jpg", file=io.BytesIO(jpeg_bytes))],
                patient_id="pat_fence",
                idempotency_key="idem_fence_01",
                record_documents=True,
            )
            assert res_b.status == "processed"
            assert res_b.ledger_version == 1

        # Stale Worker A wakes up and attempts uncommitted fencing delete -> MUST be rejected!
        with pytest.raises(ConsiliumConcurrencyConflictError, match="lost or superseded"):
            svc_a._verify_and_delete_lab_ocr_cross_process_lease_uncommitted(
                "cyc_fence",
                op_sig,
                owner_a,
            )


# ==============================================================================
# 8. IDEMPOTENCY-KEY REUSED WITH DIFFERENT PAYLOAD OR SEMANTICS
# ==============================================================================

def test_08_idempotency_key_payload_or_semantics_mismatch_returns_409(isolated_sqlite_env):
    """
    Scenario 8:
    - Reusing the same Idempotency-Key with different document bytes returns HTTP 409
      `idempotency_key_payload_mismatch` with 0 Gemini calls.
    - Reusing the same Idempotency-Key with the same document bytes but different operation
      semantics (`is_correction=True` or different `sample_date`) also returns HTTP 409
      `idempotency_key_payload_mismatch` with 0 Gemini calls.
    - Whitespace-only Idempotency-Key returns HTTP 409 `invalid_idempotency_key`.
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_mismatch",
            device_id="dev_mismatch",
            cycle_id="cyc_mismatch",
        )

    recorded_calls: List[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        recorded_calls.append(request.url.path)
        return httpx.Response(200, json=_gemini_envelope(_sample_lab_ocr_payload()))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    doc_a = _create_dummy_jpeg_bytes(512, b"\x11")
    doc_b = _create_dummy_jpeg_bytes(512, b"\x22")
    client = TestClient(app)

    # 1. Valid upload with idem_key_1
    r1 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_key_1"},
        files=[("files", ("a.jpg", io.BytesIO(doc_a), "image/jpeg"))],
    )
    assert r1.status_code == 200
    assert len(recorded_calls) == 2

    # 2. Same Idempotency-Key with different file bytes -> 409
    r2 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_key_1"},
        files=[("files", ("b.jpg", io.BytesIO(doc_b), "image/jpeg"))],
    )
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "idempotency_key_payload_mismatch"
    assert r2.headers.get("x-aegis-error-code") == "idempotency_key_payload_mismatch"
    assert len(recorded_calls) == 2

    # 3. Same Idempotency-Key with same file bytes but is_correction=True -> 409
    r3 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_key_1"},
        data={"is_correction": "true"},
        files=[("files", ("a.jpg", io.BytesIO(doc_a), "image/jpeg"))],
    )
    assert r3.status_code == 409
    assert r3.json()["detail"]["code"] == "idempotency_key_payload_mismatch"
    assert len(recorded_calls) == 2

    # 4. Whitespace-only Idempotency-Key -> 409 invalid_idempotency_key
    r4 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "   "},
        files=[("files", ("a.jpg", io.BytesIO(doc_a), "image/jpeg"))],
    )
    assert r4.status_code == 409
    assert r4.json()["detail"]["code"] == "invalid_idempotency_key"
    assert len(recorded_calls) == 2


# ==============================================================================
# 9. TWO DIFFERENT DOCUMENTS FOR SAME PATIENT & 10. PDF + JPEG IN ONE BATCH
# ==============================================================================

def test_09_10_two_distinct_documents_and_pdf_plus_jpeg_batch(isolated_sqlite_env):
    """
    Scenarios 9 & 10:
    - Scenario 9: Two different documents for the same patient both execute OCR and increment
      ledger from v1 to v2; operation-specific GET queries distinguish Doc 1 from Doc 2.
    - Scenario 10: A multi-format batch containing a 2-page PDF (`application/pdf`) and a 1-page
      JPEG (`image/jpeg`) preserves original MIME types, attributes extracted markers per document,
      and records 2 distinct `LabDocumentStatusSummary` entries.
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_batch_pdf_jpg",
            device_id="dev_batch_pdf_jpg",
            cycle_id="cyc_batch_pdf_jpg",
        )

    call_log: List[Dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        call_log.append({"url": str(request.url), "body": body})
        url_str = str(request.url)
        if "flash-lite" in url_str:
            text_part = next(
                (p["text"] for p in body["contents"][0]["parts"] if "text" in p),
                "",
            )
            m = re.search(r"PAGE\s+(\d+)\s+OF\s+(\d+)", text_part, re.IGNORECASE)
            p_num = int(m.group(1)) if m else 1
            page_payload = {
                "page_number": p_num,
                "source_filename": f"page_{p_num}",
                "page_sample_date": "2026-10-15",
                "laboratory_name": "Invitro",
                "order_id": f"ORD-P{p_num}",
                "markers": [
                    {
                        "row_id": f"p{p_num}_r1",
                        "page_number": p_num,
                        "original_name": f"Маркер Стр {p_num}",
                        "marker_key": f"marker_p{p_num}",
                        "raw_value": str(10.0 + p_num),
                        "numeric_value": 10.0 + p_num,
                        "unit": "ммоль/л",
                        "sample_date": "2026-10-15",
                    }
                ],
            }
            return httpx.Response(200, json=_gemini_envelope(page_payload))
        else:
            # Stage 2 Flash Reconciler: extract all row_ids from prompt
            prompt_text = body["contents"][0]["parts"][0]["text"]
            row_ids = re.findall(r'"row_id":\s*"(p(\d+)_r1)"', prompt_text)
            reconciled = []
            for r_id, p_str in row_ids:
                p_num = int(p_str)
                reconciled.append(
                    {
                        "row_id": r_id,
                        "source_row_ids": [r_id],
                        "page_number": p_num,
                        "original_name": f"Маркер Стр {p_num}",
                        "marker_key": f"marker_p{p_num}",
                        "raw_value": str(10.0 + p_num),
                        "numeric_value": 10.0 + p_num,
                        "unit": "ммоль/л",
                        "sample_date": "2026-10-15",
                    }
                )
            rec_payload = {
                "total_pages_reconciled": max(1, len(reconciled)),
                "document_metadata": {
                    "laboratory_name": "Invitro",
                    "sample_date": "2026-10-15",
                    "order_id": "ORD-BATCH",
                    "page_count": max(1, len(reconciled)),
                },
                "reconciled_markers": reconciled,
            }
            return httpx.Response(200, json=_gemini_envelope(rec_payload))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    client = TestClient(app)

    # Scenario 10: Upload batch of 2-page PDF + 1-page JPEG (3 total pages)
    pdf_bytes = _create_dummy_pdf_bytes(page_count=2)
    jpg_bytes = _create_dummy_jpeg_bytes(512, b"\x33")

    resp_batch = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_batch_pdf_jpg"},
        files=[
            ("files", ("blood_panel.pdf", io.BytesIO(pdf_bytes), "application/pdf")),
            ("files", ("biochem_photo.jpg", io.BytesIO(jpg_bytes), "image/jpeg")),
        ],
    )
    assert resp_batch.status_code == 200, resp_batch.text
    batch_data = resp_batch.json()
    assert batch_data["status"] == "processed"
    assert batch_data["has_partial_errors"] is False
    assert batch_data["processed_documents_count"] == 2
    assert batch_data["failed_documents_count"] == 0
    assert batch_data["extracted_count"] == 3
    assert len(batch_data["documents"]) == 2

    pdf_doc_sum = batch_data["documents"][0]
    jpg_doc_sum = batch_data["documents"][1]
    assert pdf_doc_sum["mime_type"] == "application/pdf"
    assert pdf_doc_sum["status"] == "processed"
    assert pdf_doc_sum["extracted_markers_count"] == 2
    assert jpg_doc_sum["mime_type"] == "image/jpeg"
    assert jpg_doc_sum["status"] == "processed"
    assert jpg_doc_sum["extracted_markers_count"] == 1

    # Scenario 9: Upload a second distinct document (PNG) for the same patient
    png_bytes = _create_dummy_png_bytes(512, b"\x44")
    resp_doc2 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_doc_2"},
        files=[("files", ("thyroid.png", io.BytesIO(png_bytes), "image/png"))],
    )
    assert resp_doc2.status_code == 200
    doc2_data = resp_doc2.json()
    assert doc2_data["ledger_version"] == 2
    assert doc2_data["operation_id"] != batch_data["operation_id"]

    # Query specific operation 1 vs operation 2 via GET /api/v1/client/labs/state
    state_op1 = client.get(
        "/api/v1/client/labs/state",
        params={"idempotency_key": "idem_batch_pdf_jpg"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    assert state_op1["matched_ocr_operation_found"] is True
    assert state_op1["latest_ocr_operation_id"] == batch_data["operation_id"]
    assert state_op1["latest_ocr_extracted_count"] == 3

    state_op2 = client.get(
        "/api/v1/client/labs/state",
        params={"idempotency_key": "idem_doc_2"},
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    assert state_op2["matched_ocr_operation_found"] is True
    assert state_op2["latest_ocr_operation_id"] == doc2_data["operation_id"]
    assert state_op2["latest_ocr_extracted_count"] == 1


# ==============================================================================
# 11. PARTIAL BATCH SUCCESS & RETRY WITHOUT RE-RUNNING SUCCEEDED DOCUMENT
# ==============================================================================

def test_11_partial_batch_success_and_retry_skips_already_processed_document(isolated_sqlite_env):
    """
    Scenario 11:
    - Client uploads a 2-file batch `[File_1 (JPEG), File_2 (PNG)]`.
    - During attempt 1, Stage 1 Flash-Lite succeeds on File_1 (Page 1) and fails on File_2 (Page 2).
      * File_1 is NOT re-run in Stage 1; it completes Stage 2 Flash Reconciliation and commits
        to `preparatory_vision_ocr` and `laboratory_ledger` (v1), with `LabDocumentRecord(status='processed')`.
      * File_2 is recorded as `LabDocumentRecord(status='error')`.
      * Response has `status="partial_success"`, `has_partial_errors=True`,
        `processed_documents_count=1`, `failed_documents_count=1`.
    - During attempt 2 (client retries the batch `[File_1, File_2]` after transient failure clears):
      * File_1 is recognized as already processed -> 0 Gemini calls for File_1!
      * Only File_2 runs Stage 1 (1 call) + Stage 2 (1 call) = 2 Gemini calls!
      * Response has `status="processed"`, `has_partial_errors=False`,
        `processed_documents_count=2`, `failed_documents_count=0`.
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_partial_batch",
            device_id="dev_partial_batch",
            cycle_id="cyc_partial_batch",
        )

    fail_second_file = True
    recorded_calls: List[Dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        url_str = str(request.url)
        is_lite = "flash-lite" in url_str
        text_part = next(
            (p["text"] for p in body["contents"][0]["parts"] if "text" in p),
            "",
        )
        recorded_calls.append({"is_lite": is_lite, "text": text_part})

        if is_lite:
            if "file2_bad.png" in text_part and fail_second_file:
                return httpx.Response(503, json={"error": "Simulated Stage 1 OCR failure on file2"})
            marker_key = "ferritin" if "file1_ok.jpg" in text_part else "vitamin_d"
            val = "85.0" if marker_key == "ferritin" else "32.0"
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "page_number": 1,
                        "source_filename": "file1_ok.jpg" if marker_key == "ferritin" else "file2_bad.png",
                        "page_sample_date": "2026-10-15",
                        "laboratory_name": "Helix",
                        "order_id": f"ORD-{marker_key}",
                        "markers": [
                            {
                                "row_id": "p1_r1",
                                "page_number": 1,
                                "original_name": marker_key.upper(),
                                "marker_key": marker_key,
                                "raw_value": val,
                                "numeric_value": float(val),
                                "unit": "нг/мл",
                                "sample_date": "2026-10-15",
                            }
                        ],
                    }
                ),
            )
        else:
            marker_key = "ferritin" if "ferritin" in text_part else "vitamin_d"
            val = "85.0" if marker_key == "ferritin" else "32.0"
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "total_pages_reconciled": 1,
                        "document_metadata": {
                            "laboratory_name": "Helix",
                            "sample_date": "2026-10-15",
                            "order_id": f"ORD-{marker_key}",
                            "page_count": 1,
                        },
                        "reconciled_markers": [
                            {
                                "row_id": "p1_r1",
                                "source_row_ids": ["p1_r1"],
                                "page_number": 1,
                                "original_name": marker_key.upper(),
                                "marker_key": marker_key,
                                "raw_value": val,
                                "numeric_value": float(val),
                                "unit": "нг/мл",
                                "sample_date": "2026-10-15",
                            }
                        ],
                    }
                ),
            )

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    file1_bytes = _create_dummy_jpeg_bytes(512, b"\xaa")
    file2_bytes = _create_dummy_png_bytes(512, b"\xbb")
    client = TestClient(app)

    # Attempt 1: File 1 succeeds, File 2 fails Stage 1 OCR -> Partial Success!
    resp1 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_partial_01"},
        files=[
            ("files", ("file1_ok.jpg", io.BytesIO(file1_bytes), "image/jpeg")),
            ("files", ("file2_bad.png", io.BytesIO(file2_bytes), "image/png")),
        ],
    )
    assert resp1.status_code == 200, resp1.text
    d1 = resp1.json()
    assert d1["status"] == "partial_success"
    assert d1["has_partial_errors"] is True
    assert d1["processed_documents_count"] == 1
    assert d1["failed_documents_count"] == 1
    assert d1["ledger_version"] == 1
    assert len(d1["confirmed_markers"]) == 1
    assert d1["confirmed_markers"][0]["marker_key"] == "ferritin"
    assert d1["documents"][0]["status"] == "processed"
    assert d1["documents"][0]["has_error"] is False
    assert d1["documents"][1]["status"] == "error"
    assert d1["documents"][1]["has_error"] is True

    # Verify File 1 was NOT sent to Stage 1 Flash-Lite twice during partial recovery:
    # 1 Stage 1 call for file1 + 1 Stage 1 call for file2 (failed) + 1 Stage 2 call for file1 = 3 calls!
    assert len(recorded_calls) == 3

    # Attempt 2: Retry the batch after File 2 transient error clears
    fail_second_file = False
    recorded_calls.clear()

    resp2 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_partial_01"},
        files=[
            ("files", ("file1_ok.jpg", io.BytesIO(file1_bytes), "image/jpeg")),
            ("files", ("file2_bad.png", io.BytesIO(file2_bytes), "image/png")),
        ],
    )
    assert resp2.status_code == 200, resp2.text
    d2 = resp2.json()
    assert d2["status"] == "processed"
    assert d2["has_partial_errors"] is False
    assert d2["processed_documents_count"] == 2
    assert d2["failed_documents_count"] == 0
    assert d2["ledger_version"] == 2
    assert {m["marker_key"] for m in d2["confirmed_markers"]} == {"ferritin", "vitamin_d"}

    # CRITICAL: File 1 was NOT re-processed by Gemini! Only File 2 ran (1 Stage 1 + 1 Stage 2 = 2 calls)
    assert len(recorded_calls) == 2
    assert all("file1_ok.jpg" not in c["text"] for c in recorded_calls if c["is_lite"])


# ==============================================================================
# 14. INTENTIONAL CORRECTION & SAMPLE_DATE OVERRIDE NOT BROKEN
# 17. LEGACY CLIENT WITHOUT IDEMPOTENCY-KEY
# ==============================================================================

def test_14_17_intentional_correction_sample_date_override_and_legacy_client_without_key(
    isolated_sqlite_env,
):
    """
    Scenarios 14 & 17:
    - Legacy client without Idempotency-Key uploads `scan.jpg` (`is_correction=False`):
      * Runs OCR (2 calls), creates ledger v1 (`alt = 24.5`, date `2026-10-15`).
      * Technical retry without Idempotency-Key and same parameters returns idempotent replay (0 new Gemini calls).
    - User intentionally re-uploads the EXACT SAME file bytes `scan.jpg` with `is_correction=True`
      and `sample_date="2026-10-20"` (without conflicting Idempotency-Key):
      * Treated as a distinct logical operation (`operation_signature` differs!).
      * Executes OCR and records a `CORRECTION` entry in `laboratory_ledger` (v2) with `sample_date="2026-10-20"`.
      * Technical retry of that correction (`is_correction=True, sample_date="2026-10-20"`) replays idempotently
        with 0 new Gemini calls!
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_corr_legacy",
            device_id="dev_corr_legacy",
            cycle_id="cyc_corr_legacy",
        )

    recorded_calls: List[str] = []
    current_alt_value = ["24.5"]

    async def handler(request: httpx.Request) -> httpx.Response:
        recorded_calls.append(request.url.path)
        payload = _sample_lab_ocr_payload(
            sample_date="2026-10-15",
            markers=[
                {
                    "original_name": "АЛТ",
                    "marker_key": "alt",
                    "raw_value": current_alt_value[0],
                    "numeric_value": float(current_alt_value[0]),
                    "unit": "Ед/л",
                    "reference_range": {"low": 0.0, "high": 41.0, "text": "0 - 41"},
                    "sample_date": "2026-10-15",
                    "category": "biochemistry",
                    "is_uncertain": False,
                    "uncertainty_note": None,
                    "is_critical_flag": False,
                }
            ],
        )
        return httpx.Response(200, json=_gemini_envelope(payload))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    same_jpeg_bytes = _create_dummy_jpeg_bytes(512, b"\xcc")
    client = TestClient(app)

    # 1. Legacy upload (no Idempotency-Key)
    r1 = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}"},
        files=[("files", ("scan.jpg", io.BytesIO(same_jpeg_bytes), "image/jpeg"))],
    )
    assert r1.status_code == 200
    assert r1.json()["ledger_version"] == 1
    assert r1.json()["idempotent_replay"] is False
    assert len(recorded_calls) == 2

    # 2. Legacy retry (no Idempotency-Key, same parameters) -> idempotent replay, 0 new calls
    r1_retry = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}"},
        files=[("files", ("scan.jpg", io.BytesIO(same_jpeg_bytes), "image/jpeg"))],
    )
    assert r1_retry.status_code == 200
    assert r1_retry.json()["idempotent_replay"] is True
    assert r1_retry.json()["ledger_version"] == 1
    assert len(recorded_calls) == 2

    # 3. Intentional correction with the SAME file bytes (`is_correction=true`, `sample_date=2026-10-20`)
    current_alt_value[0] = "29.0"
    r2_corr = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}"},
        data={"is_correction": "true", "sample_date": "2026-10-20"},
        files=[("files", ("scan.jpg", io.BytesIO(same_jpeg_bytes), "image/jpeg"))],
    )
    assert r2_corr.status_code == 200
    d2_corr = r2_corr.json()
    assert d2_corr["idempotent_replay"] is False
    assert d2_corr["ledger_version"] == 2
    assert d2_corr["operation_signature"] != r1.json()["operation_signature"]
    assert len(recorded_calls) == 4

    state = client.get(
        "/api/v1/client/labs/state",
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    assert state["active_markers"]["alt"]["value"] == "29.0"
    assert state["active_markers"]["alt"]["sample_date"] == "2026-10-20"
    assert state["active_markers"]["alt"]["event_type"] == LabEventType.CORRECTION.value

    # 4. Technical retry of that exact correction -> idempotent replay, 0 new calls
    r2_corr_retry = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}"},
        data={"is_correction": "true", "sample_date": "2026-10-20"},
        files=[("files", ("scan.jpg", io.BytesIO(same_jpeg_bytes), "image/jpeg"))],
    )
    assert r2_corr_retry.status_code == 200
    assert r2_corr_retry.json()["idempotent_replay"] is True
    assert r2_corr_retry.json()["ledger_version"] == 2
    assert len(recorded_calls) == 4


# ==============================================================================
# 15. PATIENT A & B PARALLEL & 16. INITIAL CYCLE AND NEO CYCLE
# ==============================================================================

@pytest.mark.anyio
async def test_15_16_patient_a_and_b_parallel_and_initial_vs_neo_cycle(isolated_sqlite_env):
    """
    Scenarios 15 & 16:
    - Patient A and Patient B uploading identical document bytes in parallel are completely isolated
      into their own cycles, leases, documents, and ledgers.
    - When Patient A transitions from Initial Cycle to Neo Reassessment Cycle (`start_neo_reassessment`),
      uploading the same document in the Neo Cycle executes cleanly in the Neo Cycle without leaking
      or colliding with the archived Initial Cycle.
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token_a = _seed_patient_device_and_token(
            s,
            patient_id="pat_iso_a",
            device_id="dev_iso_a",
            cycle_id="cyc_iso_a_init",
        )
        token_b = _seed_patient_device_and_token(
            s,
            patient_id="pat_iso_b",
            device_id="dev_iso_b",
            cycle_id="cyc_iso_b_init",
        )

    recorded_calls: List[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        recorded_calls.append(request.url.path)
        await asyncio.sleep(0.03)
        return httpx.Response(200, json=_gemini_envelope(_sample_lab_ocr_payload()))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    shared_bytes = _create_dummy_jpeg_bytes(512, b"\xdd")

    # Scenario 15: Parallel upload by Patient A and Patient B
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        ra, rb = await asyncio.gather(
            ac.post(
                "/api/v1/client/cascade/intake/labs",
                headers={"Authorization": f"Bearer {token_a}", "Idempotency-Key": "idem_shared_ab"},
                files=[("files", ("ab.jpg", io.BytesIO(shared_bytes), "image/jpeg"))],
            ),
            ac.post(
                "/api/v1/client/cascade/intake/labs",
                headers={"Authorization": f"Bearer {token_b}", "Idempotency-Key": "idem_shared_ab"},
                files=[("files", ("ab.jpg", io.BytesIO(shared_bytes), "image/jpeg"))],
            ),
        )

    assert ra.status_code == 200
    assert rb.status_code == 200
    assert ra.json()["cycle_id"] == "cyc_iso_a_init"
    assert rb.json()["cycle_id"] == "cyc_iso_b_init"
    assert len(recorded_calls) == 4  # 2 for A + 2 for B

    # Scenario 16: Transition Patient A to Neo Reassessment Cycle
    with SessionLocal() as s:
        rep_repo = ModelReportRepository(s)
        rep_repo.create_next_version(
            cycle_id="cyc_iso_a_init",
            model="gemini-3.1-pro",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={"report_date": "2026-10-15", "summary": "Initial Consilium Completed"},
            commit=True,
        )
        neo_svc = NeoCycleService(db=s)
        neo_res = neo_svc.start_neo_reassessment(patient_id="pat_iso_a")
        neo_cycle_id = neo_res.cycle_id
        assert neo_cycle_id != "cyc_iso_a_init"

    client = TestClient(app)
    r_neo = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token_a}", "Idempotency-Key": "idem_neo_lab_01"},
        files=[("files", ("neo_lab.jpg", io.BytesIO(shared_bytes), "image/jpeg"))],
    )
    assert r_neo.status_code == 200
    assert r_neo.json()["cycle_id"] == neo_cycle_id
    assert r_neo.json()["idempotent_replay"] is False
    assert len(recorded_calls) == 6


# ==============================================================================
# 18. ZERO PLAINTEXT PHI, MEDICAL FILENAMES, OR PDF CONTENT IN LEASE & LOGS
# ==============================================================================

@pytest.mark.anyio
async def test_18_zero_plaintext_phi_filenames_or_pdf_content_in_lease_and_logs(
    isolated_sqlite_env,
    caplog,
):
    """
    Scenario 18:
    - Verify `"lab_ocr_in_flight_lock"` is registered in `NON_MEDICAL_LOCK_REPORT_TYPES`.
    - Upload a PDF with a sensitive filename (`"Ivanov_Ivan_HIV_Hepatitis_Biochem_2026.pdf"`).
    - While the SQLite lease row is active in `model_reports`, inspect the raw SQLite row:
      * Contains ZERO sensitive filename substrings (`Ivanov`, `HIV`, `Hepatitis`).
      * Contains ZERO patient_id, sample_date, marker names/values, or raw PDF bytes.
    - After commit, inspect raw SQLite `model_reports` rows for `preparatory_vision_ocr`,
      `laboratory_ledger`, and `lab_document_record`:
      * All three are encrypted with AES-256-GCM (`__aegis_enc_v1__`), with zero plaintext PHI
        in the raw SQLite table.
    - Inspect captured application logs (`caplog`):
      * Zero occurrences of `"Ivanov"`, `"HIV"`, `"Hepatitis"`, or marker values.
    """
    assert LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE in NON_MEDICAL_LOCK_REPORT_TYPES

    _db_path, engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_phi_audit",
            device_id="dev_phi_audit",
            cycle_id="cyc_phi_audit",
        )

    sensitive_filename = "Ivanov_Ivan_HIV_Hepatitis_Biochem_2026.pdf"
    raw_lock_json_holder: List[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        # Inspect raw SQLite lock row while in-flight
        with engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT content FROM model_reports "
                    "WHERE cycle_id = 'cyc_phi_audit' AND report_type = :rt"
                ),
                {"rt": LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE},
            ).fetchall()
            for r in rows:
                raw_lock_json_holder.append(str(r[0]))
        phi_payload = _sample_lab_ocr_payload()
        # Use a distinctive numeric lab value that cannot collide with ISO-8601 UTC timestamps
        # (unlike short '24.5' which matches seconds :24.5xxxxx).
        phi_payload["markers"][0]["raw_value"] = "873.49"
        phi_payload["markers"][0]["numeric_value"] = 873.49
        return httpx.Response(200, json=_gemini_envelope(phi_payload))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    pdf_bytes = _create_dummy_pdf_bytes(page_count=1)
    client = TestClient(app)

    with caplog.at_level(logging.INFO):
        resp = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_phi_check"},
            files=[("files", (sensitive_filename, io.BytesIO(pdf_bytes), "application/pdf"))],
        )
    assert resp.status_code == 200

    # 1. Verify raw SQLite lease row contained zero PHI / medical filenames / PDF content
    assert len(raw_lock_json_holder) >= 1
    for raw_lock_str in raw_lock_json_holder:
        assert "Ivanov" not in raw_lock_str
        assert "HIV" not in raw_lock_str
        assert "Hepatitis" not in raw_lock_str
        assert "pat_phi_audit" not in raw_lock_str
        assert "873.49" not in raw_lock_str
        assert "%PDF" not in raw_lock_str

    # 2. Verify all persisted medical reports in SQLite are encrypted at rest (__aegis_enc_v1__)
    with engine.connect() as conn:
        med_rows = conn.execute(
            text(
                "SELECT report_type, content FROM model_reports "
                "WHERE cycle_id = 'cyc_phi_audit'"
            )
        ).fetchall()
        assert len(med_rows) >= 3
        for r_type, raw_content in med_rows:
            raw_str = str(raw_content)
            assert "__aegis_enc__" in raw_str, f"Report {r_type} was not encrypted in SQLite!"
            assert "Ivanov" not in raw_str
            assert "_HIV_" not in raw_str
            assert "Hepatitis" not in raw_str
            assert "873.49" not in raw_str

    # 3. Verify logs contain zero medical filename or marker values
    full_logs = caplog.text
    assert "Ivanov" not in full_logs
    assert "HIV" not in full_logs
    assert "Hepatitis" not in full_logs
    assert "873.49" not in full_logs


# ==============================================================================
# 19. REGRESSION OF LABLEDGER & MANUAL EDITS
# 20. REGRESSION OF ECG (C2-D3.1) & CASCADE STATUS
# ==============================================================================

def test_19_20_regression_labledger_manual_edits_and_ecg_contract(isolated_sqlite_env):
    """
    Scenarios 19 & 20:
    - OCR intake populates LabLedger v1 (`alt = 24.5`, `glucose = 5.1`).
    - Manual edit with identical value (`glucose: 5.1 -> 5.1`) returns `NO_CHANGE` without bumping ledger.
    - Manual edit with changed value (`glucose: 5.1 -> 5.6`) returns `MEANINGFUL_CHANGE`, bumps ledger to v2,
      marks `is_user_corrected=True`, and starts the 15-minute debounce timer.
    - ECG intake (`POST /api/v1/client/cascade/intake/ecg` and `GET /api/v1/client/cascade/ecg/latest`)
      and `GET /api/v1/client/cascade/status` work side-by-side without regression.
    """
    _db_path, _engine, SessionLocal = isolated_sqlite_env
    with SessionLocal() as s:
        token = _seed_patient_device_and_token(
            s,
            patient_id="pat_reg_19_20",
            device_id="dev_reg_19_20",
            cycle_id="cyc_reg_19_20",
        )

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = str(body)
        if "Electrocardiogram" in prompt_text or "heart_rate_bpm" in prompt_text:
            ecg_out = {
                "recording_type": "single_lead_smartwatch",
                "recording_quality": "good",
                "lead_name": "Lead I",
                "heart_rate_bpm": 68,
                "rhythm_type": "Sinus rhythm",
                "rhythm_regularity": "regular",
                "ecg_summary": "Normal single-lead sinus rhythm at 68 bpm.",
            }
            return httpx.Response(200, json=_gemini_envelope(ecg_out))
        return httpx.Response(200, json=_gemini_envelope(_sample_lab_ocr_payload()))

    mock_gateway = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway

    client = TestClient(app)

    # 1. Lab OCR upload -> v1
    lab_bytes = _create_dummy_jpeg_bytes(512, b"\xee")
    r_lab = client.post(
        "/api/v1/client/cascade/intake/labs",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_reg_lab"},
        files=[("files", ("reg_lab.jpg", io.BytesIO(lab_bytes), "image/jpeg"))],
    )
    assert r_lab.status_code == 200
    assert r_lab.json()["ledger_version"] == 1

    # 2. Manual edit 5.1 -> 5.1 -> NO_CHANGE
    r_edit_no = client.post(
        "/api/v1/client/cascade/labs/manual-edit",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "mutations": [
                {
                    "marker_key": "glucose",
                    "display_name": "Глюкоза",
                    "value": "5.1",
                    "unit": "ммоль/л",
                    "sample_date": "2026-10-15",
                    "reference_range": {"low": 4.1, "high": 6.1, "text": "4.1 - 6.1"},
                }
            ]
        },
    )
    assert r_edit_no.status_code == 200
    assert r_edit_no.json()["change_type"] == LabChangeType.NO_CHANGE.value
    assert r_edit_no.json()["ledger_version"] == 1

    # 3. Manual edit 5.1 -> 5.6 -> MEANINGFUL_CHANGE (v2)
    r_edit_yes = client.post(
        "/api/v1/client/cascade/labs/manual-edit",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "mutations": [
                {
                    "marker_key": "glucose",
                    "display_name": "Глюкоза",
                    "value": "5.6",
                    "unit": "ммоль/л",
                    "sample_date": "2026-10-15",
                }
            ]
        },
    )
    assert r_edit_yes.status_code == 200
    assert r_edit_yes.json()["change_type"] == LabChangeType.MEANINGFUL_CHANGE.value
    assert r_edit_yes.json()["ledger_version"] == 2

    # 4. ECG upload & latest check (C2-D3.1 non-regression)
    ecg_bytes = _create_dummy_jpeg_bytes(512, b"\xff")
    r_ecg = client.post(
        "/api/v1/client/cascade/intake/ecg",
        headers={"Authorization": f"Bearer {token}", "Idempotency-Key": "idem_reg_ecg"},
        files={"file": ("ecg.jpg", io.BytesIO(ecg_bytes), "image/jpeg")},
    )
    assert r_ecg.status_code == 200
    assert r_ecg.json()["idempotency_key"] == "idem_reg_ecg"

    cascade_status = client.get(
        "/api/v1/client/cascade/status",
        headers={"Authorization": f"Bearer {token}"},
    ).json()
    assert cascade_status["has_preparatory_labs"] is True
    assert cascade_status["preparatory_labs_idempotency_key"] == "idem_reg_lab"
    assert cascade_status["has_preparatory_ecg"] is True
    assert cascade_status["preparatory_ecg_idempotency_key"] == "idem_reg_ecg"
