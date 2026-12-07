"""
HR-02B Backend verification:
- Truthfully surfaces watch scheduler degradation (`scheduler_degraded=True`, reason,
  `can_schedule_exact_alarms`, `ignoring_battery_optimizations`, `watch_battery_pct`)
  through `HealthMeasurementBatchResponse` and `WatchMonitoringDirective` without altering
  clinical thresholds, baseline, Mode 2, or DB schema.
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

import app.database as app_db  # noqa: F401,E402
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
def hr02b_client(monkeypatch):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    db = TestingSessionLocal()
    now_utc = datetime(2026, 12, 6, 16, 0, 0, tzinfo=timezone.utc)
    db.add(Patient(patient_id="pat_hr02b_be"))
    db.add(
        MedicalCycle(
            cycle_id="cyc_hr02b_be",
            patient_id="pat_hr02b_be",
            status="active",
            started_at=now_utc - timedelta(hours=1),
        )
    )
    db.commit()

    def override_get_db():
        s = TestingSessionLocal()
        try:
            yield s
        finally:
            s.close()

    def override_auth():
        return DeviceSession(
            device_id="dev_hr02b",
            patient_id="pat_hr02b_be",
            jti="jti_hr02b",
            family_id="fam_hr02b",
            scope="vitals:read vitals:write cycle:read",
            scopes=frozenset({"vitals:read", "vitals:write", "cycle:read"}),
            issued_at=now_utc - timedelta(minutes=5),
            expires_at=now_utc + timedelta(hours=2),
        )

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: now_utc)
    app.dependency_overrides[verify_client_token] = override_auth
    try:
        with TestClient(app) as client:
            yield client, TestingSessionLocal, now_utc
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def test_hr02b_surfaces_scheduler_degradation_and_preserves_screen_off_and_battery_metadata(hr02b_client):
    client, SessionLocal, now_utc = hr02b_client
    resp = client.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_hr02b_be",
            "measurements": [
                {
                    "cycle_id": "cyc_hr02b_be",
                    "measured_at": (now_utc - timedelta(seconds=15)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 79,
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {
                        "idempotency_key": "wsdk:hr:pat_hr02b_be:s1:79",
                        "transport_origin": "samsung_health_sensor_sdk",
                        "scheduler_trigger_source": "alarm_inexact",
                        "screen_interactive_at_flush_trigger": False,
                        "watch_battery_pct": 85,
                        "flush_wakelock_held_ms": 640,
                    },
                }
            ],
            "telemetry_diagnostics": {
                "sdk_raw_count": 300,
                "sdk_invalid_count": 2,
                "sdk_valid_count": 298,
                "overflow": 0,
                "monitoring_degraded": True,
                "scheduler_degraded": True,
                "scheduler_degradation_reason": "battery_optimization_active_doze_9m_floor",
                "scheduler_diagnostics": {
                    "trigger_source": "alarm_inexact",
                    "can_schedule_exact_alarms": True,
                    "ignoring_battery_optimizations": False,
                    "screen_interactive_at_trigger": False,
                    "last_scheduler_delay_ms": 234000,
                    "scheduler_degraded": True,
                    "scheduler_degradation_reason": "battery_optimization_active_doze_9m_floor",
                    "watch_battery_pct": 85,
                },
            },
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["monitoring_degraded"] is True
    assert body["data_gap_summary"]["scheduler_degraded"] is True
    assert body["data_gap_summary"]["source"] == "watch_scheduler"
    assert body["data_gap_summary"]["reason"] == "battery_optimization_active_doze_9m_floor"
    assert body["data_gap_summary"]["ignoring_battery_optimizations"] is False
    assert body["data_gap_summary"]["watch_battery_pct"] == 85
    assert body["monitoring_directive"]["monitoring_degraded"] is True

    with SessionLocal() as db:
        rows = HealthMeasurementRepository(db).list_by_cycle(
            "cyc_hr02b_be", limit=0
        )
        assert len(rows) == 1
        row = rows[0]
        assert row.raw_metadata["screen_interactive_at_flush_trigger"] is False
        assert row.raw_metadata["watch_battery_pct"] == 85
        assert row.raw_metadata["flush_wakelock_held_ms"] == 640
