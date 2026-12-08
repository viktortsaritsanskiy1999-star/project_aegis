"""
AEGIS — STAGE 1: ACCELERATED SCENARIOS & ALTERNATIVE / RESILIENCE BRANCHES

Strictly separated from the continuous 7-virtual-day simulation (each test uses its
own fresh isolated SQLite DB, VirtualClock, and Stage1DeterministicMockTransport,
with the same hard httpx.AsyncHTTPTransport guard guaranteeing ZERO live API calls).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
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
    INITIAL_CHIEF_DASHBOARD_STATUSES,
    NEO_CHIEF_DASHBOARD_STATUSES,
    Stage1DeterministicMockTransport,
    VirtualClock,
)

TINY_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?"
    b"\x00\x05\xfe\x02\xfeA\x89\x18\xeb\x00\x00\x00\x00IEND\xaeB`\x82"
)

VALID_M1_ANSWERS: Dict[str, Any] = {
    "age_confirmation": "Confirmed",
    "gender": "Male",
    "age": 38,
    "height": 180,
    "weight": 82,
    "weight_change_status": "Stable",
    "nicotine_status": "Never smoked",
    "alcohol_status": "Rarely",
    "spec_factors": "None",
    "sleep_quality": "Fair",
    "diet_types": "Balanced",
    "diet_habits": "3 regular meals",
    "gi_signals": "None",
    "work_type": "Sedentary office work",
    "chronic_diseases": "None",
    "recent_illness": "None",
    "critical_infections": "None",
    "heredity_risks": "Father hypertension",
    "medications": "None",
}


async def _no_sleep(_seconds: float) -> None:
    return None


def _setup_isolated_env(
    tmp_path: Path,
    monkeypatch,
    *,
    days_ago: int = 30,
    weekly_referral_recommended: bool = True,
    max_retries: int = 2,
):
    live_attempts: List[str] = []

    async def _forbid_live_network(self, request):
        live_attempts.append(str(request.url))
        raise AssertionError(f"FORBIDDEN LIVE NETWORK REQUEST: {request.url}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_live_network)
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    monkeypatch.setattr(settings, "enable_wellness_daily", True)
    monkeypatch.setattr(settings, "enable_daily_journal", True)
    monkeypatch.setattr(settings, "enable_weekly_plan", True)
    monkeypatch.setattr(settings, "enable_server_daily_questions", True)
    monkeypatch.setattr(settings, "enable_automatic_weekly", True)
    monkeypatch.setattr(settings, "enable_lab_revision", True)
    monkeypatch.setattr(settings, "gemini_api_key", "mock-stage1-zero-live-key")
    monkeypatch.setattr(settings, "gemini_base_url", "http://mock-gemini.invalid/v1beta")
    if not settings.pairing_secret:
        monkeypatch.setattr(settings, "pairing_secret", "stage1-mock-pairing-secret-001")
    if not settings.api_secret:
        monkeypatch.setattr(settings, "api_secret", "stage1-mock-admin-secret-001")
    if not settings.jwt_secret:
        monkeypatch.setattr(settings, "jwt_secret", "stage1-mock-jwt-secret-001-must-be-long-32b!")

    t0 = (datetime.now(timezone.utc) - timedelta(days=days_ago)).replace(
        hour=8, minute=0, second=0, microsecond=0
    )
    clock = VirtualClock(t0)
    transport = Stage1DeterministicMockTransport(
        clock=clock,
        weekly_referral_recommended=weekly_referral_recommended,
    )
    db_path = tmp_path / "isolated_stage1.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    gateway = GeminiGateway(
        api_key="mock-stage1-zero-live-key",
        base_url="http://mock-gemini.invalid/v1beta",
        transport=transport,
        sleep_func=_no_sleep,
        max_retries=max_retries,
        initial_backoff_seconds=0.001,
    )

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[cascade_router.get_gemini_gateway] = lambda: gateway
    app.dependency_overrides[client_cascade_router.get_gemini_gateway] = lambda: gateway
    app.dependency_overrides[client_chat_router.get_gemini_gateway] = lambda: gateway
    app.dependency_overrides[vitals_router.get_gemini_gateway] = lambda: gateway
    app.dependency_overrides[cascade_router.get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[client_cascade_router.get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[client_chat_router.get_server_now_provider] = lambda: clock.now
    from app.routers import cycles as cycles_router
    app.dependency_overrides[vitals_router.get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[cycles_router.get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[draft_router.get_draft_now_provider] = lambda: clock.now

    def run_worker_drain(max_cycles: int = 12, *, enable_automatic_weekly: bool = True) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for _ in range(max_cycles):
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
                    enable_automatic_weekly=enable_automatic_weekly,
                    enable_lab_revision=True,
                )
                jobs = asyncio.run(svc.process_due_jobs(discover=True, limit=25))
                out.append({
                    "processed": len(jobs),
                    "jobs": [{"job_type": str(j.job_type.value), "status": str(j.status.value)} for j in jobs],
                })
                if not jobs:
                    break
            finally:
                db.close()
        return out

    def pair_patient(client: TestClient, patient_id: str, code: str) -> Dict[str, str]:
        db = SessionLocal()
        try:
            db.add(Patient(patient_id=patient_id))
            db.add(
                PairingCode(
                    code_hash=PairingCode.hash_code(code),
                    patient_id=patient_id,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
                )
            )
            db.commit()
        finally:
            db.close()
        r = client.post(
            "/api/v1/auth/pair",
            json={"pairing_code": code, "device_name": f"Device-{patient_id}", "platform": "android"},
        )
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    def run_full_initial_baseline(
        client: TestClient,
        headers: Dict[str, str],
        *,
        include_ecg: bool = True,
        suffix: str = "init",
    ) -> str:
        m1 = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": f"m1_{suffix}"},
            json={"answers": VALID_M1_ANSWERS},
        )
        assert m1.status_code == 200, m1.text
        cid = m1.json()["cycle_id"]
        vb = client.post(
            "/api/v1/vitals/batch",
            headers=headers,
            json={
                "cycle_id": cid,
                "measurements": [
                    {
                        "measured_at": clock.iso(),
                        "pulse": 72,
                        "systolic": 130,
                        "diastolic": 82,
                        "spo2": 98,
                        "source": "watch_sensor",
                        "phase": "standard",
                    }
                ],
            },
        )
        assert vb.status_code in (200, 201), vb.text
        if include_ecg:
            er = client.post(
                "/api/v1/client/cascade/intake/ecg",
                headers={**headers, "Idempotency-Key": f"ecg_{suffix}"},
                files=[("file", (f"ecg_{suffix}.png", TINY_PNG_BYTES + suffix.encode(), "image/png"))],
                data={"recording_type": "single_lead_watch"},
            )
            assert er.status_code == 200, er.text
        lr = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": f"labs_{suffix}"},
            files=[("files", (f"labs_{suffix}.png", TINY_PNG_BYTES + suffix.encode(), "image/png"))],
            data={"sample_date": clock.now().strftime("%Y-%m-%d")},
        )
        assert lr.status_code == 200, lr.text
        pr = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers, "Idempotency-Key": f"primary_{cid}_{suffix}"},
        )
        assert pr.status_code == 200, pr.text
        return cid

    def cleanup():
        app.dependency_overrides.clear()
        engine.dispose()

    return {
        "t0": t0,
        "clock": clock,
        "transport": transport,
        "engine": engine,
        "SessionLocal": SessionLocal,
        "gateway": gateway,
        "live_attempts": live_attempts,
        "run_worker_drain": run_worker_drain,
        "pair_patient": pair_patient,
        "run_full_initial_baseline": run_full_initial_baseline,
        "cleanup": cleanup,
    }


# ==============================================================================
# PART A — ACCELERATED SCENARIO COVERAGE (ISOLATED FIXTURES)
# ==============================================================================

def test_accelerated_168h_referral_reminder_and_visit_confirmation_via_athena_chat(tmp_path, monkeypatch):
    """
    Verifies:
    1. Weekly Consilium Chief Referral Signal -> Doctor Document (document_ready).
    2. 168h Referral Follow-up Reminder does NOT fire before +168h, fires at +168h+.
    3. Patient confirms doctor visit naturally in Athena Chat -> referral_visit_event=COMPLETED_VISIT
       -> referral_lifecycle_state transitions to visit_confirmed, reminders cancelled,
       and NEO is NOT auto-started.
    """
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=30, weekly_referral_recommended=True)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_acc_ref_001", "111222")
        cycle_id = env["run_full_initial_baseline"](client, headers, suffix="ref1")
        env["run_worker_drain"]()  # POST_PRIMARY_INIT establishes T0

        # Enqueue Week 1 Weekly Consilium via real discovery, then drain with Week 2 automatic weekly disabled
        # so we can cleanly test the standalone 168-hour REFERRAL_FOLLOWUP_REMINDER without Week 2 wrap-up superseding it.
        env["clock"].set(env["t0"] + timedelta(hours=168, minutes=15))
        db_w1 = env["SessionLocal"]()
        try:
            svc_w1 = ClinicalAutomationService(
                db=db_w1,
                gateway=env["gateway"],
                now_provider=env["clock"].now,
                enable_weekly_plan=True,
                enable_automatic_weekly=True,
            )
            svc_w1.discover_and_enqueue_jobs()
        finally:
            db_w1.close()
        env["run_worker_drain"](enable_automatic_weekly=False)

        st_doc = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert st_doc["has_active_referral"] is True
        assert st_doc["referral_status"]["status"] == "document_ready"

        # Before +168h from document_ready (+160h) -> NO standalone reminder yet!
        env["clock"].advance(timedelta(hours=160))
        rem_before = env["transport"].role_counts().get("ATHENA_REFERRAL_REMINDER", 0)
        env["run_worker_drain"](enable_automatic_weekly=False)
        assert env["transport"].role_counts().get("ATHENA_REFERRAL_REMINDER", 0) == rem_before

        # Past +168h from referral created_at (+10h more = +170h) -> 168h standalone reminder fires!
        env["clock"].advance(timedelta(hours=10))
        env["run_worker_drain"](enable_automatic_weekly=False)
        assert env["transport"].role_counts().get("ATHENA_REFERRAL_REMINDER", 0) >= 1

        # Patient confirms doctor visit naturally in Athena Chat
        env["transport"].next_athena_visit_confirmed = True
        visit_chat = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "confirm_visit_acc_1"},
            json={
                "event_type": "user_message",
                "message": "I visited the cardiologist yesterday and completed my doctor visit.",
            },
        )
        assert visit_chat.status_code == 200, visit_chat.text

        st_after = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert st_after["referral_status"]["status"] == "visit_confirmed"
        assert st_after["has_active_referral"] is False

        # Verify confirm_referral_visit NEVER auto-started a NEO cycle
        db = env["SessionLocal"]()
        try:
            cycles = db.query(MedicalCycle).filter(MedicalCycle.patient_id == "pat_acc_ref_001").all()
            assert len(cycles) == 1 and cycles[0].cycle_id == cycle_id and cycles[0].status == "active"
        finally:
            db.close()
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_accelerated_initial_to_neo_two_phase_reassessment_lifecycle(tmp_path, monkeypatch):
    """
    Verifies full INITIAL -> NEO two-phase reassessment lifecycle:
    - Cycle 1 completed with Weekly Consilium & confirmed referral visit.
    - POST /cycles/start-neo-reassessment creates Cycle 2 (pending_reassessment) while Cycle 1 remains active.
    - Fresh NEO intake (M1 + Vitals + Labs) submitted to Cycle 2.
    - POST /run-primary runs 10 NEO models (prepared, NOT active!).
    - Isolation check: GET /reports/client?cycle_id=<cycle2> returns [] while pending_reassessment!
    - POST /activate-neo performs atomic swap with ZERO LLM calls; Cycle 1 -> completed, Cycle 2 -> active.
    - GET /reports/client now returns Cycle 2's updated NEO statuses (zero INITIAL/NEO mixing!).
    """
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=30, weekly_referral_recommended=True)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_acc_neo_001", "222333")
        c1_id = env["run_full_initial_baseline"](client, headers, suffix="c1")
        env["run_worker_drain"]()

        # Weekly Consilium + confirmed referral in Cycle 1
        env["clock"].set(env["t0"] + timedelta(hours=168, minutes=15))
        env["run_worker_drain"]()
        env["transport"].next_athena_visit_confirmed = True
        vc = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "neo_pre_visit"},
            json={"event_type": "user_message", "message": "I completed my doctor visit."},
        )
        assert vc.status_code == 200

        # Start NEO Reassessment (two-phase: pending_reassessment)
        env["clock"].advance(timedelta(days=2))
        start_neo = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers)
        assert start_neo.status_code in (200, 201), start_neo.text
        c2_id = start_neo.json()["cycle_id"]
        assert c2_id != c1_id
        assert start_neo.json()["status"] == "pending_reassessment"

        # Advance server clock past Cycle 1 closure timestamp before submitting Cycle 2 vitals
        env["clock"].advance(timedelta(minutes=1))

        # Submit fresh NEO intake on pending Cycle 2
        m1_c2 = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": "m1_neo_c2"},
            json={"answers": VALID_M1_ANSWERS, "cycle_id": c2_id},
        )
        assert m1_c2.status_code == 200, m1_c2.text
        assert m1_c2.json()["cycle_id"] == c2_id

        v_c2 = client.post(
            "/api/v1/vitals/batch",
            headers=headers,
            json={
                "cycle_id": c2_id,
                "measurements": [
                    {
                        "measured_at": env["clock"].iso(),
                        "pulse": 66,
                        "systolic": 118,
                        "diastolic": 76,
                        "spo2": 99,
                        "source": "watch_sensor",
                        "phase": "standard",
                    }
                ],
            },
        )
        assert v_c2.status_code in (200, 201), v_c2.text

        l_c2 = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "labs_neo_c2"},
            files=[("files", ("neo_labs.png", TINY_PNG_BYTES + b"NEO2", "image/png"))],
            data={"sample_date": env["clock"].now().strftime("%Y-%m-%d"), "cycle_id": c2_id},
        )
        assert l_c2.status_code == 200, l_c2.text

        # Execute NEO Primary Consilium -> prepared (NOT active!)
        calls_before_neo = len(env["transport"].invocations)
        run_neo = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers, "Idempotency-Key": f"run_primary_{c2_id}"},
            json={"cycle_id": c2_id},
        )
        assert run_neo.status_code == 200, run_neo.text
        assert len(env["transport"].invocations) - calls_before_neo == 10

        # STRICT ISOLATION CHECK: pending_reassessment reports MUST NOT leak via GET /reports/client!
        pending_reports = client.get(f"/api/v1/reports/client?cycle_id={c2_id}", headers=headers)
        assert pending_reports.status_code == 200
        assert pending_reports.json() == [], "Pending NEO cycle must NOT expose reports before activate-neo!"

        # Activate NEO atomically -> ZERO LLM CALLS!
        calls_before_activate = len(env["transport"].invocations)
        act_neo = client.post(
            "/api/v1/client/cascade/activate-neo",
            headers=headers,
            json={"cycle_id": c2_id},
        )
        assert act_neo.status_code == 200, act_neo.text
        assert len(env["transport"].invocations) == calls_before_activate, "activate-neo MUST invoke 0 LLM calls!"

        # Verify Cycle 1 completed, Cycle 2 active, and updated NEO statuses exposed cleanly
        db = env["SessionLocal"]()
        try:
            c1 = db.query(MedicalCycle).filter(MedicalCycle.cycle_id == c1_id).one()
            c2 = db.query(MedicalCycle).filter(MedicalCycle.cycle_id == c2_id).one()
            assert c1.status == "completed"
            assert c2.status == "active"
        finally:
            db.close()

        c2_reports = client.get(f"/api/v1/reports/client?cycle_id={c2_id}", headers=headers).json()
        c2_sys = {
            r["content"]["dashboard_system_id"]: r["content"]["system_status"]
            for r in c2_reports
            if r["report_type"].startswith("system_user_report_")
        }
        assert len(c2_sys) == 8
        assert c2_sys["cardiovascular"] == NEO_CHIEF_DASHBOARD_STATUSES["cardiovascular"]
        assert c2_sys["endocrine"] == NEO_CHIEF_DASHBOARD_STATUSES["endocrine"]
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_accelerated_background_72h_and_manual_168h_lab_revision_cooldowns(tmp_path, monkeypatch):
    """
    Verifies:
    - Background Lab Revision enforces 72h cooldown after execution (new lab at +24h stays in cooldown; +73h ready).
    - Manual Lab Revision enforces 168h cooldown (429 Too Many Requests when retried within 168h).
    """
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=30)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_acc_labcd_001", "333444")
        cid = env["run_full_initial_baseline"](client, headers, suffix="labcd")
        env["run_worker_drain"]()

        # Upload lab update #1 -> wait 16m -> background lab revision runs & starts 72h cooldown
        env["clock"].advance(timedelta(days=1))
        up1 = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "lab_cd_up1"},
            files=[("files", ("lab_cd_1.png", TINY_PNG_BYTES + b"CD1", "image/png"))],
            data={"sample_date": env["clock"].now().strftime("%Y-%m-%d")},
        )
        assert up1.status_code == 200, up1.text
        env["clock"].advance(timedelta(minutes=16))
        env["run_worker_drain"]()
        assert env["transport"].role_counts().get("LAB_REVISION_CHIEF_BG", 0) == 1

        # Upload lab update #2 at +24h -> inside 72h background cooldown!
        env["clock"].advance(timedelta(hours=24))
        up2 = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "lab_cd_up2"},
            files=[("files", ("lab_cd_2.png", TINY_PNG_BYTES + b"CD2", "image/png"))],
            data={"sample_date": env["clock"].now().strftime("%Y-%m-%d")},
        )
        assert up2.status_code == 200, up2.text
        env["clock"].advance(timedelta(minutes=20))
        sched_24h = client.get("/api/v1/client/cascade/labs/scheduling-status", headers=headers).json()
        assert sched_24h["is_ready_for_revision"] is False
        assert "72" in (sched_24h.get("readiness_reason") or "") or "cooldown" in (sched_24h.get("readiness_reason") or "").lower()

        # Advance +50h (total > 72h since revision #1) -> background revision #2 runs!
        env["clock"].advance(timedelta(hours=50))
        env["run_worker_drain"]()
        assert env["transport"].role_counts().get("LAB_REVISION_CHIEF_BG", 0) == 2

        # Manual Lab Revision enforces 168h cooldown (already active 2h after bg revision #2 -> 429!)
        env["clock"].advance(timedelta(hours=2))
        up3 = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "lab_cd_up3"},
            files=[("files", ("lab_cd_3.png", TINY_PNG_BYTES + b"CD3", "image/png"))],
            data={"sample_date": env["clock"].now().strftime("%Y-%m-%d")},
        )
        assert up3.status_code == 200
        admin_headers = {"Authorization": f"Bearer {settings.api_secret}"}
        man_blocked = client.post(
            "/api/v1/cascade/run-lab-revision",
            headers=admin_headers,
            json={"cycle_id": cid},
        )
        assert man_blocked.status_code == 429, f"Expected 429 on 168h manual cooldown, got {man_blocked.status_code}: {man_blocked.text}"
        assert man_blocked.json()["detail"]["cooldown_hours"] == 168

        # Advance +169h past 168h cooldown -> Manual Lab Revision succeeds 200 OK!
        env["clock"].advance(timedelta(hours=169))
        man_ok = client.post(
            "/api/v1/cascade/run-lab-revision",
            headers=admin_headers,
            json={"cycle_id": cid},
        )
        assert man_ok.status_code == 200, man_ok.text

        # Immediate second Manual Lab Revision within 168h -> 429 again!
        env["clock"].advance(timedelta(hours=12))
        up4 = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "lab_cd_up4"},
            files=[("files", ("lab_cd_4.png", TINY_PNG_BYTES + b"CD4", "image/png"))],
            data={"sample_date": env["clock"].now().strftime("%Y-%m-%d")},
        )
        assert up4.status_code == 200
        man2 = client.post(
            "/api/v1/cascade/run-lab-revision",
            headers=admin_headers,
            json={"cycle_id": cid},
        )
        assert man2.status_code == 429, f"Expected 429 on 168h manual cooldown, got {man2.status_code}: {man2.text}"
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_accelerated_conversational_emergency_manual_sos_and_explicit_close(tmp_path, monkeypatch):
    """
    Verifies:
    1. Conversational Emergency Transition (delay_seconds=5 + target_chat_id).
    2. Explicit POST /chat/athena/emergency/close -> patient_exited_unresolved & archived_read_only.
    3. Manual SOS Cancel -> 0 LLM calls.
    4. Manual SOS Confirm + test-only SOS reply -> clean closure.
    """
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=10)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_acc_sos_001", "444555")
        env["run_full_initial_baseline"](client, headers, suffix="sos")
        env["run_worker_drain"]()

        # 1) Manual SOS Cancel -> 0 LLM calls!
        calls_before_cancel = len(env["transport"].invocations)
        sos_cancel = client.post(
            "/api/v1/client/chat/athena/emergency/sos",
            headers=headers,
            json={"action": "cancel", "confirmed": False},
        )
        assert sos_cancel.status_code == 200, sos_cancel.text
        assert len(env["transport"].invocations) == calls_before_cancel

        # 2) Conversational Emergency Transition -> delay_seconds == 5 & target emergency chat created!
        env["transport"].next_athena_conversational_emergency = True
        conv_em = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "conv_em_1"},
            json={
                "event_type": "user_message",
                "message": "I have crushing chest pain radiating to my left arm right now.",
            },
        )
        assert conv_em.status_code == 200, conv_em.text
        conv_data = conv_em.json()
        assert conv_data["emergency_transition_required"] is True
        assert conv_data["delay_seconds"] == 5
        em_chat_id = conv_data["target_chat_id"]
        assert em_chat_id

        # 3) Explicit patient-initiated emergency close -> patient_exited_unresolved!
        close_resp = client.post(
            "/api/v1/client/chat/athena/emergency/close",
            headers=headers,
            json={
                "chat_id": em_chat_id,
                "closure_initiator": "patient",
                "closure_reason": "patient_closed_emergency_chat",
                "patient_message": "Closing chat to call local emergency doctor.",
            },
        )
        assert close_resp.status_code == 200, close_resp.text
        assert close_resp.json().get("medical_resolution_status") == "patient_exited_unresolved"

        # 4) Manual SOS Confirm + test-only SOS confirmation!
        env["clock"].advance(timedelta(minutes=10))
        sos_conf = client.post(
            "/api/v1/client/chat/athena/emergency/sos",
            headers=headers,
            json={
                "action": "confirm",
                "confirmed": True,
                "initial_message": "Sudden palpitations and dizziness",
                "idempotency_key": "sos_confirm_1",
            },
        )
        assert sos_conf.status_code == 200, sos_conf.text
        sos_chat_id = sos_conf.json().get("chat_id") or sos_conf.json().get("target_chat_id")
        assert sos_chat_id

        env["transport"].next_athena_test_only_sos = True
        test_only = client.post(
            "/api/v1/client/chat/athena",
            headers=headers,
            json={
                "event_type": "user_message",
                "chat_id": sos_chat_id,
                "message": "Sorry, this was just a test check, I feel completely fine.",
                "idempotency_key": "sos_test_only_reply",
            },
        )
        assert test_only.status_code == 200, test_only.text
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


# ==============================================================================
# PART B — SECTION 6 ALTERNATIVE & RESILIENCE BRANCHES (ISOLATED FIXTURES)
# ==============================================================================

def test_resilience_missing_required_data_409_and_absent_optional_ecg_passes(tmp_path, monkeypatch):
    """Section 6.1 & 6.2: C4-E.4 missing required data -> 409; absent optional ECG -> 200 OK."""
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=5)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_res_req_001", "555111")

        # Submit M1 only (no Vitals, no Labs) -> 409 Conflict!
        m1 = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": "res_m1_only"},
            json={"answers": VALID_M1_ANSWERS},
        )
        assert m1.status_code == 200
        calls_before_409 = len(env["transport"].invocations)
        blocked = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers, "Idempotency-Key": "res_run_missing"},
        )
        assert blocked.status_code == 409, f"Expected 409 on missing Vitals/Labs, got {blocked.status_code}"
        assert len(env["transport"].invocations) == calls_before_409

        # Now add Vitals + Labs WITHOUT optional ECG -> Primary Consilium succeeds 200 OK!
        cid = m1.json()["cycle_id"]
        client.post(
            "/api/v1/vitals/batch",
            headers=headers,
            json={
                "cycle_id": cid,
                "measurements": [{
                    "measured_at": env["clock"].iso(),
                    "pulse": 70, "systolic": 122, "diastolic": 78, "spo2": 99,
                    "source": "watch_sensor", "phase": "standard",
                }],
            },
        )
        client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "res_labs_no_ecg"},
            files=[("files", ("arbitrary_photo_scan.jpg", TINY_PNG_BYTES + b"JPG", "image/jpeg"))],
            data={"sample_date": env["clock"].now().strftime("%Y-%m-%d")},
        )
        st = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert st["has_preparatory_ecg"] is False
        assert st["is_consilium_ready"] is True

        ok = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers, "Idempotency-Key": "res_run_no_ecg_ok"},
        )
        assert ok.status_code == 200, ok.text
        # Also verifies Section 6.3 & 6.4 (arbitrary filename/mime + endocrine noData status)
        reps = client.get(f"/api/v1/reports/client?cycle_id={cid}", headers=headers).json()
        endo = [r for r in reps if r["report_type"] == "system_user_report_endocrine"]
        assert len(endo) == 1 and endo[0]["content"]["system_status"] == "noData"
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_resilience_gateway_http_500_timeout_malformed_json_and_schema_violation(tmp_path, monkeypatch):
    """Section 6.5 & 6.6: Transient 500/timeout recovers cleanly; malformed JSON / schema violation rejected safely."""
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=5, max_retries=3)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_res_fault_001", "555222")

        # 1) Transient timeout followed by success -> recovers automatically via GeminiGateway retry!
        env["transport"].enqueue_fault("ANAMNESIS_M1", "timeout")
        m1_rec = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": "fault_timeout_recover"},
            json={"answers": VALID_M1_ANSWERS},
        )
        assert m1_rec.status_code == 200, f"Transient timeout should recover via retry: {m1_rec.text}"
        assert any(r.outcome == "injected_timeout" for r in env["transport"].invocations)

        # 2) Malformed JSON on ECG -> safely rejected (503/502/422), NO corrupt ECG persisted!
        env["transport"].enqueue_fault("ECG_VISION", "malformed_json")
        bad_json = client.post(
            "/api/v1/client/cascade/intake/ecg",
            headers={**headers, "Idempotency-Key": "fault_malformed_ecg"},
            files=[("file", ("bad_ecg.png", TINY_PNG_BYTES + b"BADJ", "image/png"))],
            data={"recording_type": "single_lead_watch"},
        )
        assert bad_json.status_code >= 400
        st1 = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert st1["has_preparatory_ecg"] is False

        # 3) Schema violation on ECG -> safely rejected, NO corrupt ECG persisted!
        env["transport"].enqueue_fault("ECG_VISION", "schema_violation")
        bad_schema = client.post(
            "/api/v1/client/cascade/intake/ecg",
            headers={**headers, "Idempotency-Key": "fault_schema_ecg"},
            files=[("file", ("bad_schema_ecg.png", TINY_PNG_BYTES + b"BADS", "image/png"))],
            data={"recording_type": "single_lead_watch"},
        )
        assert bad_schema.status_code >= 400
        st2 = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert st2["has_preparatory_ecg"] is False

        # 4) Transient HTTP 500 on ECG -> retries and succeeds cleanly!
        env["transport"].enqueue_fault("ECG_VISION", "http_500")
        ok_ecg = client.post(
            "/api/v1/client/cascade/intake/ecg",
            headers={**headers, "Idempotency-Key": "fault_500_recover_ecg"},
            files=[("file", ("ok_ecg.png", TINY_PNG_BYTES + b"OK500", "image/png"))],
            data={"recording_type": "single_lead_watch"},
        )
        assert ok_ecg.status_code == 200, ok_ecg.text
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_resilience_idempotency_replay_and_mid_consilium_failure_recovery(tmp_path, monkeypatch):
    """Section 6.7, 6.8, 6.9: Duplicate Idempotency-Key -> 0 duplicate runs; mid-consilium crash -> clean retry recovery."""
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=5, max_retries=1)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_res_idem_001", "555333")

        # M1 + replay with same Idempotency-Key -> 0 extra LLM calls!
        m1_a = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": "idem_m1_key"},
            json={"answers": VALID_M1_ANSWERS},
        )
        assert m1_a.status_code == 200
        calls_after_m1 = len(env["transport"].invocations)
        m1_b = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": "idem_m1_key"},
            json={"answers": VALID_M1_ANSWERS},
        )
        assert m1_b.status_code == 200
        assert len(env["transport"].invocations) == calls_after_m1

        cid = m1_a.json()["cycle_id"]
        client.post(
            "/api/v1/vitals/batch",
            headers=headers,
            json={"cycle_id": cid, "measurements": [{
                "measured_at": env["clock"].iso(), "pulse": 70, "systolic": 124, "diastolic": 80, "spo2": 98,
                "source": "watch_sensor", "phase": "standard",
            }]},
        )
        client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "idem_labs_key"},
            files=[("files", ("idem_labs.png", TINY_PNG_BYTES + b"IDEM", "image/png"))],
            data={"sample_date": env["clock"].now().strftime("%Y-%m-%d")},
        )

        # Mid-consilium failure at Chief Argon (HTTP 500 with max_retries=1) -> fails cleanly & releases lock!
        env["transport"].enqueue_fault("PRIMARY_CHIEF", "http_500")
        fail_run = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers, "Idempotency-Key": "idem_primary_fail_1"},
        )
        assert fail_run.status_code >= 500

        st_failed = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert st_failed["is_primary_consilium_in_flight"] is False

        # Retry Primary Consilium -> completes cleanly!
        ok_run = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers, "Idempotency-Key": "idem_primary_retry_2"},
        )
        assert ok_run.status_code == 200, ok_run.text

        # Replay Primary Consilium -> 0 duplicate runs!
        calls_after_primary = len(env["transport"].invocations)
        replay_run = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers, "Idempotency-Key": "idem_primary_retry_2"},
        )
        assert replay_run.status_code == 200
        assert len(env["transport"].invocations) == calls_after_primary

        # Duplicate Athena chat request with same idempotency_key -> 0 duplicate LLM calls!
        env["run_worker_drain"]()
        chat_a = client.post(
            "/api/v1/client/chat/athena",
            headers=headers,
            json={"event_type": "user_message", "message": "Checking idempotency replay.", "idempotency_key": "idem_chat_1"},
        )
        assert chat_a.status_code == 200
        calls_after_chat = len(env["transport"].invocations)
        chat_b = client.post(
            "/api/v1/client/chat/athena",
            headers=headers,
            json={"event_type": "user_message", "message": "Checking idempotency replay.", "idempotency_key": "idem_chat_1"},
        )
        assert chat_b.status_code == 200
        assert len(env["transport"].invocations) == calls_after_chat
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_resilience_missing_and_delayed_watch_data(tmp_path, monkeypatch):
    """Section 6.12: Missing watch data -> deterministic NO_DATA Wellness (0 LLM); delayed archival vitals ignored by Mode 2."""
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=10)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_res_watch_001", "555444")
        cid = env["run_full_initial_baseline"](client, headers, suffix="watch")
        env["run_worker_drain"]()

        # Drain Day 1 & Day 2 first so baseline Day 1 measurement ages out of the 24h window,
        # then advance to Day 3 12:15 UTC with ZERO watch measurements in the last 24h -> Wellness NO_DATA (0 LLM calls!)
        env["clock"].set(env["t0"] + timedelta(days=1, hours=4, minutes=15))
        env["run_worker_drain"]()
        env["clock"].set(env["t0"] + timedelta(days=2, hours=4, minutes=15))
        wellness_before = env["transport"].role_counts().get("WELLNESS_DAILY", 0)
        env["run_worker_drain"]()
        assert env["transport"].role_counts().get("WELLNESS_DAILY", 0) == wellness_before, (
            "Wellness with ZERO watch measurements in last 24h must produce deterministic NO_DATA with 0 LLM calls!"
        )

        # Send delayed/historical high-HR reading (3 hours old, is_historical=True) -> Mode 2 MUST ignore it!
        mode2_before = env["transport"].role_counts().get("ATHENA_MODE2_ALERT", 0)
        delayed = client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cid,
                "measured_at": (env["clock"].now() - timedelta(hours=3)).isoformat().replace("+00:00", "Z"),
                "pulse": 162,
                "spo2": 93,
                "source": "watch_sensor",
                "is_historical": True,
                "phase": "standard",
            },
        )
        assert delayed.status_code in (200, 201)
        assert env["transport"].role_counts().get("ATHENA_MODE2_ALERT", 0) == mode2_before
        assert client.get(f"/api/v1/vitals/mode2/active?cycle_id={cid}", headers=headers).json() is None
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_resilience_workout_red_flag_override_and_pre_emergency_llm_failsafe(tmp_path, monkeypatch):
    """
    Section 6.13, 6.14, 6.15:
    - Confirmed workout WITH critical red-flag spike (165 bpm, SpO2 88%) overrides workout suppression!
    - Pre-emergency LLM total failure falls back to deterministic fail-safe 112/911 guidance!
    """
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=5, max_retries=1)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_res_m2rf_001", "555555")
        cid = env["run_full_initial_baseline"](client, headers, suffix="m2rf")
        env["run_worker_drain"]()
        # HR-03A: Advance +35s and drain so Stage 2 (first_planned_question) completes and activates Mode 2
        env["clock"].advance(timedelta(seconds=35))
        env["run_worker_drain"]()

        # Start confirmed workout (normal 124 bpm)
        env["clock"].advance(timedelta(hours=2))
        wc = client.post(
            "/api/v1/vitals/mode2/workout-response",
            headers={**headers, "Idempotency-Key": "rf_workout_start"},
            json={
                "cycle_id": cid,
                "is_workout": True,
                "user_message": "Starting cardio workout",
                "trigger_pulse": 124,
                "spo2": 98,
                "measured_at": env["clock"].iso(),
            },
        )
        assert wc.status_code == 200

        # Critical red-flag drop during confirmed workout (HR 168 bpm, SpO2 88%) -> MUST escalate immediately!
        env["clock"].advance(timedelta(seconds=45))
        mode2_before = env["transport"].role_counts().get("ATHENA_MODE2_ALERT", 0)
        crit = client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cid,
                "measured_at": env["clock"].iso(),
                "pulse": 168,
                "spo2": 88,
                "source": "watch_sensor",
                "phase": "workout",
            },
        )
        assert crit.status_code in (200, 201)
        assert env["transport"].role_counts().get("ATHENA_MODE2_ALERT", 0) > mode2_before

        # Now inject total LLM outage during acute emergency chat turn -> deterministic fail-safe 112/911!
        env["transport"].enqueue_fault("ATHENA_MODE2_ALERT", "http_500")
        env["transport"].enqueue_fault("ATHENA_CHAT_TURN", "http_500")
        failsafe = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "rf_failsafe_112"},
            json={
                "event_type": "user_message",
                "message": "I have severe chest pain and cannot breathe!",
            },
        )
        assert failsafe.status_code == 200, f"Pre-emergency LLM outage must fail-safe, not 500: {failsafe.text}"
        reply_text = failsafe.json()["reply"]
        assert "112" in reply_text or "911" in reply_text or "emergency" in reply_text.lower()
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_resilience_stale_cycle_after_neo_and_two_patient_anti_idor(tmp_path, monkeypatch):
    """
    Section 6.16 & 6.17:
    - Stale Cycle 1 write rejected (409) after NEO Cycle 2 activation.
    - Strict two-patient isolation (Patient B accessing Patient A resources -> 404 Anti-IDOR).
    """
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=15)
    try:
        client = TestClient(app)
        headers_a = env["pair_patient"](client, "pat_iso_A", "666111")
        headers_b = env["pair_patient"](client, "pat_iso_B", "666222")

        c1_a = env["run_full_initial_baseline"](client, headers_a, suffix="isoA")
        c1_b = env["run_full_initial_baseline"](client, headers_b, suffix="isoB")

        # Anti-IDOR: Patient B tries to read Patient A's reports & vitals -> 403/404 Access Denied!
        idor_rep = client.get(f"/api/v1/reports/client?cycle_id={c1_a}", headers=headers_b)
        assert idor_rep.status_code in (403, 404)
        idor_vit = client.get(f"/api/v1/vitals/latest?cycle_id={c1_a}", headers=headers_b)
        assert idor_vit.status_code in (403, 404)
        idor_write = client.post(
            "/api/v1/vitals/measurement",
            headers=headers_b,
            json={
                "cycle_id": c1_a,
                "measured_at": env["clock"].iso(),
                "pulse": 75, "spo2": 98, "source": "watch_sensor", "phase": "standard",
            },
        )
        assert idor_write.status_code in (403, 404)

        # Transition Patient A to NEO Cycle 2 -> writing to archived Cycle 1 rejected with 409!
        env["clock"].advance(timedelta(days=2))
        s_neo = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers_a)
        assert s_neo.status_code in (200, 201)
        c2_a = s_neo.json()["cycle_id"]
        env["clock"].advance(timedelta(minutes=1))
        client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers_a, "Idempotency-Key": "isoA_m1_c2"},
            json={"answers": VALID_M1_ANSWERS, "cycle_id": c2_a},
        )
        client.post(
            "/api/v1/vitals/batch",
            headers=headers_a,
            json={"cycle_id": c2_a, "measurements": [{
                "measured_at": env["clock"].iso(), "pulse": 68, "systolic": 120, "diastolic": 78, "spo2": 99,
                "source": "watch_sensor", "phase": "standard",
            }]},
        )
        client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers_a, "Idempotency-Key": "isoA_labs_c2"},
            files=[("files", ("isoA_c2.png", TINY_PNG_BYTES + b"ISOA2", "image/png"))],
            data={"sample_date": env["clock"].now().strftime("%Y-%m-%d"), "cycle_id": c2_a},
        )
        r_neo = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers_a, "Idempotency-Key": f"isoA_run_{c2_a}"},
            json={"cycle_id": c2_a},
        )
        assert r_neo.status_code == 200
        a_neo = client.post("/api/v1/client/cascade/activate-neo", headers=headers_a, json={"cycle_id": c2_a})
        assert a_neo.status_code == 200

        stale_write = client.post(
            "/api/v1/vitals/mode2/workout-response",
            headers=headers_a,
            json={"cycle_id": c1_a, "is_workout": False, "trigger_pulse": 145, "measured_at": env["clock"].iso()},
        )
        assert stale_write.status_code == 409, f"Expected 409 on archived Cycle 1 write, got {stale_write.status_code}"
        assert c1_b != c1_a
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()


def test_resilience_athena_5_of_5_daily_quota_free_first_answer_and_emergency_bypass(tmp_path, monkeypatch):
    """
    Section 6.18:
    - Free first answer to Athena's planned question -> 0 quota consumed.
    - 5 regular patient messages -> quota hits 5/5 (remaining == 0).
    - 6th regular message -> blocked (429, 0 LLM calls!).
    - Manual SOS / Emergency chat -> bypasses 5/5 quota completely!
    """
    env = _setup_isolated_env(tmp_path, monkeypatch, days_ago=5)
    try:
        client = TestClient(app)
        headers = env["pair_patient"](client, "pat_res_quota_001", "777888")
        env["run_full_initial_baseline"](client, headers, suffix="quota")
        env["run_worker_drain"]()

        # T0 + 35s -> FIRST_PLANNED_QUESTION delivered
        env["clock"].advance(timedelta(seconds=35))
        env["run_worker_drain"]()

        # 1) Free first answer -> 0/5 quota used!
        free_ans = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "quota_free_1"},
            json={"event_type": "user_message", "message": "Answering your first daily check-in: feeling well!"},
        )
        assert free_ans.status_code == 200, free_ans.text
        assert free_ans.json()["free_first_answer_applied"] is True
        assert free_ans.json()["daily_messages_used"] == 0

        # 2) Send 5 regular messages -> 5/5 quota used!
        for idx in range(1, 6):
            env["clock"].advance(timedelta(minutes=2))
            resp = client.post(
                "/api/v1/client/chat/athena",
                headers={**headers, "Idempotency-Key": f"quota_reg_{idx}"},
                json={"event_type": "user_message", "message": f"Follow-up question #{idx} about my daily routine."},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["daily_messages_used"] == idx
            assert resp.json()["daily_messages_remaining"] == 5 - idx

        # 3) 6th regular message -> blocked via quota_exceeded=True & ZERO LLM calls!
        calls_before_6th = len(env["transport"].invocations)
        blocked_6th = client.post(
            "/api/v1/client/chat/athena",
            headers=headers,
            json={"event_type": "user_message", "message": "One more routine question beyond limit.", "idempotency_key": "quota_reg_6_blocked"},
        )
        assert blocked_6th.status_code in (200, 429)
        if blocked_6th.status_code == 200:
            assert blocked_6th.json()["quota_exceeded"] is True
            assert blocked_6th.json()["message_counted"] is False
            assert blocked_6th.json()["daily_messages_remaining"] == 0
        assert len(env["transport"].invocations) == calls_before_6th, "6th message beyond 5/5 quota MUST invoke 0 LLM calls!"

        # 4) Emergency Manual SOS bypasses 5/5 quota cleanly!
        sos_bypass = client.post(
            "/api/v1/client/chat/athena/emergency/sos",
            headers=headers,
            json={
                "action": "confirm",
                "confirmed": True,
                "initial_message": "Sudden palpitations while at 5/5 daily quota.",
                "idempotency_key": "quota_sos_bypass",
            },
        )
        assert sos_bypass.status_code == 200, f"Emergency SOS must bypass 5/5 quota: {sos_bypass.text}"
        assert len(env["live_attempts"]) == 0
    finally:
        env["cleanup"]()
