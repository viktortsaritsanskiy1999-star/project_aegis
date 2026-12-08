"""
AEGIS — Isolated Stage 1 Local FastAPI Mock Server Launcher (ZERO LIVE AI API CALLS).

Runs the REAL FastAPI `app` on 127.0.0.1:<port> (default 18081) backed by a fresh
isolated SQLite DB and `Stage1DeterministicMockTransport` with hard
`httpx.AsyncHTTPTransport` live-network blocking.
"""

from __future__ import annotations

import argparse
import atexit
import os
import shutil
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List

import httpx
import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

tmp_dir = Path(tempfile.mkdtemp(prefix="aegis_stage1_live_"))
db_path = (tmp_dir / "stage1_live_smoke.db").resolve()

# Fail-closed DB isolation MUST be configured BEFORE importing any app.* module
os.environ["AEGIS_ENV"] = "mock"
os.environ["AEGIS_FORBID_PRIMARY_VAULT"] = "1"
os.environ["AEGIS_DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"
os.environ.pop("DATABASE_URL", None)

BACKEND_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_DIR))

from app.config import resolve_sqlite_path, settings
from app.database import get_db, init_db, is_protected_primary_vault_engine
from app.main import app
from app.models.pairing_code import PairingCode
from app.models.patient import Patient
from app.routers import (
    cascade as cascade_router,
    client_anamnesis_draft as draft_router,
    client_cascade as client_cascade_router,
    client_chat as client_chat_router,
    vitals as vitals_router,
)
from app.services.clinical_automation_service import ClinicalAutomationService
from app.services.gemini_gateway import GeminiGateway
from tests.stage1_mock_gemini_transport import (
    Stage1DeterministicMockTransport,
    VirtualClock,
)

LIVE_NETWORK_ATTEMPTS: List[str] = []


async def _forbid_live_network(self, request):
    LIVE_NETWORK_ATTEMPTS.append(str(request.url))
    raise AssertionError(f"FORBIDDEN LIVE NETWORK REQUEST: {request.url}")


# Hard zero-live-API guard at httpx transport level
httpx.AsyncHTTPTransport.handle_async_request = _forbid_live_network  # type: ignore[method-assign]

settings.enable_mode2_monitoring = True
settings.enable_wellness_daily = True
settings.enable_daily_journal = True
settings.enable_weekly_plan = True
settings.enable_server_daily_questions = True
settings.enable_automatic_weekly = True
settings.enable_lab_revision = True
settings.gemini_api_key = "mock-stage1-zero-live-key"
settings.gemini_base_url = "http://mock-gemini.invalid/v1beta"
if not settings.pairing_secret:
    settings.pairing_secret = "stage1-mock-pairing-secret-001"
if not settings.jwt_secret:
    settings.jwt_secret = "stage1-mock-jwt-secret-001-min-32-chars"

assert resolve_sqlite_path(settings.database_url) == db_path, (
    f"DB isolation guard failed: {settings.database_url!r} != {db_path}"
)
engine = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
assert not is_protected_primary_vault_engine(engine), "Refusing to run mock server on protected primary vault"
init_db(engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _cleanup_tmp() -> None:
    try:
        engine.dispose()
    except Exception:
        pass
    shutil.rmtree(tmp_dir, ignore_errors=True)


atexit.register(_cleanup_tmp)

clock = VirtualClock(datetime.now(timezone.utc))
transport = Stage1DeterministicMockTransport(clock=clock, weekly_referral_recommended=True)


async def _no_sleep(_seconds: float) -> None:
    return None


gateway = GeminiGateway(
    api_key="mock-stage1-zero-live-key",
    base_url="http://mock-gemini.invalid/v1beta",
    transport=transport,
    sleep_func=_no_sleep,
    max_retries=2,
    initial_backoff_seconds=0.001,
)

# Seed one synthetic patient + 6-digit pairing code
db_seed = SessionLocal()
try:
    db_seed.add(Patient(patient_id="patient_live_smoke_001"))
    db_seed.add(
        PairingCode(
            code_hash=PairingCode.hash_code("918273"),
            patient_id="patient_live_smoke_001",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
        )
    )
    db_seed.commit()
finally:
    db_seed.close()


def override_get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


app.state.engine = engine
app.state.enable_automation_worker = False
app.state.gateway_factory = lambda: gateway
app.state.now_provider = clock.now

app.dependency_overrides[get_db] = override_get_db
app.dependency_overrides[cascade_router.get_gemini_gateway] = lambda: gateway
app.dependency_overrides[client_cascade_router.get_gemini_gateway] = lambda: gateway
app.dependency_overrides[client_chat_router.get_gemini_gateway] = lambda: gateway
app.dependency_overrides[vitals_router.get_gemini_gateway] = lambda: gateway
app.dependency_overrides[cascade_router.get_server_now_provider] = lambda: clock.now
app.dependency_overrides[client_cascade_router.get_server_now_provider] = lambda: clock.now
app.dependency_overrides[client_chat_router.get_server_now_provider] = lambda: clock.now
app.dependency_overrides[vitals_router.get_server_now_provider] = lambda: clock.now
app.dependency_overrides[draft_router.get_draft_now_provider] = lambda: clock.now


@app.post("/__stage1_smoke__/drain_worker")
async def _drain_worker():
    db = SessionLocal()
    try:
        svc = ClinicalAutomationService(
            db=db,
            gateway=gateway,
            now_provider=clock.now,
            enable_daily_journal=True,
            enable_weekly_plan=True,
            enable_server_daily_questions=True,
            enable_wellness_daily=True,
            enable_automatic_weekly=True,
            enable_lab_revision=True,
        )
        jobs = await svc.process_due_jobs(discover=True, limit=20)
        return {
            "processed": len(jobs),
            "jobs": [j.job_type.value for j in jobs],
        }
    finally:
        db.close()


@app.get("/__stage1_smoke__/stats")
def _stats():
    return {
        "live_network_attempts": len(LIVE_NETWORK_ATTEMPTS),
        "total_mock_ai_invocations": len(transport.invocations),
        "role_counts": transport.role_counts(),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18081)
    args = parser.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
