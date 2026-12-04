from datetime import datetime, timedelta, timezone

import pytest

from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.schemas.health import HealthDataSource, HealthMeasurementCreate, IngestionMode
from app.services.wellness_daily_service import WellnessDailyService


def test_s4b_cross_source_dedup_sensor_sdk_and_health_connect_zero_double_count(db_session):
    """
    Verifies S4-B Requirement 5:
    1. Exact same physical HR and SpO2 measurement arriving via Samsung Health Sensor SDK
       (millisecond precision) and Health Connect (whole-second rounded, <= 2s drift) is
       deduplicated cleanly with zero double-counting in DB or Wellness Daily.
    2. Distinct measurements (> 2s apart or different values) are preserved cleanly.
    3. `diagnostic_rmssd_ms` with `diagnostic_rmssd_clinical_validated=False` is preserved
       in `raw_metadata` without falsely populating clinical `hrv_rmssd_ms` in Wellness Daily.
    """
    now = datetime(2026, 12, 4, 16, 10, 0, tzinfo=timezone.utc)
    patient = Patient(patient_id="pat_s4b_dedup")
    cycle = MedicalCycle(
        cycle_id="cyc_s4b_dedup",
        patient_id="pat_s4b_dedup",
        status="active",
        created_at=now - timedelta(hours=30),
    )
    db_session.add_all([patient, cycle])
    db_session.commit()

    repo = HealthMeasurementRepository(db_session)

    # 1. Live HR arrives first from Samsung Health Sensor SDK (millisecond timestamp)
    sdk_hr = HealthMeasurementCreate(
        cycle_id="cyc_s4b_dedup",
        measured_at=now + timedelta(milliseconds=420),
        source=HealthDataSource.WATCH_SENSOR,
        pulse=73,
        is_simulated=False,
        is_historical=False,
        ingestion_mode=IngestionMode.LIVE,
        raw_metadata={
            "idempotency_key": "wsdk:hr:pat:1764864600420:73",
            "external_record_id": "wsdk:hr:pat:1764864600420:73",
            "transport_origin": "samsung_health_sensor_sdk",
            "delivery_mode": "live",
            "sensor_status_code": 1,
            "sensor_quality": "valid",
            "ibi_ms_list": [812, 804],
            "ibi_valid_count": 2,
            "diagnostic_rmssd_ms": 79.8,
            "diagnostic_rmssd_unit": "ms",
            "diagnostic_rmssd_clinical_validated": False,
        },
    )
    rec1, is_new1 = repo.ingest_single(sdk_hr, cycle_id="cyc_s4b_dedup")
    assert is_new1 is True

    # 2. Same physical HR later syncs via Health Connect (rounded to whole second, different idempotency_key)
    hc_hr_dup = HealthMeasurementCreate(
        cycle_id="cyc_s4b_dedup",
        measured_at=now,
        source=HealthDataSource.WATCH_SENSOR,
        pulse=73,
        is_simulated=False,
        is_historical=False,
        ingestion_mode=IngestionMode.SYNC_BACKFILL,
        raw_metadata={
            "idempotency_key": "hc:hr:uid_abc:1764864600000",
            "external_record_id": "hc:hr:uid_abc:1764864600000",
            "hc_record_id": "uid_abc",
            "transport_origin": "health_connect",
        },
    )
    rec2, is_new2 = repo.ingest_single(hc_hr_dup, cycle_id="cyc_s4b_dedup")
    assert is_new2 is False
    assert rec2.id == rec1.id

    # 3. SpO2 arrives via Health Connect first (16:11:08.000Z), then same reading arrives via Sensor SDK (16:11:08.610Z)
    spo2_t = now + timedelta(seconds=68)
    hc_spo2_first = HealthMeasurementCreate(
        cycle_id="cyc_s4b_dedup",
        measured_at=spo2_t,
        source=HealthDataSource.WATCH_SENSOR,
        pulse=None,
        spo2=99,
        is_simulated=False,
        is_historical=False,
        ingestion_mode=IngestionMode.SYNC_BACKFILL,
        raw_metadata={
            "idempotency_key": "hc:spo2:uid_spo2:1764864668000",
            "hc_record_id": "uid_spo2",
        },
    )
    sp1, sp_new1 = repo.ingest_single(hc_spo2_first, cycle_id="cyc_s4b_dedup")
    assert sp_new1 is True

    sdk_spo2_dup = HealthMeasurementCreate(
        cycle_id="cyc_s4b_dedup",
        measured_at=spo2_t + timedelta(milliseconds=610),
        source=HealthDataSource.WATCH_SENSOR,
        pulse=None,
        spo2=99,
        is_simulated=False,
        is_historical=False,
        ingestion_mode=IngestionMode.LIVE,
        raw_metadata={
            "idempotency_key": "wsdk:spo2:pat:1764864668610:99",
            "external_record_id": "wsdk:spo2:pat:1764864668610:99",
            "transport_origin": "samsung_health_sensor_sdk",
            "sensor_status_code": 2,
            "accuracy_flag": 0,
            "heart_rate_during_spo2_bpm": 69,
        },
    )
    sp2, sp_new2 = repo.ingest_single(sdk_spo2_dup, cycle_id="cyc_s4b_dedup")
    assert sp_new2 is False
    assert sp2.id == sp1.id

    # 4. Distinct HR sample 10 seconds later is NOT deduplicated
    sdk_hr_2 = HealthMeasurementCreate(
        cycle_id="cyc_s4b_dedup",
        measured_at=now + timedelta(seconds=10),
        source=HealthDataSource.WATCH_SENSOR,
        pulse=75,
        is_simulated=False,
        is_historical=False,
        ingestion_mode=IngestionMode.LIVE,
        raw_metadata={
            "idempotency_key": "wsdk:hr:pat:1764864610000:75",
            "transport_origin": "samsung_health_sensor_sdk",
        },
    )
    _, is_new_distinct = repo.ingest_single(sdk_hr_2, cycle_id="cyc_s4b_dedup")
    assert is_new_distinct is True

    # Verify exact row count = 3 (no double-counting!)
    total_rows = (
        db_session.query(HealthMeasurement)
        .filter(HealthMeasurement.cycle_id == "cyc_s4b_dedup")
        .count()
    )
    assert total_rows == 3

    # Verify Wellness Daily consumes all 3 unique rows without promoting diagnostic RMSSD to clinical hrv_rmssd_ms
    rows = (
        db_session.query(HealthMeasurement)
        .filter(HealthMeasurement.cycle_id == "cyc_s4b_dedup")
        .all()
    )
    assert len(rows) == 3
    wellness_svc = WellnessDailyService(db=db_session)
    summary = wellness_svc.build_factual_biometrics_summary(
        rows,
        window_start=now - timedelta(hours=1),
        window_end=now + timedelta(hours=1),
        user_timezone="UTC",
        cycle_id="cyc_s4b_dedup",
    )
    assert summary.heart_rate is not None
    assert summary.heart_rate.sample_count == 2  # 73, 75 — NOT 4!
    assert summary.spo2 is not None
    assert summary.spo2.sample_count == 1  # 99 — NOT 2!
    # Non-validated diagnostic RMSSD must NOT silently appear as clinical hrv_rmssd_ms
    assert summary.other_metrics is None or summary.other_metrics.hrv_rmssd_ms is None
