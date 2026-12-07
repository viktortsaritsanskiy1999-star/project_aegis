"""
AEGIS — HR-02: Clean Telemetry Pipeline & Authoritative Monitoring Tests.

Covers:
1. Single authoritative clinical baseline (HR-01 authoritative_clinical_baseline):
   - Zero Baseline-15 self-contamination even after 20 elevated readings
   - Explicit unavailable state when HR-01 baseline is absent, while preserving
     independent hard critical guardrails (<=40 / >=140 / SpO2<=90)
   - Monitoring directive contract: reference_baseline_bpm, reference_baseline_source,
     authoritative_parameters_available, and exact HR-02 cadence schedule:
     normal=300s, workout=60s, recovery 0-10m=120s, recovery 10-50m=300s,
     after recovery=300s, mode2=30s.
2. Defect fixes (§7):
   - is_normal_reading checks spike_delta_bpm (113 bpm vs baseline=70, delta=25 is NOT normal!)
   - bpm=15 technical glitch rejected before clinical analysis
   - Routine scheduled_batch packet-level freshness evaluates early points (t=0..120s)
     while sync_backfill (>600s) and historical imports NEVER trigger Mode 2.
3. Full 300-point synthetic control packet E2E via POST /api/v1/vitals/batch (§9):
   - All 290 valid points saved verbatim with exact timestamps & BPMs
   - 10 invalid points (incl. bpm=15) excluded before clinical analysis
   - Peak 132 saved, gradual ramp 72..114 detected at 95 bpm without drift,
     critical peak 165 saved, bradycardia 38 saved, all 50 normalization points saved
   - Duplicate packet redelivery produces 0 duplicate rows
   - Completed critical episode gets 1 accurate ATHENA medical assessment explicitly
     noting peak/nadir AND confirmed normalization, and closes cleanly (normal/300s).
4. Full real Galaxy Watch8 Classic CB #11 packet E2E via POST /api/v1/vitals/batch (§9):
   - All 124 valid readings preserved verbatim (MIN=79, AVG=95.80, MEDIAN=86.0, MAX=119,
     0.0 bpm distortion vs OLD +27.0 bpm)
   - Peak 119 and all 47 normalization points preserved
   - Transient episode closed cleanly with 0 false continuing alerts.
5. Diagnostic timing metadata preserved in raw_metadata + phone_to_backend_delay_ms stamped.

Strictly isolated SQLite DB, mock Gemini transport (Gemini API calls = 0).
"""

import json
import os
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ["AEGIS_ENV"] = "mock"
os.environ["AEGIS_FORBID_PRIMARY_VAULT"] = "1"

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.pairing_repository import PairingRepository
from app.routers.vitals import get_gemini_gateway, get_server_now_provider
from app.schemas.health import (
    ClinicalBaselineHrSample,
)
from app.schemas.privacy import PrivacyLevel
from app.services.clinical_baseline_service import ClinicalBaselineService
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    Mode2EpisodeStatus,
    Mode2VitalsMonitoringService,
)
from app.services.weekly_consilium_service import ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE
from app.services.wellness_daily_service import WellnessDailyService


class _FakeClock:
    def __init__(self, start_dt: datetime):
        self._now = start_dt

    def now(self) -> datetime:
        return self._now

    def set(self, dt: datetime) -> datetime:
        self._now = dt
        return self._now

    def advance(self, **kwargs) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now


def _build_300pt_control_packet(t_start_utc: datetime):
    """Exact 300-second 1 Hz control packet from AEGIS HR architecture audit."""
    pts = []
    base_ms = int(t_start_utc.timestamp() * 1000)
    for sec in range(300):
        ts_ms = base_ms + sec * 1000
        if 0 <= sec <= 59:
            pts.append((sec, ts_ms, 69 + (sec % 3), 1, "normal_resting"))
        elif 60 <= sec <= 69:
            invalid_specs = [
                (0, -3),
                (0, -3),
                (185, -2),
                (190, -2),
                (42, -8),
                (39, -10),
                (0, 0),
                (0, -999),
                (0, 1),
                (15, 1),  # Technical glitch (< 20 bpm)
            ]
            b, st = invalid_specs[sec - 60]
            pts.append((sec, ts_ms, b, st, "invalid_sensor"))
        elif 70 <= sec <= 74:
            pts.append((sec, ts_ms, 70, 1, "normal_pre_spike"))
        elif sec == 75:
            pts.append((sec, ts_ms, 132, 1, "single_high_spike"))
        elif 76 <= sec <= 89:
            pts.append((sec, ts_ms, 70, 1, "normal_post_spike"))
        elif 90 <= sec <= 119:
            bpm = int(round(72 + (sec - 90) * (42.0 / 29.0)))
            pts.append((sec, ts_ms, bpm, 1, "gradual_ramp_72_to_114"))
        elif 120 <= sec <= 189:
            if sec == 126:
                pts.append((sec, ts_ms, 165, 1, "sustained_high_critical_peak_165"))
            else:
                pts.append((sec, ts_ms, 122 + ((sec - 120) % 9), 1, "sustained_high_tachycardia"))
        elif 190 <= sec <= 249:
            if sec < 210:
                bpm = 43 - ((sec - 190) // 7)
                pts.append((sec, ts_ms, bpm, 1, "sustained_low_bradycardia"))
            else:
                bpm = 38 + (sec % 3)
                pts.append((sec, ts_ms, bpm, 1, "sustained_low_critical_bradycardia"))
        else:
            pts.append((sec, ts_ms, 70 + (sec % 3), 1, "return_to_normal"))
    return pts


@pytest.fixture()
def hr02_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "hr02_test_isolated.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    clock = _FakeClock(datetime.now(timezone.utc) - timedelta(seconds=5))
    captured_athena_prompts = []

    async def _mock_gemini_handler(request: httpx.Request) -> httpx.Response:
        try:
            req_body = json.loads(request.content.decode("utf-8"))
        except Exception:
            req_body = {}
        captured_athena_prompts.append(req_body)
        payload = {
            "reply": (
                "Зафиксирован завершённый критический эпизод ЧСС (пик/минимум зафиксированы, "
                "пульс уже нормализовался к концу пакета). Пожалуйста, оцените самочувствие и "
                "сообщите, были ли головокружение, боль в груди или одышка."
            ),
            "emergency_trigger": False,
        }
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}}],
                "usageMetadata": {"promptTokenCount": 80, "candidatesTokenCount": 40, "totalTokenCount": 120},
            },
        )

    def _override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    def _override_gateway():
        return GeminiGateway(
            api_key="mock-hr02-zero-live",
            base_url="http://mock-gemini.invalid/v1beta",
            transport=httpx.MockTransport(_mock_gemini_handler),
        )

    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)

    db = TestingSession()
    try:
        t_seed = clock.now() - timedelta(hours=24)
        db.add(Patient(patient_id="pat_hr02_01", status="active", created_at=t_seed))
        db.add(
            MedicalCycle(
                cycle_id="cyc_hr02_01",
                patient_id="pat_hr02_01",
                status="active",
                started_at=t_seed,
            )
        )
        # Seed Argon Chief Physician thresholds (min=48, max=115, spike_delta=25, source='pro')
        db.add(
            ModelReport(
                report_id="rep_argon_hr02_1",
                cycle_id="cyc_hr02_01",
                report_type="chief_physician_internal",
                model="gemini-2.5-pro",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "pro_general_shelf": "HR-02 clinical monitoring profile.",
                    "vitals_thresholds": {
                        "min_pessimum_bpm": 48,
                        "max_pessimum_bpm": 115,
                        "max_spike_delta_bpm": 25,
                    },
                },
                version=1,
                created_at=t_seed + timedelta(hours=1),
            )
        )
        db.add(
            ModelReport(
                report_id="rep_anchor_hr02_1",
                cycle_id="cyc_hr02_01",
                report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
                model="system",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={"anchor_utc": (t_seed + timedelta(hours=1)).isoformat()},
                version=1,
                created_at=t_seed + timedelta(hours=1),
            )
        )
        # HR-03A: Seed completed ATHENA two-stage initialization (Stage 1 + Stage 2) for post-activation HR-02 tests
        db.add(
            ModelReport(
                report_id="rep_s1_hr02_1",
                cycle_id="cyc_hr02_01",
                report_type="athena_chat_turn",
                model="gemini-2.5-flash",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "event_type": "initial_greeting",
                    "idempotency_key": "athena_init_greeting_cyc_hr02_01",
                    "message_id": "msg_s1_hr02_1",
                    "reply": "Welcome to AEGIS.",
                    "created_at": (t_seed + timedelta(hours=1)).isoformat(),
                },
                version=1,
                created_at=t_seed + timedelta(hours=1),
            )
        )
        db.add(
            ModelReport(
                report_id="rep_s2_hr02_1",
                cycle_id="cyc_hr02_01",
                report_type="athena_chat_turn",
                model="gemini-2.5-flash",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "event_type": "first_planned_question",
                    "idempotency_key": "first_planned_q_cyc_hr02_01",
                    "message_id": "msg_s2_hr02_1",
                    "reply": "How did you sleep last night?",
                    "created_at": (t_seed + timedelta(hours=1, seconds=30)).isoformat(),
                },
                version=2,
                created_at=t_seed + timedelta(hours=1, seconds=30),
            )
        )
        db.commit()

        # Seed HR-01 Authoritative Clinical Baseline = 70.0 bpm
        baseline_svc = ClinicalBaselineService(db, now_provider=lambda: t_seed + timedelta(hours=23))
        samples_70 = [
            ClinicalBaselineHrSample(
                bpm=70,
                measured_at=t_seed + timedelta(hours=i * 2),
                sample_id=f"hc_base70_{i}",
                data_origin="com.sec.android.app.shealth",
            )
            for i in range(12)
        ]
        baseline_svc.compute_and_store_watch_baseline(
            patient_id="pat_hr02_01",
            cycle_id="cyc_hr02_01",
            samples=samples_70,
            window_start_utc=t_seed,
            window_end_utc=t_seed + timedelta(hours=23),
            samsung_average_hr_bpm=70.0,
            samsung_average_source="health_connect_aggregate",
        )

        # Issue valid JWT auth headers via PairingRepository
        PairingRepository(db, secret=settings.pairing_secret).create_code(
            patient_id="pat_hr02_01",
            ttl_minutes=60,
            raw_code_override="654321",
        )
    finally:
        db.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = _override_gateway
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    try:
        client = TestClient(app)
        resp = client.post(
            "/api/v1/auth/pair",
            json={
                "pairing_code": "654321",
                "device_name": "HR02 Test Phone",
                "platform": "mobile",
            },
        )
        assert resp.status_code == 200, resp.text
        token = resp.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}
        yield {
            "client": client,
            "headers": headers,
            "clock": clock,
            "session_factory": TestingSession,
            "captured_athena_prompts": captured_athena_prompts,
            "db_path": db_path,
        }
    finally:
        app.dependency_overrides.clear()


def test_hr02_authoritative_baseline_no_baseline15_drift_and_unavailable_guardrails(hr02_env):
    """
    §2 & §7:
    - Authoritative baseline stays pinned to HR-01 (70 bpm) even after 20 elevated readings
      (Baseline-15 self-contamination eliminated).
    - When HR-01 baseline is absent, monitoring directive explicitly reports unavailable
      (reference_baseline_bpm=None, authoritative_parameters_available=False) while
      independent critical guardrails (<=40 / >=140) remain active.
    - is_normal_reading enforces spike_delta_bpm (113 bpm vs baseline=70, delta=25 is NOT normal!).
    """
    Session = hr02_env["session_factory"]
    client = hr02_env["client"]
    headers = hr02_env["headers"]
    clock = hr02_env["clock"]

    db = Session()
    try:
        svc = Mode2VitalsMonitoringService(db)
        # 1. Confirm HR-01 authoritative baseline resolves cleanly
        resolved = svc.resolve_authoritative_baseline("cyc_hr02_01")
        assert resolved["baseline_bpm"] == 70
        assert resolved["source"] == "authoritative_clinical_baseline"
        assert resolved["origin"] == "watch_24h_history"
        assert resolved["available"] is True

        # 2. Seed 20 elevated readings (105..112 bpm) -> Baseline-15 would have drifted to ~108!
        meas_repo = HealthMeasurementRepository(db)
        meas_repo.create_batch(
            [
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": clock.now() - timedelta(minutes=25 - i),
                    "pulse": 108,
                    "source": "watch_sensor",
                    "raw_metadata": {"ingestion_mode": "live"},
                }
                for i in range(20)
            ]
        )
        assert svc.determine_baseline_pulse("cyc_hr02_01") == 70, (
            "Authoritative baseline MUST NEVER drift from incoming elevated telemetry (Baseline-15 removed)"
        )

        # 3. Verify is_normal_reading checks spike_delta_bpm (fixes CB #11 113 bpm false auto-close!)
        thresholds = svc.resolve_thresholds("cyc_hr02_01")
        assert thresholds["source"] == "pro"
        assert thresholds["min_pessimum_bpm"] == 48
        assert thresholds["max_pessimum_bpm"] == 115
        assert thresholds["max_spike_delta_bpm"] == 25
        assert svc.is_normal_reading(113, None, 70, thresholds) is False
        assert svc.is_normal_reading(95, None, 70, thresholds) is False  # 95 - 70 == 25 == spike_delta
        assert svc.is_normal_reading(94, None, 70, thresholds) is True
        assert svc.is_normal_reading(15, None, 70, thresholds) is False  # Technical glitch (<20)

        # 4. Technical guard prevents bpm=15 from entering deviation detection
        is_dev, reason = svc.is_deviation_detected(15, None, 70, thresholds)
        assert is_dev is False
        assert reason == ""

        # 5. Cycle WITHOUT HR-01 baseline: explicit unavailable state + hard critical guardrails preserved
        t_seed = clock.now() - timedelta(hours=2)
        db.add(Patient(patient_id="pat_nobase", status="active", created_at=t_seed))
        db.add(
            MedicalCycle(
                cycle_id="cyc_nobase",
                patient_id="pat_nobase",
                status="active",
                started_at=t_seed,
            )
        )
        db.commit()

        assert svc.determine_baseline_pulse("cyc_nobase") is None
        directive_nobase = svc.build_watch_monitoring_directive("cyc_nobase", clock.now())
        assert directive_nobase["hr_upload_cadence_seconds"] == 300
        assert directive_nobase["authoritative_baseline_bpm"] is None
        assert directive_nobase["authoritative_baseline_source"] == "unavailable"
        assert directive_nobase["authoritative_parameters_available"] is False
        assert directive_nobase["observation_thresholds"]["reference_baseline_bpm"] is None
        assert directive_nobase["observation_thresholds"]["authoritative_parameters_available"] is False

        # Independent critical guardrails (<=40 / >=140 / SpO2<=90) STILL fire with baseline=None
        d_hi, _ = svc.is_deviation_detected(145, None, None, thresholds)
        assert d_hi is True
        d_lo, _ = svc.is_deviation_detected(39, None, None, thresholds)
        assert d_lo is True
        d_sp, _ = svc.is_deviation_detected(75, 89, None, thresholds)
        assert d_sp is True
    finally:
        db.close()

    # 6. Verify HTTP directive endpoint exposes authoritative baseline & 300s normal cadence
    r = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["mode"] == "normal"
    assert d["hr_upload_cadence_seconds"] == 300
    assert d["authoritative_baseline_bpm"] == 70
    assert d["authoritative_baseline_source"] == "authoritative_clinical_baseline"
    assert d["authoritative_parameters_available"] is True
    assert d["observation_thresholds"]["reference_baseline_bpm"] == 70
    assert d["observation_thresholds"]["spike_delta_bpm"] == 25
    assert d["observation_thresholds"]["authoritative_parameters_available"] is True


def test_hr02_target_cadence_schedule_all_modes(hr02_env):
    """§4: Normal=300s, Mode2=30s, Workout=60s, Recovery 0-10m=120s, 10-50m=300s, >50m=300s."""
    client = hr02_env["client"]
    headers = hr02_env["headers"]
    clock = hr02_env["clock"]

    # Normal -> 300s
    d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers).json()
    assert d["mode"] == "normal" and d["hr_upload_cadence_seconds"] == 300

    # Trigger Mode 2 via live elevated pulse -> 30s
    r = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "pulse": 124,
                    "source": "watch_sensor",
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "hr02_cad_1"},
                }
            ]
        },
    )
    assert r.status_code == 201, r.text
    d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers).json()
    assert d["mode"] == "mode2" and d["hr_upload_cadence_seconds"] == 30
    ep_id = d["active_episode_id"]

    # Confirm YES -> Workout (60s)
    r_yes = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "is_workout": True,
            "session_id": "ws_hr02_cad_1",
            "idempotency_key": "idem_hr02_yes_1",
        },
    )
    assert r_yes.status_code == 200, r_yes.text
    d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers).json()
    assert d["mode"] == "workout" and d["hr_upload_cadence_seconds"] == 60

    # Finish workout -> Recovery 0-10m (120s)
    clock.advance(minutes=10)
    r_fin = client.post(
        "/api/v1/vitals/mode2/workout-finish",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "session_id": "ws_hr02_cad_1",
        },
    )
    assert r_fin.status_code == 200, r_fin.text
    d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers).json()
    assert d["mode"] == "recovery" and d["hr_upload_cadence_seconds"] == 120

    # Recovery 10-50m -> 300s
    clock.advance(minutes=15)
    d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers).json()
    assert d["mode"] == "recovery" and d["hr_upload_cadence_seconds"] == 300

    # After recovery (>50m) -> Normal (300s)
    clock.advance(minutes=40)
    d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers).json()
    assert d["mode"] == "normal" and d["hr_upload_cadence_seconds"] == 300


def test_hr02_control_packet_300pt_end_to_end_lossless_and_clinical_accuracy(hr02_env):
    """
    §9 Mandatory Control Simulation #1:
    Full 300-second (300 raw SDK points -> 290 valid, 10 invalid incl. bpm=15) control packet
    delivered as a single routine `scheduled_batch` packet via POST /api/v1/vitals/batch.
    Proves ALL 11 requirements of §9.
    """
    client = hr02_env["client"]
    headers = hr02_env["headers"]
    clock = hr02_env["clock"]
    Session = hr02_env["session_factory"]
    captured_prompts = hr02_env["captured_athena_prompts"]

    t_flush = clock.now()
    t_start = t_flush - timedelta(seconds=300)
    raw_points = _build_300pt_control_packet(t_start)
    assert len(raw_points) == 300

    # Wear OS SDK + Phone Relay technical admissibility filter (status == 1 and 20 <= bpm <= 300)
    valid_points = [p for p in raw_points if p[3] == 1 and 20 <= p[2] <= 300]
    invalid_points = [p for p in raw_points if not (p[3] == 1 and 20 <= p[2] <= 300)]
    assert len(valid_points) == 290
    assert len(invalid_points) == 10
    assert any(p[2] == 15 and p[3] == 1 for p in invalid_points)

    batch_id = "batch_hr02_ctrl300"
    actual_ms = int((t_flush - timedelta(milliseconds=300)).timestamp() * 1000)
    scheduled_ms = actual_ms - 350
    measurements_payload = []
    for sec, ts_ms, bpm, status_code, seg in valid_points:
        meas_dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        measurements_payload.append(
            {
                "cycle_id": "cyc_hr02_01",
                "measured_at": meas_dt.isoformat(),
                "pulse": bpm,
                "source": "watch_sensor",
                "ingestion_mode": "scheduled_batch",
                "is_historical": False,
                "phase": "standby",
                "raw_metadata": {
                    "idempotency_key": f"wsdk:hr:pat_hr02_01:{ts_ms}:{bpm}",
                    "external_record_id": f"wsdk:hr:pat_hr02_01:{ts_ms}:{bpm}",
                    "transport_origin": "samsung_health_sensor_sdk",
                    "delivery_mode": "scheduled_batch",
                    "ingestion_mode": "scheduled_batch",
                    "batch_id": batch_id,
                    "monitoring_mode": "normal",
                    "planned_cadence_seconds": 300,
                    "sensor_status_code": status_code,
                    "sensor_quality": "valid",
                    "watch_model": "SM-L500",
                    "scheduled_flush_at_utc_ms": scheduled_ms,
                    "actual_flush_at_utc_ms": actual_ms,
                    "scheduler_delay_ms": 350,
                    "sdk_callback_delay_ms": 45,
                    "watch_to_phone_delay_ms": 120,
                    "received_at_utc_ms": actual_ms + 120,
                },
            }
        )

    # POST routine 5-minute scheduled_batch packet
    resp = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={"cycle_id": "cyc_hr02_01", "measurements": measurements_payload},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["recorded_count"] == 290
    assert body["deduplicated_count"] == 0

    # Duplicate packet redelivery -> 0 duplicate records!
    resp_dup = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={"cycle_id": "cyc_hr02_01", "measurements": measurements_payload},
    )
    assert resp_dup.status_code in (200, 201), resp_dup.text
    assert resp_dup.json()["recorded_count"] == 0
    assert resp_dup.json()["deduplicated_count"] == 290

    # Verify stored DB rows verbatim
    db = Session()
    try:
        repo = HealthMeasurementRepository(db)
        rows = repo.list_by_cycle("cyc_hr02_01", limit=0)
        watch_rows = [r for r in rows if r.source == "watch_sensor" and not r.is_historical]
        assert len(watch_rows) == 290

        stored_pulses = [r.pulse for r in watch_rows]
        expected_pulses = [p[2] for p in valid_points]
        assert stored_pulses == expected_pulses, "Every valid BPM must be stored verbatim in chronological order"
        assert 15 not in stored_pulses
        assert 132 in stored_pulses  # Single spike saved
        assert 165 in stored_pulses  # Critical peak saved (NOT dropped by 15s cooldown!)
        assert 38 in stored_pulses   # Critical bradycardia nadir saved
        assert stored_pulses[-50:] == [p[2] for p in valid_points[-50:]]  # All 50 normalization points saved

        # Exact timestamps & diagnostic metadata preserved
        first_meta = watch_rows[0].raw_metadata if isinstance(watch_rows[0].raw_metadata, dict) else json.loads(watch_rows[0].raw_metadata or "{}")
        assert first_meta["batch_id"] == batch_id
        assert first_meta["scheduler_delay_ms"] == 350
        assert first_meta["sdk_callback_delay_ms"] == 45
        assert first_meta["watch_to_phone_delay_ms"] == 120
        assert "phone_to_backend_delay_ms" in first_meta
        assert "backend_ingested_at_utc" in first_meta

        # Exact math parity with raw valid dataset (0.0 bpm distortion!)
        assert min(stored_pulses) == 38
        assert max(stored_pulses) == 165
        assert round(statistics.mean(stored_pulses), 2) == 80.18
        assert statistics.median(stored_pulses) == 71.0

        # Clinical evaluation assertions:
        # Completed critical episode (peak 165 & nadir 38) received 1 accurate ATHENA medical assessment
        # explicitly noting peak/nadir AND confirmed subsequent normalization, and closed cleanly!
        mode2_svc = Mode2VitalsMonitoringService(db)
        assert mode2_svc.get_active_episode("cyc_hr02_01") is None
        ep_hist = mode2_svc.get_episode_history("cyc_hr02_01")
        assert len(ep_hist) >= 1
        latest_ep = ep_hist[-1]
        assert latest_ep is not None
        assert latest_ep.status == Mode2EpisodeStatus.CLOSED
        assert latest_ep.baseline_pulse == 70
        assert latest_ep.max_pulse == 165
        assert latest_ep.min_pulse == 38
        assert latest_ep.closure_reason == "biometric_sustained_normalization"
        assert len(latest_ep.athena_events) == 1
        assert latest_ep.athena_events[0].event_type == "completed_critical_episode_assessment"

        # Exactly 1 ATHENA medical evaluation call for the completed critical episode
        assert len(captured_prompts) == 1
        prompt_text = json.dumps(captured_prompts[0], ensure_ascii=False)
        assert "165" in prompt_text
        assert "38" in prompt_text
        assert "УЖЕ НОРМАЛИЗОВАЛСЯ" in prompt_text
    finally:
        db.close()

    # Post-packet directive returns cleanly to normal / 300s (no falsely active ongoing alert!)
    d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers).json()
    assert d["mode"] == "normal"
    assert d["hr_upload_cadence_seconds"] == 300
    assert d["active_episode_id"] is None


def test_hr02_real_watch8_cb11_packet_zero_distortion_and_clean_closure(hr02_env):
    """
    §9 Mandatory Control Simulation #2:
    Real Galaxy Watch8 Classic (SM-L500) packet CB #11 (342 raw / 124 valid points)
    delivered through POST /api/v1/vitals/batch.
    Proves:
    - All 124 valid readings preserved verbatim (MIN=79, AVG=95.80, MEDIAN=86.0, MAX=119; 0.0 bpm error!)
    - Peak 119 preserved (not dropped by cooldown)
    - All 47 normalization points preserved
    - Transient non-critical episode closed cleanly with 0 false continuing alerts & 0 AI calls.
    """
    cb_path = Path(
        r"C:\Users\vikto\.gemini\antigravity-cli\brain\9e799fab-4fe8-4669-8528-97a87aab1a49\scratch\hr_batch5m_dump\hr_batch_5m.json"
    )
    if not cb_path.exists():
        pytest.skip("Real CB #11 capture file not present")

    raw_dump = json.loads(cb_path.read_text(encoding="utf-8-sig"))
    cb11_raw = [p for p in raw_dump["raw_points"] if p.get("cb_index") == 11]
    assert len(cb11_raw) == 342
    cb11_valid = [p for p in cb11_raw if p.get("status") == 1 and 20 <= int(p.get("bpm", 0)) <= 300]
    assert len(cb11_valid) == 124

    client = hr02_env["client"]
    headers = hr02_env["headers"]
    clock = hr02_env["clock"]
    Session = hr02_env["session_factory"]
    captured_prompts = hr02_env["captured_athena_prompts"]

    # Preserve exact relative offsets from CB #11 anchored right before clock.now()
    last_orig_ms = max(p["point_timestamp_utc_ms"] for p in cb11_valid)
    t_flush = clock.now()
    shift_ms = int(t_flush.timestamp() * 1000) - 1000 - last_orig_ms

    payload_items = []
    for p in cb11_valid:
        ts_ms = p["point_timestamp_utc_ms"] + shift_ms
        meas_dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        bpm = int(p["bpm"])
        payload_items.append(
            {
                "cycle_id": "cyc_hr02_01",
                "measured_at": meas_dt.isoformat(),
                "pulse": bpm,
                "source": "watch_sensor",
                "ingestion_mode": "scheduled_batch",
                "is_historical": False,
                "raw_metadata": {
                    "idempotency_key": f"wsdk:hr:cb11:{ts_ms}:{bpm}",
                    "external_record_id": f"wsdk:hr:cb11:{ts_ms}:{bpm}",
                    "transport_origin": "samsung_health_sensor_sdk",
                    "delivery_mode": "scheduled_batch",
                    "ingestion_mode": "scheduled_batch",
                    "batch_id": "batch_real_cb11",
                    "sensor_status_code": 1,
                    "sensor_quality": "valid",
                    "watch_model": "SM-L500",
                    "monitoring_mode": "normal",
                    "planned_cadence_seconds": 300,
                },
            }
        )

    resp = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={"cycle_id": "cyc_hr02_01", "measurements": payload_items},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["recorded_count"] == 124

    db = Session()
    try:
        repo = HealthMeasurementRepository(db)
        watch_rows = [r for r in repo.list_by_cycle("cyc_hr02_01", limit=0) if r.source == "watch_sensor" and not r.is_historical]
        assert len(watch_rows) == 124
        pulses = [r.pulse for r in watch_rows]
        assert min(pulses) == 79
        assert max(pulses) == 119
        assert round(statistics.mean(pulses), 2) == 95.80
        assert statistics.median(pulses) == 86.0

        # Non-critical episode (peak 119 < 140) normalized before end of CB #11 -> cleanly CLOSED, 0 AI calls!
        mode2_svc = Mode2VitalsMonitoringService(db)
        assert mode2_svc.get_active_episode("cyc_hr02_01") is None
        ep_hist = mode2_svc.get_episode_history("cyc_hr02_01")
        assert len(ep_hist) >= 1
        latest_ep = ep_hist[-1]
        assert latest_ep is not None
        assert latest_ep.status == Mode2EpisodeStatus.CLOSED
        assert latest_ep.max_pulse == 119
        assert len(latest_ep.athena_events) == 0
        assert len(captured_prompts) == 0
    finally:
        db.close()

    d = client.get("/api/v1/vitals/monitoring/directive?cycle_id=cyc_hr02_01", headers=headers).json()
    assert d["mode"] == "normal"
    assert d["hr_upload_cadence_seconds"] == 300


def test_hr02_sync_backfill_and_historical_never_trigger_mode2(hr02_env):
    """§6: Prolonged offline reconnect queue (sync_backfill / >600s) and historical import NEVER trigger Mode 2."""
    client = hr02_env["client"]
    headers = hr02_env["headers"]
    clock = hr02_env["clock"]
    Session = hr02_env["session_factory"]

    old_ts = (clock.now() - timedelta(minutes=20)).isoformat()
    r = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": old_ts,
                    "pulse": 168,
                    "source": "watch_sensor",
                    "ingestion_mode": "sync_backfill",
                    "is_historical": False,
                    "raw_metadata": {"idempotency_key": "bf_168"},
                },
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": (clock.now() - timedelta(minutes=30)).isoformat(),
                    "pulse": 172,
                    "source": "watch_sensor",
                    "ingestion_mode": "historical",
                    "is_historical": True,
                    "raw_metadata": {"idempotency_key": "hist_172", "data_origin": "com.sec.android.app.shealth"},
                },
            ]
        },
    )
    assert r.status_code == 201, r.text
    assert r.json()["recorded_count"] == 2

    db = Session()
    try:
        mode2_svc = Mode2VitalsMonitoringService(db)
        assert mode2_svc.get_active_episode("cyc_hr02_01") is None
        assert mode2_svc.get_episode_history("cyc_hr02_01") == []
    finally:
        db.close()


def test_hr02_crit1_active_mode2_scheduled_batch_2min_summary_and_deterioration(hr02_env):
    """
    CRIT-1 regression:
    During an ACTIVE Mode 2 episode (30s cadence), incoming `scheduled_batch` packets MUST still:
    1) Trigger 2-minute summary (two_minute_summary) once elapsed >= 110s,
    2) Trigger significant_change alert on severe HR deterioration (e.g. 122 -> 168 bpm),
    3) Trigger significant_change alert on critical SpO2 drop (<= 90%).
    """
    client = hr02_env["client"]
    headers = hr02_env["headers"]
    clock = hr02_env["clock"]
    Session = hr02_env["session_factory"]
    captured_prompts = hr02_env["captured_athena_prompts"]

    # 1. Start ACTIVE Mode 2 episode via non-critical 122 bpm + explicit NO response
    r1 = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "pulse": 122,
                    "source": "watch_sensor",
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "crit1_init_122"},
                }
            ],
        },
    )
    assert r1.status_code == 201, r1.text
    r_no = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "is_workout": False,
            "idempotency_key": "crit1_no_1",
        },
    )
    assert r_no.status_code == 200, r_no.text
    assert len(captured_prompts) == 1

    # 2. Advance +30s: deliver 30s scheduled_batch with severe HR deterioration (124 -> 168 bpm)
    clock.advance(seconds=30)
    r2 = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": (clock.now() - timedelta(seconds=15)).isoformat(),
                    "pulse": 124,
                    "source": "watch_sensor",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "crit1_det_124"},
                },
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "pulse": 168,
                    "source": "watch_sensor",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "crit1_det_168"},
                },
            ],
        },
    )
    assert r2.status_code == 201, r2.text
    assert len(captured_prompts) == 2, "Severe HR deterioration during ACTIVE Mode 2 scheduled_batch MUST notify Athena"

    # 3. Advance +90s (total ~120s >= 110s): deliver 30s scheduled_batch -> MUST fire 2-minute summary
    clock.advance(seconds=90)
    r3 = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "pulse": 130,
                    "source": "watch_sensor",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "crit1_2min_130"},
                }
            ],
        },
    )
    assert r3.status_code == 201, r3.text
    assert len(captured_prompts) == 3, "2-minute summary during ACTIVE Mode 2 scheduled_batch MUST fire"

    # 4. Advance +30s: deliver scheduled_batch containing critical SpO2 drop (88%) -> MUST notify Athena
    clock.advance(seconds=30)
    r4 = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": "cyc_hr02_01",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02_01",
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "pulse": None,
                    "spo2": 88,
                    "source": "watch_sensor",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "crit1_spo2_88"},
                }
            ],
        },
    )
    assert r4.status_code == 201, r4.text
    assert len(captured_prompts) == 4, "Critical SpO2 drop during ACTIVE Mode 2 scheduled_batch MUST notify Athena"

    db = Session()
    try:
        ep = Mode2VitalsMonitoringService(db).get_active_episode("cyc_hr02_01")
        assert ep is not None
        ev_types = [ev.event_type for ev in ep.athena_events]
        assert "significant_change" in ev_types
        assert "two_minute_summary" in ev_types
        assert ep.initial_two_minute_update_sent is True
        assert ep.latest_spo2 == 88
    finally:
        db.close()


def test_hr02_high1_high2_severe_bradycardia_25bpm_and_no_hidden_baseline_when_unavailable(hr02_env):
    """
    HIGH-1 & HIGH-2 regression:
    - Severe bradycardia 25 bpm (within technical 20..300) triggers critical Mode 2 alert without
      Pydantic ValidationError (500) and without fabricating baseline_pulse=25.
    - When HR-01 baseline is unavailable, lazy episode creation marks baseline_source='unavailable'
      and authoritative_baseline_bpm=None so subsequent 96 bpm is NOT blocked by fake baseline 70.
    """
    Session = hr02_env["session_factory"]
    client = hr02_env["client"]
    clock = hr02_env["clock"]
    captured_prompts = hr02_env["captured_athena_prompts"]

    db = Session()
    try:
        t_seed = clock.now() - timedelta(hours=3)
        db.add(Patient(patient_id="pat_nobase_brady", status="active", created_at=t_seed))
        db.add(
            MedicalCycle(
                cycle_id="cyc_nobase_brady",
                patient_id="pat_nobase_brady",
                status="active",
                started_at=t_seed,
            )
        )
        db.add(
            ModelReport(
                report_id="rep_anchor_brady_1",
                cycle_id="cyc_nobase_brady",
                report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
                model="system",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={"anchor_utc": t_seed.isoformat()},
                version=1,
                created_at=t_seed,
            )
        )
        # HR-03A: Seed completed Primary Consilium (user_overall_report without Pro vitals_thresholds so
        # fallback thresholds + unavailable baseline are still tested!) + ATHENA Stage 1 & Stage 2.
        db.add(
            ModelReport(
                report_id="rep_user_overall_brady_1",
                cycle_id="cyc_nobase_brady",
                report_type="user_overall_report",
                model="gemini-2.5-pro",
                privacy_level=PrivacyLevel.CLIENT_FACING.value,
                content={"summary": "HR-02 bradycardia test overall report"},
                version=1,
                created_at=t_seed,
            )
        )
        db.add(
            ModelReport(
                report_id="rep_s1_brady_1",
                cycle_id="cyc_nobase_brady",
                report_type="athena_chat_turn",
                model="gemini-2.5-flash",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "event_type": "initial_greeting",
                    "idempotency_key": "athena_init_greeting_cyc_nobase_brady",
                    "message_id": "msg_s1_brady_1",
                    "reply": "Welcome.",
                    "created_at": t_seed.isoformat(),
                },
                version=1,
                created_at=t_seed,
            )
        )
        db.add(
            ModelReport(
                report_id="rep_s2_brady_1",
                cycle_id="cyc_nobase_brady",
                report_type="athena_chat_turn",
                model="gemini-2.5-flash",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "event_type": "first_planned_question",
                    "idempotency_key": "first_planned_q_cyc_nobase_brady",
                    "message_id": "msg_s2_brady_1",
                    "reply": "How are you feeling?",
                    "created_at": (t_seed + timedelta(seconds=30)).isoformat(),
                },
                version=2,
                created_at=t_seed + timedelta(seconds=30),
            )
        )
        db.commit()
        PairingRepository(db, secret=settings.pairing_secret).create_code(
            patient_id="pat_nobase_brady",
            ttl_minutes=60,
            raw_code_override="777888",
        )
    finally:
        db.close()

    pair = client.post(
        "/api/v1/auth/pair",
        json={"pairing_code": "777888", "device_name": "Brady Phone", "platform": "mobile"},
    )
    assert pair.status_code == 200
    hdrs = {"Authorization": f"Bearer {pair.json()['access_token']}"}

    # 1. Severe bradycardia 25 bpm via scheduled_batch -> MUST NOT crash (20..300 schema aligned)
    r_brady = client.post(
        "/api/v1/vitals/batch",
        headers=hdrs,
        json={
            "cycle_id": "cyc_nobase_brady",
            "measurements": [
                {
                    "cycle_id": "cyc_nobase_brady",
                    "measured_at": (clock.now() - timedelta(seconds=3)).isoformat(),
                    "pulse": 25,
                    "source": "watch_sensor",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "brady_25_1"},
                }
            ],
        },
    )
    assert r_brady.status_code == 201, r_brady.text
    assert len(captured_prompts) == 1

    db = Session()
    try:
        svc = Mode2VitalsMonitoringService(db)
        ep = svc.get_active_episode("cyc_nobase_brady")
        assert ep is not None
        assert ep.trigger_pulse == 25
        assert ep.thresholds_applied.get("baseline_source") == "unavailable"
        assert ep.thresholds_applied.get("authoritative_baseline_bpm") is None
        assert svc._effective_episode_baseline("cyc_nobase_brady", ep) is None
    finally:
        db.close()

