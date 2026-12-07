"""
HR-02A Backend verification suite:
- Sanitizes literal "null" active_session_id in raw_metadata while preserving valid session IDs.
- Accepts batch-level aggregated telemetry_diagnostics (sdk_raw/invalid/valid, queued/sent/acked/persisted/overflow).
- Surfaces explicit monitoring_degraded + data_gap_summary in HealthMeasurementBatchResponse,
  WatchMonitoringDirective, and encrypted raw_metadata["queue_degradation"] without HR-05 schema changes.
- Verifies idempotent 1,210-record replay returns persisted_count == 1210 with 0 duplicates in DB.
"""

from datetime import datetime, timedelta, timezone
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.database as app_db  # noqa: F401,E402 (registers AEAD ORM hooks)
from app.config import settings  # noqa: E402
from app.database import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.health_measurement import HealthMeasurement  # noqa: E402
from app.models.medical_cycle import MedicalCycle  # noqa: E402
from app.models.patient import Patient  # noqa: E402
from app.repositories.measurement_repository import HealthMeasurementRepository  # noqa: E402
from app.routers.vitals import get_server_now_provider  # noqa: E402
from app.security.auth import DeviceSession, verify_client_token  # noqa: E402


@pytest.fixture
def hr02a_client(monkeypatch):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    db = TestingSessionLocal()
    now_utc = datetime(2026, 12, 6, 15, 0, 0, tzinfo=timezone.utc)
    patient = Patient(patient_id="pat_hr02a_be")
    cycle = MedicalCycle(
        cycle_id="cyc_hr02a_be",
        patient_id="pat_hr02a_be",
        status="active",
        started_at=now_utc - timedelta(hours=2),
    )
    db.add(patient)
    db.add(cycle)
    db.commit()

    def override_get_db():
        s = TestingSessionLocal()
        try:
            yield s
        finally:
            s.close()

    def override_verify_client_token():
        return DeviceSession(
            device_id="dev_hr02a",
            patient_id="pat_hr02a_be",
            jti="jti_hr02a",
            family_id="fam_hr02a",
            scope="vitals:read vitals:write cycle:read",
            scopes=frozenset({"vitals:read", "vitals:write", "cycle:read"}),
            issued_at=now_utc - timedelta(minutes=5),
            expires_at=now_utc + timedelta(hours=2),
        )

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: now_utc)
    app.dependency_overrides[verify_client_token] = override_verify_client_token

    try:
        with TestClient(app) as client:
            yield client, TestingSessionLocal, now_utc
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_hr02a_sanitizes_literal_null_active_session_id_and_preserves_valid_session_id(hr02a_client):
    client, SessionLocal, now_utc = hr02a_client
    t1 = (now_utc - timedelta(seconds=30)).isoformat()
    t2 = (now_utc - timedelta(seconds=20)).isoformat()

    resp = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_hr02a_be",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02a_be",
                    "measured_at": t1,
                    "source": "watch_sensor",
                    "pulse": 78,
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {
                        "idempotency_key": "wsdk:hr:pat_hr02a_be:t1:78",
                        "transport_origin": "samsung_health_sensor_sdk",
                        "active_session_id": "null",
                        "command_id": "NULL",
                        "flush_cycle_id": "fc_1_1796568387398",
                    },
                },
                {
                    "cycle_id": "cyc_hr02a_be",
                    "measured_at": t2,
                    "source": "watch_sensor",
                    "pulse": 81,
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {
                        "idempotency_key": "wsdk:hr:pat_hr02a_be:t2:81",
                        "transport_origin": "samsung_health_sensor_sdk",
                        "active_session_id": "ws_valid_42",
                        "flush_cycle_id": "fc_1_1796568387398",
                    },
                },
            ],
            "telemetry_diagnostics": {
                "sdk_raw_count": 3,
                "sdk_invalid_count": 1,
                "sdk_valid_count": 2,
                "watch_queued": 2,
                "phone_sent": 2,
                "phone_acknowledged": 2,
                "overflow": 0,
                "monitoring_degraded": False,
            },
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["recorded_count"] == 2
    assert body["deduplicated_count"] == 0
    assert body["persisted_count"] == 2
    assert body["monitoring_degraded"] is False
    assert body["data_gap_summary"] is None

    with SessionLocal() as db:
        rows = HealthMeasurementRepository(db).list_by_cycle(
            "cyc_hr02a_be", limit=0
        )
        assert len(rows) == 2
        assert (
            db.query(HealthMeasurement)
            .filter(HealthMeasurement.cycle_id == "cyc_hr02a_be")
            .count()
            == 0
        )
        assert "active_session_id" not in (rows[0].raw_metadata or {})
        assert "command_id" not in (rows[0].raw_metadata or {})
        assert rows[0].raw_metadata["flush_cycle_id"] == "fc_1_1796568387398"
        assert rows[1].raw_metadata["active_session_id"] == "ws_valid_42"


def test_hr02a_surfaces_and_persists_explicit_queue_degradation_and_data_gap(hr02a_client):
    client, SessionLocal, now_utc = hr02a_client
    gap_from_ms = int((now_utc - timedelta(hours=2)).timestamp() * 1000)
    gap_to_ms = int((now_utc - timedelta(hours=1, minutes=45)).timestamp() * 1000)

    resp = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_hr02a_be",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02a_be",
                    "measured_at": (now_utc - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 76,
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {
                        "idempotency_key": "wsdk:hr:pat_hr02a_be:gap_after:76",
                        "transport_origin": "samsung_health_sensor_sdk",
                    },
                }
            ],
            "telemetry_diagnostics": {
                "sdk_raw_count": 5000,
                "sdk_invalid_count": 20,
                "sdk_valid_count": 4980,
                "overflow": 125,
                "monitoring_degraded": True,
                "queue_degradation": {
                    "monitoring_degraded": True,
                    "total_overflow_count": 125,
                    "gap_from_utc_ms": gap_from_ms,
                    "gap_to_utc_ms": gap_to_ms,
                    "reason": "watch_queue_capacity_exhausted",
                    "source": "watch_queue",
                },
            },
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["monitoring_degraded"] is True
    assert body["data_gap_summary"]["overflow_count"] == 125
    assert body["data_gap_summary"]["gap_from_utc_ms"] == gap_from_ms
    assert body["data_gap_summary"]["gap_to_utc_ms"] == gap_to_ms
    assert body["data_gap_summary"]["reason"] == "watch_queue_capacity_exhausted"
    assert body["monitoring_directive"]["monitoring_degraded"] is True
    assert body["monitoring_directive"]["data_gap_summary"]["overflow_count"] == 125

    with SessionLocal() as db:
        rows = HealthMeasurementRepository(db).list_by_cycle(
            "cyc_hr02a_be", limit=0
        )
        assert len(rows) == 1
        row = rows[0]
        assert row.raw_metadata["queue_degradation"]["monitoring_degraded"] is True
        assert row.raw_metadata["queue_degradation"]["overflow_count"] == 125
        assert row.raw_metadata["queue_degradation"]["gap_from_utc_ms"] == gap_from_ms
        assert row.raw_metadata["queue_degradation"]["gap_to_utc_ms"] == gap_to_ms


def test_hr02a_1210_record_idempotent_batch_persisted_count_zero_duplicates(hr02a_client):
    client, SessionLocal, now_utc = hr02a_client
    start = now_utc - timedelta(seconds=1220)
    measurements = [
        {
            "cycle_id": "cyc_hr02a_be",
            "measured_at": (start + timedelta(seconds=i)).isoformat(),
            "source": "watch_sensor",
            "pulse": 75 + (i % 10),
            "ingestion_mode": "scheduled_batch",
            "raw_metadata": {
                "idempotency_key": f"wsdk:hr:pat_hr02a_be:{i}:{75 + (i % 10)}",
                "transport_origin": "samsung_health_sensor_sdk",
            },
        }
        for i in range(1210)
    ]

    r1 = client.post(
        "/api/v1/vitals/batch",
        json={"cycle_id": "cyc_hr02a_be", "measurements": measurements},
    )
    assert r1.status_code == 201, r1.text
    b1 = r1.json()
    assert b1["recorded_count"] == 1210
    assert b1["deduplicated_count"] == 0
    assert b1["persisted_count"] == 1210

    # Re-posting the exact same 1,210 records is 100% deduplicated with persisted_count == 1210
    r2 = client.post(
        "/api/v1/vitals/batch",
        json={"cycle_id": "cyc_hr02a_be", "measurements": measurements},
    )
    assert r2.status_code == 200, r2.text
    b2 = r2.json()
    assert b2["recorded_count"] == 0
    assert b2["deduplicated_count"] == 1210
    assert b2["persisted_count"] == 1210

    with SessionLocal() as db:
        total = len(
            HealthMeasurementRepository(db).list_by_cycle("cyc_hr02a_be", limit=0)
        )
        assert total == 1210
        assert (
            db.query(HealthMeasurement)
            .filter(HealthMeasurement.cycle_id == "cyc_hr02a_be")
            .count()
            == 0
        )
