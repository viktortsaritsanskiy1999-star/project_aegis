from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Tuple

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event, text as sql_text
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaVitalsAlertContext,
    AthenaWeeklyWrapupOutput,
)
from app.schemas.consilium import AegisAgentRole
from app.schemas.privacy import PrivacyLevel
from app.security.auth import DeviceSession, require_device_session
from app.security.orm_encryption import (
    NON_MEDICAL_LOCK_REPORT_TYPES,
    register_orm_encryption,
    reset_encryption_service_cache,
)
from app.security.tokens import (
    SCOPE_CHAT_READ,
    SCOPE_CHAT_WRITE,
)
from app.services.athena_chat_service import (
    ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE,
    ATHENA_CHAT_TURN_REPORT_TYPE,
    AthenaChatInFlightError,
    AthenaChatLeaseLostError,
    AthenaChatService,
)
from app.services.gemini_gateway import GeminiGateway, GeminiGatewayError
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.primary_consilium_service import (
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
)
from app.services.weekly_consilium_service import (
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CLINICAL_LOG_REPORT_TYPE,
    WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
    WeeklyConsiliumService,
)


def _gemini_envelope(text: str) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": text}],
                }
            }
        ]
    }


def _athena_reply_with_clinical_report(
    user_reply: str,
    *,
    summary: str = "Automated clinical turn observation",
    severity: int = 1,
) -> str:
    report_payload = {
        "status": "NORMAL",
        "symptoms_mentioned": [],
        "subjective_wellbeing_score": 8,
        "adherence_to_plan": "HIGH",
        "red_flags": False,
        "summary_for_master": summary,
    }
    return f"{user_reply}\n[CLINICAL_REPORT]\n{json.dumps(report_payload, ensure_ascii=False)}\n[/CLINICAL_REPORT]"


def _create_file_session_factory(db_path: Path) -> Tuple[Any, sessionmaker]:
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15.0},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, factory


def _seed_patient_and_cycle(
    session: Session,
    *,
    patient_id: str,
    cycle_id: str,
    device_id: str = "dev_c2d1_1",
) -> None:
    if session.get(Patient, patient_id) is None:
        session.add(
            Patient(
                patient_id=patient_id,
                status="active",
            )
        )

    cycle = (
        session.query(MedicalCycle)
        .filter(MedicalCycle.cycle_id == cycle_id)
        .first()
    )
    if cycle is None:
        cycle = MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
        )
        session.add(cycle)
    session.commit()

    repo = ModelReportRepository(session)
    if not repo.list_server_only(cycle_id, PREPARATORY_ANAMNESIS_REPORT_TYPE):
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"structured_narrative": f"Anamnesis for {patient_id}"},
        )
    if not repo.list_server_only(cycle_id, "chief_physician_internal"):
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
                "pro_general_shelf": "Focus on sleep hygiene, hydration, and daily pulse monitoring.",
                "pro_training_shelf": "Mild autonomic lability under stress.",
            },
        )
    if not repo.list_server_only(cycle_id, "deputy_chief_physician_internal"):
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3-flash-preview",
            report_type="deputy_chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": AegisAgentRole.DEPUTY_CHIEF_PHYSICIAN.value,
                "flash_general_shelf": "Stable baseline vitals.",
            },
        )
    if not repo.list_client_facing(cycle_id, "user_overall_report"):
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={"title": "Primary Summary", "summary": "Completed primary consilium."},
        )


# ==============================================================================
# A. 10 CONCURRENT REQUESTS OF THE SAME MESSAGE -> 1 GEMINI CALL, 1 TURN IN DB
# ==============================================================================


def test_a_10_concurrent_requests_same_message_single_gemini_call(tmp_path: Path):
    """
    Scenario A:
    10 concurrent requests with the same (patient_id, cycle_id, idempotency_key)
    across 10 independent workers (isolated lock_registry={} and separate SQLite
    sessions) result in:
    - gemini_calls == 1;
    - 1 turn in DB (2 chat history messages: 1 user + 1 curator);
    - all 10 requests receive the identical response and message_id.
    """
    db_path = tmp_path / "c2d1_1_10_concurrent.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_a"
    cycle_id = "cycle_c2d1_1_a"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    gemini_calls = {"count": 0}
    calls_lock = threading.Lock()
    barrier = threading.Barrier(10, timeout=10.0)

    async def _handler(request: httpx.Request) -> httpx.Response:
        with calls_lock:
            gemini_calls["count"] += 1
            call_num = gemini_calls["count"]
        await asyncio.sleep(0.08)
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    f"Единственный ответ Афины (вызов #{call_num})",
                    summary="10-way concurrent idempotent turn",
                )
            ),
        )

    responses: List[Any] = []
    errors: List[BaseException] = []
    res_lock = threading.Lock()

    def _worker(idx: int) -> None:
        try:
            with SessionFactory() as s:
                gw = GeminiGateway(
                    api_key="test-key",
                    transport=httpx.MockTransport(_handler),
                    sleep_func=lambda _: asyncio.sleep(0),
                )
                svc = AthenaChatService(db=s, gateway=gw, lock_registry={})
                barrier.wait()
                resp = asyncio.run(
                    svc.handle_turn(
                        patient_id=patient_id,
                        cycle_id=cycle_id,
                        request=AthenaChatRequest(
                            event_type="user_message",
                            message="После прогулки пульс 88, чувствую себя спокойно.",
                            idempotency_key="idem_c2d1_1_ten_concurrent",
                        ),
                    )
                )
                with res_lock:
                    responses.append(resp)
        except BaseException as exc:
            with res_lock:
                errors.append(exc)

    try:
        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)

        assert not errors, f"Unexpected errors across 10 workers: {errors}"
        assert len(responses) == 10
        assert gemini_calls["count"] == 1

        first_msg_id = responses[0].message_id
        first_reply = responses[0].reply
        for r in responses:
            assert r.message_id == first_msg_id
            assert r.reply == first_reply

        with SessionFactory() as verify_db:
            weekly = WeeklyConsiliumService(db=verify_db)
            rep_repo = ModelReportRepository(verify_db)
            history = weekly.get_athena_chat_history(cycle_id)
            assert len(history) == 2
            assert history[0]["sender"] == "user"
            assert history[1]["sender"] == "curator"
            assert len(rep_repo.list_server_only(cycle_id, ATHENA_CHAT_TURN_REPORT_TYPE)) == 1
            assert len(rep_repo.list_server_only(cycle_id, ATHENA_CLINICAL_LOG_REPORT_TYPE)) == 1
            assert (
                verify_db.query(ModelReport)
                .filter(ModelReport.report_type == ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE)
                .count()
                == 0
            )
    finally:
        engine.dispose()


# ==============================================================================
# B. TWO INDEPENDENT OS PROCESSES -> 1 GEMINI CALL, 1 TURN IN DB
# ==============================================================================


def test_b_two_separate_os_processes_same_idempotency_key_single_gemini_call(tmp_path: Path):
    """
    Scenario B:
    Two completely separate OS processes (subprocess.Popen) with zero shared memory
    or shared asyncio.Lock execute handle_turn concurrently against the same SQLite
    database file with the same (patient_id, cycle_id, idempotency_key).
    Verifies:
    - Total Gemini calls across both OS processes == 1;
    - Both OS processes return identical message_id and reply;
    - Exactly 1 turn is persisted in SQLite.
    """
    db_path = tmp_path / "c2d1_1_multiprocess.db"
    calls_dir = tmp_path / "gemini_calls"
    calls_dir.mkdir(parents=True, exist_ok=True)
    ready_dir = tmp_path / "ready_flags"
    ready_dir.mkdir(parents=True, exist_ok=True)

    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_b"
    cycle_id = "cycle_c2d1_1_b"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)
    engine.dispose()

    worker_script = tmp_path / "mp_athena_worker.py"
    worker_script.write_text(
        """
import asyncio
import json
from pathlib import Path
import sys
import time
import uuid
import httpx
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.schemas.chat import AthenaChatRequest
from app.services.athena_chat_service import AthenaChatService
from app.services.gemini_gateway import GeminiGateway

db_path = Path(sys.argv[1])
calls_dir = Path(sys.argv[2])
ready_dir = Path(sys.argv[3])
worker_id = sys.argv[4]
patient_id = sys.argv[5]
cycle_id = sys.argv[6]
idem_key = sys.argv[7]

engine = create_engine(
    f"sqlite:///{db_path}",
    connect_args={"check_same_thread": False, "timeout": 15.0},
)

@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA synchronous=NORMAL")
    cursor.execute("PRAGMA busy_timeout=15000")
    cursor.close()

SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

async def _handler(request: httpx.Request) -> httpx.Response:
    marker = calls_dir / f"call_{worker_id}_{uuid.uuid4().hex}.txt"
    marker.write_text(worker_id, encoding="utf-8")
    await asyncio.sleep(0.25)
    report_payload = {
        "agent_role": "athena_curator",
        "event_type": "daily_check_in",
        "clinical_summary": f"Multiprocess summary by {worker_id}",
        "severity_score": 1,
        "detected_triggers": [],
        "recommended_next_focus": "Continue observation",
        "emergency_triggered": False,
    }
    text = f"Межпроцессный ответ Афины от {worker_id}\\n[CLINICAL_REPORT]\\n{json.dumps(report_payload)}\\n[/CLINICAL_REPORT]"
    return httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": text}]}}]},
    )

async def main():
    (ready_dir / f"ready_{worker_id}").write_text("1", encoding="utf-8")
    deadline = time.time() + 10.0
    while len(list(ready_dir.glob("ready_*"))) < 2 and time.time() < deadline:
        await asyncio.sleep(0.01)

    with SessionFactory() as s:
        gw = GeminiGateway(
            api_key="test-key",
            transport=httpx.MockTransport(_handler),
            sleep_func=lambda _: asyncio.sleep(0),
        )
        svc = AthenaChatService(db=s, gateway=gw)
        resp = await svc.handle_turn(
            patient_id=patient_id,
            cycle_id=cycle_id,
            request=AthenaChatRequest(
                event_type="user_message",
                message="Проверка межпроцессной идемпотентности.",
                idempotency_key=idem_key,
            ),
        )
        print(json.dumps({"message_id": resp.message_id, "reply": resp.reply}, ensure_ascii=False))

try:
    asyncio.run(main())
finally:
    engine.dispose()
""",
        encoding="utf-8",
    )

    backend_root = str(Path(__file__).resolve().parents[1])
    env = dict(**__import__("os").environ)
    env["PYTHONPATH"] = backend_root

    p1 = subprocess.Popen(
        [
            sys.executable,
            str(worker_script),
            str(db_path),
            str(calls_dir),
            str(ready_dir),
            "proc_1",
            patient_id,
            cycle_id,
            "idem_c2d1_1_mp_001",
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
            patient_id,
            cycle_id,
            "idem_c2d1_1_mp_001",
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

    data1 = json.loads(out1.strip().splitlines()[-1])
    data2 = json.loads(out2.strip().splitlines()[-1])

    call_markers = list(calls_dir.glob("call_*.txt"))
    assert len(call_markers) == 1, f"Expected 1 Gemini call across 2 OS processes, got {len(call_markers)}"
    assert data1["message_id"] == data2["message_id"]
    assert data1["reply"] == data2["reply"]

    v_engine, VSessionFactory = _create_file_session_factory(db_path)
    try:
        with VSessionFactory() as verify_db:
            weekly = WeeklyConsiliumService(db=verify_db)
            rep_repo = ModelReportRepository(verify_db)
            assert len(weekly.get_athena_chat_history(cycle_id)) == 2
            assert len(rep_repo.list_server_only(cycle_id, ATHENA_CHAT_TURN_REPORT_TYPE)) == 1
    finally:
        v_engine.dispose()


# ==============================================================================
# C. RETRY DURING IN-FLIGHT -> ZERO SECOND GEMINI CALL, DETERMINISTIC 409 OR REPLAY
# ==============================================================================


@pytest.mark.anyio
async def test_c_retry_during_in_flight_waits_or_returns_409_with_zero_second_gemini_call(tmp_path: Path):
    """
    Scenario C:
    While Request 1 is in-flight inside Gemini:
    1) A retry whose wait window expires while Request 1 is still executing receives
       a deterministic HTTP 409 (`code == "athena_chat_in_flight"`, `Retry-After` header)
       with ZERO second Gemini calls.
    2) Once Request 1 completes, a subsequent retry with the same idempotency_key
       receives HTTP 200 with the saved turn and still total gemini_calls == 1.
    """
    db_path = tmp_path / "c2d1_1_in_flight.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_c"
    cycle_id = "cycle_c2d1_1_c"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    gemini_started = asyncio.Event()
    release_gemini = asyncio.Event()
    gemini_calls = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        gemini_calls["count"] += 1
        gemini_started.set()
        await release_gemini.wait()
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    "Ответ после завершения in-flight генерации.",
                    summary="In-flight completion",
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )

    try:
        with SessionFactory() as s1, SessionFactory() as s2:
            svc1 = AthenaChatService(db=s1, gateway=gw, lock_registry={})
            # Short wait timeout on Worker 2 to verify deterministic 409 while Worker 1 is still generating
            svc2 = AthenaChatService(
                db=s2,
                gateway=gw,
                lock_registry={},
                lease_wait_timeout_seconds=0.04,
            )

            req = AthenaChatRequest(
                event_type="user_message",
                message="Моё сообщение во время долгой генерации.",
                idempotency_key="idem_c2d1_1_inflight_001",
            )

            t1 = asyncio.create_task(
                svc1.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)
            )
            await asyncio.wait_for(gemini_started.wait(), timeout=3.0)
            assert gemini_calls["count"] == 1

            # Retry arrives on Worker 2 while Worker 1 is still in-flight -> raises AthenaChatInFlightError
            with pytest.raises(AthenaChatInFlightError) as exc_info:
                await svc2.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)

            assert exc_info.value.cycle_id == cycle_id
            assert exc_info.value.idempotency_key == "idem_c2d1_1_inflight_001"
            assert exc_info.value.same_key is True
            assert gemini_calls["count"] == 1

            # Also verify router endpoint raises HTTPException 409 with code="athena_chat_in_flight" and Retry-After
            from fastapi import HTTPException
            from app.routers.client_chat import athena_chat_turn_endpoint

            now = datetime.now(timezone.utc)
            dev_session = DeviceSession(
                patient_id=patient_id,
                device_id="dev_c2d1_1",
                jti="jti_c2d1_1",
                family_id="fam_c2d1_1",
                scope=f"{SCOPE_CHAT_READ} {SCOPE_CHAT_WRITE}",
                scopes=frozenset({SCOPE_CHAT_READ, SCOPE_CHAT_WRITE}),
                issued_at=now,
                expires_at=now,
            )
            orig_init = AthenaChatService.__init__

            def _fast_wait_init(self, *args, **kwargs):
                kwargs.setdefault("lease_wait_timeout_seconds", 0.03)
                orig_init(self, *args, **kwargs)

            AthenaChatService.__init__ = _fast_wait_init
            try:
                with SessionFactory() as router_db:
                    with pytest.raises(HTTPException) as http_exc:
                        await athena_chat_turn_endpoint(
                            payload=req,
                            session=dev_session,
                            _scope=dev_session,
                            db=router_db,
                            gateway=gw,
                            now_provider=lambda: datetime.now(timezone.utc),
                        )
                    assert http_exc.value.status_code == 409
                    assert (http_exc.value.headers or {}).get("Retry-After") is not None
                    detail = http_exc.value.detail
                    assert isinstance(detail, dict)
                    assert detail["code"] == "athena_chat_in_flight"
                    assert detail["in_flight"] is True
                    assert detail["same_key"] is True
            finally:
                AthenaChatService.__init__ = orig_init

            # Still only 1 Gemini call
            assert gemini_calls["count"] == 1

            # Release Worker 1
            release_gemini.set()
            resp1 = await t1
            assert resp1.reply == "Ответ после завершения in-flight генерации."
            assert gemini_calls["count"] == 1

            # Now Worker 2 retries after Worker 1 finished -> HTTP 200 idempotent replay with 0 new Gemini calls
            resp2 = await svc2.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)
            assert resp2.message_id == resp1.message_id
            assert resp2.reply == resp1.reply
            assert gemini_calls["count"] == 1
    finally:
        engine.dispose()


# ==============================================================================
# D. RETRY AFTER SUCCESSFUL COMMIT -> SAVED RESPONSE, 0 NEW GEMINI CALLS
# ==============================================================================


@pytest.mark.anyio
async def test_d_retry_after_successful_commit_returns_saved_response_zero_gemini_calls(tmp_path: Path):
    """
    Scenario D:
    Retry with the same idempotency_key after a successful commit returns the saved
    AthenaChatResponse with 0 new Gemini calls.
    """
    db_path = tmp_path / "c2d1_1_post_commit.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_d"
    cycle_id = "cycle_c2d1_1_d"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    gemini_calls = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        gemini_calls["count"] += 1
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    "Сохранённый ответ Афины.",
                    summary="Post-commit replay test",
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )

    try:
        req = AthenaChatRequest(
            event_type="user_message",
            message="Принял утренние препараты вовремя.",
            idempotency_key="idem_c2d1_1_post_commit",
        )
        with SessionFactory() as s1:
            svc1 = AthenaChatService(db=s1, gateway=gw, lock_registry={})
            resp1 = await svc1.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)

        assert gemini_calls["count"] == 1

        with SessionFactory() as s2:
            svc2 = AthenaChatService(db=s2, gateway=gw, lock_registry={})
            resp2 = await svc2.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)

        assert gemini_calls["count"] == 1
        assert resp2.message_id == resp1.message_id
        assert resp2.reply == resp1.reply
        assert resp2.created_at == resp1.created_at
    finally:
        engine.dispose()


# ==============================================================================
# E. GEMINI ERROR -> LEASE RELEASED IMMEDIATELY, SUBSEQUENT RETRY SUCCEEDS
# ==============================================================================


@pytest.mark.anyio
async def test_e_gemini_failure_releases_lease_and_allows_clean_retry(tmp_path: Path):
    """
    Scenario E:
    When Gemini fails on the first attempt:
    - The cross-process SQLite lease is released immediately in `finally:`;
    - Zero partial turn or history records are saved;
    - A subsequent retry with the exact same idempotency_key succeeds cleanly.
    """
    db_path = tmp_path / "c2d1_1_gemini_error.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_e"
    cycle_id = "cycle_c2d1_1_e"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    attempt_counter = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        attempt_counter["count"] += 1
        if attempt_counter["count"] == 1:
            return httpx.Response(503, json={"error": {"message": "Upstream unavailable"}})
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    "Ответ Афины после успешного повтора.",
                    summary="Recovered after Gemini failure",
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=lambda _: asyncio.sleep(0),
    )

    try:
        req = AthenaChatRequest(
            event_type="user_message",
            message="Чувствую небольшую усталость вечером.",
            idempotency_key="idem_c2d1_1_error_retry",
        )
        with SessionFactory() as s1:
            svc1 = AthenaChatService(db=s1, gateway=gw, lock_registry={})
            with pytest.raises((GeminiGatewayError, Exception)):
                await svc1.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)

        # Verify lease was released and zero partial history exists
        with SessionFactory() as check_db:
            assert (
                check_db.query(ModelReport)
                .filter(ModelReport.report_type == ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE)
                .count()
                == 0
            )
            weekly = WeeklyConsiliumService(db=check_db)
            assert weekly.get_athena_chat_history(cycle_id) == []

        # Retry with the exact same idempotency_key -> succeeds cleanly
        with SessionFactory() as s2:
            svc2 = AthenaChatService(db=s2, gateway=gw, lock_registry={})
            resp2 = await svc2.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)
            assert resp2.reply == "Ответ Афины после успешного повтора."

        with SessionFactory() as verify_db:
            weekly = WeeklyConsiliumService(db=verify_db)
            assert len(weekly.get_athena_chat_history(cycle_id)) == 2
    finally:
        engine.dispose()


# ==============================================================================
# F. CLIENT TIMEOUT DURING SERVER PROCESSING -> SINGLE RESPONSE WITHOUT DUPLICATES
# ==============================================================================


@pytest.mark.anyio
async def test_f_client_timeout_during_server_processing_completes_and_replays_without_duplicates(
    tmp_path: Path,
):
    """
    Scenario F:
    - Request 1 times out on the client (`asyncio.wait_for` raises TimeoutError at 40ms)
      while the server continues shielded Gemini processing (150ms);
    - Immediate retry with the same idempotency_key waits for the in-flight shielded turn
      to finish and receives the committed response with 0 extra Gemini calls;
    - Exactly 1 turn exists in the database.
    """
    db_path = tmp_path / "c2d1_1_client_timeout.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_f"
    cycle_id = "cycle_c2d1_1_f"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    gemini_calls = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        gemini_calls["count"] += 1
        await asyncio.sleep(0.14)
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    "Ответ, завершившийся на сервере после клиентского таймаута.",
                    summary="Completed after client timeout",
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )

    try:
        req = AthenaChatRequest(
            event_type="user_message",
            message="Сообщение, отправленное перед обрывом соединения на клиенте.",
            idempotency_key="idem_c2d1_1_client_timeout_001",
        )
        with SessionFactory() as s1, SessionFactory() as s2:
            svc1 = AthenaChatService(db=s1, gateway=gw, lock_registry={})
            svc2 = AthenaChatService(db=s2, gateway=gw, lock_registry={})

            # 1. Client times out after 35ms while server is still in Gemini (140ms)
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(
                    svc1.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req),
                    timeout=0.035,
                )

            # 2. Client immediately retries on a new connection/worker with the same idempotency_key
            retry_resp = await svc2.handle_turn(
                patient_id=patient_id, cycle_id=cycle_id, request=req
            )
            assert retry_resp.reply == "Ответ, завершившийся на сервере после клиентского таймаута."
            assert gemini_calls["count"] == 1

        with SessionFactory() as verify_db:
            weekly = WeeklyConsiliumService(db=verify_db)
            rep_repo = ModelReportRepository(verify_db)
            assert len(weekly.get_athena_chat_history(cycle_id)) == 2
            assert len(rep_repo.list_server_only(cycle_id, ATHENA_CHAT_TURN_REPORT_TYPE)) == 1
    finally:
        engine.dispose()


# ==============================================================================
# G. LEASE EXPIRATION AND FENCING OF STALE OWNER
# ==============================================================================


@pytest.mark.anyio
async def test_g_expired_lease_takeover_and_stale_owner_fencing(tmp_path: Path):
    """
    Scenario G:
    - Worker 1 acquires the lease with a short TTL (`lease_ttl_seconds=0.06`) and its
      heartbeat is suppressed while Worker 1 stalls in Gemini;
    - Worker 1's lease expires and is taken over by Worker 2, which completes and
      commits Turn 2;
    - When Worker 1 wakes up and attempts to persist its stale result, it is fenced by
      `AthenaChatLeaseLostError` and rolls back without overwriting Worker 2's committed turn.
    """
    db_path = tmp_path / "c2d1_1_lease_fencing.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_g"
    cycle_id = "cycle_c2d1_1_g"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    w1_in_gemini = asyncio.Event()
    release_w1 = asyncio.Event()
    call_idx = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        call_idx["count"] += 1
        my_call = call_idx["count"]
        if my_call == 1:
            w1_in_gemini.set()
            await release_w1.wait()
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    _athena_reply_with_clinical_report(
                        "УСТАРЕВШИЙ ОТВЕТ ВОРКЕРА 1 (НЕ ДОЛЖЕН СОХРАНИТЬСЯ)",
                        summary="Stale worker 1",
                    )
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    "АКТУАЛЬНЫЙ ОТВЕТ ВОРКЕРА 2",
                    summary="Fresh owner worker 2",
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )

    try:
        with SessionFactory() as s1, SessionFactory() as s2:
            # Worker 1 has 60ms TTL and 10s heartbeat interval so its lease expires while hung
            svc1 = AthenaChatService(
                db=s1,
                gateway=gw,
                lock_registry={},
                lease_ttl_seconds=0.06,
                lease_heartbeat_interval_seconds=10.0,
            )
            svc2 = AthenaChatService(
                db=s2,
                gateway=gw,
                lock_registry={},
                lease_ttl_seconds=5.0,
            )

            req = AthenaChatRequest(
                event_type="user_message",
                message="Проверка перехвата просроченного lease и fencing.",
                idempotency_key="idem_c2d1_1_fencing_001",
            )

            t1 = asyncio.create_task(
                svc1.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)
            )
            await asyncio.wait_for(w1_in_gemini.wait(), timeout=3.0)

            # Wait for Worker 1's 60ms lease to expire
            await asyncio.sleep(0.09)

            # Worker 2 steals the expired lease, executes Gemini, and commits
            resp2 = await svc2.handle_turn(
                patient_id=patient_id, cycle_id=cycle_id, request=req
            )
            assert resp2.reply == "АКТУАЛЬНЫЙ ОТВЕТ ВОРКЕРА 2"

            # Now unfreeze Worker 1 -> must be fenced with AthenaChatLeaseLostError
            release_w1.set()
            with pytest.raises(AthenaChatLeaseLostError):
                await t1

        # Verify DB strictly contains Worker 2's turn and history, untouched by stale Worker 1
        with SessionFactory() as verify_db:
            weekly = WeeklyConsiliumService(db=verify_db)
            rep_repo = ModelReportRepository(verify_db)
            history = weekly.get_athena_chat_history(cycle_id)
            assert len(history) == 2
            assert history[1]["text"] == "АКТУАЛЬНЫЙ ОТВЕТ ВОРКЕРА 2"
            turns = rep_repo.list_server_only(cycle_id, ATHENA_CHAT_TURN_REPORT_TYPE)
            assert len(turns) == 1
            assert turns[0].content["message_id"] == resp2.message_id
            assert turns[0].content["reply"] == "АКТУАЛЬНЫЙ ОТВЕТ ВОРКЕРА 2"
    finally:
        engine.dispose()


# ==============================================================================
# H. TWO IDENTICAL TEXTS WITH DIFFERENT IDEMPOTENCY KEYS -> BOTH EXECUTE
# ==============================================================================


@pytest.mark.anyio
async def test_h_two_identical_texts_with_different_idempotency_keys_both_execute(tmp_path: Path):
    """
    Scenario H:
    Two intentionally identical user messages ("Да, всё хорошо") submitted with
    different idempotency_keys are processed as two distinct turns.
    """
    db_path = tmp_path / "c2d1_1_identical_text_diff_keys.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_h"
    cycle_id = "cycle_c2d1_1_h"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    gemini_calls = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        gemini_calls["count"] += 1
        idx = gemini_calls["count"]
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    f"Ответ Афины #{idx} на подтверждение.",
                    summary=f"Confirmation turn #{idx}",
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )

    try:
        with SessionFactory() as s:
            svc = AthenaChatService(db=s, gateway=gw, lock_registry={})
            r1 = await svc.handle_turn(
                patient_id=patient_id,
                cycle_id=cycle_id,
                request=AthenaChatRequest(
                    event_type="user_message",
                    message="Да, всё хорошо",
                    idempotency_key="idem_c2d1_1_same_text_1",
                ),
            )
            r2 = await svc.handle_turn(
                patient_id=patient_id,
                cycle_id=cycle_id,
                request=AthenaChatRequest(
                    event_type="user_message",
                    message="Да, всё хорошо",
                    idempotency_key="idem_c2d1_1_same_text_2",
                ),
            )

            assert gemini_calls["count"] == 2
            assert r1.message_id != r2.message_id
            assert r1.reply == "Ответ Афины #1 на подтверждение."
            assert r2.reply == "Ответ Афины #2 на подтверждение."

            weekly = WeeklyConsiliumService(db=s)
            history = weekly.get_athena_chat_history(cycle_id)
            assert len(history) == 4
            assert [m["text"] for m in history] == [
                "Да, всё хорошо",
                "Ответ Афины #1 на подтверждение.",
                "Да, всё хорошо",
                "Ответ Афины #2 на подтверждение.",
            ]
    finally:
        engine.dispose()


# ==============================================================================
# I. TWO DIFFERENT MESSAGES OF THE SAME CYCLE CONCURRENTLY -> SERIALIZED WITH CONTEXT
# ==============================================================================


def test_i_two_different_messages_same_cycle_concurrently_preserve_context_and_order(
    tmp_path: Path,
):
    """
    Scenario I:
    Two different messages of the same cycle submitted concurrently across separate
    workers (`lock_registry={}`):
    - Do not conflict as duplicate idempotency keys;
    - Are serialized by the per-cycle SQLite lease so the second Gemini invocation
      receives the first turn's user message and curator reply in its conversation
      history (`contents`);
    - Both turns are persisted in strict dialogue order (4 history messages total).
    """
    db_path = tmp_path / "c2d1_1_two_diff_messages.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_i"
    cycle_id = "cycle_c2d1_1_i"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    recorded_gemini_contents: List[List[Dict[str, Any]]] = []
    calls_lock = threading.Lock()
    barrier = threading.Barrier(2, timeout=5.0)

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        contents = body.get("contents") or []
        with calls_lock:
            recorded_gemini_contents.append(contents)
            call_num = len(recorded_gemini_contents)
        await asyncio.sleep(0.06)
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    f"Ответ Афины на шаг #{call_num}",
                    summary=f"Turn #{call_num} summary",
                )
            ),
        )

    errors: List[BaseException] = []
    responses: List[Any] = []

    def _worker(msg_text: str, idem_key: str) -> None:
        try:
            with SessionFactory() as s:
                gw = GeminiGateway(
                    api_key="test-key",
                    transport=httpx.MockTransport(_handler),
                    sleep_func=lambda _: asyncio.sleep(0),
                )
                svc = AthenaChatService(db=s, gateway=gw, lock_registry={})
                barrier.wait()
                resp = asyncio.run(
                    svc.handle_turn(
                        patient_id=patient_id,
                        cycle_id=cycle_id,
                        request=AthenaChatRequest(
                            event_type="user_message",
                            message=msg_text,
                            idempotency_key=idem_key,
                        ),
                    )
                )
                with calls_lock:
                    responses.append((idem_key, resp))
        except BaseException as exc:
            with calls_lock:
                errors.append(exc)

    try:
        t1 = threading.Thread(target=_worker, args=("Первое сообщение: болит висок", "idem_diff_1"))
        t2 = threading.Thread(target=_worker, args=("Второе сообщение: давление 125/80", "idem_diff_2"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert not errors, f"Unexpected errors: {errors}"
        assert len(responses) == 2
        assert len(recorded_gemini_contents) == 2

        # The first Gemini call had empty prior history (1 content item), while the second
        # Gemini call observed the committed first user message + first Athena reply (3 content items)!
        assert len(recorded_gemini_contents[0]) == 1
        assert len(recorded_gemini_contents[1]) == 3
        second_call_texts = [
            part.get("text", "")
            for item in recorded_gemini_contents[1]
            for part in (item.get("parts") or [])
        ]
        assert any("Ответ Афины на шаг #1" in t for t in second_call_texts)

        with SessionFactory() as verify_db:
            weekly = WeeklyConsiliumService(db=verify_db)
            history = weekly.get_athena_chat_history(cycle_id)
            assert len(history) == 4
            assert [m["sender"] for m in history] == ["user", "curator", "user", "curator"]
            assert history[1]["text"] == "Ответ Афины на шаг #1"
            assert history[3]["text"] == "Ответ Афины на шаг #2"
    finally:
        engine.dispose()


# ==============================================================================
# J. DIFFERENT PATIENTS AND DIFFERENT CYCLES -> PARALLEL & ISOLATED
# ==============================================================================


def test_j_different_patients_and_cycles_isolated_and_parallel(tmp_path: Path):
    """
    Scenario J:
    Requests for different patients/cycles do not block each other and remain strictly
    isolated even if they use the same idempotency_key string.
    """
    db_path = tmp_path / "c2d1_1_patient_isolation.db"
    engine, SessionFactory = _create_file_session_factory(db_path)

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(
            seed_db,
            patient_id="pat_iso_A",
            cycle_id="cycle_iso_A",
            device_id="dev_iso_A",
        )
        _seed_patient_and_cycle(
            seed_db,
            patient_id="pat_iso_B",
            cycle_id="cycle_iso_B",
            device_id="dev_iso_B",
        )

    barrier = threading.Barrier(2, timeout=5.0)
    in_flight_overlap = {"current": 0, "max_concurrent": 0}
    lock = threading.Lock()

    async def _handler(request: httpx.Request) -> httpx.Response:
        with lock:
            in_flight_overlap["current"] += 1
            if in_flight_overlap["current"] > in_flight_overlap["max_concurrent"]:
                in_flight_overlap["max_concurrent"] = in_flight_overlap["current"]
        await asyncio.sleep(0.08)
        with lock:
            in_flight_overlap["current"] -= 1
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    "Изолированный ответ Афины.",
                    summary="Isolated turn",
                )
            ),
        )

    results: Dict[str, Any] = {}
    errors: List[BaseException] = []

    def _worker(patient_id: str, cycle_id: str) -> None:
        try:
            with SessionFactory() as s:
                gw = GeminiGateway(
                    api_key="test-key",
                    transport=httpx.MockTransport(_handler),
                    sleep_func=lambda _: asyncio.sleep(0),
                )
                svc = AthenaChatService(db=s, gateway=gw, lock_registry={})
                barrier.wait()
                resp = asyncio.run(
                    svc.handle_turn(
                        patient_id=patient_id,
                        cycle_id=cycle_id,
                        request=AthenaChatRequest(
                            event_type="user_message",
                            message=f"Сообщение пациента {patient_id}",
                            idempotency_key="shared_idem_key_across_patients",
                        ),
                    )
                )
                with lock:
                    results[patient_id] = resp
        except BaseException as exc:
            with lock:
                errors.append(exc)

    try:
        t1 = threading.Thread(target=_worker, args=("pat_iso_A", "cycle_iso_A"))
        t2 = threading.Thread(target=_worker, args=("pat_iso_B", "cycle_iso_B"))
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert not errors, f"Unexpected errors: {errors}"
        assert len(results) == 2
        assert results["pat_iso_A"].message_id != results["pat_iso_B"].message_id
        # Both patients ran Gemini concurrently without blocking each other
        assert in_flight_overlap["max_concurrent"] == 2

        with SessionFactory() as verify_db:
            weekly = WeeklyConsiliumService(db=verify_db)
            hist_a = weekly.get_athena_chat_history("cycle_iso_A")
            hist_b = weekly.get_athena_chat_history("cycle_iso_B")
            assert len(hist_a) == 2
            assert len(hist_b) == 2
            assert hist_a[0]["text"] == "Сообщение пациента pat_iso_A"
            assert hist_b[0]["text"] == "Сообщение пациента pat_iso_B"
    finally:
        engine.dispose()


# ==============================================================================
# K. REGRESSION OF MODE 2, WEEKLY WRAPUP, CLINICAL AUTOMATION, AND NORMAL CHAT
# ==============================================================================


@pytest.mark.anyio
async def test_k_regression_mode2_weekly_automation_and_chat_coexistence(tmp_path: Path):
    """
    Scenario K:
    Verifies that internal AthenaChatService callers:
    1) post-Primary initial_greeting (Clinical Automation);
    2) Mode2VitalsMonitoringService.process_measurement (vitals_alert);
    3) AthenaChatService.send_weekly_wrapup_message (including concurrent cross-worker call);
    4) Normal patient user_message turn
    all coexist and succeed on the same cycle without deadlock or duplicate AI calls.
    """
    db_path = tmp_path / "c2d1_1_regression_coexistence.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_k"
    cycle_id = "cycle_c2d1_1_k"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)
        rep_repo = ModelReportRepository(seed_db)
        rep_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type=WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": "Итоги недели 1",
                "summary": "Стабильная динамика первой недели.",
                "highlights": ["Хорошая переносимость нагрузок"],
                "metrics": {"sprint_number": 1},
            },
        )

    raw_calls = {"count": 0}
    structured_calls = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        body_str = request.content.decode("utf-8")
        if "application/json" in body_str:
            structured_calls["count"] += 1
            await asyncio.sleep(0.05)
            payload = AthenaWeeklyWrapupOutput(
                message="Итоги 1-й недели готовы в медицинском сейфе."
            ).model_dump(mode="json")
            return httpx.Response(200, json=_gemini_envelope(json.dumps(payload, ensure_ascii=False)))

        raw_calls["count"] += 1
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    f"Ответ Афины #{raw_calls['count']}",
                    summary="Coexistence turn",
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )

    try:
        with SessionFactory() as s1, SessionFactory() as s2:
            svc1 = AthenaChatService(db=s1, gateway=gw, lock_registry={})
            svc2 = AthenaChatService(db=s2, gateway=gw, lock_registry={})

            # 1. Post-Primary initial_greeting
            greet_resp = await svc1.handle_turn(
                patient_id=patient_id,
                cycle_id=cycle_id,
                request=AthenaChatRequest(
                    event_type="initial_greeting",
                    idempotency_key=f"athena_init_greeting_{cycle_id}",
                ),
            )
            assert greet_resp.reply == "Ответ Афины #1"
            assert raw_calls["count"] == 1

            # 2. Complete HR-03A Stage 2, then Mode 2 critical pulse deviation -> invokes AthenaChatService.handle_turn(event_type="vitals_alert")
            from tests.hr03a_test_helpers import seed_athena_two_stage_activation
            seed_athena_two_stage_activation(s1, cycle_id, include_chief_if_missing=True, commit=True)
            mode2_svc = Mode2VitalsMonitoringService(db=s1, gateway=gw)
            ep = await mode2_svc.process_measurement(
                cycle_id=cycle_id,
                pulse=148,
                spo2=98,
                source="wearable",
            )
            assert ep is not None
            assert len(ep.athena_events) == 1
            assert raw_calls["count"] == 2

            # 3. Concurrent Weekly Wrapup across two workers -> exactly 1 structured Gemini call
            w_res1, w_res2 = await asyncio.gather(
                svc1.send_weekly_wrapup_message(cycle_id=cycle_id, sprint_number=1),
                svc2.send_weekly_wrapup_message(cycle_id=cycle_id, sprint_number=1),
            )
            assert structured_calls["count"] == 1
            assert w_res1.message_id == w_res2.message_id
            assert w_res1.reply == "Итоги 1-й недели готовы в медицинском сейфе."

            # 4. Normal user_message turn
            chat_resp = await svc1.handle_turn(
                patient_id=patient_id,
                cycle_id=cycle_id,
                request=AthenaChatRequest(
                    event_type="user_message",
                    message="Спасибо, чувствую себя лучше.",
                    idempotency_key="idem_c2d1_1_normal_chat",
                ),
            )
            assert chat_resp.reply == "Ответ Афины #3"
            assert raw_calls["count"] == 3
    finally:
        engine.dispose()


# ==============================================================================
# L. ZERO PLAINTEXT MEDICAL CONTENT IN LEASE ROW OR TECHNICAL LOGS (+ ENCRYPTION)
# ==============================================================================


@pytest.mark.anyio
async def test_l_no_plaintext_medical_message_in_lease_row_or_technical_logs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """
    Scenario L:
    Verifies with field-level ORM encryption enabled that:
    1) `athena_chat_in_flight_lock` is registered in `NON_MEDICAL_LOCK_REPORT_TYPES`
       so SQLite JSON-path lease queries work under encryption;
    2) While a turn is actively in-flight, the `athena_chat_in_flight_lock` row in
       `model_reports` contains ZERO plaintext medical text (neither `request.message`,
       `vitals_alert.notes`, nor Athena's reply);
    3) Technical logs (`aegis.*`) contain ZERO plaintext medical message content.
    """
    assert ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE in NON_MEDICAL_LOCK_REPORT_TYPES

    monkeypatch.setattr(settings, "data_encryption_keys", f"k1:{'11' * 32}")
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    reset_encryption_service_cache()
    register_orm_encryption()

    db_path = tmp_path / "c2d1_1_phi_privacy.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c2d1_1_l"
    cycle_id = "cycle_c2d1_1_l"

    sensitive_user_msg = "СЕКРЕТНЫЙ_СИМПТОМ_ПАЦИЕНТА_99412: острая боль под лопаткой"
    sensitive_vitals_note = "СЕКРЕТНАЯ_ЗАМЕТКА_ПУЛЬСА_7731: после подъема по лестнице"
    sensitive_ai_reply = "СЕКРЕТНЫЙ_ОТВЕТ_АФИНЫ_55109: оставайтесь в покое"

    with SessionFactory() as seed_db:
        _seed_patient_and_cycle(seed_db, patient_id=patient_id, cycle_id=cycle_id)

    in_gemini = asyncio.Event()
    release_gemini = asyncio.Event()

    async def _handler(request: httpx.Request) -> httpx.Response:
        in_gemini.set()
        await release_gemini.wait()
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    sensitive_ai_reply,
                    summary="Encrypted PHI turn",
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test-key",
        transport=httpx.MockTransport(_handler),
        sleep_func=lambda _: asyncio.sleep(0),
    )

    caplog.set_level(logging.DEBUG, logger="aegis")

    try:
        with SessionFactory() as s1, SessionFactory() as s2:
            svc1 = AthenaChatService(db=s1, gateway=gw, lock_registry={})
            svc2 = AthenaChatService(
                db=s2,
                gateway=gw,
                lock_registry={},
                lease_wait_timeout_seconds=0.03,
            )
            req = AthenaChatRequest(
                event_type="vitals_alert",
                message=sensitive_user_msg,
                idempotency_key="idem_c2d1_1_phi_lock_check",
                vitals_alert=AthenaVitalsAlertContext(
                    current_pulse=132,
                    baseline_pulse=70,
                    measured_at=datetime.now(timezone.utc).isoformat(),
                    notes=sensitive_vitals_note,
                ),
            )

            t1 = asyncio.create_task(
                svc1.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)
            )
            await asyncio.wait_for(in_gemini.wait(), timeout=3.0)

            # Inspect the raw SQLite row of `athena_chat_in_flight_lock` while in-flight
            raw_lock_row = s2.execute(
                sql_text(
                    "SELECT content FROM model_reports WHERE report_type = :rt"
                ),
                {"rt": ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE},
            ).fetchone()
            assert raw_lock_row is not None
            raw_lock_str = str(raw_lock_row[0])
            assert "СЕКРЕТНЫЙ_СИМПТОМ_ПАЦИЕНТА_99412" not in raw_lock_str
            assert "СЕКРЕТНАЯ_ЗАМЕТКА_ПУЛЬСА_7731" not in raw_lock_str
            assert "СЕКРЕТНЫЙ_ОТВЕТ_АФИНЫ_55109" not in raw_lock_str
            lock_json = json.loads(raw_lock_str)
            assert "message" not in lock_json
            assert "notes" not in lock_json
            assert len(lock_json["payload_hash"]) == 64

            # Trigger an in-flight log message via Worker 2 timeout
            with pytest.raises(AthenaChatInFlightError):
                await svc2.handle_turn(patient_id=patient_id, cycle_id=cycle_id, request=req)

            release_gemini.set()
            resp = await t1
            assert resp.reply == sensitive_ai_reply

        # Verify committed medical turn report IS encrypted in raw SQLite storage
        with SessionFactory() as raw_db:
            raw_turn_row = raw_db.execute(
                sql_text(
                    "SELECT content FROM model_reports WHERE report_type = :rt"
                ),
                {"rt": ATHENA_CHAT_TURN_REPORT_TYPE},
            ).fetchone()
            assert raw_turn_row is not None
            raw_turn_str = str(raw_turn_row[0])
            assert "СЕКРЕТНЫЙ_ОТВЕТ_АФИНЫ_55109" not in raw_turn_str
            assert "__aegis_enc__" in raw_turn_str

        # Verify technical logs contain zero sensitive medical strings
        full_log_text = "\n".join(r.getMessage() for r in caplog.records)
        assert "СЕКРЕТНЫЙ_СИМПТОМ_ПАЦИЕНТА_99412" not in full_log_text
        assert "СЕКРЕТНАЯ_ЗАМЕТКА_ПУЛЬСА_7731" not in full_log_text
        assert "СЕКРЕТНЫЙ_ОТВЕТ_АФИНЫ_55109" not in full_log_text
    finally:
        engine.dispose()
        reset_encryption_service_cache()
