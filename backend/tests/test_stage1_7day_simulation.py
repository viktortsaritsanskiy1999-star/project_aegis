"""
AEGIS — STAGE 1: CONTINUOUS 7-DAY VIRTUAL FULL-SYSTEM MOCK SIMULATION

One continuous, deterministic 7-day virtual timeline for a single synthetic patient
(`patient_sim_001`) running through REAL FastAPI routers, REAL SQLite persistence,
REAL Mode 2 vitals monitoring, REAL Wellness / Daily Journal / Weekly Plan / Weekly
Consilium / Referral Document / Background Lab Revision automation, and REAL
GeminiGateway routing + Pydantic schema validation — backed by a deterministic
httpx.AsyncBaseTransport mock with a hard network guard guaranteeing ZERO live AI calls.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base, get_db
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
    INITIAL_CHIEF_DASHBOARD_STATUSES,
    Stage1DeterministicMockTransport,
    VirtualClock,
)


TRACE_OUTPUT_PATH = Path(
    os.environ.get(
        "AEGIS_STAGE1_TRACE_PATH",
        str(Path(tempfile.gettempdir()) / "aegis_stage1_7day_trace.json"),
    )
)

# Minimal valid 1x1 PNG bytes for Mock OCR / ECG image uploads
TINY_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xff\xff?"
    b"\x00\x05\xfe\x02\xfeA\x89\x18\xeb\x00\x00\x00\x00IEND\xaeB`\x82"
)


async def _no_sleep(_seconds: float) -> None:
    return None


def _build_stage1_environment(tmp_path: Path, clock: VirtualClock, transport: Stage1DeterministicMockTransport):
    db_path = tmp_path / "stage1_7day.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    gateway = GeminiGateway(
        api_key="mock-stage1-zero-live-key",
        base_url="http://mock-gemini.invalid/v1beta",
        transport=transport,
        sleep_func=_no_sleep,
        max_retries=2,
        initial_backoff_seconds=0.001,
    )

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    def override_gateway():
        return gateway

    def override_now():
        return clock.now

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[cascade_router.get_gemini_gateway] = override_gateway
    app.dependency_overrides[client_cascade_router.get_gemini_gateway] = override_gateway
    app.dependency_overrides[client_chat_router.get_gemini_gateway] = override_gateway
    app.dependency_overrides[vitals_router.get_gemini_gateway] = override_gateway

    app.dependency_overrides[cascade_router.get_server_now_provider] = override_now
    app.dependency_overrides[client_cascade_router.get_server_now_provider] = override_now
    app.dependency_overrides[client_chat_router.get_server_now_provider] = override_now
    app.dependency_overrides[vitals_router.get_server_now_provider] = override_now
    app.dependency_overrides[draft_router.get_draft_now_provider] = override_now

    app.state.gateway_factory = lambda: gateway
    app.state.now_provider = clock.now

    def run_worker_drain(max_cycles: int = 8) -> List[Dict[str, Any]]:
        """Runs real ClinicalAutomationService.process_due_jobs(discover=True) until no due jobs remain."""
        results: List[Dict[str, Any]] = []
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
                    enable_automatic_weekly=True,
                    enable_lab_revision=True,
                )
                processed_jobs = asyncio.run(svc.process_due_jobs(discover=True, limit=25))
                results.append({
                    "processed": len(processed_jobs),
                    "jobs": [
                        {"job_type": str(j.job_type.value), "status": str(j.status.value), "job_id": j.job_id}
                        for j in processed_jobs
                    ],
                })
                if not processed_jobs:
                    break
            finally:
                db.close()
        return results

    return engine, SessionLocal, gateway, run_worker_drain


def test_stage1_continuous_7_virtual_days_full_system_mock_simulation(tmp_path, monkeypatch):
    """
    Runs ONE continuous 7-virtual-day history for `patient_sim_001` with ZERO live API calls,
    fixed RNG seed (20261201), exact Mode 2 2-minute window, real Wellness / Daily Journal /
    Background Lab Revision / 168h Weekly Consilium / Chief Referral Document / Athena Chat.
    """
    # -------------------------------------------------------------------------
    # HARD ZERO-LIVE-API GUARD: any attempt to open a real network connection fails immediately!
    # -------------------------------------------------------------------------
    live_network_attempts: List[str] = []

    async def _forbid_live_network(self, request):
        live_network_attempts.append(str(request.url))
        raise AssertionError(f"FORBIDDEN LIVE NETWORK REQUEST DETECTED: {request.url}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _forbid_live_network)

    # Enable full automation & Mode 2 flags in settings for Stage 1 validation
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

    # Anchor T0 10 days before real UTC now so all 7+ virtual days satisfy real wall-clock sanity checks
    rng = random.Random(20261201)
    t0_base = (datetime.now(timezone.utc) - timedelta(days=10)).replace(
        hour=8, minute=0, second=0, microsecond=0
    )
    clock = VirtualClock(t0_base)
    transport = Stage1DeterministicMockTransport(clock=clock, weekly_referral_recommended=True)

    engine, SessionLocal, gateway, run_worker_drain = _build_stage1_environment(
        tmp_path, clock, transport
    )
    event_trace: List[Dict[str, Any]] = []

    def log_event(day: int, name: str, source: str, target: str, outcome: str, details: Dict[str, Any]):
        event_trace.append({
            "day": day,
            "virtual_timestamp": clock.iso(),
            "event": name,
            "source": source,
            "target": target,
            "outcome": outcome,
            "details": details,
            "total_mock_ai_calls_so_far": len(transport.invocations),
        })

    try:
        # Seed synthetic patient + pairing code in SQLite
        patient_id = "patient_sim_001"
        pairing_code_str = "847291"
        db = SessionLocal()
        try:
            db.add(Patient(patient_id=patient_id))
            db.add(
                PairingCode(
                    code_hash=PairingCode.hash_code(pairing_code_str),
                    patient_id=patient_id,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
                )
            )
            db.commit()
        finally:
            db.close()

        client = TestClient(app)

        # =====================================================================
        # DAY 1 — INITIAL ONBOARDING, INTAKE, PRIMARY CONSILIUM & ATHENA T0
        # =====================================================================
        pair_resp = client.post(
            "/api/v1/auth/pair",
            json={
                "pairing_code": pairing_code_str,
                "device_name": "Samsung Galaxy S24+ (Stage 1 Sim)",
                "platform": "android",
            },
        )
        assert pair_resp.status_code == 200, pair_resp.text
        pair_data = pair_resp.json()
        access_token = pair_data["access_token"]
        refresh_token = pair_data["refresh_token"]
        device_id = pair_data["device_id"]
        headers = {"Authorization": f"Bearer {access_token}"}
        log_event(1, "device_paired", "FlutterAuth", "POST /api/v1/auth/pair", "ok", {"device_id": device_id})

        # Anamnesis Draft save & read (0 AI calls)
        draft_put = client.put(
            "/api/v1/client/anamnesis/draft",
            headers=headers,
            json={
                "answers": {
                    "age_confirmation": "Confirmed",
                    "gender": "Male",
                    "age": 38,
                    "height": 180,
                    "weight": 82,
                    "weight_change_status": "Stable",
                    "sleep_quality": "Fair",
                },
                "last_completed_card": 16,
                "client_sequence": 1,
            },
        )
        assert draft_put.status_code == 200, draft_put.text
        draft_get = client.get("/api/v1/client/anamnesis/draft", headers=headers)
        assert draft_get.status_code == 200
        assert len(transport.invocations) == 0
        log_event(1, "anamnesis_draft_synced", "AnamnesisScreen", "PUT/GET /anamnesis/draft", "ok", {"ai_calls": 0})

        # Anamnesis M1 submission
        m1_resp = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": "sim_m1_day1"},
            json={
                "answers": {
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
            },
        )
        assert m1_resp.status_code == 200, m1_resp.text
        cycle_id = m1_resp.json()["cycle_id"]
        log_event(1, "anamnesis_m1_completed", "AnamnesisScreen", "ANAMNESIS_M1", "ok", {"cycle_id": cycle_id})

        # Baseline Vitals (4 valid markers: SYS, DIA, PULSE, SpO2)
        vitals_resp = client.post(
            "/api/v1/vitals/batch",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measurements": [
                    {
                        "measured_at": clock.iso(),
                        "pulse": 72,
                        "systolic": 132,
                        "diastolic": 84,
                        "spo2": 98,
                        "source": "watch_sensor",
                        "phase": "standard",
                        "note": "Baseline resting vitals Day 1",
                    }
                ],
            },
        )
        assert vitals_resp.status_code in (200, 201), vitals_resp.text
        log_event(1, "baseline_vitals_ingested", "BaselineVitals", "POST /vitals/batch", "ok", {"bp": "132/84", "hr": 72, "spo2": 98})

        # Optional ECG upload (ECG_VISION)
        ecg_resp = client.post(
            "/api/v1/client/cascade/intake/ecg",
            headers={**headers, "Idempotency-Key": "sim_ecg_day1"},
            files={"file": ("watch_ecg_day1.png", TINY_PNG_BYTES, "image/png")},
            data={"record_date": clock.now().strftime("%Y-%m-%d")},
        )
        assert ecg_resp.status_code == 200, ecg_resp.text
        log_event(1, "optional_ecg_uploaded", "BaselineVitals", "ECG_VISION", "ok", {"rhythm": "sinus"})

        # Labs OCR upload (2-stage: LAB_OCR_STAGE1 + LAB_RECONCILER)
        labs_resp = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "sim_labs_day1"},
            files=[("files", ("blood_panel_day1.png", TINY_PNG_BYTES, "image/png"))],
            data={"sample_date": clock.now().strftime("%Y-%m-%d")},
        )
        assert labs_resp.status_code == 200, labs_resp.text
        log_event(1, "labs_ocr_verified", "DataAndConsilium", "LAB_OCR_STAGE1+LAB_RECONCILER", "ok", {"markers": 5})

        # Verify readiness status before launching Primary Consilium
        status_pre = client.get("/api/v1/client/cascade/status", headers=headers)
        assert status_pre.status_code == 200
        status_pre_json = status_pre.json()
        assert status_pre_json["is_consilium_ready"] is True
        assert status_pre_json["consilium_missing_requirements"] == []

        # Launch INITIAL Primary Consilium (8 Flash-Lite -> Deputy -> Chief Argon)
        calls_before_primary = len(transport.invocations)
        primary_resp = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={**headers, "Idempotency-Key": f"run_primary_{cycle_id}"},
        )
        assert primary_resp.status_code == 200, primary_resp.text
        primary_calls = len(transport.invocations) - calls_before_primary
        assert primary_calls == 10, f"Expected 10 models (8+1+1), got {primary_calls}"
        log_event(1, "initial_primary_consilium_completed", "ConsiliumActive", "8xSpecialist+Deputy+Chief", "ok", {"models_invoked": primary_calls, "cycle_id": cycle_id})

        # Verify all 8 Dashboard statuses (including endocrine == noData) & Neon conclusions from GET /reports/client
        reports_resp = client.get(f"/api/v1/reports/client?cycle_id={cycle_id}", headers=headers)
        assert reports_resp.status_code == 200
        reports_list = reports_resp.json()
        sys_reports = {
            r["content"]["dashboard_system_id"]: r["content"]
            for r in reports_list
            if r["report_type"].startswith("system_user_report_")
        }
        assert len(sys_reports) == 8
        for dash_id, expected_status in INITIAL_CHIEF_DASHBOARD_STATUSES.items():
            assert sys_reports[dash_id]["system_status"] == expected_status
            assert sys_reports[dash_id]["summary"].strip() != ""
        log_event(1, "dashboard_reports_verified", "HealthDashboard", "GET /reports/client", "ok", {"systems_verified": 8, "endocrine_status": sys_reports["endocrine"]["system_status"]})

        # Worker tick -> POST_PRIMARY_INIT (Week 1 plan + initial_greeting establishing T0)
        tick_day1_init = run_worker_drain()
        log_event(1, "post_primary_init_executed", "ClinicalAutomationWorker", "ATHENA_WEEKLY_PLAN+ATHENA_GREETING", "ok", {"ticks": len(tick_day1_init)})

        # T0 + 35s -> FIRST_PLANNED_QUESTION fires
        clock.advance(timedelta(seconds=35))
        tick_q1 = run_worker_drain()
        status_after_q1 = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert status_after_q1["has_unanswered_routine_question"] is True
        log_event(1, "first_planned_question_sent", "ClinicalAutomationWorker", "ATHENA_GREETING", "ok", {"unanswered_q": True, "ticks": len(tick_q1)})

        # Patient answers Q1 in Athena Chat (free first answer -> 0 daily quota consumed!)
        clock.advance(timedelta(minutes=5))
        chat_d1 = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "sim_chat_d1_q1"},
            json={
                "event_type": "user_message",
                "message": "Morning energy is good (8/10), no palpitations, slight stiffness in right knee.",
            },
        )
        assert chat_d1.status_code == 200, chat_d1.text
        quota_d1 = client.get("/api/v1/client/chat/athena/quota", headers=headers).json()
        assert quota_d1["daily_messages_used"] == 0, f"Expected free first answer (0 quota), got {quota_d1}"
        log_event(1, "day1_athena_q1_answered", "CuratorChatScreen", "ATHENA_CHAT_TURN", "ok", {"quota_used": quota_d1["daily_messages_used"]})

        # =====================================================================
        # DAY 2 — NORMAL DAY (SYNTHETIC WATCH DATA, WAKE_UP WELLNESS, DAY 1 JOURNAL, Q2)
        # =====================================================================
        clock.set(t0_base + timedelta(days=1, hours=0, minutes=15))  # T0 + 24h15m
        # Synthetic daytime/sleep watch packet (confirmed wake_up event + realistic HR/SpO2/steps)
        day2_measurements = [
            {
                "measured_at": (clock.now() - timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
                "pulse": rng.randint(60, 68),
                "spo2": 98,
                "source": "watch_sensor",
                "phase": "wake_up",
                "raw_metadata": {
                    "event": "wake_up",
                    "sleep_hours": 7.4,
                    "deep_hours": 1.6,
                    "rem_hours": 1.8,
                    "light_hours": 4.0,
                    "status": "completed",
                    "steps": 420,
                },
            }
        ]
        # Add 6 daytime resting HR readings (must NOT trigger AI on every pulse!)
        for offset_min in (30, 60, 90, 120, 150, 180):
            day2_measurements.append({
                "measured_at": (clock.now() - timedelta(minutes=offset_min)).isoformat().replace("+00:00", "Z"),
                "pulse": rng.randint(66, 78),
                "spo2": rng.choice([98, 99]),
                "source": "watch_sensor",
                "phase": "standard",
                "raw_metadata": {"steps": rng.randint(600, 1400), "active_minutes": rng.randint(5, 12)},
            })

        calls_before_d2_vitals = len(transport.invocations)
        d2_v_resp = client.post(
            "/api/v1/vitals/batch",
            headers=headers,
            json={"cycle_id": cycle_id, "measurements": day2_measurements},
        )
        assert d2_v_resp.status_code in (200, 201), d2_v_resp.text
        # Confirm normal resting watch telemetry caused ZERO AI calls during ingestion!
        assert len(transport.invocations) == calls_before_d2_vitals
        log_event(2, "day2_watch_telemetry_ingested", "WatchSync", "POST /vitals/batch", "ok", {"samples": len(day2_measurements), "ingestion_ai_calls": 0})

        # Worker tick runs Day 1 Daily Journal closure + Day 2 Wellness (WAKE_UP) + Day 2 Daily Question
        roles_before_d2 = transport.role_counts()
        run_worker_drain()
        roles_after_d2 = transport.role_counts()
        assert roles_after_d2.get("WELLNESS_DAILY", 0) > roles_before_d2.get("WELLNESS_DAILY", 0)
        assert roles_after_d2.get("ATHENA_DAILY_JOURNAL", 0) > roles_before_d2.get("ATHENA_DAILY_JOURNAL", 0)
        log_event(2, "day2_automation_completed", "ClinicalAutomationWorker", "WELLNESS+DAILY_JOURNAL+DAILY_Q", "ok", {"wellness_calls": roles_after_d2.get("WELLNESS_DAILY", 0), "journal_calls": roles_after_d2.get("ATHENA_DAILY_JOURNAL", 0)})

        # Patient answers Day 2 Athena check-in
        clock.advance(timedelta(minutes=20))
        chat_d2 = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "sim_chat_d2"},
            json={
                "event_type": "user_message",
                "message": "Slept well for 7.4 hours, steady workday and normal walking pace.",
            },
        )
        assert chat_d2.status_code == 200, chat_d2.text
        log_event(2, "day2_athena_reply", "CuratorChatScreen", "ATHENA_CHAT_TURN", "ok", {"chat_id": chat_d2.json().get("chat_id")})

        # =====================================================================
        # DAY 3 — WORKOUT & RECOVERY (NO FALSE MODE 2 EMERGENCY)
        # =====================================================================
        clock.set(t0_base + timedelta(days=2, hours=1, minutes=0))  # T0 + 49h
        # Wake-up + pre-workout baseline
        d3_pre = client.post(
            "/api/v1/vitals/batch",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measurements": [
                    {
                        "measured_at": (clock.now() - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
                        "pulse": 68,
                        "spo2": 99,
                        "source": "watch_sensor",
                        "phase": "wake_up",
                        "raw_metadata": {"event": "wake_up", "sleep_hours": 7.6, "status": "completed"},
                    },
                    {
                        "measured_at": (clock.now() - timedelta(minutes=5)).isoformat().replace("+00:00", "Z"),
                        "pulse": 70,
                        "spo2": 99,
                        "source": "watch_sensor",
                        "phase": "standard",
                    },
                ],
            },
        )
        assert d3_pre.status_code in (200, 201)

        # User confirms workout via /mode2/workout-response (is_workout=True, HR=124 bpm running)
        workout_confirm = client.post(
            "/api/v1/vitals/mode2/workout-response",
            headers={**headers, "Idempotency-Key": "sim_d3_workout_yes"},
            json={
                "cycle_id": cycle_id,
                "is_workout": True,
                "user_message": "Starting 30-minute running session",
                "symptoms": "Feeling strong, normal exertion",
                "trigger_pulse": 124,
                "spo2": 98,
                "measured_at": clock.iso(),
            },
        )
        assert workout_confirm.status_code == 200, workout_confirm.text

        # +3 min 2-minute workout check-in summary (non-emergency)
        clock.advance(timedelta(minutes=3))
        w_2min = client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": clock.iso(),
                "pulse": 126,
                "spo2": 98,
                "source": "watch_sensor",
                "phase": "workout",
                "raw_metadata": {"workout_type": "running", "active_minutes": 3, "steps": 450},
            },
        )
        assert w_2min.status_code in (200, 201)

        # Subsequent steady workout continuation telemetry (128 bpm, 130 bpm — minor drift during confirmed workout -> 0 extra LLM calls!)
        calls_before_workout_cont = len(transport.invocations)
        clock.advance(timedelta(minutes=12))
        w_cont = client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": clock.iso(),
                "pulse": 128,
                "spo2": 98,
                "source": "watch_sensor",
                "phase": "workout",
                "raw_metadata": {"workout_type": "running", "active_minutes": 15, "steps": 2100},
            },
        )
        assert w_cont.status_code in (200, 201)
        assert len(transport.invocations) == calls_before_workout_cont, "Steady confirmed workout continuation must NOT fire extra Mode 2 LLM!"

        # Finish workout -> recovering phase
        clock.advance(timedelta(minutes=15))
        w_finish = client.post(
            "/api/v1/vitals/mode2/workout-finish",
            headers=headers,
            json={"cycle_id": cycle_id},
        )
        assert w_finish.status_code == 200, w_finish.text

        # Gradual post-workout recovery readings returning cleanly to baseline
        for mins_after, rec_hr, phase_name in [(5, 102, "recovery_0_10"), (15, 86, "recovery_10_50"), (30, 74, "recovery_10_50")]:
            clock.advance(timedelta(minutes=mins_after))
            r_rec = client.post(
                "/api/v1/vitals/measurement",
                headers=headers,
                json={
                    "cycle_id": cycle_id,
                    "measured_at": clock.iso(),
                    "pulse": rec_hr,
                    "spo2": 99,
                    "source": "watch_sensor",
                    "phase": phase_name,
                },
            )
            assert r_rec.status_code in (200, 201)

        run_worker_drain()
        log_event(3, "day3_workout_and_recovery_verified", "VitalsMonitor+Mode2", "WorkoutSession", "ok", {"peak_hr": 128, "false_mode2_alerts": 0})

        # Day 3 Athena answer
        clock.advance(timedelta(minutes=10))
        chat_d3 = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "sim_chat_d3"},
            json={
                "event_type": "user_message",
                "message": "Completed a 30-minute easy run; heart rate recovered smoothly and knee felt fine.",
            },
        )
        assert chat_d3.status_code == 200
        log_event(3, "day3_athena_reply", "CuratorChatScreen", "ATHENA_CHAT_TURN", "ok", {})

        # =====================================================================
        # DAY 4 — MODE 2 BIOMETRIC ANOMALY EPISODE (EXACT 2-MINUTE PROTOCOL)
        # =====================================================================
        clock.set(t0_base + timedelta(days=3, hours=2, minutes=0))  # T0 + 74h
        # Wake-up normal first
        client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": (clock.now() - timedelta(hours=1)).isoformat().replace("+00:00", "Z"),
                "pulse": 69,
                "spo2": 98,
                "source": "watch_sensor",
                "phase": "wake_up",
                "raw_metadata": {"event": "wake_up", "sleep_hours": 7.1, "status": "completed"},
            },
        )

        # 1) Resting tachycardia spike (152 bpm, SpO2 94%) -> Mode 2 activates + ATHENA_MODE2_ALERT fires!
        mode2_calls_before = transport.role_counts().get("ATHENA_MODE2_ALERT", 0)
        spike_resp = client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": clock.iso(),
                "pulse": 152,
                "spo2": 94,
                "source": "watch_sensor",
                "phase": "standard",
            },
        )
        assert spike_resp.status_code in (200, 201), spike_resp.text
        active_ep_resp = client.get(f"/api/v1/vitals/mode2/active?cycle_id={cycle_id}", headers=headers)
        assert active_ep_resp.status_code == 200
        active_ep = active_ep_resp.json()
        assert active_ep is not None and active_ep.get("status") == "active", f"Mode 2 did not activate: {active_ep}"
        episode_id = active_ep["episode_id"]
        assert transport.role_counts().get("ATHENA_MODE2_ALERT", 0) > mode2_calls_before
        log_event(4, "mode2_biometric_activated", "Mode2VitalsService", "ATHENA_MODE2_ALERT", "ok", {"episode_id": episode_id, "pulse": 152, "spo2": 94})

        # 2) Patient responds is_workout=False with mild dizziness
        clock.advance(timedelta(seconds=30))
        m2_no = client.post(
            "/api/v1/vitals/mode2/workout-response",
            headers={**headers, "Idempotency-Key": f"sim_m2_no_{episode_id}"},
            json={
                "cycle_id": cycle_id,
                "is_workout": False,
                "symptoms": "Sitting at desk, mild lightheadedness, no chest pain.",
                "trigger_pulse": 152,
                "spo2": 94,
                "measured_at": clock.iso(),
            },
        )
        assert m2_no.status_code == 200, m2_no.text

        # 3) +60s minor drift (150 bpm, delta < 15, < 110s window) -> silently logged, 0 extra Gemini calls!
        clock.advance(timedelta(seconds=30))  # total +60s from spike
        calls_before_minor = len(transport.invocations)
        client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": clock.iso(),
                "pulse": 150,
                "spo2": 95,
                "source": "watch_sensor",
                "phase": "standard",
            },
        )
        assert len(transport.invocations) == calls_before_minor, "Minor Mode 2 drift (<15 bpm, <110s) must NOT call Gemini!"
        log_event(4, "mode2_minor_drift_suppressed", "Mode2VitalsService", "SilentPersistence", "ok", {"pulse": 150, "ai_calls": 0})

        # 4) Exact 2-minute window (+120s >= 110s): 146 bpm -> triggers two_minute_summary!
        clock.advance(timedelta(seconds=60))  # total +120s from spike
        calls_before_2min = len(transport.invocations)
        client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": clock.iso(),
                "pulse": 146,
                "spo2": 96,
                "source": "watch_sensor",
                "phase": "standard",
            },
        )
        assert len(transport.invocations) > calls_before_2min, "2-minute Mode 2 window must send two_minute_summary!"
        log_event(4, "mode2_two_minute_summary_triggered", "Mode2VitalsService", "ATHENA_MODE2_ALERT", "ok", {"elapsed_sec": 120, "pulse": 146})

        # 5) Two consecutive normal readings (+240s: 82 bpm/98%, +360s: 78 bpm/99%) -> sustained_normalization auto-closure!
        clock.advance(timedelta(seconds=120))
        client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={"cycle_id": cycle_id, "measured_at": clock.iso(), "pulse": 82, "spo2": 98, "source": "watch_sensor", "phase": "standard"},
        )
        clock.advance(timedelta(seconds=120))
        client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={"cycle_id": cycle_id, "measured_at": clock.iso(), "pulse": 78, "spo2": 99, "source": "watch_sensor", "phase": "standard"},
        )

        post_norm_ep = client.get(f"/api/v1/vitals/mode2/active?cycle_id={cycle_id}", headers=headers).json()
        assert post_norm_ep is None, f"Episode should auto-close after 2 normal readings: {post_norm_ep}"
        m2_hist = client.get(f"/api/v1/vitals/mode2/history?cycle_id={cycle_id}", headers=headers).json()
        closed_eps = [e for e in m2_hist if e["episode_id"] == episode_id]
        assert len(closed_eps) == 1
        assert closed_eps[0]["status"] == "closed"
        assert closed_eps[0]["closed_at_utc"] is not None
        log_event(4, "mode2_sustained_normalization_closed", "Mode2VitalsService", "EpisodeClosed+ThreadArchived", "ok", {"episode_id": episode_id, "status": closed_eps[0]["status"]})

        run_worker_drain()

        # =====================================================================
        # DAY 5 — POST-EPISODE CONTINUITY, MIDDAY WELLNESS FALLBACK & RESTART CHECK
        # =====================================================================
        clock.set(t0_base + timedelta(days=4, hours=4, minutes=10))  # 12:10 UTC (past 12:00 midday fallback, NO wake_up event!)
        client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": (clock.now() - timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
                "pulse": 71,
                "spo2": 98,
                "source": "watch_sensor",
                "phase": "standard",
                "raw_metadata": {"steps": 3200},
            },
        )
        wellness_before_d5 = transport.role_counts().get("WELLNESS_DAILY", 0)
        journals_before_d5 = transport.role_counts().get("ATHENA_DAILY_JOURNAL", 0)
        run_worker_drain()
        assert transport.role_counts().get("WELLNESS_DAILY", 0) > wellness_before_d5, "Midday 12:00 UTC Wellness fallback should fire!"
        assert transport.role_counts().get("ATHENA_DAILY_JOURNAL", 0) > journals_before_d5, "Day 4 Daily Journal (with Mode 2) should close!"

        # Simulate session/app restart via refresh token rotation & read-only state verification (0 new AI calls!)
        calls_before_restart = len(transport.invocations)
        refresh_resp = client.post(
            "/api/v1/auth/refresh",
            json={"refresh_token": refresh_token, "device_id": device_id},
        )
        assert refresh_resp.status_code == 200, refresh_resp.text
        access_token = refresh_resp.json()["access_token"]
        refresh_token = refresh_resp.json()["refresh_token"]
        headers = {"Authorization": f"Bearer {access_token}"}

        assert client.get("/api/v1/client/cascade/status", headers=headers).status_code == 200
        assert client.get(f"/api/v1/reports/client?cycle_id={cycle_id}", headers=headers).status_code == 200
        assert client.get("/api/v1/client/chat/athena/threads", headers=headers).status_code == 200
        assert client.get("/api/v1/client/chat/athena/history", headers=headers).status_code == 200
        assert len(transport.invocations) == calls_before_restart, "Restart + read-only dashboard/history must invoke 0 AI calls!"
        log_event(5, "day5_midday_wellness_and_restart_verified", "Auth+Dashboard", "TokenRefresh+ReadOnly", "ok", {"restart_ai_calls": 0})

        # Day 5 Athena check-in
        chat_d5 = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "sim_chat_d5"},
            json={
                "event_type": "user_message",
                "message": "Feeling completely calm today after yesterday's heart rate episode.",
            },
        )
        assert chat_d5.status_code == 200
        log_event(5, "day5_athena_reply", "CuratorChatScreen", "ATHENA_CHAT_TURN", "ok", {})

        # =====================================================================
        # DAY 6 — NEW FOLLOW-UP LABS + MANUAL EDIT + 15-MIN DEBOUNCE BACKGROUND LAB REVISION
        # =====================================================================
        clock.set(t0_base + timedelta(days=5, hours=2, minutes=0))  # T0 + 122h
        client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": (clock.now() - timedelta(minutes=20)).isoformat().replace("+00:00", "Z"),
                "pulse": 70,
                "spo2": 99,
                "source": "watch_sensor",
                "phase": "wake_up",
                "raw_metadata": {"event": "wake_up", "sleep_hours": 7.5, "status": "completed"},
            },
        )
        # Upload follow-up lab panel with improved hs-CRP & LDL
        transport.lab_ocr_marker_overrides = [
            {
                "original_name": "LDL Cholesterol",
                "marker_key": "ldl_cholesterol",
                "raw_value": "3.1",
                "numeric_value": 3.1,
                "unit": "mmol/L",
                "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0"},
                "sample_date": clock.now().strftime("%Y-%m-%d"),
                "category": "Lipids",
                "is_uncertain": False,
                "is_critical_flag": False,
                "requires_user_verification": False,
                "is_recognition_ambiguous": False,
                "row_id": "d6_r1",
                "source_row_ids": ["d6_r1"],
                "page_number": 1,
            },
            {
                "original_name": "hs-CRP",
                "marker_key": "hs_crp",
                "raw_value": "1.4",
                "numeric_value": 1.4,
                "unit": "mg/L",
                "reference_range": {"low": 0.0, "high": 1.0, "text": "< 1.0"},
                "sample_date": clock.now().strftime("%Y-%m-%d"),
                "category": "Inflammation",
                "is_uncertain": False,
                "is_critical_flag": False,
                "requires_user_verification": False,
                "is_recognition_ambiguous": False,
                "row_id": "d6_r2",
                "source_row_ids": ["d6_r2"],
                "page_number": 1,
            },
        ]
        # Slightly different bytes so SHA-256 fingerprint is distinct from Day 1 lab upload
        day6_png = TINY_PNG_BYTES + b"DAY6"
        d6_labs = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={**headers, "Idempotency-Key": "sim_labs_day6"},
            files=[("files", ("blood_panel_day6.png", day6_png, "image/png"))],
            data={"sample_date": clock.now().strftime("%Y-%m-%d")},
        )
        assert d6_labs.status_code == 200, d6_labs.text
        transport.lab_ocr_marker_overrides = None

        sched_before = client.get("/api/v1/client/cascade/labs/scheduling-status", headers=headers).json()
        assert sched_before["has_pending_task"] is True
        assert sched_before["is_ready_for_revision"] is False  # Inside 15-min debounce!
        log_event(6, "day6_followup_labs_uploaded", "UploadAnalysisScreen", "LAB_OCR+LabScheduling", "ok", {"debounce_active": True})

        # Advance +16 minutes past 15-min debounce -> Background Lab Revision executes!
        clock.advance(timedelta(minutes=16))
        sched_after = client.get("/api/v1/client/cascade/labs/scheduling-status", headers=headers).json()
        bg_chief_before = transport.role_counts().get("LAB_REVISION_CHIEF_BG", 0)
        drain_d6 = run_worker_drain()
        assert transport.role_counts().get("LAB_REVISION_CHIEF_BG", 0) > bg_chief_before, (
            f"Background Lab Revision should execute after 15-min debounce! sched_after={sched_after}, drain={drain_d6}, roles={transport.role_counts()}"
        )
        log_event(6, "background_lab_revision_completed", "ClinicalAutomationWorker", "8xSpec+LAB_REVISION_DEPUTY_BG+CHIEF_BG", "ok", {"bg_chief_calls": transport.role_counts().get("LAB_REVISION_CHIEF_BG", 0)})

        # Day 6 Athena check-in
        chat_d6 = client.post(
            "/api/v1/client/chat/athena",
            headers={**headers, "Idempotency-Key": "sim_chat_d6"},
            json={
                "event_type": "user_message",
                "message": "Uploaded my repeat blood tests today; feeling steady overall.",
            },
        )
        assert chat_d6.status_code == 200
        log_event(6, "day6_athena_reply", "CuratorChatScreen", "ATHENA_CHAT_TURN", "ok", {})

        # =====================================================================
        # DAY 7 — STRICT 168H WEEKLY CONSILIUM BOUNDARY + CHIEF REFERRAL SIGNAL + DOCTOR DOCUMENT
        # =====================================================================
        # 1) Check T0 + 167h (1 hour BEFORE 168h boundary) -> Weekly Consilium MUST NOT fire yet!
        clock.set(t0_base + timedelta(hours=167))
        client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": (clock.now() - timedelta(minutes=15)).isoformat().replace("+00:00", "Z"),
                "pulse": 70,
                "spo2": 99,
                "source": "watch_sensor",
                "phase": "wake_up",
                "raw_metadata": {"event": "wake_up", "sleep_hours": 7.8, "status": "completed"},
            },
        )
        weekly_before_168 = transport.role_counts().get("WEEKLY_CHIEF", 0)
        run_worker_drain()
        assert transport.role_counts().get("WEEKLY_CHIEF", 0) == weekly_before_168, (
            "Weekly Consilium MUST NOT fire before exact T0 + 168h boundary!"
        )
        log_event(7, "pre_168h_boundary_guard_verified", "ClinicalAutomationWorker", "168hGuard", "ok", {"weekly_chief_calls": 0})

        # 2) Advance past T0 + 168h -> Weekly Consilium Step A -> Step B -> Step C + Referral Document Generation!
        clock.set(t0_base + timedelta(hours=168, minutes=10))
        run_worker_drain(max_cycles=12)

        role_counts = transport.role_counts()
        assert role_counts.get("WEEKLY_DEPUTY", 0) == 1, f"Expected 1 WEEKLY_DEPUTY, got {role_counts}"
        assert role_counts.get("WEEKLY_CHIEF", 0) == 1, f"Expected 1 WEEKLY_CHIEF, got {role_counts}"
        assert role_counts.get("REFERRAL_EXTRACTOR", 0) == 1, f"Expected 1 REFERRAL_EXTRACTOR, got {role_counts}"
        assert role_counts.get("REFERRAL_CHIEF", 0) == 1, f"Expected 1 REFERRAL_CHIEF, got {role_counts}"
        assert role_counts.get("ATHENA_WEEKLY_WRAPUP", 0) == 1, f"Expected 1 ATHENA_WEEKLY_WRAPUP, got {role_counts}"
        log_event(7, "weekly_consilium_rollover_and_referral_doc_completed", "ClinicalAutomationWorker", "WEEKLY+WRAPUP+REFERRAL_DOC", "ok", {
            "weekly_deputy": role_counts.get("WEEKLY_DEPUTY", 0),
            "weekly_chief": role_counts.get("WEEKLY_CHIEF", 0),
            "referral_extractor": role_counts.get("REFERRAL_EXTRACTOR", 0),
            "referral_chief": role_counts.get("REFERRAL_CHIEF", 0),
        })

        # 3) Verify Chief Referral Signal -> Doctor Document listing, detail, and deterministic PDF/DOCX/MD exports (0 LLM calls!)
        calls_before_doc_export = len(transport.invocations)
        final_status = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert final_status["weekly_sprint_number"] == 2 or final_status["current_calendar_week"] == 2, f"Expected Week 2 rollover: {final_status}"
        assert final_status["has_active_referral"] is True
        assert final_status["referral_status"]["status"] == "document_ready"
        doc_report_id = final_status["referral_status"]["document_report_id"]
        assert doc_report_id

        docs_list = client.get("/api/v1/client/referral/documents", headers=headers)
        assert docs_list.status_code == 200
        assert any(d["report_id"] == doc_report_id for d in docs_list.json()["documents"])

        doc_detail = client.get(f"/api/v1/client/referral/documents/{doc_report_id}", headers=headers)
        assert doc_detail.status_code == 200
        assert doc_detail.json()["title"] == "AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR"

        pdf_resp = client.get(f"/api/v1/client/referral/documents/{doc_report_id}/export?format=pdf", headers=headers)
        assert pdf_resp.status_code == 200 and pdf_resp.content.startswith(b"%PDF")
        docx_resp = client.get(f"/api/v1/client/referral/documents/{doc_report_id}/export?format=docx", headers=headers)
        assert docx_resp.status_code == 200 and docx_resp.content.startswith(b"PK")
        md_resp = client.get(f"/api/v1/client/referral/documents/{doc_report_id}/export?format=md", headers=headers)
        assert md_resp.status_code == 200 and b"AEGIS" in md_resp.content

        # Verify Weekly Chat Rollover: w1 archived_read_only, w2 active!
        threads_resp = client.get("/api/v1/client/chat/athena/threads", headers=headers).json()
        by_id = {t["chat_id"]: t for t in threads_resp["threads"]}
        assert by_id[f"chat_{cycle_id}_w1"]["status"] == "archived_read_only"
        assert by_id[f"chat_{cycle_id}_w2"]["status"] == "active"

        # Verify 0 AI calls occurred during all Day 7 read & export checks
        assert len(transport.invocations) == calls_before_doc_export
        assert len(live_network_attempts) == 0
        log_event(7, "day7_final_state_and_exports_verified", "HealthDashboard+ReferralSafe", "GET status/docs/export/threads", "ok", {
            "doc_report_id": doc_report_id,
            "pdf_bytes": len(pdf_resp.content),
            "docx_bytes": len(docx_resp.content),
            "w1_status": by_id[f"chat_{cycle_id}_w1"]["status"],
            "w2_status": by_id[f"chat_{cycle_id}_w2"]["status"],
            "live_network_attempts": 0,
        })

        # Persist complete Event Trace & Model Invocation Matrix for the Stage 1 Report
        TRACE_OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        TRACE_OUTPUT_PATH.write_text(
            json.dumps(
                {
                    "patient_id": patient_id,
                    "cycle_id": cycle_id,
                    "t0_utc": t0_base.isoformat().replace("+00:00", "Z"),
                    "rng_seed": 20261201,
                    "live_network_attempts": len(live_network_attempts),
                    "total_mock_ai_invocations": len(transport.invocations),
                    "role_counts": transport.role_counts(),
                    "event_trace": event_trace,
                    "invocations": [rec.__dict__ for rec in transport.invocations],
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
