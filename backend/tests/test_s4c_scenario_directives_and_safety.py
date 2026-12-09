"""
AEGIS S4-C Targeted Integration & Live Data Safety Tests.
Covers:
1. Authoritative Watch monitoring directives derived strictly from existing Mode 2 / Workout / Recovery / Pro thresholds:
   - Normal (600s + continuous observation bounds)
   - Mode 2 active (30s + idempotent request_spo2 + pending workout_confirmation wc_{episode_id})
   - Workout confirmed via YES (60s + workout_confirmation answered)
   - Recovery phases via workout-finish (0-10m -> 120s, 10-50m -> 300s, 50m+ -> 600s normal)
2. Batched HR live data safety with S4-B latencies (21s median, 59s max):
   - Out-of-order batch sorted chronologically by original measured_at ASC
   - Original measured_at used for 2-minute summary (elapsed >= 110s) and sustained normalization
   - Duplicate records deduplicated cleanly
   - Health Connect sync_backfill & stale (> 180s) records NEVER trigger Mode 2
3. Live SpO2-only Watch SDK record (pulse=None, spo2=98/88) updates active Mode 2 without blocking when absent
4. Interactive Workout Confirmation single canonical request_id:
   - YES confirms workout, NO routes to emergency_chat_id
   - Duplicate identical reply -> idempotent replay
   - Conflicting YES vs NO on same request_id -> 409 conflict
   - Unanswered > 10 min -> workout_confirmation.status == 'expired' while Mode 2 stays active
Strictly isolated SQLite DB, zero live Gemini API calls.
"""

import json
import os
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
from app.repositories.pairing_repository import PairingRepository
from app.routers.vitals import get_gemini_gateway, get_server_now_provider
from app.schemas.privacy import PrivacyLevel
from app.services.gemini_gateway import GeminiGateway
from app.services.weekly_consilium_service import ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE


class _FakeClock:
    def __init__(self, start_dt: datetime):
        self._now = start_dt

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now


@pytest.fixture()
def s4c_env(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "s4c_test_isolated.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    # Use current UTC time (aligned with schema validator's now check)
    clock = _FakeClock(datetime.now(timezone.utc) - timedelta(minutes=2))
    gemini_mock_calls = {"count": 0}

    async def _mock_gemini_handler(request: httpx.Request) -> httpx.Response:
        gemini_mock_calls["count"] += 1
        payload = {
            "reply": "Зафиксирован повышенный пульс. Уточните, тренируетесь ли вы сейчас и как себя чувствуете.",
            "emergency_trigger": False,
        }
        return httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}}],
                "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 30, "totalTokenCount": 80},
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
            api_key="mock-s4c-zero-live",
            base_url="http://mock-gemini.invalid/v1beta",
            transport=httpx.MockTransport(_mock_gemini_handler),
        )

    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)

    # Seed patient, active cycle, personalized Pro thresholds, schedule anchor, and pairing code
    db = TestingSession()
    try:
        t_seed = clock.now() - timedelta(hours=24)
        db.add(Patient(patient_id="pat_s4c_01", status="active", created_at=t_seed))
        db.add(MedicalCycle(cycle_id="cyc_s4c_01", patient_id="pat_s4c_01", status="active", created_at=t_seed))
        db.add(
            ModelReport(
                report_id="rep_s4c_chief_v1",
                cycle_id="cyc_s4c_01",
                model="aegis-pro-mock",
                version=1,
                report_type="chief_physician_internal",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "pro_general_shelf": "Stable monitoring profile.",
                    "vitals_thresholds": {
                        "min_pessimum_bpm": 48,
                        "max_pessimum_bpm": 118,
                        "max_spike_delta_bpm": 28,
                    },
                },
                created_at=t_seed,
            )
        )
        db.add(
            ModelReport(
                report_id="rep_s4c_active_strat_v1",
                cycle_id="cyc_s4c_01",
                model="aegis-pro-mock",
                version=1,
                report_type="athena_active_strategy",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "active_strategy_text": "Monitor HR and SpO2.",
                    "clinical_background_text": "Cardiorespiratory monitoring profile.",
                    "deputy_synthesis_text": "Baseline vitals synthesis.",
                },
                created_at=t_seed,
            )
        )
        db.add(
            ModelReport(
                report_id="rep_s4c_anchor_v1",
                cycle_id="cyc_s4c_01",
                model="aegis-anchor",
                version=1,
                report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={"anchor_timestamp_utc": t_seed.isoformat()},
                created_at=t_seed,
            )
        )
        # HR-03A: Seed completed ATHENA Stage 1 + Stage 2 for active monitoring cycle
        db.add(
            ModelReport(
                report_id="rep_s4c_athena_stage1",
                cycle_id="cyc_s4c_01",
                model="aegis-athena-mock",
                version=1,
                report_type="athena_chat_turn",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "event_type": "initial_greeting",
                    "idempotency_key": "athena_init_greeting_cyc_s4c_01",
                    "message_id": "msg_s1_cyc_s4c_01",
                    "reply": "Здравствуйте! Это ATHENA.",
                    "created_at": (t_seed + timedelta(minutes=1)).isoformat(),
                },
                created_at=t_seed + timedelta(minutes=1),
            )
        )
        db.add(
            ModelReport(
                report_id="rep_s4c_athena_stage2",
                cycle_id="cyc_s4c_01",
                model="aegis-athena-mock",
                version=2,
                report_type="athena_chat_turn",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "event_type": "first_planned_question",
                    "idempotency_key": "first_planned_q_cyc_s4c_01",
                    "message_id": "msg_s2_cyc_s4c_01",
                    "reply": "Как вы себя чувствуете сегодня?",
                    "created_at": (t_seed + timedelta(minutes=2)).isoformat(),
                },
                created_at=t_seed + timedelta(minutes=2),
            )
        )
        db.commit()
        PairingRepository(db, secret=settings.pairing_secret).create_code(
            patient_id="pat_s4c_01",
            ttl_minutes=60,
            raw_code_override="654321",
        )
    finally:
        db.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_gemini_gateway] = _override_gateway
    app.dependency_overrides[get_server_now_provider] = lambda: clock.now

    client = TestClient(app)
    pair_resp = client.post(
        "/api/v1/auth/pair",
        json={"pairing_code": "654321", "device_name": "S4-C Test S24+", "platform": "mobile"},
    )
    assert pair_resp.status_code == 200, pair_resp.text
    client.headers.update({"Authorization": f"Bearer {pair_resp.json()['access_token']}"})
    try:
        yield {
            "client": client,
            "clock": clock,
            "mock_calls": gemini_mock_calls,
            "Session": TestingSession,
        }
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_s4c_directive_transitions_normal_mode2_workout_recovery_and_spo2(s4c_env):
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]

    # 1. Normal standby monitoring -> 600s planned upload cadence + Pro thresholds for observation guard
    r0 = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"})
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["mode"] == "normal"
    assert d0["hr_upload_cadence_seconds"] == 300
    assert d0["hr_observation_enabled"] is True
    assert d0["observation_thresholds"]["min_bpm"] == 48
    assert d0["observation_thresholds"]["max_bpm"] == 118
    assert d0["observation_thresholds"]["spike_delta_bpm"] == 28
    assert d0["observation_thresholds"]["source"] == "pro"
    assert d0["request_spo2"] is False
    assert d0["workout_confirmation"] is None

    # 2. Health Connect sync_backfill spike (>140 bpm) MUST NOT trigger Mode 2!
    r_hc = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=25)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 152,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "sync_backfill",
                    "raw_metadata": {"idempotency_key": "hc_backfill_1", "ingestion_mode": "sync_backfill"},
                }
            ],
        },
    )
    assert r_hc.status_code == 201
    assert r_hc.json()["monitoring_directive"]["mode"] == "normal"
    assert mock_calls["count"] == 0

    # 3. Stale (>180s) Watch batch MUST NOT trigger Mode 2!
    r_stale = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=240)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 148,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "watch_stale_1", "ingestion_mode": "live"},
                }
            ],
        },
    )
    assert r_stale.status_code == 201
    assert r_stale.json()["monitoring_directive"]["mode"] == "normal"
    assert mock_calls["count"] == 0

    # 4. Out-of-order live Watch batch with real S4-B latencies (55s and 22s ago):
    #    resting 70 bpm (55s ago) + elevated 145 bpm (22s ago) delivered out of order -> sorted ASC!
    t_rest = clock.now() - timedelta(seconds=55)
    t_spike = clock.now() - timedelta(seconds=22)
    r_live = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": t_spike.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 145,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:hr:s4c:spike1", "ingestion_mode": "live"},
                },
                {
                    "measured_at": t_rest.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:hr:s4c:rest1", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_live.status_code == 201
    d_mode2 = r_live.json()["monitoring_directive"]
    assert d_mode2["mode"] == "mode2"
    assert d_mode2["hr_upload_cadence_seconds"] == 30
    assert d_mode2["request_spo2"] is True
    assert d_mode2["spo2_request_id"].startswith("spo2_ep_mode2_")
    wc = d_mode2["workout_confirmation"]
    assert wc is not None
    assert wc["status"] == "pending"
    assert wc["request_id"] == f"wc_{d_mode2['active_episode_id']}"
    assert wc["trigger_pulse"] == 145
    assert wc["baseline_pulse"] == 70
    assert wc["emergency_chat_id"] is not None

    # 5. Live SpO2-only Watch SDK record (pulse=None, spo2=98) updates active Mode 2 & clears request_spo2!
    r_spo2 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                    "source": "watch_sensor",
                    "spo2": 98,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {
                        "idempotency_key": "wsdk:spo2:s4c:1",
                        "ingestion_mode": "live",
                        "transport_origin": "samsung_health_sensor_sdk",
                    },
                }
            ],
        },
    )
    assert r_spo2.status_code == 201
    assert r_spo2.json()["monitoring_directive"]["request_spo2"] is False

    # 6. User answers YES via interactive notification (canonical request_id == Idempotency-Key)
    req_id = wc["request_id"]
    r_yes = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": req_id},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": req_id,
            "session_id": "ws_s4c_01",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes.status_code == 200
    assert r_yes.json()["workout_context"] == "confirmed_workout"
    # P1-4: workout-response returns authoritative monitoring_directive directly
    yes_dir = r_yes.json()["monitoring_directive"]
    assert yes_dir is not None
    assert yes_dir["mode"] == "mode2"  # pulse is still critical 145 >= 140
    assert yes_dir["hr_upload_cadence_seconds"] == 30

    # Duplicate YES replay on another surface -> idempotent replay (200)
    r_yes_dup = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": req_id},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": req_id,
            "session_id": "ws_s4c_01",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes_dup.status_code == 200
    assert r_yes_dup.json()["idempotent_replay"] is True

    # Conflicting NO on same request_id -> 409 conflict blocked!
    r_conflict = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": req_id},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": False,
            "user_message": "Нет, не тренируюсь",
            "idempotency_key": req_id,
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_conflict.status_code == 409

    # Confirm directive reflects Workout (60s) once pulse stabilizes below critical 140
    # Drop pulse to 125 (above 118 workout range, below critical 140)
    r_w_hr = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": clock.now().isoformat(),
                    "source": "watch_sensor",
                    "pulse": 125,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:hr:s4c:workout1", "ingestion_mode": "live"},
                }
            ],
        },
    )
    assert r_w_hr.status_code == 201
    d_workout = r_w_hr.json()["monitoring_directive"]
    assert d_workout["mode"] == "workout"
    assert d_workout["hr_upload_cadence_seconds"] == 60
    assert d_workout["workout_confirmation"]["status"] == "answered"
    assert d_workout["workout_confirmation"]["answered_is_workout"] is True

    # 7. Finish workout -> Recovery 0-10m (120s), 10-50m (300s), 50m+ (600s normal)
    r_fin = client.post(
        "/api/v1/vitals/mode2/workout-finish",
        json={"cycle_id": "cyc_s4c_01", "session_id": "ws_s4c_01"},
    )
    assert r_fin.status_code == 200

    clock.advance(minutes=3)
    d_rec1 = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_rec1["mode"] == "recovery"
    assert d_rec1["hr_upload_cadence_seconds"] == 120

    clock.advance(minutes=15)
    d_rec2 = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_rec2["mode"] == "recovery"
    assert d_rec2["hr_upload_cadence_seconds"] == 300

    # P1-3: After 50m post-workout recovery window -> automatically returns to normal 600s monitoring!
    clock.advance(minutes=37)  # total 55m elapsed
    d_norm = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_norm["mode"] == "normal"
    assert d_norm["hr_upload_cadence_seconds"] == 300


def test_s4c_workout_confirmation_no_and_expiry_behavior(s4c_env):
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]

    # Trigger live Mode 2 via resting + elevated HR
    t1 = clock.now() - timedelta(seconds=30)
    t2 = clock.now() - timedelta(seconds=10)
    r = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": t1.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 68,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:hr:s4c:no_rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": t2.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 146,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:hr:s4c:no_spike", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r.status_code == 201
    wc = r.json()["monitoring_directive"]["workout_confirmation"]
    assert wc["status"] == "pending"
    chat_id = wc["emergency_chat_id"]
    assert chat_id

    # Answering NO before 10m expiry routes cleanly into the exact emergency_chat_id and returns directive
    r_no = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": False,
            "user_message": "Нет, не тренируюсь",
            "idempotency_key": wc["request_id"],
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_no.status_code == 200
    assert r_no.json()["workout_context"] == "not_working_out"
    assert r_no.json()["emergency_chat_id"] == chat_id
    assert r_no.json()["monitoring_directive"]["mode"] == "mode2"

    # P0-2: Stale cross-episode wc_{old_ep} against a different active episode is rejected with 409!
    r_cross = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": "wc_ep_mode2_stale_other"},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": "wc_ep_mode2_stale_other",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_cross.status_code == 409


def test_s4c_expired_workout_confirmation_tap_rejected_422(s4c_env):
    """P0-2: Tapping a wc_{episode_id} notification past the 10-min expiry window MUST fail with 422."""
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]

    t1 = clock.now() - timedelta(seconds=30)
    t2 = clock.now() - timedelta(seconds=10)
    r = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": t1.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 68,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:hr:s4c:exp_rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": t2.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 146,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:hr:s4c:exp_spike", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r.status_code == 201
    wc = r.json()["monitoring_directive"]["workout_confirmation"]
    assert wc["status"] == "pending"

    # Advance past 10-min expiry window -> directive marks confirmation expired, Mode 2 stays active
    clock.advance(minutes=11)
    d_exp = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_exp["mode"] == "mode2"
    assert d_exp["workout_confirmation"]["status"] == "expired"

    # Submitting late wc_{episode_id} tap returns 422 expired (cannot mutate state after expiry)
    r_late = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc["request_id"],
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_late.status_code == 422
    assert r_late.json()["detail"]["code"] == "mode2_workout_confirmation_expired"


def test_s4c_spo2_only_never_fabricates_hr_and_triggers_critical_spo2_alert(s4c_env):
    """P0-1: Live SpO2-only records MUST NOT fabricate HR samples or falsely close Mode 2,
    AND a first critical SpO2 (<= 90%) MUST immediately trigger an Athena alert."""
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]

    # 1. Start Mode 2 via resting 70 + elevated 146
    r1 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=35)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:p01:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=15)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 146,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:p01:spike", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r1.status_code == 201
    assert r1.json()["monitoring_directive"]["mode"] == "mode2"
    calls_after_open = mock_calls["count"]
    assert calls_after_open >= 1

    # 2. Send ONE normal HR (72 bpm) + ONE SpO2-only (98%, pulse=None)
    #    If SpO2-only fabricated HR=72, consecutive_normal_readings would hit 2 and falsely close Mode 2!
    clock.advance(seconds=20)
    r2 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 72,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:p01:norm1", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "source": "watch_sensor",
                    "spo2": 98,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:p01:spo2_98", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r2.status_code == 201
    d2 = r2.json()["monitoring_directive"]
    assert d2["mode"] == "mode2"  # MUST still be active (not falsely closed!)
    assert d2["request_spo2"] is False

    # 3. Send first critical SpO2-only reading (85%) -> MUST trigger immediate Athena alert!
    clock.advance(seconds=15)
    r3 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "source": "watch_sensor",
                    "spo2": 85,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:p01:spo2_85", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r3.status_code == 201
    assert mock_calls["count"] > calls_after_open


def test_s4c_completed_cycle_directive_returns_inactive_standby(s4c_env):
    """P2-4: Non-active cycle MUST return standby directive with hr_observation_enabled=False."""
    client: TestClient = s4c_env["client"]
    Session = s4c_env["Session"]
    db = Session()
    try:
        cyc = db.query(MedicalCycle).filter(MedicalCycle.cycle_id == "cyc_s4c_01").first()
        cyc.status = "completed"
        db.commit()
    finally:
        db.close()

    r = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"})
    assert r.status_code == 200
    d = r.json()
    assert d["mode"] == "normal"
    assert d["hr_upload_cadence_seconds"] == 300
    assert d["hr_observation_enabled"] is False
    assert d["request_spo2"] is False
    assert d["workout_confirmation"] is None


# ==============================================================================
# S4-C REMEDIATION STEP 1: SERVER WORKOUT CONFIRMATION GATE REGRESSION TESTS
# ==============================================================================

def test_s4c_step1_noncritical_hr_yes_zero_ai_zero_emergency_chat_and_activates_workout(s4c_env):
    """Non-critical HR (> max_bpm=118, < critical_high=140):
    1. Enters PENDING_CONFIRMATION with 0 AI calls and NO Emergency Chat thread.
    2. YES activates existing WorkoutSession, transitions directive to workout (60s),
       still 0 AI calls, NO Emergency Chat created.
    """
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]
    Session = s4c_env["Session"]

    t_rest = clock.now() - timedelta(seconds=45)
    t_spike = clock.now() - timedelta(seconds=15)
    r = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": t_rest.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": t_spike.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1:noncrit_126", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r.status_code == 201
    assert mock_calls["count"] == 0, "Non-critical HR must make 0 AI calls before YES/NO!"

    d = r.json()["monitoring_directive"]
    assert d["mode"] == "mode2"
    assert d["hr_upload_cadence_seconds"] == 30
    assert d["request_spo2"] is False
    wc = d["workout_confirmation"]
    assert wc is not None
    assert wc["status"] == "pending"
    assert wc["trigger_pulse"] == 126
    assert wc["emergency_chat_id"] is None

    # Verify 0 Emergency Chat threads exist in DB before YES
    db = Session()
    try:
        emg_threads = (
            db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_s4c_01",
                ModelReport.report_type == "athena_chat_thread_meta",
            )
            .all()
        )
        assert len(emg_threads) == 0
    finally:
        db.close()

    # User answers YES -> activates WorkoutSession, closes confirmation cleanly, STILL 0 AI calls & 0 Emergency Chats!
    r_yes = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc["request_id"],
            "session_id": "ws_step1_clean",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes.status_code == 200
    body = r_yes.json()
    assert body["workout_context"] == "confirmed_workout"
    assert body["session_id"] == "ws_step1_clean"
    assert body["emergency_chat_id"] is None
    assert body["events_count"] == 0
    assert mock_calls["count"] == 0, "Non-critical HR + YES must make 0 AI calls!"
    assert body["monitoring_directive"]["mode"] == "workout"
    assert body["monitoring_directive"]["hr_upload_cadence_seconds"] == 60
    assert body["monitoring_directive"]["active_session_id"] == "ws_step1_clean"
    assert body["monitoring_directive"]["workout_confirmation"] is None

    db = Session()
    try:
        emg_threads_after = (
            db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_s4c_01",
                ModelReport.report_type == "athena_chat_thread_meta",
            )
            .all()
        )
        assert len(emg_threads_after) == 0
    finally:
        db.close()


def test_s4c_step1_ongoing_confirmed_workout_noncritical_hr_zero_ai_and_critical_escalates(s4c_env):
    """P0-1 regression: After YES activates WorkoutSession, subsequent 60s routine non-critical
    workout HR batches (+60s, +180s, +240s) MUST NOT open an ACTIVE Mode 2 episode, MUST make
    0 AI calls, and MUST create 0 Emergency Chats; while a later critical spike (>= 140 bpm)
    during the same workout STILL escalates immediately to ACTIVE Emergency Mode 2 + Athena."""
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]
    Session = s4c_env["Session"]

    # Anchor clock 8 min in the past so +60s/+180s/+240s/+300s stay <= real wall clock
    clock._now = datetime.now(timezone.utc) - timedelta(minutes=8)

    # 1. Initial non-critical HR (126 bpm) -> PENDING_CONFIRMATION (0 AI)
    r0 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=30)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:p01w:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:p01w:spike1", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r0.status_code == 201
    assert mock_calls["count"] == 0
    wc = r0.json()["monitoring_directive"]["workout_confirmation"]
    assert wc is not None and wc["status"] == "pending"

    # 2. User confirms YES -> activates WorkoutSession (0 AI, 0 Emergency Chats)
    r_yes = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc["request_id"],
            "session_id": "ws_p01w_01",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes.status_code == 200
    assert mock_calls["count"] == 0
    assert r_yes.json()["monitoring_directive"]["mode"] == "workout"

    # 3. Subsequent routine 60s non-critical workout HR readings at +60s, +180s, +240s:
    #    MUST stay in workout mode with 0 AI calls, 0 active Mode 2 episodes, 0 Emergency Chats!
    for idx, (delta_s, bpm) in enumerate([(60, 128), (120, 130), (60, 134)], start=1):
        clock.advance(seconds=delta_s)
        rw = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_s4c_01",
                "measurements": [
                    {
                        "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": bpm,
                        "is_simulated": False,
                        "is_historical": False,
                        "ingestion_mode": "live",
                        "raw_metadata": {"idempotency_key": f"wsdk:p01w:wk_{idx}", "ingestion_mode": "live"},
                    },
                ],
            },
        )
        assert rw.status_code == 201, rw.text
        dw = rw.json()["monitoring_directive"]
        assert dw["mode"] == "workout", f"Step {idx} ({bpm} bpm) must remain workout, got {dw['mode']}"
        assert dw["hr_upload_cadence_seconds"] == 60
        assert dw["active_episode_id"] is None
        assert dw["workout_confirmation"] is None
        assert mock_calls["count"] == 0, f"Step {idx} ({bpm} bpm) must make 0 AI calls!"

    assert client.get("/api/v1/vitals/mode2/active", params={"cycle_id": "cyc_s4c_01"}).json() is None
    db = Session()
    try:
        emg_threads = (
            db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_s4c_01",
                ModelReport.report_type == "athena_chat_thread_meta",
            )
            .all()
        )
        assert len(emg_threads) == 0
    finally:
        db.close()

    # 4. Critical HR spike (>= 140 bpm) during the SAME confirmed workout MUST escalate immediately!
    clock.advance(seconds=60)
    rc = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 146,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:p01w:crit_146", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert rc.status_code == 201, rc.text
    assert mock_calls["count"] == 1
    dc = rc.json()["monitoring_directive"]
    assert dc["mode"] == "mode2"
    assert dc["hr_upload_cadence_seconds"] == 30
    assert dc["active_episode_id"] is not None
    assert dc["workout_confirmation"]["emergency_chat_id"] is not None


def test_s4c_step1_noncritical_hr_no_promotes_to_active_emergency_chat_and_calls_athena(s4c_env):
    """Non-critical HR (126 bpm) -> PENDING_CONFIRMATION (0 AI) -> NO -> promotes to ACTIVE,
    creates Emergency ATHENA Chat, executes Athena turn, returns emergency_chat_id."""
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]

    r = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=40)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 68,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_no:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=12)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_no:spike", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r.status_code == 201
    assert mock_calls["count"] == 0
    wc = r.json()["monitoring_directive"]["workout_confirmation"]
    assert wc is not None and wc["status"] == "pending"
    assert wc["emergency_chat_id"] is None

    r_no = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": False,
            "user_message": "Нет, не тренируюсь",
            "idempotency_key": wc["request_id"],
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_no.status_code == 200
    body = r_no.json()
    assert body["status"] == "active"
    assert body["workout_context"] == "not_working_out"
    assert body["emergency_chat_id"] is not None
    assert mock_calls["count"] == 1
    assert body["monitoring_directive"]["mode"] == "mode2"
    assert body["monitoring_directive"]["request_spo2"] is True


def test_s4c_step1_noncritical_hr_unanswered_10min_escalates_to_active_athena(s4c_env):
    """Non-critical HR (126 bpm) unanswered >= 10 min with continuing elevated HR
    automatically escalates to ACTIVE Mode 2 + Emergency Chat + Athena AI."""
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]

    # Anchor fake clock 13 min in the past so advancing +11 min stays <= real wall clock
    clock._now = datetime.now(timezone.utc) - timedelta(minutes=13)

    r1 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=30)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_to:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_to:spike1", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r1.status_code == 201
    assert mock_calls["count"] == 0

    # Advance 11 minutes without user response; pulse still elevated at 128 bpm -> auto-escalates!
    clock.advance(minutes=11)
    r2 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 128,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_to:spike2", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r2.status_code == 201, r2.text
    assert mock_calls["count"] == 1
    d2 = r2.json()["monitoring_directive"]
    assert d2["mode"] == "mode2"
    assert d2["workout_confirmation"]["status"] == "expired"
    assert d2["workout_confirmation"]["emergency_chat_id"] is not None


def test_s4c_step1_noncritical_hr_two_normal_readings_closes_silently_zero_ai(s4c_env):
    """Non-critical HR (126 bpm) followed by 2 normal resting readings closes silently with 0 AI calls."""
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]

    r1 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=30)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_norm:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_norm:spike", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r1.status_code == 201
    assert r1.json()["monitoring_directive"]["mode"] == "mode2"
    assert mock_calls["count"] == 0

    clock.advance(seconds=35)
    r2 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=20)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 76,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_norm:n1", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 74,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_norm:n2", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r2.status_code == 201
    assert mock_calls["count"] == 0
    d2 = r2.json()["monitoring_directive"]
    assert d2["mode"] == "normal"
    assert d2["workout_confirmation"] is None


def test_s4c_step1_yes_with_red_flag_symptom_escalates_and_never_closes_active_emergency(s4c_env):
    """1. Non-critical HR + YES containing dangerous red-flag symptom ('боль в груди')
       MUST escalate to ACTIVE Emergency Chat + Athena AI call.
    2. An already-active independent Emergency Episode MUST NOT be closed by confirming workout."""
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]

    r1 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=30)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_rf:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step1_rf:spike", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r1.status_code == 201
    assert mock_calls["count"] == 0
    wc = r1.json()["monitoring_directive"]["workout_confirmation"]

    # YES with chest pain red flag -> escalates to ACTIVE + Emergency Chat + AI call!
    r_rf = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, бегу, но резко появилась боль в груди",
            "idempotency_key": wc["request_id"],
            "session_id": "ws_step1_rf",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_rf.status_code == 200
    body = r_rf.json()
    assert body["status"] == "active"
    assert body["emergency_chat_id"] is not None
    assert mock_calls["count"] == 1

    # Confirm the active emergency episode stays ACTIVE and was NOT closed!
    r_act = client.get("/api/v1/vitals/mode2/active", params={"cycle_id": "cyc_s4c_01"})
    assert r_act.status_code == 200
    assert r_act.json() is not None
    assert r_act.json()["status"] == "active"
    assert r_act.json()["emergency_chat_id"] == body["emergency_chat_id"]


def test_s4c_step2_stale_no_with_new_idempotency_key_after_yes_rejected_409_while_new_medical_event_allowed(s4c_env):
    """Step 2 authoritative server regression:
    1. Non-critical HR (126 bpm) -> PENDING_CONFIRMATION -> YES with canonical wc_{ep} (0 AI, WorkoutSession active).
    2. A stale conflicting NO for the SAME pulse event (same trigger_pulse & measured_at) with a DIFFERENT /
       fallback idempotency_key MUST be rejected with HTTP 409 (0 AI, 0 Emergency Chat, WorkoutSession stays active).
    3. A NEW independent medical trigger (e.g., critical 146 bpm or red-flag symptom) MUST still open a new
       ACTIVE Emergency Episode normally.
    """
    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]
    Session = s4c_env["Session"]

    clock._now = datetime.now(timezone.utc) - timedelta(minutes=5)
    t_rest = clock.now() - timedelta(seconds=30)
    t_spike = clock.now() - timedelta(seconds=10)

    r1 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": t_rest.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step2_409:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": t_spike.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step2_409:spike", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r1.status_code == 201
    assert mock_calls["count"] == 0
    wc = r1.json()["monitoring_directive"]["workout_confirmation"]
    assert wc is not None and wc["status"] == "pending"

    # 1. Watch confirms YES using canonical wc_{episode_id}
    r_yes = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc["request_id"],
            "session_id": "ws_step2_409",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes.status_code == 200
    assert mock_calls["count"] == 0
    assert r_yes.json()["monitoring_directive"]["mode"] == "workout"

    # 2. Stale surface submits conflicting NO for the SAME pulse event with a BRAND NEW idempotency_key
    clock.advance(seconds=18)
    r_stale_no = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": "mode2_cyc_s4c_01_stale_fallback_no"},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": False,
            "user_message": "Нет, не тренируюсь",
            "idempotency_key": "mode2_cyc_s4c_01_stale_fallback_no",
            "trigger_pulse": 126,
            "baseline_pulse": 70,
            "measured_at": wc["measured_at_utc"],
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_stale_no.status_code == 409, r_stale_no.text
    assert mock_calls["count"] == 0
    assert client.get("/api/v1/vitals/mode2/active", params={"cycle_id": "cyc_s4c_01"}).json() is None
    d_after = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_after["mode"] == "workout"
    assert d_after["active_session_id"] == "ws_step2_409"

    db = Session()
    try:
        threads = (
            db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_s4c_01",
                ModelReport.report_type == "athena_chat_threads",
            )
            .all()
        )
        assert len(threads) == 0
    finally:
        db.close()

    # 3. Independent new medical basis (red-flag chest pain or critical pulse 146) MUST still open Emergency Episode!
    clock.advance(seconds=30)
    r_crit = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 146,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:step2_409:new_crit", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_crit.status_code == 201
    assert mock_calls["count"] == 1
    assert r_crit.json()["monitoring_directive"]["mode"] == "mode2"
    assert r_crit.json()["monitoring_directive"]["workout_confirmation"]["emergency_chat_id"] is not None


# ==============================================================================
# WORKOUT LIFECYCLE: 3-HOUR TIMEOUT -> RECOVERY -> NORMAL & CRITICAL ESCALATION
# ==============================================================================

def test_workout_lifecycle_3h_timeout_transitions_to_recovery_then_normal_with_virtual_time(s4c_env):
    """Owner Workout Lifecycle rule (virtual time, 0 real wait, 0 Gemini calls):
    1. Before 3h timeout (+2h 59m): WorkoutSession stays active, directive = workout (60s).
    2. After 3h timeout (+3h 02m): functional equivalent of Finish Workout -> status='recovering',
       completion_reason='timeout', is_activity_end_time_verified=False, physiological_end_time=None,
       directive = recovery (120s for 0-10m, 300s for 10-50m).
    3. After recovery elapses (+3h 55m, e.g. long background return): status='completed',
       directive = normal (600s), no duplicate WorkoutSessions created.
    """
    from app.models.workout_session import WorkoutSession

    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]
    Session = s4c_env["Session"]

    # Anchor virtual clock 5 hours in the past so +3h/+3h55m stay <= wall clock
    clock._now = datetime.now(timezone.utc) - timedelta(hours=5)

    # Start workout via non-critical HR (126 bpm) + YES (0 AI calls)
    r0 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=30)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:wlc:t_rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:wlc:t_spike", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r0.status_code == 201
    wc = r0.json()["monitoring_directive"]["workout_confirmation"]
    assert wc is not None and wc["status"] == "pending"

    r_yes = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc["request_id"],
            "session_id": "ws_timeout_virtual_1",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes.status_code == 200
    assert mock_calls["count"] == 0
    assert r_yes.json()["monitoring_directive"]["mode"] == "workout"
    assert r_yes.json()["monitoring_directive"]["hr_upload_cadence_seconds"] == 60

    # 1. At +2h 59m (before 3h timeout): MUST remain workout (60s)
    clock.advance(minutes=179)
    d_before = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_before["mode"] == "workout"
    assert d_before["hr_upload_cadence_seconds"] == 60
    assert d_before["active_session_id"] == "ws_timeout_virtual_1"

    # 2. At +3h 02m (just after 3h timeout): MUST transition to Recovery (0-10m -> 120s),
    #    completion_reason='timeout', physiological_end_time=None, is_activity_end_time_verified=False!
    clock.advance(minutes=3)
    d_rec_0_10 = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_rec_0_10["mode"] == "recovery"
    assert d_rec_0_10["hr_upload_cadence_seconds"] == 120
    assert d_rec_0_10["active_session_id"] == "ws_timeout_virtual_1"
    assert d_rec_0_10["workout_completion_reason"] == "timeout"
    assert d_rec_0_10["workout_completed_at_utc"] is not None
    assert mock_calls["count"] == 0

    db = Session()
    try:
        sessions = db.query(WorkoutSession).filter(WorkoutSession.cycle_id == "cyc_s4c_01").all()
        assert len(sessions) == 1
        ws = sessions[0]
        assert ws.status == "recovering"
        assert ws.physiological_end_time is None
        meta = db.query(ModelReport).filter(ModelReport.report_id == "ws_meta_ws_timeout_virtual_1").first()
        assert meta is not None
        assert meta.content["completion_reason"] == "timeout"
        assert meta.content["is_activity_end_time_verified"] is False
    finally:
        db.close()

    # 3. At +3h 15m (15m into recovery): MUST step to 300s (10-50m recovery window)
    clock.advance(minutes=13)
    d_rec_10_50 = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_rec_10_50["mode"] == "recovery"
    assert d_rec_10_50["hr_upload_cadence_seconds"] == 300
    assert d_rec_10_50["workout_completion_reason"] == "timeout"

    # 4. At +3h 55m (55m after timeout -> recovery complete): MUST finalize to completed & normal (600s)
    clock.advance(minutes=40)
    d_normal = client.get("/api/v1/vitals/monitoring/directive", params={"cycle_id": "cyc_s4c_01"}).json()
    assert d_normal["mode"] == "normal"
    assert d_normal["hr_upload_cadence_seconds"] == 300
    assert d_normal["active_session_id"] is None
    assert d_normal["workout_completion_reason"] == "timeout"
    assert mock_calls["count"] == 0

    db = Session()
    try:
        sessions = db.query(WorkoutSession).filter(WorkoutSession.cycle_id == "cyc_s4c_01").all()
        assert len(sessions) == 1
        assert sessions[0].status == "completed"
        assert sessions[0].is_data_collection_finished is True
        assert sessions[0].physiological_end_time is None
    finally:
        db.close()


def test_workout_lifecycle_critical_escalation_auto_closes_workout_and_preserves_mode2_priority(s4c_env):
    """Owner Workout Lifecycle rule:
    1. Critical medical trigger during active workout (HR 148 >= 140) automatically completes
       WorkoutSession with reason='emergency_escalation', preserves all collected measurements,
       and opens exactly 1 ACTIVE Emergency Mode 2 episode + 1 Athena AI turn.
    2. Monitoring directive exposes mode='mode2' (30s), active_emergency_chat_id,
       workout_completion_reason='emergency_escalation', and keeps Mode 2 priority even if
       the next HR sample temporarily dips below 140 while Mode 2 is still open.
    3. Subsequent samples do NOT create duplicate Emergency Episodes or duplicate WorkoutSessions.
    """
    from app.models.workout_session import WorkoutSession

    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]
    Session = s4c_env["Session"]

    clock._now = datetime.now(timezone.utc) - timedelta(minutes=20)

    # 1. Start confirmed workout
    r0 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=30)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 68,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:wesc:rest", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 124,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:wesc:start", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r0.status_code == 201
    wc = r0.json()["monitoring_directive"]["workout_confirmation"]
    r_yes = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc["request_id"],
            "session_id": "ws_esc_01",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes.status_code == 200
    assert mock_calls["count"] == 0

    # 2. Record normal workout sample (128 bpm) before critical spike
    clock.advance(minutes=1)
    r_mid = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 128,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "phase": "workout",
                    "session_id": "ws_esc_01",
                    "raw_metadata": {"idempotency_key": "wsdk:wesc:mid128", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_mid.status_code == 201
    assert mock_calls["count"] == 0

    # 3. Critical spike (148 bpm >= 140) during active workout -> auto-finishes workout & escalates
    clock.advance(minutes=1)
    r_crit = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=3)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 148,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "phase": "workout",
                    "session_id": "ws_esc_01",
                    "raw_metadata": {"idempotency_key": "wsdk:wesc:crit148", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_crit.status_code == 201
    assert mock_calls["count"] == 1
    d_crit = r_crit.json()["monitoring_directive"]
    assert d_crit["mode"] == "mode2"
    assert d_crit["hr_upload_cadence_seconds"] == 30
    assert d_crit["active_episode_id"] is not None
    assert d_crit["active_emergency_chat_id"] is not None
    assert d_crit["request_spo2"] is True
    assert d_crit["workout_completion_reason"] == "emergency_escalation"

    first_ep_id = d_crit["active_episode_id"]
    first_chat_id = d_crit["active_emergency_chat_id"]

    db = Session()
    try:
        sessions = db.query(WorkoutSession).filter(WorkoutSession.cycle_id == "cyc_s4c_01").all()
        assert len(sessions) == 1
        assert sessions[0].status == "completed"
        assert sessions[0].is_data_collection_finished is True
        assert sessions[0].physiological_end_time is None
        meta = db.query(ModelReport).filter(ModelReport.report_id == "ws_meta_ws_esc_01").first()
        assert meta is not None
        assert meta.content["completion_reason"] == "emergency_escalation"
        assert meta.content["is_activity_end_time_verified"] is False
    finally:
        db.close()

    # 4. Next reading temporarily dips below 140 (136 bpm, delta < 15 bpm so no significant_change AI spam)
    #    while Mode 2 is open: MUST keep mode='mode2' priority (30s), same episode_id, same chat_id,
    #    NO duplicate episode and NO extra AI call!
    clock.advance(seconds=30)
    r_follow = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=2)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 136,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:wesc:follow136", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_follow.status_code == 201
    d_follow = r_follow.json()["monitoring_directive"]
    assert d_follow["mode"] == "mode2"
    assert d_follow["hr_upload_cadence_seconds"] == 30
    assert d_follow["active_episode_id"] == first_ep_id
    assert d_follow["active_emergency_chat_id"] == first_chat_id
    assert mock_calls["count"] == 1  # No duplicate Athena call on minor sub-threshold fluctuation!


def test_part2_repeated_spike_after_normalization_yes_continues_same_workout(s4c_env):
    """Part 2 (Repeated YES):
    1. Non-critical spike (122 bpm) -> YES -> WorkoutSession ('ws_rep_yes_01') active, 0 AI calls.
    2. Ongoing elevated workout HR (124, 128 bpm) stays silent (0 new episodes, 0 AI calls).
    3. Pulse normalizes (>= 2 consecutive valid readings within personalized resting bounds: 74, 72 bpm).
    4. ~1.5h later (within 3h workout window), new independent non-critical spike (125 bpm):
       Backend opens PENDING_CONFIRMATION (0 AI calls, NO Emergency Chat, canonical wc_<ep2>,
       preserving active session_id='ws_rep_yes_01').
    5. User answers YES: closes confirmation (0 AI calls, 0 Emergency Chats), continues the EXACT
       same WorkoutSession (unchanged session_id & activity_confirmed_at, 1 total session in DB),
       directive returns workout 60s, and subsequent workout HR does NOT re-trigger confirmation.
    """
    from app.models.model_report import ModelReport
    from app.models.workout_session import WorkoutSession

    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]
    Session = s4c_env["Session"]

    # Anchor virtual clock 2h in the past so +95m stays <= wall clock
    clock._now = datetime.now(timezone.utc) - timedelta(hours=2)

    # 1. Initial resting + non-critical spike (122 bpm > max_pessimum 118, < critical 140)
    r1 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=35)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 70,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:repyes:rest0", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 122,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:repyes:spike1", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r1.status_code == 201
    assert mock_calls["count"] == 0
    wc1 = r1.json()["monitoring_directive"]["workout_confirmation"]
    assert wc1 is not None and wc1["status"] == "pending"

    r_yes1 = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc1["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc1["request_id"],
            "session_id": "ws_rep_yes_01",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes1.status_code == 200
    assert mock_calls["count"] == 0
    assert r_yes1.json()["monitoring_directive"]["mode"] == "workout"

    db = Session()
    try:
        orig_ws = db.query(WorkoutSession).filter(WorkoutSession.session_id == "ws_rep_yes_01").one()
        orig_confirmed_at = orig_ws.activity_confirmed_at
    finally:
        db.close()

    # 2. Ongoing continuous workout HR (no normalization yet) -> MUST stay silent
    for idx, hr in enumerate((124, 128, 126), start=1):
        clock.advance(minutes=15)
        r_cont = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_s4c_01",
                "measurements": [
                    {
                        "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": hr,
                        "is_simulated": False,
                        "is_historical": False,
                        "ingestion_mode": "live",
                        "phase": "workout",
                        "raw_metadata": {"idempotency_key": f"wsdk:repyes:cont_{idx}", "ingestion_mode": "live"},
                    },
                ],
            },
        )
        assert r_cont.status_code == 201
        d_cont = r_cont.json()["monitoring_directive"]
        assert d_cont["mode"] == "workout"
        assert d_cont["workout_confirmation"] is None
        assert mock_calls["count"] == 0

    # 3. Sustained normalization (>= 2 consecutive valid readings inside [48..118])
    for idx, hr in enumerate((74, 72), start=1):
        clock.advance(minutes=10)
        r_norm = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_s4c_01",
                "measurements": [
                    {
                        "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": hr,
                        "is_simulated": False,
                        "is_historical": False,
                        "ingestion_mode": "live",
                        "phase": "workout",
                        "raw_metadata": {"idempotency_key": f"wsdk:repyes:norm_{idx}", "ingestion_mode": "live"},
                    },
                ],
            },
        )
        assert r_norm.status_code == 201
        assert r_norm.json()["monitoring_directive"]["mode"] == "workout"
        assert r_norm.json()["monitoring_directive"]["workout_confirmation"] is None

    # 4. >= 90m (~1.5h) into session: NEW independent non-critical spike (125 bpm) after normalization!
    clock.advance(minutes=26)
    r_rep = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 125,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "phase": "workout",
                    "raw_metadata": {"idempotency_key": "wsdk:repyes:spike2", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_rep.status_code == 201
    assert mock_calls["count"] == 0  # 0 AI calls while awaiting repeated confirmation!
    d_rep = r_rep.json()["monitoring_directive"]
    wc2 = d_rep["workout_confirmation"]
    assert wc2 is not None
    assert wc2["status"] == "pending"
    assert wc2["request_id"] == f"wc_{d_rep['active_episode_id']}"
    assert wc2["request_id"] != wc1["request_id"]
    assert wc2["trigger_pulse"] == 125
    assert wc2["emergency_chat_id"] is None
    assert wc2["session_id"] == "ws_rep_yes_01"
    assert d_rep["active_emergency_chat_id"] is None
    assert d_rep["request_spo2"] is False

    # Verify a subsequent 30s sample while PENDING_CONFIRMATION does NOT auto-confirm it!
    clock.advance(seconds=30)
    r_wait = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=3)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "phase": "workout",
                    "raw_metadata": {"idempotency_key": "wsdk:repyes:wait30", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_wait.status_code == 201
    assert r_wait.json()["monitoring_directive"]["workout_confirmation"]["status"] == "pending"
    assert mock_calls["count"] == 0

    # 5. User answers repeated YES -> same WorkoutSession continues, 0 AI, 0 Emergency Chat!
    r_yes2 = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc2["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc2["request_id"],
            "session_id": "ws_rep_yes_01",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes2.status_code == 200
    assert mock_calls["count"] == 0
    body_yes2 = r_yes2.json()
    assert body_yes2["status"] == "closed"
    assert body_yes2["session_id"] == "ws_rep_yes_01"
    assert body_yes2["emergency_chat_id"] is None
    d_after_yes2 = body_yes2["monitoring_directive"]
    assert d_after_yes2["mode"] == "workout"
    assert d_after_yes2["hr_upload_cadence_seconds"] == 60
    assert d_after_yes2["active_session_id"] == "ws_rep_yes_01"
    assert d_after_yes2["workout_confirmation"] is None

    db = Session()
    try:
        sessions = db.query(WorkoutSession).filter(WorkoutSession.cycle_id == "cyc_s4c_01").all()
        assert len(sessions) == 1  # Strictly NO duplicate WorkoutSession!
        assert sessions[0].session_id == "ws_rep_yes_01"
        assert sessions[0].status == "active"
        assert sessions[0].activity_confirmed_at == orig_confirmed_at  # Timer NOT reset!
    finally:
        db.close()

    # 6. Immediate follow-up workout reading (+5m, 128 bpm) does NOT re-trigger confirmation!
    clock.advance(minutes=5)
    r_post = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=3)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 128,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "phase": "workout",
                    "raw_metadata": {"idempotency_key": "wsdk:repyes:post128", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_post.status_code == 201
    assert r_post.json()["monitoring_directive"]["mode"] == "workout"
    assert r_post.json()["monitoring_directive"]["workout_confirmation"] is None
    assert mock_calls["count"] == 0


def test_part2_repeated_spike_after_normalization_no_closes_workout_and_escalates_mode2(s4c_env):
    """Part 2 (Repeated NO):
    1. Active WorkoutSession ('ws_rep_no_01') with collected workout measurements.
    2. Pulse normalizes (73, 71 bpm), then a repeated non-critical spike (126 bpm) opens PENDING_CONFIRMATION (0 AI).
    3. User answers NO -> closes WorkoutSession cleanly (reason='emergency_escalation',
       physiological_end_time=None, all collected measurements preserved), opens 1 Emergency ATHENA Chat,
       executes 1 AI turn, directive transitions to mode='mode2' (30s + request_spo2=True), 0 duplicates.
    """
    from app.models.model_report import ModelReport
    from app.models.workout_session import WorkoutSession

    client: TestClient = s4c_env["client"]
    clock: _FakeClock = s4c_env["clock"]
    mock_calls = s4c_env["mock_calls"]
    Session = s4c_env["Session"]

    clock._now = datetime.now(timezone.utc) - timedelta(hours=2)

    # 1. Start WorkoutSession via initial non-critical spike + YES
    r1 = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=35)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 69,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:repno:rest0", "ingestion_mode": "live"},
                },
                {
                    "measured_at": (clock.now() - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 121,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "raw_metadata": {"idempotency_key": "wsdk:repno:spike1", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r1.status_code == 201
    wc1 = r1.json()["monitoring_directive"]["workout_confirmation"]
    assert wc1 is not None and wc1["status"] == "pending"

    r_yes1 = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc1["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": True,
            "user_message": "Да, тренируюсь",
            "idempotency_key": wc1["request_id"],
            "session_id": "ws_rep_no_01",
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_yes1.status_code == 200
    assert mock_calls["count"] == 0

    # Record workout telemetry + normalization (73, 71 bpm)
    for idx, (mins, hr) in enumerate([(20, 126), (40, 73), (50, 71)], start=1):
        clock.advance(minutes=mins)
        r_m = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_s4c_01",
                "measurements": [
                    {
                        "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": hr,
                        "is_simulated": False,
                        "is_historical": False,
                        "ingestion_mode": "live",
                        "phase": "workout",
                        "raw_metadata": {"idempotency_key": f"wsdk:repno:m_{idx}", "ingestion_mode": "live"},
                    },
                ],
            },
        )
        assert r_m.status_code == 201

    # 2. Repeated independent non-critical spike (126 bpm) -> PENDING_CONFIRMATION (0 AI)
    clock.advance(minutes=15)
    r_rep = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_s4c_01",
            "measurements": [
                {
                    "measured_at": (clock.now() - timedelta(seconds=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 126,
                    "is_simulated": False,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "phase": "workout",
                    "raw_metadata": {"idempotency_key": "wsdk:repno:spike2", "ingestion_mode": "live"},
                },
            ],
        },
    )
    assert r_rep.status_code == 201
    assert mock_calls["count"] == 0
    wc2 = r_rep.json()["monitoring_directive"]["workout_confirmation"]
    assert wc2 is not None and wc2["status"] == "pending"
    assert wc2["emergency_chat_id"] is None

    # 3. User answers NO -> WorkoutSession closes cleanly + Mode 2 Emergency Chat activates!
    r_no = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc2["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": False,
            "user_message": "Нет, не тренируюсь",
            "idempotency_key": wc2["request_id"],
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_no.status_code == 200
    body_no = r_no.json()
    assert body_no["status"] == "active"
    assert body_no["workout_context"] == "not_working_out"
    assert body_no["emergency_chat_id"] is not None
    assert mock_calls["count"] == 1

    d_no = body_no["monitoring_directive"]
    assert d_no["mode"] == "mode2"
    assert d_no["hr_upload_cadence_seconds"] == 30
    assert d_no["request_spo2"] is True
    assert d_no["active_session_id"] is None
    assert d_no["active_emergency_chat_id"] == body_no["emergency_chat_id"]
    assert d_no["workout_completion_reason"] == "emergency_escalation"

    # Idempotent duplicate NO -> 0 duplicate AI calls, same episode & chat
    r_no_dup = client.post(
        "/api/v1/vitals/mode2/workout-response",
        headers={"Idempotency-Key": wc2["request_id"]},
        json={
            "cycle_id": "cyc_s4c_01",
            "is_workout": False,
            "user_message": "Нет, не тренируюсь",
            "idempotency_key": wc2["request_id"],
            "source": "watch_sensor",
            "is_simulated": False,
        },
    )
    assert r_no_dup.status_code == 200
    assert r_no_dup.json()["idempotent_replay"] is True
    assert mock_calls["count"] == 1

    db = Session()
    try:
        ws = db.query(WorkoutSession).filter(WorkoutSession.session_id == "ws_rep_no_01").one()
        assert ws.status == "completed"
        assert ws.is_data_collection_finished is True
        assert ws.physiological_end_time is None
        meta = db.query(ModelReport).filter(ModelReport.report_id == "ws_meta_ws_rep_no_01").first()
        assert meta is not None
        assert meta.content["completion_reason"] == "emergency_escalation"
        assert meta.content["is_activity_end_time_verified"] is False
    finally:
        db.close()


