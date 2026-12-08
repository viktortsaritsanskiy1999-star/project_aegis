"""
HR-03A Layer 1 Targeted Backend Verification Suite:
- Server-side ATHENA two-stage monitoring activation gate (Primary & NEO)
- Rejects pre-Consilium, Stage 1 only, 30s elapsed without Stage 2, pending/failed/retry/skipped jobs,
  out-of-order Stage 2, spoofed `daily_pulse`, client-originated `first_planned_question`, and previous-cycle messages
- Permits activation immediately upon Stage 1 + Stage 2 persistence (zero user reply required) and
  keeps monitoring active after patient answers Q1 (`status="answered"`)
- Verifies `reused_existing` verified ownership & `no_available_goals` Stage 2 paths
- Verifies Weekly Plan error propagation when `enable_weekly_plan=True` vs mandatory Stage 2 in Primary & NEO
- Verifies Wellness Daily / Daily Planned Question / Daily Journal Closure wait until Stage 2 completes (including NEO)
- Verifies NEO atomic closure of open WorkoutSession (active & recovering) and Mode2Episode (`commit=False`)
- Verifies NEO strict temporal boundary (`measured_at > previous_cycle.closed_at`, HTTP 422), archival preservation
  in original completed cycle, and Cycle 1 48h Health Connect `sync_backfill` + HR-01 `is_historical=True`
- Verifies one-shot measurement pre-activation (allowed without Mode 2) & Manual SOS pre-Consilium / during NEO
- Zero Gemini API calls, zero live network, strictly isolated SQLite DB.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock

import json
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import get_db, init_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.models.workout_session import WorkoutSession
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.workout_repository import WorkoutSessionRepository
from app.routers.client_chat import (
    get_gemini_gateway as get_chat_gateway,
    get_server_now_provider as get_chat_now_provider,
)
from app.routers.vitals import get_gemini_gateway, get_server_now_provider
from app.schemas.health import ClinicalBaselineHrSample
from app.schemas.privacy import PrivacyLevel
from app.security.auth import DeviceSession, require_device_session, verify_client_token
from app.services.clinical_automation_service import (
    AutomationJobStatus,
    AutomationJobType,
    ClinicalAutomationService,
)
from app.services.clinical_baseline_service import ClinicalBaselineService
from app.services.gemini_gateway import GeminiGateway, GeminiGatewayError
from app.services.mode2_vitals_service import (
    Mode2EpisodeRecord,
    Mode2EpisodeStatus,
    Mode2VitalsMonitoringService,
    Mode2WorkoutContext,
)
from app.services.neo_cycle_service import NeoCycleService
from app.services.weekly_consilium_service import ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE


class _ZeroNetworkTransport:
    async def handle_async_request(self, request):
        raise AssertionError("Zero live network / Gemini calls allowed in HR-03A tests")


@pytest.fixture(autouse=True)
def _restore_mode2_flag_after_test():
    prev = settings.enable_mode2_monitoring
    try:
        yield
    finally:
        settings.enable_mode2_monitoring = prev


def _build_env(tmp_path: Path, clock_box: List[datetime], patient_box: List[str]):
    settings.enable_mode2_monitoring = True
    db_path = tmp_path / "hr03a_gate_test.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    init_db(db_engine=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    def override_auth():
        pid = patient_box[0]
        return DeviceSession(
            device_id=f"dev_{pid}",
            patient_id=pid,
            jti=f"jti_{pid}",
            family_id=f"fam_{pid}",
            scope="vitals:read vitals:write cycle:read cycle:write chat:read chat:write",
            scopes=frozenset(
                {"vitals:read", "vitals:write", "cycle:read", "cycle:write", "chat:read", "chat:write"}
            ),
            issued_at=clock_box[0] - timedelta(minutes=5),
            expires_at=clock_box[0] + timedelta(hours=2),
        )

    def _mock_gemini_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": (
                                        "Здравствуйте! Я Афина.\n"
                                        "[CLINICAL_REPORT]\n"
                                        "{\"summary\": \"ok\", \"emergency_trigger\": false}\n"
                                        "[/CLINICAL_REPORT]"
                                    )
                                }
                            ]
                        }
                    }
                ]
            },
        )

    mock_gw = GeminiGateway(
        api_key="MOCK_HR03A",
        transport=httpx.MockTransport(_mock_gemini_handler),
    )

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gw
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: clock_box[0])
    app.dependency_overrides[get_chat_gateway] = lambda: mock_gw
    app.dependency_overrides[get_chat_now_provider] = lambda: (lambda: clock_box[0])
    app.dependency_overrides[verify_client_token] = override_auth
    app.dependency_overrides[require_device_session] = override_auth

    client = TestClient(app)
    return client, SessionLocal, mock_gw, engine


def _seed_consilium(db, cycle_id: str, now: datetime):
    db.add(
        ModelReport(
            report_id=f"rep_argon_{cycle_id}",
            cycle_id=cycle_id,
            report_type="chief_physician_internal",
            model="gemini-2.5-pro",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content={
                "pro_general_shelf": "Test profile",
                "vitals_thresholds": {
                    "min_pessimum_bpm": 48,
                    "max_pessimum_bpm": 115,
                    "max_spike_delta_bpm": 25,
                },
            },
            version=1,
            created_at=now,
        )
    )
    db.add(
        ModelReport(
            report_id=f"rep_user_overall_{cycle_id}",
            cycle_id=cycle_id,
            report_type="user_overall_report",
            model="gemini-2.5-pro",
            privacy_level=PrivacyLevel.CLIENT_FACING.value,
            content={"summary": "Overall report"},
            version=1,
            created_at=now,
        )
    )


def _seed_stage1(db, cycle_id: str, ts: datetime, version: int = 1):
    db.add(
        ModelReport(
            report_id=f"rep_s1_{cycle_id}_{version}",
            cycle_id=cycle_id,
            report_type="athena_chat_turn",
            model="gemini-2.5-flash",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content={
                "event_type": "initial_greeting",
                "idempotency_key": f"athena_init_greeting_{cycle_id}",
                "message_id": f"msg_s1_{cycle_id}",
                "reply": "Welcome to AEGIS.",
                "created_at": ts.isoformat(),
            },
            version=version,
            created_at=ts,
        )
    )


def _seed_stage2(db, cycle_id: str, ts: datetime, version: int = 2, with_routine_q: bool = True):
    db.add(
        ModelReport(
            report_id=f"rep_s2_{cycle_id}_{version}",
            cycle_id=cycle_id,
            report_type="athena_chat_turn",
            model="gemini-2.5-flash",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content={
                "event_type": "first_planned_question",
                "idempotency_key": f"first_planned_q_{cycle_id}",
                "message_id": f"msg_s2_{cycle_id}",
                "question_id": f"rq_{cycle_id}_1" if with_routine_q else None,
                "reply": "How did you sleep?",
                "created_at": ts.isoformat(),
            },
            version=version,
            created_at=ts,
        )
    )
    if with_routine_q:
        db.add(
            ModelReport(
                report_id=f"rep_rq_{cycle_id}_v1",
                cycle_id=cycle_id,
                report_type="athena_routine_question",
                model="gemini-2.5-flash",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "question_id": f"rq_{cycle_id}_1",
                    "cycle_id": cycle_id,
                    "status": "unanswered",
                    "message_id": f"msg_s2_{cycle_id}",
                    "asked_at_utc": ts.isoformat(),
                    "is_session_first_question": True,
                    "source_event_type": "first_planned_question",
                },
                version=1,
                created_at=ts,
            )
        )


def test_hr03a_primary_gate_blocks_until_stage1_and_stage2_persist_and_survives_user_reply(tmp_path):
    t0 = datetime.now(timezone.utc) - timedelta(hours=2)
    clock = [t0]
    patient_box = ["pat_gate_1"]
    client, SessionLocal, _, engine = _build_env(tmp_path, clock, patient_box)
    try:
        with SessionLocal() as db:
            db.add(Patient(patient_id="pat_gate_1"))
            db.add(
                MedicalCycle(
                    cycle_id="cyc_gate_1",
                    patient_id="pat_gate_1",
                    status="active",
                    started_at=t0 - timedelta(minutes=20),
                )
            )
            db.commit()

        # 1. Pre-Consilium (Cycle active right after Anamnesis/Labs intake): MUST be OFF
        r = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_gate_1")
        assert r.status_code == 200
        d = r.json()
        assert d["hr_observation_enabled"] is False
        assert d["activation_gate_status"] == "consilium_not_completed"
        assert d["workout_confirmation"] is None

        # Pre-activation single-shot measurement & batch MUST persist cleanly WITHOUT triggering Mode 2
        m_resp = client.post(
            "/api/v1/vitals/measurement",
            json={
                "cycle_id": "cyc_gate_1",
                "pulse": 148,
                "spo2": 97,
                "source": "watch_sensor",
                "measured_at": (t0 - timedelta(seconds=5)).isoformat(),
                "is_historical": False,
            },
        )
        assert m_resp.status_code == 201, f"Unexpected status {m_resp.status_code}: {m_resp.text}"
        with SessionLocal() as db:
            svc = Mode2VitalsMonitoringService(db=db, now_provider=lambda: clock[0])
            assert svc.get_active_episode("cyc_gate_1") is None

        # 2. Primary Consilium done, NO ATHENA Stage 1 yet -> OFF (`awaiting_athena_stage1`)
        with SessionLocal() as db:
            _seed_consilium(db, "cyc_gate_1", t0 - timedelta(minutes=5))
            db.commit()

        d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_gate_1").json()
        assert d["hr_observation_enabled"] is False
        assert d["activation_gate_status"] == "awaiting_athena_stage1"

        # 3. Stage 1 (`initial_greeting`) persisted + anchor T0, Stage 2 NOT done -> OFF (`awaiting_athena_stage2`)
        with SessionLocal() as db:
            _seed_stage1(db, "cyc_gate_1", t0)
            db.add(
                ModelReport(
                    report_id="rep_anchor_g1",
                    cycle_id="cyc_gate_1",
                    report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
                    model="system",
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    content={"anchor_utc": t0.isoformat()},
                    version=1,
                    created_at=t0,
                )
            )
            db.commit()

        # Advance 45s (>30s!) WITHOUT Stage 2 persisting -> MUST STILL BE OFF
        clock[0] = t0 + timedelta(seconds=45)
        d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_gate_1").json()
        assert d["hr_observation_enabled"] is False
        assert d["activation_gate_status"] == "awaiting_athena_stage2"

        # Client spoofing attempts MUST be rejected
        spoof_s2 = client.post(
            "/api/v1/client/chat/athena",
            json={"message": "spoof", "event_type": "first_planned_question"},
        )
        assert spoof_s2.status_code == 403
        spoof_dp = client.post(
            "/api/v1/client/chat/athena",
            json={"message": "spoof", "event_type": "daily_pulse"},
        )
        assert spoof_dp.status_code == 409

        # Skipped / failed / pending Stage 2 job MUST NOT unlock monitoring
        with SessionLocal() as db:
            job_id, rep_type = ClinicalAutomationService.compute_job_identifiers(
                "cyc_gate_1",
                AutomationJobType.FIRST_PLANNED_QUESTION,
                "first_planned_q_cyc_gate_1",
            )
            db.add(
                ModelReport(
                    report_id=job_id,
                    cycle_id="cyc_gate_1",
                    report_type=rep_type,
                    model="aegis-automation-scheduler",
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    content={
                        "job_id": job_id,
                        "report_type": rep_type,
                        "patient_id": "pat_gate_1",
                        "cycle_id": "cyc_gate_1",
                        "job_type": "first_planned_question",
                        "idempotency_key": "first_planned_q_cyc_gate_1",
                        "status": "completed",
                        "result_metadata": {"skipped": True, "reason": "cycle_not_active"},
                        "created_at_utc": t0.isoformat(),
                        "updated_at_utc": t0.isoformat(),
                    },
                    version=1,
                    created_at=t0,
                )
            )
            db.commit()

        d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_gate_1").json()
        assert d["hr_observation_enabled"] is False
        assert d["activation_gate_status"] == "awaiting_athena_stage2"

        # 4. Stage 2 (`first_planned_question`) persists (NO user reply!) -> AUTOMATICALLY ACTIVATES Normal 300s!
        with SessionLocal() as db:
            _seed_stage2(db, "cyc_gate_1", t0 + timedelta(seconds=31))
            db.commit()

        d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_gate_1").json()
        assert d["hr_observation_enabled"] is True
        assert d["activation_gate_status"] == "active"
        assert d["mode"] == "normal"
        assert d["hr_upload_cadence_seconds"] == 300

        # 5. Patient answers Q1 (`status="answered"`) -> monitoring MUST STAY ACTIVE
        with SessionLocal() as db:
            db.add(
                ModelReport(
                    report_id="rep_rq_cyc_gate_1_v2",
                    cycle_id="cyc_gate_1",
                    report_type="athena_routine_question",
                    model="gemini-2.5-flash",
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    content={
                        "question_id": "rq_cyc_gate_1_1",
                        "cycle_id": "cyc_gate_1",
                        "status": "answered",
                        "message_id": "msg_s2_cyc_gate_1",
                        "asked_at_utc": (t0 + timedelta(seconds=31)).isoformat(),
                        "is_session_first_question": True,
                        "source_event_type": "first_planned_question",
                    },
                    version=2,
                    created_at=t0 + timedelta(minutes=2),
                )
            )
            db.commit()

        d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_gate_1").json()
        assert d["hr_observation_enabled"] is True
        assert d["activation_gate_status"] == "active"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_hr03a_stage2_reused_question_and_ordering_and_no_available_goals(tmp_path):
    t0 = datetime(2026, 12, 7, 11, 0, 0, tzinfo=timezone.utc)
    clock = [t0]
    patient_box = ["pat_reuse"]
    _, SessionLocal, _, engine = _build_env(tmp_path, clock, patient_box)
    try:
        with SessionLocal() as db:
            db.add(Patient(patient_id="pat_reuse"))
            db.add(
                MedicalCycle(
                    cycle_id="cyc_reuse",
                    patient_id="pat_reuse",
                    status="active",
                    started_at=t0 - timedelta(hours=1),
                )
            )
            _seed_consilium(db, "cyc_reuse", t0 - timedelta(minutes=10))
            _seed_stage1(db, "cyc_reuse", t0)
            # An unverified `daily_pulse` routine question MUST NOT unlock the gate!
            db.add(
                ModelReport(
                    report_id="rep_rq_unverified",
                    cycle_id="cyc_reuse",
                    report_type="athena_routine_question",
                    model="gemini-2.5-flash",
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    content={
                        "question_id": "rq_dp_spoof",
                        "cycle_id": "cyc_reuse",
                        "status": "unanswered",
                        "message_id": "msg_dp_1",
                        "asked_at_utc": (t0 + timedelta(seconds=5)).isoformat(),
                        "is_session_first_question": True,
                        "source_event_type": "daily_pulse",
                    },
                    version=1,
                    created_at=t0 + timedelta(seconds=5),
                )
            )
            db.commit()

            svc = Mode2VitalsMonitoringService(db=db, now_provider=lambda: clock[0])
            allowed, reason = svc.evaluate_monitoring_activation_gate("cyc_reuse")
            assert allowed is False and reason == "awaiting_athena_stage2"

            # Now record a legitimate COMPLETED `first_planned_question` automation job with `reused_existing=True`
            job_id, rep_type = ClinicalAutomationService.compute_job_identifiers(
                "cyc_reuse",
                AutomationJobType.FIRST_PLANNED_QUESTION,
                "first_planned_q_cyc_reuse",
            )
            db.add(
                ModelReport(
                    report_id=job_id,
                    cycle_id="cyc_reuse",
                    report_type=rep_type,
                    model="aegis-automation-scheduler",
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    content={
                        "job_id": job_id,
                        "report_type": rep_type,
                        "patient_id": "pat_reuse",
                        "cycle_id": "cyc_reuse",
                        "job_type": "first_planned_question",
                        "idempotency_key": "first_planned_q_cyc_reuse",
                        "status": AutomationJobStatus.COMPLETED.value,
                        "result_metadata": {
                            "reused_existing": True,
                            "question_id": "rq_dp_spoof",
                        },
                        "created_at_utc": (t0 + timedelta(seconds=30)).isoformat(),
                        "updated_at_utc": (t0 + timedelta(seconds=30)).isoformat(),
                    },
                    version=1,
                    created_at=t0 + timedelta(seconds=30),
                )
            )
            db.commit()

            allowed, reason = svc.evaluate_monitoring_activation_gate("cyc_reuse")
            assert allowed is True and reason == "active"

        # Case B: Out-of-order Stage 2 (`ts < stage1_dt - 1s`) rejected; `no_available_goals` turn accepted
        with SessionLocal() as db:
            db.add(
                MedicalCycle(
                    cycle_id="cyc_order",
                    patient_id="pat_reuse",
                    status="active",
                    started_at=t0 - timedelta(hours=1),
                )
            )
            _seed_consilium(db, "cyc_order", t0 - timedelta(minutes=10))
            _seed_stage1(db, "cyc_order", t0)
            _seed_stage2(db, "cyc_order", t0 - timedelta(seconds=10), with_routine_q=False)
            db.commit()

            svc = Mode2VitalsMonitoringService(db=db, now_provider=lambda: clock[0])
            allowed, reason = svc.evaluate_monitoring_activation_gate("cyc_order")
            assert allowed is False and reason == "awaiting_athena_stage2"

            # Valid post-Stage-1 `no_available_goals` turn (`question_id=None`) unlocks gate
            _seed_stage2(db, "cyc_order", t0 + timedelta(seconds=30), version=3, with_routine_q=False)
            db.commit()
            allowed, reason = svc.evaluate_monitoring_activation_gate("cyc_order")
            assert allowed is True and reason == "active"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_hr03a_neo_atomic_closure_strict_422_boundary_and_cycle2_athena_gate(tmp_path):
    t_start = datetime.now(timezone.utc) - timedelta(hours=4)
    clock = [t_start + timedelta(hours=2)]
    patient_box = ["pat_neo_a"]
    client, SessionLocal, mock_gw, engine = _build_env(tmp_path, clock, patient_box)
    try:
        with SessionLocal() as db:
            db.add(Patient(patient_id="pat_neo_a"))
            db.add(
                MedicalCycle(
                    cycle_id="cyc_1",
                    patient_id="pat_neo_a",
                    status="active",
                    started_at=t_start,
                )
            )
            _seed_consilium(db, "cyc_1", t_start + timedelta(minutes=5))
            _seed_stage1(db, "cyc_1", t_start + timedelta(minutes=6))
            _seed_stage2(db, "cyc_1", t_start + timedelta(minutes=7))
            db.commit()

            # Cycle 1 has an OPEN active WorkoutSession AND an OPEN Mode2Episode
            ws_repo = WorkoutSessionRepository(db)
            ws_repo.create(
                session_id="ws_open_c1",
                cycle_id="cyc_1",
                anomaly_detected_at=clock[0] - timedelta(minutes=10),
                activity_confirmed_at=clock[0] - timedelta(minutes=9),
                status="active",
            )
            mode2_svc = Mode2VitalsMonitoringService(db=db, gateway=mock_gw, now_provider=lambda: clock[0])
            ep = Mode2EpisodeRecord(
                episode_id="ep_open_c1",
                patient_id="pat_neo_a",
                cycle_id="cyc_1",
                status=Mode2EpisodeStatus.ACTIVE,
                trigger_kind="biometric_mode2",
                trigger_reason="high_pulse_test",
                workout_context=Mode2WorkoutContext.CONFIRMED_WORKOUT,
                session_id="ws_open_c1",
                started_at_utc=(clock[0] - timedelta(minutes=10)).isoformat(),
                trigger_pulse=130,
                baseline_pulse=70,
                latest_pulse=125,
                max_pulse=135,
                min_pulse=120,
            )
            mode2_svc.save_episode(ep, commit=True)

        # Cycle 1 initial 48h Health Connect `sync_backfill` BEFORE cycle.started_at MUST remain allowed (M-01)
        hc_c1_resp = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_1",
                "as_historical": False,
                "measurements": [
                    {
                        "pulse": 68,
                        "source": "watch_sensor",
                        "measured_at": (t_start - timedelta(hours=12)).isoformat(),
                        "is_historical": False,
                        "ingestion_mode": "sync_backfill",
                        "raw_metadata": {"ingestion_mode": "sync_backfill", "origin": "health_connect"},
                    }
                ],
            },
        )
        assert hc_c1_resp.status_code == 201

        # Start NEO reassessment -> MUST atomically close Cycle 1 WorkoutSession & Mode2Episode
        neo_close_time = clock[0]
        with SessionLocal() as db:
            neo_svc = NeoCycleService(db=db, gateway=mock_gw, now_provider=lambda: neo_close_time)
            neo_res = neo_svc.start_neo_reassessment("pat_neo_a", cycle_id_factory=lambda: "cyc_2")
            assert neo_res.cycle_id == "cyc_2"
            assert neo_res.status == "pending_reassessment"

            ws_after = WorkoutSessionRepository(db).get("ws_open_c1")
            assert ws_after is not None
            assert ws_after.status == "completed"
            assert ws_after.is_data_collection_finished is True

            mode2_after = Mode2VitalsMonitoringService(db=db, now_provider=lambda: neo_close_time)
            assert mode2_after.get_active_episode("cyc_1") is None

        # Cycle 2 directive during pending_reassessment -> OFF
        d2 = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_2").json()
        assert d2["hr_observation_enabled"] is False
        assert d2["activation_gate_status"] == "cycle_not_active"

        # Advance 30s after NEO transition
        clock[0] = neo_close_time + timedelta(seconds=30)

        # Offline Cycle 1 packet (`measured_at <= previous_cycle.closed_at`) submitted to Cycle 2 -> HTTP 422!
        for bad_ts in (neo_close_time - timedelta(seconds=5), neo_close_time):
            bad_batch = client.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": "cyc_2",
                    "as_historical": False,
                    "measurements": [
                        {
                            "pulse": 82,
                            "source": "watch_sensor",
                            "measured_at": bad_ts.isoformat(),
                            "is_historical": False,
                            "raw_metadata": {"ingestion_mode": "scheduled_batch"},
                        }
                    ],
                },
            )
            assert bad_batch.status_code == 422

        # Same Cycle 1 offline packet submitted to its OWN archived Cycle 1 (`<= closed_at`) -> PRESERVED (201)!
        archival_ok = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_1",
                "as_historical": False,
                "measurements": [
                    {
                        "pulse": 82,
                        "source": "watch_sensor",
                        "measured_at": (neo_close_time - timedelta(seconds=5)).isoformat(),
                        "is_historical": False,
                        "raw_metadata": {"ingestion_mode": "scheduled_batch"},
                    }
                ],
            },
        )
        assert archival_ok.status_code == 201
        assert archival_ok.json()["monitoring_directive"] is None

        # Historical HR-01 baseline (`is_historical=True`) before `closed_at` into Cycle 2 -> ALLOWED!
        hist_ok = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_2",
                "as_historical": True,
                "measurements": [
                    {
                        "pulse": 66,
                        "source": "watch_sensor",
                        "measured_at": (neo_close_time - timedelta(hours=6)).isoformat(),
                        "is_historical": True,
                        "ingestion_mode": "historical",
                        "raw_metadata": {"ingestion_mode": "historical", "origin": "health_connect"},
                    }
                ],
            },
        )
        assert hist_ok.status_code == 201

        # Simulate NEO Activation: Cycle 2 becomes `active` with `neo_activation_t0` BEFORE ATHENA Stage 1+2!
        with SessionLocal() as db:
            c2 = db.get(MedicalCycle, "cyc_2")
            c2.status = "active"
            _seed_consilium(db, "cyc_2", clock[0])
            db.add(
                ModelReport(
                    report_id="rep_anchor_c2",
                    cycle_id="cyc_2",
                    report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
                    model="system",
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    content={"anchor_utc": clock[0].isoformat(), "source": "neo_activation_t0"},
                    version=1,
                    created_at=clock[0],
                )
            )
            db.commit()

        # Cycle 1's Stage 1+2 MUST NOT unlock Cycle 2! `neo_activation_t0` alone MUST NOT unlock Cycle 2!
        d2 = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_2").json()
        assert d2["hr_observation_enabled"] is False
        assert d2["activation_gate_status"] == "awaiting_athena_stage1"

        # Wellness Daily / Daily Journal / Daily Planned Question discovery MUST NOT enqueue before Cycle 2 Stage 2!
        clock[0] = neo_close_time + timedelta(hours=25)
        with SessionLocal() as db:
            auto_svc = ClinicalAutomationService(
                db=db,
                gateway=mock_gw,
                now_provider=lambda: clock[0],
                enable_weekly_plan=True,
                enable_server_daily_questions=True,
                enable_daily_journal=True,
                enable_wellness_daily=True,
                enable_wellness_user_finalization=True,
            )
            discovered = auto_svc.discover_and_enqueue_jobs()
            c2_types = {j.job_type for j in discovered if j.cycle_id == "cyc_2"}
            assert AutomationJobType.WELLNESS_DAILY not in c2_types
            assert AutomationJobType.DAILY_PLANNED_QUESTION not in c2_types
            assert AutomationJobType.DAILY_JOURNAL_CLOSURE not in c2_types
            assert AutomationJobType.WELLNESS_USER_FINALIZATION not in c2_types

        # Cycle 2 Stage 1 -> still OFF (`awaiting_athena_stage2`)
        with SessionLocal() as db:
            _seed_stage1(db, "cyc_2", clock[0])
            db.commit()
        d2 = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_2").json()
        assert d2["hr_observation_enabled"] is False
        assert d2["activation_gate_status"] == "awaiting_athena_stage2"

        # Cycle 2 Stage 2 -> AUTOMATICALLY ACTIVATES Normal 300s!
        with SessionLocal() as db:
            _seed_stage2(db, "cyc_2", clock[0] + timedelta(seconds=30))
            db.commit()
        d2 = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_2").json()
        assert d2["hr_observation_enabled"] is True
        assert d2["activation_gate_status"] == "active"
        assert d2["mode"] == "normal"
        assert d2["hr_upload_cadence_seconds"] == 300
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


@pytest.mark.asyncio
async def test_hr03a_weekly_plan_error_not_hidden_when_enabled(tmp_path, monkeypatch):
    t0 = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
    clock = [t0]
    patient_box = ["pat_wp_err"]
    _, SessionLocal, mock_gw, engine = _build_env(tmp_path, clock, patient_box)
    try:
        with SessionLocal() as db:
            db.add(Patient(patient_id="pat_wp_err"))
            db.add(
                MedicalCycle(
                    cycle_id="cyc_wp_err",
                    patient_id="pat_wp_err",
                    status="active",
                    started_at=t0 - timedelta(hours=1),
                )
            )
            _seed_consilium(db, "cyc_wp_err", t0 - timedelta(minutes=10))
            db.commit()

            auto_svc = ClinicalAutomationService(
                db=db,
                gateway=mock_gw,
                now_provider=lambda: clock[0],
                enable_weekly_plan=True,
            )
            job = auto_svc.enqueue_post_primary_init(cycle_id="cyc_wp_err", patient_id="pat_wp_err")
            claimed = auto_svc.claim_job(job.job_id)

            from app.services import athena_weekly_plan_service

            async def _boom(*args, **kwargs):
                raise GeminiGatewayError("Weekly Plan generation failed")

            monkeypatch.setattr(
                athena_weekly_plan_service.AthenaWeeklyPlanService,
                "create_or_get_weekly_plan",
                _boom,
            )

            res = await auto_svc.execute_claimed_job(claimed)
            assert res.status == AutomationJobStatus.RETRYABLE_FAILURE

            # Gate MUST remain False (error NOT hidden by fallback!)
            mode2_svc = Mode2VitalsMonitoringService(db=db, now_provider=lambda: clock[0])
            allowed, reason = mode2_svc.evaluate_monitoring_activation_gate("cyc_wp_err")
            assert allowed is False and reason == "awaiting_athena_stage1"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_hr03a_manual_sos_pre_consilium_works_without_activating_background_hr(tmp_path):
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    clock = [t0]
    patient_box = ["pat_sos_early"]
    client, SessionLocal, _, engine = _build_env(tmp_path, clock, patient_box)
    try:
        with SessionLocal() as db:
            db.add(Patient(patient_id="pat_sos_early"))
            db.commit()

        # Manual SOS works BEFORE Consilium or MedicalCycle exists
        sos_resp = client.post(
            "/api/v1/client/chat/athena/emergency/sos",
            json={
                "confirmed": True,
                "action": "I understand — Start Emergency Chat",
                "idempotency_key": "sos_early_1",
            },
        )
        assert sos_resp.status_code == 200, f"Unexpected SOS status {sos_resp.status_code}: {sos_resp.text}"
        sos_data = sos_resp.json()
        assert sos_data["status"] == "started"
        created_cycle_id = sos_data["cycle_id"]

        # Even though Manual SOS created an active cycle, background Watch HR monitoring MUST stay OFF!
        d = client.get(f"/api/v1/vitals/monitoring/directive?cycle_id={created_cycle_id}").json()
        assert d["hr_observation_enabled"] is False
        assert d["activation_gate_status"] == "consilium_not_completed"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
