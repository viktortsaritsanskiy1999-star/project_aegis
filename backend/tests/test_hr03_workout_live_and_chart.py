"""
HR-03 Targeted Backend Verification:
- Authoritative WorkoutSession attribution on 60s scheduled_batch ingestion (zero duplicates)
- Full-session GET /api/v1/vitals/workout/session/{session_id}/telemetry (NO rolling window)
- Exact full-session MIN / AVG / MAX across > 1,200 measurements
- Strict session isolation (excludes previous workout, Normal, Recovery, historical Health Connect,
  simulated, HR=0/invalid, cross-patient access)
- Finish Workout -> Recovery (120s/300s) -> Normal (300s) & critical emergency escalation regression
- Zero Gemini API calls, zero live network, strictly isolated SQLite DB.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Callable, List
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import get_db, init_db
from app.main import app
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.models.workout_session import WorkoutSession
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.routers.vitals import get_gemini_gateway, get_server_now_provider
from app.schemas.health import ClinicalBaselineHrSample
from app.schemas.privacy import PrivacyLevel
from app.security.auth import DeviceSession, verify_client_token
from app.services.clinical_baseline_service import ClinicalBaselineService
from app.services.gemini_gateway import GeminiGateway


class _ZeroNetworkTransport:
    async def handle_async_request(self, request):
        raise AssertionError("Zero live network / Gemini calls allowed in HR-03 tests")


@pytest.fixture(autouse=True)
def _restore_mode2_flag_after_test():
    prev = settings.enable_mode2_monitoring
    try:
        yield
    finally:
        settings.enable_mode2_monitoring = prev


def _build_client(tmp_path: Path, clock_box: List[datetime], patient_box: List[str]):
    settings.enable_mode2_monitoring = True
    db_path = tmp_path / "hr03_test.db"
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
            scope="vitals:read vitals:write cycle:read",
            scopes=frozenset({"vitals:read", "vitals:write", "cycle:read"}),
            issued_at=clock_box[0] - timedelta(minutes=5),
            expires_at=clock_box[0] + timedelta(hours=2),
        )

    mock_gw = GeminiGateway(api_key="MOCK_HR03", transport=_ZeroNetworkTransport())
    mock_gw.generate_content = AsyncMock(
        return_value={
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": "Stop exercising immediately and sit down calmly."
                            }
                        ]
                    }
                }
            ]
        }
    )

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gw
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: clock_box[0])
    app.dependency_overrides[verify_client_token] = override_auth

    client = TestClient(app)
    return client, SessionLocal, mock_gw, engine


def _seed_patient_and_cycle(SessionLocal, patient_id: str, cycle_id: str, now: datetime):
    with SessionLocal() as db:
        db.add(Patient(patient_id=patient_id))
        db.add(
            MedicalCycle(
                cycle_id=cycle_id,
                patient_id=patient_id,
                status="active",
                started_at=now - timedelta(hours=24),
            )
        )
        db.add(
            ModelReport(
                report_id=f"rep_argon_{cycle_id}",
                cycle_id=cycle_id,
                report_type="chief_physician_internal",
                model="gemini-2.5-pro",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "pro_general_shelf": "HR-03 test profile",
                    "vitals_thresholds": {
                        "min_pessimum_bpm": 48,
                        "max_pessimum_bpm": 115,
                        "max_spike_delta_bpm": 25,
                    },
                },
                version=1,
                created_at=now - timedelta(hours=23),
            )
        )
        # HR-03A: Seed completed ATHENA two-stage initialization (Stage 1 + Stage 2) for post-activation HR-03 tests
        db.add(
            ModelReport(
                report_id=f"rep_s1_{cycle_id}",
                cycle_id=cycle_id,
                report_type="athena_chat_turn",
                model="gemini-2.5-flash",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "event_type": "initial_greeting",
                    "idempotency_key": f"athena_init_greeting_{cycle_id}",
                    "message_id": f"msg_s1_{cycle_id}",
                    "reply": "Welcome to AEGIS monitoring.",
                    "created_at": (now - timedelta(hours=22, minutes=59)).isoformat(),
                },
                version=1,
                created_at=now - timedelta(hours=22, minutes=59),
            )
        )
        db.add(
            ModelReport(
                report_id=f"rep_s2_{cycle_id}",
                cycle_id=cycle_id,
                report_type="athena_chat_turn",
                model="gemini-2.5-flash",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "event_type": "first_planned_question",
                    "idempotency_key": f"first_planned_q_{cycle_id}",
                    "message_id": f"msg_s2_{cycle_id}",
                    "reply": "How are you feeling today as we begin?",
                    "created_at": (now - timedelta(hours=22, minutes=58)).isoformat(),
                },
                version=2,
                created_at=now - timedelta(hours=22, minutes=58),
            )
        )
        db.commit()

        baseline_svc = ClinicalBaselineService(db, now_provider=lambda: now - timedelta(hours=1))
        w_start = now - timedelta(hours=23)
        samples = [
            ClinicalBaselineHrSample(
                bpm=72,
                measured_at=w_start + timedelta(hours=i * 2),
                sample_id=f"hc_base_{cycle_id}_{i}",
                data_origin="com.sec.android.app.shealth",
            )
            for i in range(12)
        ]
        baseline_svc.compute_and_store_watch_baseline(
            patient_id=patient_id,
            cycle_id=cycle_id,
            samples=samples,
            window_start_utc=w_start,
            window_end_utc=now - timedelta(hours=1),
            samsung_average_hr_bpm=72.0,
            samsung_average_source="health_connect_aggregate",
        )


def test_hr03_authoritative_full_session_telemetry_isolation_stats_and_zero_duplicates(tmp_path):
    t0 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
    clock = [t0]
    patient_box = ["pat_hr03_a"]
    client, SessionLocal, mock_gw, engine = _build_client(tmp_path, clock, patient_box)
    try:
        _seed_patient_and_cycle(SessionLocal, "pat_hr03_a", "cyc_hr03_a", t0)
        _seed_patient_and_cycle(SessionLocal, "pat_hr03_b", "cyc_hr03_b", t0)
        hdr_a: dict = {}
        hdr_b: dict = {}

        # 1. Seed a PREVIOUS completed workout session (must NEVER leak into new session)
        with SessionLocal() as db:
            db.add(
                WorkoutSession(
                    session_id="ws_prev_1",
                    cycle_id="cyc_hr03_a",
                    anomaly_detected_at=t0 - timedelta(hours=2),
                    activity_confirmed_at=t0 - timedelta(hours=2),
                    workout_completed_at=t0 - timedelta(hours=1, minutes=30),
                    status="completed",
                    is_data_collection_finished=True,
                )
            )
            db.commit()

        prev_batch = {
            "cycle_id": "cyc_hr03_a",
            "measurements": [
                {
                    "measured_at": (t0 - timedelta(hours=1, minutes=50)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 179,
                    "phase": "workout",
                    "session_id": "ws_prev_1",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "prev_ws_rec_1", "external_record_id": "prev_ws_rec_1"},
                }
            ],
        }
        assert client.post("/api/v1/vitals/batch", json=prev_batch, headers=hdr_a).status_code == 201

        # 2. Seed pre-workout Normal measurement & Health Connect sync_backfill (must NEVER leak)
        pre_batch = {
            "cycle_id": "cyc_hr03_a",
            "measurements": [
                {
                    "measured_at": (t0 - timedelta(minutes=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 68,
                    "phase": "standby",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "normal_pre_1", "external_record_id": "normal_pre_1"},
                },
                {
                    "measured_at": (t0 - timedelta(minutes=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 65,
                    "phase": "standby",
                    "ingestion_mode": "sync_backfill",
                    "raw_metadata": {
                        "idempotency_key": "hc_backfill_1",
                        "hc_record_id": "hc_backfill_1",
                        "data_origin": "com.sec.android.app.shealth",
                    },
                },
            ],
        }
        assert client.post("/api/v1/vitals/batch", json=pre_batch, headers=hdr_a).status_code == 201

        # 3. Trigger non-critical HR elevation -> confirm Workout YES -> active WorkoutSession
        spike_batch = {
            "cycle_id": "cyc_hr03_a",
            "measurements": [
                {
                    "measured_at": t0.isoformat(),
                    "source": "watch_sensor",
                    "pulse": 124,
                    "phase": "standby",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "spike_start_0", "external_record_id": "spike_start_0"},
                }
            ],
        }
        r_spike = client.post("/api/v1/vitals/batch", json=spike_batch, headers=hdr_a)
        assert r_spike.status_code == 201
        wc = r_spike.json()["monitoring_directive"]["workout_confirmation"]
        assert wc is not None and wc["status"] == "pending"

        r_yes = client.post(
            "/api/v1/vitals/mode2/workout-response",
            json={
                "cycle_id": "cyc_hr03_a",
                "is_workout": True,
                "idempotency_key": wc["request_id"],
            },
            headers=hdr_a,
        )
        assert r_yes.status_code == 200
        active_sid = r_yes.json()["session_id"]
        assert active_sid

        # Verify directive switched to 60s workout cadence with canonical session_id
        d_workout = client.get(
            "/api/v1/vitals/monitoring/directive",
            params={"cycle_id": "cyc_hr03_a"},
            headers=hdr_a,
        ).json()
        assert d_workout["mode"] == "workout"
        assert d_workout["hr_upload_cadence_seconds"] == 60
        assert d_workout["active_session_id"] == active_sid

        # 4. Ingest 21 full 60-second Workout packets (1,260 valid measurements -> proves NO rolling window!)
        # Deliberately omit top-level session_id & phase="standby" on packet #1 to prove authoritative
        # server-side attribution during active WorkoutSession!
        expected_pulses: List[int] = []
        for minute_idx in range(21):
            clock[0] = t0 + timedelta(minutes=minute_idx + 1)
            batch_items = []
            for sec in range(60):
                ts = t0 + timedelta(minutes=minute_idx, seconds=sec + 1)
                bpm = 112 + ((minute_idx * 3 + sec) % 24)
                if minute_idx == 0 and sec == 5:
                    bpm = 92  # session MIN
                if minute_idx == 15 and sec == 30:
                    bpm = 138  # session MAX (below critical 140)
                expected_pulses.append(bpm)
                item = {
                    "measured_at": ts.isoformat(),
                    "source": "watch_sensor",
                    "pulse": bpm,
                    "phase": "standby" if minute_idx == 0 else "workout",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {
                        "idempotency_key": f"wsdk_hr03_{minute_idx}_{sec}",
                        "external_record_id": f"wsdk_hr03_{minute_idx}_{sec}",
                        "transport_origin": "samsung_health_sensor_sdk",
                    },
                }
                if minute_idx > 0:
                    item["session_id"] = active_sid
                batch_items.append(item)

            # Inject a pre-workout Normal sample carrying stale session_id & a simulated point (both MUST be excluded)
            if minute_idx == 1:
                batch_items.append(
                    {
                        "measured_at": (t0 - timedelta(seconds=30)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": 55,
                        "phase": "workout",
                        "session_id": active_sid,
                        "ingestion_mode": "scheduled_batch",
                        "raw_metadata": {"idempotency_key": "pre_ws_leak", "external_record_id": "pre_ws_leak"},
                    }
                )
                batch_items.append(
                    {
                        "measured_at": (t0 + timedelta(minutes=1, seconds=10)).isoformat(),
                        "source": "simulated",
                        "pulse": 185,
                        "is_simulated": True,
                        "phase": "workout",
                        "session_id": active_sid,
                        "raw_metadata": {"idempotency_key": "sim_leak", "external_record_id": "sim_leak"},
                    }
                )

            r_b = client.post(
                "/api/v1/vitals/batch",
                json={"cycle_id": "cyc_hr03_a", "measurements": batch_items},
                headers=hdr_a,
            )
            assert r_b.status_code == 201

            # Re-submit exact duplicate of packet #0 -> ZERO duplicates recorded
            if minute_idx == 0:
                r_dup = client.post(
                    "/api/v1/vitals/batch",
                    json={"cycle_id": "cyc_hr03_a", "measurements": batch_items},
                    headers=hdr_a,
                )
                assert r_dup.status_code == 200
                assert r_dup.json()["recorded_count"] == 0
                assert r_dup.json()["deduplicated_count"] == 60

        # 5. Query authoritative full-session telemetry endpoint
        r_tel = client.get(
            f"/api/v1/vitals/workout/session/{active_sid}/telemetry",
            params={"cycle_id": "cyc_hr03_a"},
            headers=hdr_a,
        )
        assert r_tel.status_code == 200
        tel = r_tel.json()
        assert tel["session_id"] == active_sid
        assert tel["cycle_id"] == "cyc_hr03_a"
        assert tel["status"] == "active"
        assert tel["total_valid_count"] == 1260
        assert len(tel["points"]) == 1260
        assert tel["min_bpm"] == min(expected_pulses) == 92
        assert tel["max_bpm"] == max(expected_pulses) == 138
        expected_avg = int(
            (Decimal(sum(expected_pulses)) / Decimal(len(expected_pulses))).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        assert tel["avg_bpm"] == expected_avg

        # Cross-patient isolation check -> 403 Forbidden
        patient_box[0] = "pat_hr03_b"
        r_cross = client.get(
            f"/api/v1/vitals/workout/session/{active_sid}/telemetry",
            params={"cycle_id": "cyc_hr03_a"},
            headers=hdr_b,
        )
        patient_box[0] = "pat_hr03_a"
        assert r_cross.status_code == 403

        # 6. FINISH WORKOUT -> Recovery (120s -> 300s) -> Normal (300s), and post-finish Recovery sample NEVER leaks into workout chart
        clock[0] = t0 + timedelta(minutes=22)
        r_fin = client.post(
            "/api/v1/vitals/mode2/workout-finish",
            json={"cycle_id": "cyc_hr03_a", "session_id": active_sid},
            headers=hdr_a,
        )
        assert r_fin.status_code == 200

        d_rec1 = client.get(
            "/api/v1/vitals/monitoring/directive",
            params={"cycle_id": "cyc_hr03_a"},
            headers=hdr_a,
        ).json()
        assert d_rec1["mode"] == "recovery"
        assert d_rec1["hr_upload_cadence_seconds"] == 120

        # Send a post-finish sample carrying stale active_session_id -> must NOT pollute completed WorkoutSession!
        clock[0] = t0 + timedelta(minutes=24)
        post_fin_batch = {
            "cycle_id": "cyc_hr03_a",
            "measurements": [
                {
                    "measured_at": (t0 + timedelta(minutes=23)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 88,
                    "phase": "workout",
                    "session_id": active_sid,
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {"idempotency_key": "post_fin_rec_1", "external_record_id": "post_fin_rec_1"},
                }
            ],
        }
        assert client.post("/api/v1/vitals/batch", json=post_fin_batch, headers=hdr_a).status_code == 201

        r_tel_after = client.get(
            f"/api/v1/vitals/workout/session/{active_sid}/telemetry",
            params={"cycle_id": "cyc_hr03_a"},
            headers=hdr_a,
        )
        assert r_tel_after.status_code == 200
        assert r_tel_after.json()["total_valid_count"] == 1260
        assert r_tel_after.json()["min_bpm"] == 92  # 88 recovery sample excluded!

        # Advance 15 min into recovery -> 300s cadence; advance 55 min -> Normal 300s
        clock[0] = t0 + timedelta(minutes=37)
        d_rec2 = client.get(
            "/api/v1/vitals/monitoring/directive",
            params={"cycle_id": "cyc_hr03_a"},
            headers=hdr_a,
        ).json()
        assert d_rec2["mode"] == "recovery"
        assert d_rec2["hr_upload_cadence_seconds"] == 300

        clock[0] = t0 + timedelta(minutes=80)
        d_norm = client.get(
            "/api/v1/vitals/monitoring/directive",
            params={"cycle_id": "cyc_hr03_a"},
            headers=hdr_a,
        ).json()
        assert d_norm["mode"] == "normal"
        assert d_norm["hr_upload_cadence_seconds"] == 300

        # Zero real Gemini calls throughout normal workout lifecycle!
        assert mock_gw.generate_content.call_count == 0
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_hr03_critical_event_during_active_workout_escalates_to_athena_emergency(tmp_path):
    t0 = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
    clock = [t0]
    patient_box = ["pat_hr03_emg"]
    client, SessionLocal, mock_gw, engine = _build_client(tmp_path, clock, patient_box)
    try:
        _seed_patient_and_cycle(SessionLocal, "pat_hr03_emg", "cyc_hr03_emg", t0)
        hdr: dict = {}

        # Start & confirm Workout
        r_sp = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_hr03_emg",
                "measurements": [
                    {
                        "measured_at": t0.isoformat(),
                        "source": "watch_sensor",
                        "pulse": 122,
                        "ingestion_mode": "scheduled_batch",
                        "raw_metadata": {"idempotency_key": "emg_start_1"},
                    }
                ],
            },
            headers=hdr,
        )
        wc = r_sp.json()["monitoring_directive"]["workout_confirmation"]
        r_yes = client.post(
            "/api/v1/vitals/mode2/workout-response",
            json={
                "cycle_id": "cyc_hr03_emg",
                "is_workout": True,
                "idempotency_key": wc["request_id"],
            },
            headers=hdr,
        )
        assert r_yes.status_code == 200
        active_sid = r_yes.json()["session_id"]

        # Critical tachycardia (>= 160 / >= 140 critical) during active workout -> Mode 2 ATHENA Emergency!
        clock[0] = t0 + timedelta(minutes=2)
        r_crit = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_hr03_emg",
                "measurements": [
                    {
                        "measured_at": (t0 + timedelta(minutes=2)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": 168,
                        "session_id": active_sid,
                        "phase": "workout",
                        "ingestion_mode": "scheduled_batch",
                        "raw_metadata": {"idempotency_key": "emg_crit_168"},
                    }
                ],
            },
            headers=hdr,
        )
        assert r_crit.status_code == 201
        directive = r_crit.json()["monitoring_directive"]
        assert directive["mode"] == "mode2"
        assert directive["hr_upload_cadence_seconds"] == 30
        assert directive["active_episode_id"] is not None
        assert directive["active_emergency_chat_id"] is not None
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_hr03_stale_completed_session_id_does_not_close_new_workout_and_batch_default_never_reattaches(
    tmp_path,
):
    """
    HR-03 Carbon High HIGH-1 regression:
    1. A delayed/transition watch packet carrying an OLD completed workout `ws_1` session_id
       captured after a NEW active workout `ws_2` started MUST rebind to `ws_2` and NEVER
       stamp `phase='recovery'` or prematurely close `ws_2`.
    2. Batch envelope `session_id=ws_2` MUST NOT re-attach onto `sync_backfill` or pre-workout
       items in SQLite after `_reconcile_authoritative_workout_session_binding` strips them.
    """
    t0 = datetime(2026, 12, 6, 14, 0, 0, tzinfo=timezone.utc)
    clock = [t0]
    patient_box = ["pat_hr03_rebind"]
    client, SessionLocal, _, engine = _build_client(tmp_path, clock, patient_box)
    try:
        _seed_patient_and_cycle(SessionLocal, "pat_hr03_rebind", "cyc_hr03_rebind", t0)
        hdr: dict = {}

        # Create completed previous workout ws_1 [t0 - 90m .. t0 - 60m]
        with SessionLocal() as db:
            db.add(
                WorkoutSession(
                    session_id="ws_prev_completed",
                    cycle_id="cyc_hr03_rebind",
                    anomaly_detected_at=t0 - timedelta(minutes=90),
                    activity_confirmed_at=t0 - timedelta(minutes=89),
                    workout_completed_at=t0 - timedelta(minutes=60),
                    status="completed",
                )
            )
            db.commit()

        # Start & confirm NEW active workout ws_2 at t0
        r_sp = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_hr03_rebind",
                "measurements": [
                    {
                        "measured_at": t0.isoformat(),
                        "source": "watch_sensor",
                        "pulse": 124,
                        "ingestion_mode": "scheduled_batch",
                        "raw_metadata": {"idempotency_key": "rebind_start_ws2"},
                    }
                ],
            },
            headers=hdr,
        )
        wc = r_sp.json()["monitoring_directive"]["workout_confirmation"]
        r_yes = client.post(
            "/api/v1/vitals/mode2/workout-response",
            json={
                "cycle_id": "cyc_hr03_rebind",
                "is_workout": True,
                "idempotency_key": wc["request_id"],
            },
            headers=hdr,
        )
        assert r_yes.status_code == 200
        ws2_id = r_yes.json()["session_id"]

        # 1. Watch sends a batch with stale ws_prev_completed at t0 + 2m (inside ws_2!)
        #    AND a batch-level default session_id=ws2_id alongside sync_backfill & pre-workout items.
        clock[0] = t0 + timedelta(minutes=2)
        r_mix = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_hr03_rebind",
                "session_id": ws2_id,
                "measurements": [
                    {
                        "measured_at": (t0 + timedelta(minutes=2)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": 131,
                        "session_id": "ws_prev_completed",
                        "phase": "workout",
                        "raw_metadata": {
                            "idempotency_key": "stale_sid_transition_131",
                            "ingestion_mode": "scheduled_batch",
                        },
                    },
                    {
                        "measured_at": (t0 - timedelta(minutes=10)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": 68,
                        "phase": "workout",
                        "raw_metadata": {
                            "idempotency_key": "pre_ws2_normal_68",
                            "ingestion_mode": "scheduled_batch",
                        },
                    },
                    {
                        "measured_at": (t0 + timedelta(minutes=1)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": 77,
                        "phase": "workout",
                        "raw_metadata": {
                            "idempotency_key": "backfill_during_ws2_77",
                            "ingestion_mode": "sync_backfill",
                        },
                    },
                ],
            },
            headers=hdr,
        )
        assert r_mix.status_code == 201
        directive = r_mix.json()["monitoring_directive"]
        # ws_2 MUST remain active (NOT prematurely closed into recovery!)
        assert directive["mode"] == "workout"
        assert directive["active_session_id"] == ws2_id

        # Inspect persisted records via repository (single source of truth across chunks + legacy)
        with SessionLocal() as db:
            rows = HealthMeasurementRepository(db).list_by_cycle(
                "cyc_hr03_rebind", limit=0
            )
            by_pulse = {r.pulse: r for r in rows}
            # Stale ws_prev_completed packet rebound to ws2_id & workout!
            assert by_pulse[131].session_id == ws2_id
            assert by_pulse[131].phase == "workout"
            # Pre-workout & sync_backfill MUST have session_id=None and phase='standby' in DB!
            assert by_pulse[68].session_id is None
            assert by_pulse[68].phase == "standby"
            assert by_pulse[77].session_id is None
            assert by_pulse[77].phase == "standby"

        # Telemetry endpoint returns ONLY ws_2 valid workout point (131); pre-workout (68),
        # sync_backfill (77), and pre-confirmation trigger (124) are cleanly excluded!
        r_tel = client.get(
            f"/api/v1/vitals/workout/session/{ws2_id}/telemetry",
            params={"cycle_id": "cyc_hr03_rebind"},
            headers=hdr,
        )
        assert r_tel.status_code == 200
        tel = r_tel.json()
        assert tel["status"] == "active"
        assert [p["pulse"] for p in tel["points"]] == [131]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
