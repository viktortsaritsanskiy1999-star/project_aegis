"""
AEGIS S2 — Mandatory Backend Guardrails for Real Smartwatch / Health Connect Ingestion.

Verifies:
1. Mode 2 Live Staleness Guard (> 180s) blocks delayed watch measurements from opening Mode 2
   while preserving them as medically admissible for Wellness Daily.
2. ingestion_mode="sync_backfill" blocks Mode 2 even when timestamp is recent (< 180s),
   while preserving is_historical=False & is_medically_admissible=True.
3. pending_reassessment cycles never trigger live Mode 2.
4. Fresh live watch measurements (<= 180s, active cycle, ingestion_mode="live") DO trigger Mode 2
   (clinical safety unchanged), and out-of-order batches are evaluated in chronological measured_at ASC order.
5. Standalone non-vital wellness metrics (sleep, steps, activity, HRV, skin temp, resp rate, stress)
   are accepted in HealthMeasurementCreate without fabricated pulse/spo2/BP, with collision-free
   deduplication at identical timestamps, while empty or garbage payloads remain strictly 422.
6. Conflicting ingestion_mode vs is_historical combinations are rejected with 422.
7. Defense-in-depth inside Mode2VitalsMonitoringService.process_measurement rejects sync_backfill,
   historical, and stale enforce_live_freshness calls directly.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.pairing_repository import PairingRepository
from app.repositories.patient_repository import PatientRepository
from app.routers.vitals import get_gemini_gateway, get_server_now_provider
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService

TEST_JWT_SECRET = "test_s2_guardrails_jwt_secret_12345678!"
TEST_PAIRING_SECRET = "test_s2_guardrails_pairing_secret_12345678!"
TEST_ADMIN_SECRET = "test_s2_guardrails_admin_secret_12345678!"


class _CountingMockGatewayTracker:
    """Tracks offline MockTransport Gemini invocations (zero live network calls)."""

    def __init__(self) -> None:
        self.call_count = 0

    def build_gateway(self) -> GeminiGateway:
        def _handler(request: Any) -> httpx.Response:
            self.call_count += 1
            reply_text = (
                "Зафиксировано повышение пульса. Вы сейчас тренируетесь?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "ALERT", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
                '"adherence_to_plan": "UNKNOWN", "red_flags": false, "summary_for_master": "Mode 2 alert"}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [{"text": reply_text}],
                                "role": "model",
                            },
                            "finishReason": "STOP",
                        }
                    ]
                },
            )

        return GeminiGateway(
            api_key="test-s2-guardrails-offline-key",
            transport=httpx.MockTransport(_handler),
            max_retries=1,
            sleep_func=lambda _: asyncio.sleep(0),
        )


@pytest.fixture
def s2_env(monkeypatch):
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET)
    monkeypatch.setattr(settings, "pairing_secret", TEST_PAIRING_SECRET)
    monkeypatch.setattr(settings, "api_secret", TEST_ADMIN_SECRET)
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    monkeypatch.setattr(settings, "mode2_live_max_staleness_seconds", 180)

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = TestingSessionLocal()

    fixed_now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
    gateway_tracker = _CountingMockGatewayTracker()
    mock_gateway = gateway_tracker.build_gateway()

    def override_get_db():
        try:
            yield db
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gateway
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: fixed_now)

    client = TestClient(app)

    patient_id = "pat-s2-guard-01"
    cycle_id = "cyc-s2-guard-active-01"
    PatientRepository(db).create(patient_id=patient_id)
    PairingRepository(db, secret=TEST_PAIRING_SECRET).create_code(
        patient_id=patient_id,
        raw_code_override="654321",
    )
    cycle = MedicalCycle(
        cycle_id=cycle_id,
        patient_id=patient_id,
        status="active",
        started_at=fixed_now - timedelta(days=1),
    )
    db.add(cycle)
    db.commit()

    # HR-03A: Seed completed Primary Consilium + ATHENA Stage 1 & Stage 2 for active monitoring
    from app.models.model_report import ModelReport
    from app.schemas.privacy import PrivacyLevel
    t_seed = fixed_now - timedelta(hours=12)
    db.add(
        ModelReport(
            report_id="rep_s2_chief_v1",
            cycle_id=cycle_id,
            model="aegis-pro-mock",
            version=1,
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content={"vitals_thresholds": {"min_pessimum_bpm": 48, "max_pessimum_bpm": 115, "max_spike_delta_bpm": 25}},
            created_at=t_seed,
        )
    )
    db.add(
        ModelReport(
            report_id="rep_s2_stage1_v1",
            cycle_id=cycle_id,
            model="aegis-athena-mock",
            version=1,
            report_type="athena_chat_turn",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content={
                "event_type": "initial_greeting",
                "idempotency_key": f"athena_init_greeting_{cycle_id}",
                "message_id": f"msg_s1_{cycle_id}",
                "reply": "Здравствуйте! Это ATHENA.",
                "created_at": (t_seed + timedelta(minutes=1)).isoformat(),
            },
            created_at=t_seed + timedelta(minutes=1),
        )
    )
    db.add(
        ModelReport(
            report_id="rep_s2_stage2_v1",
            cycle_id=cycle_id,
            model="aegis-athena-mock",
            version=2,
            report_type="athena_chat_turn",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content={
                "event_type": "first_planned_question",
                "idempotency_key": f"first_planned_q_{cycle_id}",
                "message_id": f"msg_s2_{cycle_id}",
                "reply": "Как вы себя чувствуете сегодня?",
                "created_at": (t_seed + timedelta(minutes=2)).isoformat(),
            },
            created_at=t_seed + timedelta(minutes=2),
        )
    )
    db.commit()

    pair_resp = client.post(
        "/api/v1/auth/pair",
        json={
            "pairing_code": "654321",
            "device_name": "Galaxy S24+",
            "device_id": "dev-s24-s2-01",
            "platform": "android",
        },
    )
    assert pair_resp.status_code == 200, pair_resp.text
    headers = {"Authorization": f"Bearer {pair_resp.json()['access_token']}"}

    try:
        yield {
            "client": client,
            "db": db,
            "headers": headers,
            "patient_id": patient_id,
            "cycle_id": cycle_id,
            "now": fixed_now,
            "gateway": mock_gateway,
            "gateway_tracker": gateway_tracker,
        }
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_gemini_gateway, None)
        app.dependency_overrides.pop(get_server_now_provider, None)
        db.close()
        Base.metadata.drop_all(bind=engine)


def test_stale_measurement_over_180s_persists_without_triggering_mode2(s2_env):
    client = s2_env["client"]
    db = s2_env["db"]
    headers = s2_env["headers"]
    cycle_id = s2_env["cycle_id"]
    now = s2_env["now"]
    gateway = s2_env["gateway_tracker"]

    stale_ts = (now - timedelta(minutes=15)).isoformat()
    resp = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measured_at": stale_ts,
            "source": "watch_sensor",
            "pulse": 158,
            "is_historical": False,
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["pulse"] == 158
    assert body["is_historical"] is False

    # HR-05 Phase 2: Pulse-only watch_sensor readings are persisted losslessly in
    # telemetry_hr_chunks (synthetic negative id) and read back via HealthMeasurementRepository.
    persisted = [
        m for m in HealthMeasurementRepository(db).list_by_cycle(cycle_id=cycle_id)
        if m.id == body["id"]
    ]
    assert len(persisted) == 1
    assert persisted[0].pulse == 158
    assert persisted[0].is_medically_admissible is True

    # Strictly ZERO Mode 2 episodes and ZERO Gemini calls for delayed watch readings
    active_ep = Mode2VitalsMonitoringService(db=db).get_active_episode(cycle_id)
    assert active_ep is None
    assert gateway.call_count == 0


def test_sync_backfill_mode_blocks_mode2_even_when_timestamp_is_recent(s2_env):
    client = s2_env["client"]
    db = s2_env["db"]
    headers = s2_env["headers"]
    cycle_id = s2_env["cycle_id"]
    now = s2_env["now"]
    gateway = s2_env["gateway_tracker"]

    recent_ts = (now - timedelta(seconds=20)).isoformat()
    resp = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measurements": [
                {
                    "measured_at": recent_ts,
                    "source": "watch_sensor",
                    "pulse": 162,
                    "is_historical": False,
                    "ingestion_mode": "sync_backfill",
                    "raw_metadata": {
                        "data_origin": "com.sec.android.app.shealth",
                        "external_record_id": "hc:hr:001",
                    },
                }
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["recorded_count"] == 1

    rec = db.query(HealthMeasurement).filter_by(cycle_id=cycle_id).one()
    assert rec.is_medically_admissible is True
    assert rec.raw_metadata["ingestion_mode"] == "sync_backfill"

    active_ep = Mode2VitalsMonitoringService(db=db).get_active_episode(cycle_id)
    assert active_ep is None
    assert gateway.call_count == 0


def test_pending_reassessment_cycle_never_triggers_live_mode2(s2_env):
    client = s2_env["client"]
    db = s2_env["db"]
    headers = s2_env["headers"]
    patient_id = s2_env["patient_id"]
    now = s2_env["now"]
    gateway = s2_env["gateway_tracker"]

    neo_cycle_id = "cyc-s2-guard-neo-pending"
    db.add(
        MedicalCycle(
            cycle_id=neo_cycle_id,
            patient_id=patient_id,
            status="pending_reassessment",
            started_at=now - timedelta(minutes=5),
        )
    )
    db.commit()

    resp = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": neo_cycle_id,
            "measured_at": (now - timedelta(seconds=10)).isoformat(),
            "source": "watch_sensor",
            "pulse": 165,
            "is_historical": False,
            "ingestion_mode": "live",
        },
    )
    assert resp.status_code == 201, resp.text
    assert Mode2VitalsMonitoringService(db=db).get_active_episode(neo_cycle_id) is None
    assert gateway.call_count == 0


def test_fresh_live_measurement_still_triggers_mode2_and_batch_sorts_chronologically(s2_env):
    client = s2_env["client"]
    db = s2_env["db"]
    headers = s2_env["headers"]
    cycle_id = s2_env["cycle_id"]
    now = s2_env["now"]
    gateway = s2_env["gateway_tracker"]

    # Out-of-order fresh live batch: spike at T-10s arrives before normal resting baseline at T-60s
    resp = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measurements": [
                {
                    "measured_at": (now - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 152,
                    "spo2": 97,
                    "is_historical": False,
                    "ingestion_mode": "live",
                },
                {
                    "measured_at": (now - timedelta(seconds=60)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 68,
                    "spo2": 98,
                    "is_historical": False,
                    "ingestion_mode": "live",
                },
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["recorded_count"] == 2

    active_ep = Mode2VitalsMonitoringService(db=db).get_active_episode(cycle_id)
    assert active_ep is not None
    assert active_ep.trigger_pulse == 152
    assert gateway.call_count >= 1


def test_standalone_wellness_metrics_accepted_without_fake_vitals_and_empty_still_422(s2_env):
    client = s2_env["client"]
    db = s2_env["db"]
    headers = s2_env["headers"]
    cycle_id = s2_env["cycle_id"]
    now = s2_env["now"]
    gateway = s2_env["gateway_tracker"]

    shared_ts = (now - timedelta(hours=2)).isoformat()

    # Sleep-only + Steps-only + HRV-only at identical timestamp must all persist without colliding
    resp = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measurements": [
                {
                    "measured_at": shared_ts,
                    "source": "watch_sensor",
                    "ingestion_mode": "sync_backfill",
                    "raw_metadata": {
                        "sleep_hours": 7.5,
                        "sleep_start": (now - timedelta(hours=9, minutes=30)).isoformat(),
                        "sleep_end": shared_ts,
                        "event": "sleep_end",
                    },
                },
                {
                    "measured_at": shared_ts,
                    "source": "watch_sensor",
                    "ingestion_mode": "sync_backfill",
                    "raw_metadata": {
                        "steps": 8420,
                        "step_record_id": "hc:steps:001",
                    },
                },
                {
                    "measured_at": shared_ts,
                    "source": "watch_sensor",
                    "ingestion_mode": "sync_backfill",
                    "raw_metadata": {
                        "hrv_rmssd_ms": 48.2,
                    },
                },
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["recorded_count"] == 3
    assert resp.json()["deduplicated_count"] == 0
    assert gateway.call_count == 0

    # Re-sending identical standalone wellness records deduplicates cleanly
    resp_dup = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measurements": [
                {
                    "measured_at": shared_ts,
                    "source": "watch_sensor",
                    "ingestion_mode": "sync_backfill",
                    "raw_metadata": {
                        "steps": 8420,
                        "step_record_id": "hc:steps:001",
                    },
                },
            ],
        },
    )
    assert resp_dup.status_code == 200, resp_dup.text
    assert resp_dup.json()["deduplicated_count"] == 1

    # Empty or invalid/garbage standalone payloads MUST STILL be rejected with 422
    for invalid_meta in [None, {}, {"foo": "bar"}, {"steps": -10}, {"steps": True}, {"sleep_hours": 0}]:
        r_bad = client.post(
            "/api/v1/vitals/measurement",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measured_at": shared_ts,
                "source": "watch_sensor",
                "raw_metadata": invalid_meta,
            },
        )
        assert r_bad.status_code == 422, f"Expected 422 for raw_metadata={invalid_meta}, got {r_bad.status_code}"


def test_conflicting_ingestion_mode_and_is_historical_rejected_with_422(s2_env):
    client = s2_env["client"]
    headers = s2_env["headers"]
    cycle_id = s2_env["cycle_id"]
    now = s2_env["now"]

    # live + is_historical=True -> 422
    r1 = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measured_at": now.isoformat(),
            "source": "watch_sensor",
            "pulse": 75,
            "is_historical": True,
            "ingestion_mode": "live",
        },
    )
    assert r1.status_code == 422

    # historical + is_historical=False -> 422
    r2 = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measured_at": now.isoformat(),
            "source": "watch_sensor",
            "pulse": 75,
            "is_historical": False,
            "ingestion_mode": "historical",
        },
    )
    assert r2.status_code == 422

    # historical + omitted is_historical -> auto-normalizes is_historical=True
    r3 = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measured_at": now.isoformat(),
            "source": "watch_sensor",
            "pulse": 160,
            "ingestion_mode": "historical",
        },
    )
    assert r3.status_code == 201, r3.text
    assert r3.json()["is_historical"] is True


@pytest.mark.asyncio
async def test_mode2_service_defense_in_depth_blocks_sync_backfill_and_stale(s2_env):
    db = s2_env["db"]
    cycle_id = s2_env["cycle_id"]
    now = s2_env["now"]
    gateway = s2_env["gateway_tracker"]

    svc = Mode2VitalsMonitoringService(
        db=db,
        gateway=s2_env["gateway"],
        now_provider=lambda: now,
    )

    ep_backfill = await svc.process_measurement(
        cycle_id=cycle_id,
        pulse=160,
        measured_at=now - timedelta(seconds=10),
        source="watch_sensor",
        ingestion_mode="sync_backfill",
    )
    assert ep_backfill is None

    ep_stale = await svc.process_measurement(
        cycle_id=cycle_id,
        pulse=160,
        measured_at=now - timedelta(minutes=10),
        source="watch_sensor",
        enforce_live_freshness=True,
    )
    assert ep_stale is None
    assert gateway.call_count == 0


def test_p2_vitals_latest_ignores_standalone_wellness_and_schema_rejects_bad_sleep_and_sync_backfill_hist(s2_env):
    client = s2_env["client"]
    headers = s2_env["headers"]
    cycle_id = s2_env["cycle_id"]
    now = s2_env["now"]

    # P2-3: sync_backfill + is_historical=True -> 422
    r_bad_mode = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measured_at": (now - timedelta(minutes=5)).isoformat(),
            "source": "watch_sensor",
            "pulse": 72,
            "is_historical": True,
            "ingestion_mode": "sync_backfill",
        },
    )
    assert r_bad_mode.status_code == 422

    # P2-3: batch as_historical=True + item ingestion_mode='sync_backfill' -> 422
    r_bad_batch = client.post(
        "/api/v1/vitals/batch",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "as_historical": True,
            "measurements": [
                {
                    "measured_at": (now - timedelta(minutes=5)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 72,
                    "ingestion_mode": "sync_backfill",
                }
            ],
        },
    )
    assert r_bad_batch.status_code == 422

    # P2-3: non-ISO sleep_start/sleep_end strings rejected -> 422
    r_bad_sleep = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measured_at": (now - timedelta(minutes=5)).isoformat(),
            "source": "watch_sensor",
            "ingestion_mode": "sync_backfill",
            "raw_metadata": {"sleep_start": "not-a-date", "sleep_end": "still-not-a-date"},
        },
    )
    assert r_bad_sleep.status_code == 422

    # P2-2: standalone wellness record alone must NOT fake core vitals on GET /vitals/latest
    r_steps = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measured_at": (now - timedelta(minutes=4)).isoformat(),
            "source": "watch_sensor",
            "ingestion_mode": "sync_backfill",
            "raw_metadata": {"steps": 4500},
        },
    )
    assert r_steps.status_code == 201, r_steps.text

    r_latest_empty = client.get(f"/api/v1/vitals/latest?cycle_id={cycle_id}", headers=headers)
    assert r_latest_empty.status_code == 200
    assert r_latest_empty.json()["recency_status"] == "no_data"
    assert r_latest_empty.json()["latest_measured_at"] is None

    # Adding a real pulse measurement earlier than a newer steps record returns the pulse's timestamp
    pulse_ts = (now - timedelta(minutes=10)).isoformat()
    r_pulse = client.post(
        "/api/v1/vitals/measurement",
        headers=headers,
        json={
            "cycle_id": cycle_id,
            "measured_at": pulse_ts,
            "source": "watch_sensor",
            "pulse": 71,
            "spo2": 98,
            "ingestion_mode": "sync_backfill",
        },
    )
    assert r_pulse.status_code == 201, r_pulse.text

    r_latest = client.get(f"/api/v1/vitals/latest?cycle_id={cycle_id}", headers=headers)
    assert r_latest.status_code == 200
    assert r_latest.json()["heart_rate"] == "71 bpm"
    assert r_latest.json()["spo2"] == "98%"
    assert r_latest.json()["latest_measured_at"].startswith(pulse_ts[:19])

