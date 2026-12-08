"""
AEGIS — Isolated Real FastAPI Backend E2E Server for NEO Trigger Verification.

Runs the REAL FastAPI `app` on 127.0.0.1:<port> (default 18091) against an
ISOLATED temporary SQLite DB with:
- Hard `httpx.AsyncHTTPTransport` block guaranteeing `live_network_attempts == 0`
- Real JWT pairing (`/api/v1/auth/pair`), real `/api/v1/client/cascade/status`,
  real `/api/v1/client/referral/documents`, real PDF export,
  real `/api/v1/client/reports`, real `/api/v1/cycles/start-neo-reassessment`
  (`NeoCycleService`), and real `ReferralDocumentService.generate_referral_document(...)`
  backed by `Stage1DeterministicMockTransport` (0 live Gemini calls).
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
from typing import Any, Dict, List

import httpx
import uvicorn
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

TMP_DIR = Path(tempfile.mkdtemp(prefix="aegis_neo_e2e_"))
DB_PATH = (TMP_DIR / "neo_backend_e2e.db").resolve()

# Fail-closed DB isolation MUST be configured BEFORE importing any app.* module
os.environ["AEGIS_ENV"] = "e2e"
os.environ["AEGIS_FORBID_PRIMARY_VAULT"] = "1"
os.environ["AEGIS_DATABASE_URL"] = f"sqlite:///{DB_PATH.as_posix()}"
os.environ.pop("DATABASE_URL", None)

BACKEND_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_DIR))

from app.config import resolve_sqlite_path, settings
from app.database import get_db, init_db, is_protected_primary_vault_engine
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.pairing_code import PairingCode
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.routers import (
    cascade as cascade_router,
    client_anamnesis_draft as draft_router,
    client_cascade as client_cascade_router,
    client_chat as client_chat_router,
    vitals as vitals_router,
)
from app.schemas.privacy import PrivacyLevel
from app.services.gemini_gateway import GeminiGateway
from app.services.referral_document_service import ReferralDocumentService
from app.services.weekly_consilium_service import REFERRAL_LIFECYCLE_STATE_REPORT_TYPE
from tests.stage1_mock_gemini_transport import (
    INITIAL_CHIEF_DASHBOARD_STATUSES,
    Stage1DeterministicMockTransport,
)

# ==============================================================================
# HARD ZERO-LIVE-API GUARD
# ==============================================================================
LIVE_NETWORK_ATTEMPTS: List[str] = []


async def _forbid_live_network(self, request):
    LIVE_NETWORK_ATTEMPTS.append(str(request.url))
    raise AssertionError(f"FORBIDDEN LIVE NETWORK REQUEST BLOCKED: {request.url}")


httpx.AsyncHTTPTransport.handle_async_request = _forbid_live_network  # type: ignore[method-assign]

settings.gemini_api_key = "mock-neo-e2e-zero-live-key"
settings.gemini_base_url = "http://mock-gemini.invalid/v1beta"
settings.enable_weekly_plan = True
settings.enable_server_daily_questions = True
settings.enable_automatic_weekly = True
settings.enable_wellness_daily = True
settings.enable_daily_journal = True
settings.enable_mode2_monitoring = True
if not settings.pairing_secret:
    settings.pairing_secret = "neo-e2e-mock-pairing-secret-001"
if not settings.api_secret:
    settings.api_secret = "neo-e2e-mock-admin-secret-001"
if not settings.jwt_secret:
    settings.jwt_secret = "neo-e2e-mock-jwt-secret-001-min-32-chars"


class RealUtcClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def iso(self) -> str:
        return self.now().isoformat().replace("+00:00", "Z")


assert resolve_sqlite_path(settings.database_url) == DB_PATH, (
    f"DB isolation guard failed: {settings.database_url!r} != {DB_PATH}"
)
engine = create_engine(f"sqlite:///{DB_PATH.as_posix()}", connect_args={"check_same_thread": False})
assert not is_protected_primary_vault_engine(engine), "Refusing to run E2E server on protected primary vault"
init_db(engine)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _cleanup_tmp() -> None:
    try:
        engine.dispose()
    except Exception:
        pass
    shutil.rmtree(TMP_DIR, ignore_errors=True)


atexit.register(_cleanup_tmp)

clock = RealUtcClock()
transport = Stage1DeterministicMockTransport(
    clock=clock,  # type: ignore[arg-type]
    weekly_referral_recommended=True,
    initial_statuses=INITIAL_CHIEF_DASHBOARD_STATUSES,
)


async def _no_sleep(_seconds: float) -> None:
    return None


gateway = GeminiGateway(
    api_key="mock-neo-e2e-zero-live-key",
    base_url="http://mock-gemini.invalid/v1beta",
    transport=transport,
    sleep_func=_no_sleep,
    max_retries=2,
    initial_backoff_seconds=0.01,
)

PATIENT_ID = "pat_neo_backend_e2e"
PAIRING_CODE = "918273"
BASE_CYCLE_ID = "cyc_neo_e2e_base_1"
SPRINT_ID = "sprint_neo_e2e_w1"


def _seed_baseline_cycle() -> None:
    db = SessionLocal()
    try:
        now = clock.now()
        now_iso = clock.iso()
        report_date = now.strftime("%Y-%m-%d")

        db.add(Patient(patient_id=PATIENT_ID))
        db.add(
            PairingCode(
                code_hash=PairingCode.hash_code(PAIRING_CODE),
                patient_id=PATIENT_ID,
                expires_at=now + timedelta(hours=24),
            )
        )
        db.add(
            MedicalCycle(
                cycle_id=BASE_CYCLE_ID,
                patient_id=PATIENT_ID,
                status="active",
                created_at=now - timedelta(days=8),
            )
        )
        db.add(
            WeeklySprint(
                sprint_id=SPRINT_ID,
                cycle_id=BASE_CYCLE_ID,
                sprint_number=1,
                status="completed",
                started_at=now - timedelta(days=7),
                completed_at=now - timedelta(hours=2),
            )
        )
        db.flush()

        report_repo = ModelReportRepository(db)
        report_repo.create_next_version(
            cycle_id=BASE_CYCLE_ID,
            model="gemini-2.5-flash",
            report_type="preparatory_anamnesis",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "patient_id": PATIENT_ID,
                "structured_summary": "38yo male with mild LDL elevation and occasional post-run knee sensitivity.",
                "chronological_facts": ["Baseline intake completed."],
            },
            created_at=now - timedelta(days=8),
            commit=False,
        )
        report_repo.create_next_version(
            cycle_id=BASE_CYCLE_ID,
            model="gemini-2.5-pro",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": "Primary Consilium",
                "summary": "Initial Chief Physician baseline synthesis across all 8 physiological systems.",
                "report_date": (now - timedelta(days=8)).strftime("%Y-%m-%d"),
                "system_key": None,
                "has_changes": True,
                "highlights": [
                    "Cardiovascular & metabolic markers monitored closely.",
                    "Autonomic nervous & respiratory baselines optimal.",
                ],
                "metrics": {"cycle_id": BASE_CYCLE_ID, "created_at_utc": now_iso},
                "entries": [],
            },
            created_at=now - timedelta(days=8),
            commit=False,
        )
        report_repo.create_next_version(
            cycle_id=BASE_CYCLE_ID,
            model="gemini-2.5-pro",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "dashboard_organ_statuses": {
                    "nervous": {"status": "optimal"},
                    "endocrine": {"status": "no_data"},
                    "respiratory": {"status": "optimal"},
                    "cardiovascular": {"status": "attention"},
                    "gi_tract": {"status": "attention"},
                    "renal": {"status": "optimal"},
                    "immune_blood": {"status": "optimal"},
                    "musculoskeletal": {"status": "action"},
                },
                "executive_synthesis": "Baseline established; continue 7-day observation.",
            },
            created_at=now - timedelta(days=8),
            commit=False,
        )
        report_repo.create_next_version(
            cycle_id=BASE_CYCLE_ID,
            sprint_id=SPRINT_ID,
            model="gemini-2.5-pro",
            report_type="weekly_chief_synthesis",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": "Week 01",
                "summary": "First 7-day clinical observation synthesis completed.",
                "report_date": report_date,
                "system_key": None,
                "has_changes": True,
                "highlights": ["Observed transient resting tachycardia episode on Day 4."],
                "metrics": {"sprint_number": 1, "created_at_utc": now_iso},
                "entries": [],
            },
            created_at=now - timedelta(hours=2),
            commit=False,
        )
        db.commit()
    finally:
        db.close()


_seed_baseline_cycle()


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


@app.post("/__neo_e2e__/publish-doctor-document")
async def publish_doctor_document_via_canonical_service() -> Dict[str, Any]:
    db = SessionLocal()
    try:
        now = clock.now()
        now_iso = clock.iso()
        report_repo = ModelReportRepository(db)

        report_repo.create_next_version(
            cycle_id=BASE_CYCLE_ID,
            sprint_id=SPRINT_ID,
            model="gemini-2.5-pro",
            report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "referral_id": "REF-E2E-001",
                "sprint_id": SPRINT_ID,
                "sprint_number": 1,
                "status": "generating_document",
                "document_generation_state": "generating",
                "pending_document_sprint_id": SPRINT_ID,
                "referral_source": "weekly_consilium_pro",
                "urgency": "priority",
                "target_specialties": ["Cardiology", "Internal Medicine"],
                "clinical_reason_for_referral": (
                    "Recurring resting tachycardia episode alongside mild LDL and hs-CRP elevation."
                ),
                "created_at_utc": now_iso,
                "updated_at_utc": now_iso,
            },
            created_at=now,
            commit=True,
        )

        service = ReferralDocumentService(
            db=db,
            gateway=gateway,
            now_provider=clock.now,
        )
        result = await service.generate_referral_document(
            cycle_id=BASE_CYCLE_ID,
            patient_id=PATIENT_ID,
            sprint_id=SPRINT_ID,
        )
        return result.model_dump()
    finally:
        db.close()


@app.get("/__neo_e2e__/stats")
def neo_e2e_stats() -> Dict[str, Any]:
    db = SessionLocal()
    try:
        cycles = (
            db.query(MedicalCycle)
            .filter(MedicalCycle.patient_id == PATIENT_ID)
            .order_by(MedicalCycle.created_at.desc())
            .all()
        )
        return {
            "status": "ok",
            "patient_id": PATIENT_ID,
            "pairing_code": PAIRING_CODE,
            "base_cycle_id": BASE_CYCLE_ID,
            "live_network_attempts": len(LIVE_NETWORK_ATTEMPTS),
            "cycles": [
                {"cycle_id": c.cycle_id, "status": c.status} for c in cycles
            ],
        }
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18091)
    args = parser.parse_args()
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
