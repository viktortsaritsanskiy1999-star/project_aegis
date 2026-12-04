"""
AEGIS S3 — Background Health Connect Sync, Reconciliation, Timezone &
End-to-End Downstream Compatibility Verification (Wellness Daily, Wellness Weekly, ATHENA).

Verifies:
1. Alembic 0009 O(1) indexed deduplication (plaintext + AEAD-encrypted + blind-index key rotation).
2. POST /api/v1/vitals/sync-reconcile (DeletionChange soft-delete, UpsertionChange replace,
   S2 historical baseline preservation, strict cross-patient anti-IDOR).
3. PUT /api/v1/client/wellness/timezone (IANA validation, server-resolved active cycle isolation).
4. Zero Mode 2 triggers for Health Connect sync_backfill even with extreme pulse and recent timestamp.
5. End-to-end downstream payload & contract verification through mock GeminiGateway (0 real Gemini calls):
   - Wellness Daily (local-day attribution in Europe/Moscow, sleep stages + wake-up trigger,
     incremental steps without double-counting, exercise/activity, resting HR, BP, SpO2,
     respiratory rate, skin temperature, calories via extra_metrics, S2+S3 overlap without
     double-counting, deleted record exclusion, non-fabrication of missing metrics).
   - Athena Daily Journal (biometrics summary + Health Connect provenance in model payload).
   - Wellness Weekly (WeeklyConsiliumService Flash + Pro prompts with real Health Connect
     vitals preserved even after >120 standalone non-vital rows + Daily Journal wellness assessment).
   - ATHENA Chat (build_patient_medical_context + send_patient_message mock prompt payload).
   - Athena Weekly Plan (deleted tombstones excluded, standalone non-vital rows never fabricate
     'Базовые измерения в норме.').
"""

import json
import os
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.schemas.chat import AthenaChatRequest
from app.schemas.health import HealthDataSource, HealthMeasurementCreate, IngestionMode
from app.schemas.privacy import PrivacyLevel
from app.security.auth import DeviceSession, require_device_session, verify_client_token
from app.security.orm_encryption import (
    register_orm_encryption,
    reset_encryption_service_cache,
)
from app.security.tokens import STANDARD_DEVICE_SCOPES
from app.services.athena_chat_service import AthenaChatService
from app.services.athena_daily_journal_service import AthenaDailyJournalService
from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
from app.services.gemini_gateway import GeminiGateway
from app.services.weekly_consilium_service import (
    ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
    WeeklyConsiliumService,
)
from app.services.wellness_daily_service import (
    WELLNESS_DAILY_REPORT_TYPE,
    WellnessDailyService,
)

# Import existing mock builders so we compare Health Connect S3 against the exact verified contracts
from tests.test_weekly_consilium import (
    _build_weekly_mock_gateway,
    _seed_completed_primary_consilium,
)


def _create_isolated_db():
    fd, db_path = tempfile.mkstemp(prefix="aegis_s3_test_", suffix=".db")
    os.close(fd)
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory, db_path


def _cleanup_db(engine, db_path: str) -> None:
    try:
        engine.dispose()
    finally:
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except OSError:
                pass


def _make_session_override(patient_id: str, device_id: str = "dev_s3_s24"):
    def _override() -> DeviceSession:
        now = datetime.now(timezone.utc)
        return DeviceSession(
            patient_id=patient_id,
            device_id=device_id,
            jti=f"jti_{patient_id}",
            family_id=f"fam_{patient_id}",
            scope=" ".join(STANDARD_DEVICE_SCOPES),
            scopes=frozenset(STANDARD_DEVICE_SCOPES),
            issued_at=now,
            expires_at=now + timedelta(hours=1),
        )

    return _override


def _seed_schedule_anchor(db: Session, cycle_id: str, anchor_dt: datetime, patient_id: str = "pat_s3_downstream") -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active", created_at=anchor_dt))
    cyc = db.get(MedicalCycle, cycle_id)
    if cyc is not None and not cyc.patient_id:
        cyc.patient_id = patient_id
    db.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_anchor_v1",
            cycle_id=cycle_id,
            model="aegis-schedule-anchor",
            version=1,
            report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "anchor_timestamp_utc": anchor_dt.isoformat(),
                "source": "initial_greeting_turn",
            },
            created_at=anchor_dt,
        )
    )
    db.commit()


def _gemini_envelope(payload_obj: Any) -> Dict[str, Any]:
    text = (
        payload_obj
        if isinstance(payload_obj, str)
        else json.dumps(payload_obj, ensure_ascii=False)
    )
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": text}],
                }
            }
        ]
    }


def _seed_patient_and_cycle(
    db: Session,
    patient_id: str,
    cycle_id: str,
    created_at: datetime,
    status: str = "active",
) -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active", created_at=created_at))
    db.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status=status,
            created_at=created_at,
        )
    )
    db.commit()


def _build_realistic_health_connect_s3_batch(
    cycle_id: str,
    day_anchor_utc: datetime,
) -> List[Dict[str, Any]]:
    """
    Constructs a realistic Samsung Health -> Health Connect S3 sync_backfill batch
    for a single observation day in Europe/Moscow (UTC+3), including:
    - Resting HR, daytime HR, workout HR, nighttime HR (with authentic Galaxy Watch8 /
      Samsung Health metadata where recording_method='unknown' & hardware_origin_verified=False,
      plus one watch-verified record where hardware_origin_verified=True).
    - SpO2 (night & morning).
    - Blood Pressure.
    - Completed Sleep Session with aggregated stages (deep/rem/light/awake/awakenings) + sleep_end wake-up trigger.
    - Multiple incremental Steps buckets with distinct step_record_id.
    - Exercise / Workout session.
    - Secondary metrics: respiratory_rate, skin_temperature_c, hrv_rmssd_ms.
    - Standalone Calories via extra_metrics (active_calories_kcal, total_calories_kcal).
    - One extra record marked for DeletionChange reconciliation test.
    """
    # Day 1 window starts at day_anchor_utc (e.g., 2026-10-19T00:00:00Z)
    # Moscow time (UTC+3): 2026-10-19 03:00 MSK .. 2026-10-20 03:00 MSK
    sleep_start = day_anchor_utc + timedelta(hours=0, minutes=15)  # 03:15 MSK
    sleep_end = day_anchor_utc + timedelta(hours=7, minutes=45)  # 10:45 MSK (7.5h)

    return [
        # 1. Night HR during sleep (Samsung Health unknown metadata -> honest hardware_origin_verified=False)
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=2, minutes=0)).isoformat(),
            "source": "watch_sensor",
            "pulse": 58,
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_hr_night_1",
                "hc_record_id": "hc_rec_hr_night_1",
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "unknown",
                "device_type": "unknown",
                "hardware_origin_verified": False,
            },
        },
        # 2. Night SpO2
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=2, minutes=30)).isoformat(),
            "source": "watch_sensor",
            "spo2": 97,
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_spo2_night_1",
                "hc_record_id": "hc_rec_spo2_night_1",
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # 3. Completed Sleep Session + Sleep Stages + wake-up trigger (standalone non-vital)
        {
            "cycle_id": cycle_id,
            "measured_at": sleep_end.isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_sleep_1",
                "hc_record_id": "hc_rec_sleep_1",
                "sleep_session_id": "hc:sleep:hc_rec_sleep_1",
                "sleep_start": sleep_start.isoformat(),
                "sleep_end": sleep_end.isoformat(),
                "sleep_hours": 7.5,
                "deep_hours": 1.6,
                "rem_hours": 1.9,
                "light_hours": 3.7,
                "awake_hours": 0.3,
                "awakenings_count": 2,
                "event": "sleep_end",
                "status": "completed",
                "is_complete": True,
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # 4. Resting HR (explicitly tagged phase='resting')
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=8, minutes=10)).isoformat(),
            "source": "watch_sensor",
            "pulse": 62,
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "resting",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_rhr_1",
                "hc_record_id": "hc_rec_rhr_1",
                "context": "resting",
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "unknown",
                "device_type": "unknown",
                "hardware_origin_verified": False,
            },
        },
        # 5. Morning Blood Pressure
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=8, minutes=30)).isoformat(),
            "source": "watch_sensor",
            "systolic": 122,
            "diastolic": 78,
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "resting",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_bp_1",
                "hc_record_id": "hc_rec_bp_1",
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "active_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # 6. Incremental Steps Bucket 1 (2400 steps)
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=10, minutes=0)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_steps_1",
                "hc_record_id": "hc_rec_steps_1",
                "steps": 2400,
                "step_record_id": "hc:steps:hc_rec_steps_1",
                "steps_window_start": (day_anchor_utc + timedelta(hours=9, minutes=0)).isoformat(),
                "steps_window_end": (day_anchor_utc + timedelta(hours=10, minutes=0)).isoformat(),
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # 7. Incremental Steps Bucket 2 (3150 steps -> expected daily sum = 5550)
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=14, minutes=0)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_steps_2",
                "hc_record_id": "hc_rec_steps_2",
                "steps": 3150,
                "step_record_id": "hc:steps:hc_rec_steps_2",
                "steps_window_start": (day_anchor_utc + timedelta(hours=13, minutes=0)).isoformat(),
                "steps_window_end": (day_anchor_utc + timedelta(hours=14, minutes=0)).isoformat(),
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # 8. Exercise / Workout session (40 min brisk walking)
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=15, minutes=40)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "workout",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_exercise_1",
                "hc_record_id": "hc_rec_exercise_1",
                "workout_session_id": "hc:exercise:hc_rec_exercise_1",
                "activity_record_id": "hc:exercise:hc_rec_exercise_1",
                "workout_type": "walking",
                "workout_duration_minutes": 40,
                "activity_minutes": 40,
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "active_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # 9. Workout HR sample overlapping exercise session (context='workout')
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=15, minutes=20)).isoformat(),
            "source": "watch_sensor",
            "pulse": 124,
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "workout",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_hr_workout_1",
                "hc_record_id": "hc_rec_hr_workout_1",
                "workout_session_id": "hc:exercise:hc_rec_exercise_1",
                "context": "workout",
                "workout_type": "walking",
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "unknown",
                "device_type": "unknown",
                "hardware_origin_verified": False,
            },
        },
        # 10. Secondary watch metrics: respiratory_rate & skin_temperature_c
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=4, minutes=0)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_resp_1",
                "hc_record_id": "hc_rec_resp_1",
                "respiratory_rate": 14.5,
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=4, minutes=30)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_skin_temp_1",
                "hc_record_id": "hc_rec_skin_temp_1",
                "skin_temperature_c": 35.8,
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # 11. Standalone Active & Total Calories across multiple Health Connect intervals (220.5 + 200.0 = 420.5 kcal)
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=12, minutes=0)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_cal_1",
                "hc_record_id": "hc_rec_cal_1",
                "extra_metrics": {
                    "active_calories_kcal": {"value": 220.5, "unit": "kcal"},
                    "total_calories_kcal": {"value": 1050.0, "unit": "kcal"},
                },
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=16, minutes=0)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_cal_2",
                "hc_record_id": "hc_rec_cal_2",
                "extra_metrics": {
                    "active_calories_kcal": {"value": 200.0, "unit": "kcal"},
                    "total_calories_kcal": {"value": 1100.0, "unit": "kcal"},
                },
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # Duplicate hc_record_id calorie row (different measured_at/idempotency_key) -> must NOT double-count!
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=16, minutes=1)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_cal_2_dup",
                "hc_record_id": "hc_rec_cal_2",
                "extra_metrics": {
                    "active_calories_kcal": {"value": 200.0, "unit": "kcal"},
                },
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "automatically_recorded",
                "device_type": "watch",
                "hardware_origin_verified": True,
            },
        },
        # Calorie row WITHOUT hc_record_id (exercises m_dt_utc fallback dedup branch -> +30.0 kcal = 450.5 total)
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=17, minutes=0)).isoformat(),
            "source": "watch_sensor",
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_cal_noid",
                "extra_metrics": {
                    "active_calories_kcal": {"value": 30.0, "unit": "kcal"},
                },
                "data_origin": "com.sec.android.app.shealth",
            },
        },
        # 12. Record that will later be soft-deleted via Health Connect DeletionChange
        {
            "cycle_id": cycle_id,
            "measured_at": (day_anchor_utc + timedelta(hours=11, minutes=0)).isoformat(),
            "source": "watch_sensor",
            "pulse": 148,
            "is_simulated": False,
            "is_historical": False,
            "ingestion_mode": "sync_backfill",
            "phase": "standby",
            "raw_metadata": {
                "idempotency_key": f"idem_{cycle_id}_hc_to_delete",
                "hc_record_id": "hc_rec_to_delete",
                "data_origin": "com.sec.android.app.shealth",
                "recording_method": "unknown",
                "device_type": "unknown",
                "hardware_origin_verified": False,
            },
        },
    ]


# ==============================================================================
# TEST 1: O(1) Indexed Dedup + AEAD Encryption + Blind-Index Key Rotation
# ==============================================================================


def test_01_o1_indexed_dedup_under_aead_encryption_and_key_rotation(monkeypatch):
    engine, SessionFactory, db_path = _create_isolated_db()
    register_orm_encryption()
    key_v1 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
    bkey_h1 = "YWJjZGVmMDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODk="
    bkey_h2 = "OTg3NjU0MzIxMGZlZGNiYTk4NzY1NDMyMTBmZWRjYmE="

    monkeypatch.setattr(settings, "data_encryption_keys", f"v1:{key_v1}")
    monkeypatch.setattr(settings, "active_encryption_kid", "v1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "blind_index_keys", f"h1:{bkey_h1}")
    monkeypatch.setattr(settings, "active_blind_index_kid", "h1")
    reset_encryption_service_cache()

    try:
        db = SessionFactory()
        try:
            now_dt = datetime.now(timezone.utc) - timedelta(hours=2)
            _seed_patient_and_cycle(db, "pat_enc_s3", "cyc_enc_s3", now_dt - timedelta(days=1))
            repo = HealthMeasurementRepository(db)

            m = HealthMeasurementCreate(
                cycle_id="cyc_enc_s3",
                measured_at=now_dt,
                source=HealthDataSource.WATCH_SENSOR,
                pulse=71,
                is_simulated=False,
                is_historical=False,
                ingestion_mode=IngestionMode.SYNC_BACKFILL,
                raw_metadata={
                    "idempotency_key": "idem_enc_hc_001",
                    "hc_record_id": "hc_ext_enc_001",
                    "hardware_origin_verified": True,
                },
            )
            rec1, is_new1 = repo.ingest_single(m, cycle_id="cyc_enc_s3")
            assert is_new1 is True
            assert rec1.idempotency_key_hash is not None
            assert rec1.idempotency_key_hash.startswith("h1:")
            assert rec1.external_record_hash is not None
            assert rec1.external_record_hash.startswith("h1:")

            # Same idempotency_key -> O(1) duplicate hit (not new)
            rec2, is_new2 = repo.ingest_single(m, cycle_id="cyc_enc_s3")
            assert is_new2 is False
            assert rec2.id == rec1.id

            # Rotate blind index key h1 -> h2 (keeping h1 in blind_index_keys)
            monkeypatch.setattr(settings, "blind_index_keys", f"h1:{bkey_h1},h2:{bkey_h2}")
            monkeypatch.setattr(settings, "active_blind_index_kid", "h2")
            reset_encryption_service_cache()

            # Duplicate lookup STILL matches h1-indexed row cleanly
            rec3, is_new3 = repo.ingest_single(m, cycle_id="cyc_enc_s3")
            assert is_new3 is False
            assert rec3.id == rec1.id

            # Soft-delete reconciliation via external_record_hash ALSO matches across rotation h1 -> h2
            deleted = repo.soft_delete_by_external_record_ids("cyc_enc_s3", ["hc_ext_enc_001"])
            assert deleted == 1
            visible = repo.list_by_cycle("cyc_enc_s3")
            assert len(visible) == 0
        finally:
            db.close()
    finally:
        reset_encryption_service_cache()
        _cleanup_db(engine, db_path)


# ==============================================================================
# TEST 2: Sync-Reconcile API, Timezone API, S2 Historical Preservation & Mode 2 Zero Trigger
# ==============================================================================


def test_02_api_sync_reconcile_timezone_and_zero_mode2(monkeypatch):
    engine, SessionFactory, db_path = _create_isolated_db()
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)

    def _override_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    now_utc = datetime.now(timezone.utc)
    db_seed = SessionFactory()
    try:
        _seed_patient_and_cycle(db_seed, "pat_s3_a", "cyc_s3_a", now_utc - timedelta(days=2))
        _seed_patient_and_cycle(db_seed, "pat_s3_b", "cyc_s3_b", now_utc - timedelta(days=2))
    finally:
        db_seed.close()

    app.dependency_overrides[get_db] = _override_db
    session_override_a = _make_session_override("pat_s3_a")
    app.dependency_overrides[require_device_session] = session_override_a
    app.dependency_overrides[verify_client_token] = session_override_a

    try:
        with TestClient(app) as client:
            # 1. Valid timezone update
            tz_res = client.put(
                "/api/v1/client/wellness/timezone",
                json={"timezone": "Europe/Moscow"},
            )
            assert tz_res.status_code == 200, tz_res.text
            assert tz_res.json()["cycle_id"] == "cyc_s3_a"
            assert tz_res.json()["timezone"] == "Europe/Moscow"

            # 2. Invalid timezone -> 422
            bad_tz = client.put(
                "/api/v1/client/wellness/timezone",
                json={"timezone": "Mars/Olympus_Mons"},
            )
            assert bad_tz.status_code == 422

            # 3. Ingest S2 historical baseline + S3 sync_backfill (including extreme recent pulse 168 bpm!)
            batch_res = client.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": "cyc_s3_a",
                    "measurements": [
                        # S2 historical baseline sharing the same hc_record_id (must NEVER be soft-deleted!)
                        {
                            "measured_at": (now_utc - timedelta(minutes=4)).isoformat(),
                            "source": "watch_sensor",
                            "pulse": 68,
                            "spo2": 98,
                            "is_historical": True,
                            "ingestion_mode": "historical",
                            "phase": "historical",
                            "raw_metadata": {
                                "idempotency_key": "idem_s2_hist_shared",
                                "hc_record_id": "hc_shared_id_01",
                            },
                        },
                        # S3 sync_backfill with extreme recent pulse (168 bpm, 10 seconds ago) -> ZERO Mode 2!
                        {
                            "measured_at": (now_utc - timedelta(seconds=10)).isoformat(),
                            "source": "watch_sensor",
                            "pulse": 168,
                            "is_historical": False,
                            "ingestion_mode": "sync_backfill",
                            "phase": "standby",
                            "raw_metadata": {
                                "idempotency_key": "idem_s3_sync_shared_v1",
                                "hc_record_id": "hc_shared_id_01",
                            },
                        },
                        # S3 standalone calories record
                        {
                            "measured_at": (now_utc - timedelta(minutes=2)).isoformat(),
                            "source": "watch_sensor",
                            "is_historical": False,
                            "ingestion_mode": "sync_backfill",
                            "phase": "standby",
                            "raw_metadata": {
                                "idempotency_key": "idem_s3_cal_01",
                                "hc_record_id": "hc_cal_01",
                                "extra_metrics": {
                                    "active_calories_kcal": {"value": 310.0, "unit": "kcal"},
                                },
                            },
                        },
                    ],
                },
            )
            assert batch_res.status_code == 201, batch_res.text
            body = batch_res.json()
            assert body["recorded_count"] == 3
            assert body["deduplicated_count"] == 0

            # Confirm ZERO Mode 2 episodes were created despite 168 bpm 10 seconds ago!
            db_chk = SessionFactory()
            try:
                mode2_reports = list(
                    db_chk.scalars(
                        select(ModelReport).where(
                            ModelReport.cycle_id == "cyc_s3_a",
                            ModelReport.report_type.like("%mode2%"),
                        )
                    ).all()
                )
                assert len(mode2_reports) == 0
            finally:
                db_chk.close()

            # 4. Reconcile UpsertionChange for hc_shared_id_01 & DeletionChange for hc_cal_01
            rec_res = client.post(
                "/api/v1/vitals/sync-reconcile",
                json={
                    "cycle_id": "cyc_s3_a",
                    "deleted_record_ids": ["hc_cal_01"],
                    "replaced_record_ids": ["hc_shared_id_01"],
                },
            )
            assert rec_res.status_code == 200, rec_res.text
            assert rec_res.json()["soft_deleted_count"] == 1
            assert rec_res.json()["replaced_count"] == 1

            # Verify S2 historical record with hc_shared_id_01 is STILL intact!
            db_chk2 = SessionFactory()
            try:
                repo = HealthMeasurementRepository(db_chk2)
                hist_rows = repo.list_by_cycle("cyc_s3_a", is_historical=True)
                live_rows = repo.list_by_cycle("cyc_s3_a", is_historical=False)
                assert len(hist_rows) == 1
                assert hist_rows[0].pulse == 68
                assert len(live_rows) == 0
            finally:
                db_chk2.close()

            # 5. Re-ingest updated version of hc_shared_id_01 with new idempotency_key (UpsertionChange)
            upsert_res = client.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": "cyc_s3_a",
                    "measurements": [
                        {
                            "measured_at": (now_utc - timedelta(seconds=10)).isoformat(),
                            "source": "watch_sensor",
                            "pulse": 74,
                            "is_historical": False,
                            "ingestion_mode": "sync_backfill",
                            "phase": "standby",
                            "raw_metadata": {
                                "idempotency_key": "idem_s3_sync_shared_v2",
                                "hc_record_id": "hc_shared_id_01",
                            },
                        }
                    ],
                },
            )
            assert upsert_res.status_code == 201
            assert upsert_res.json()["recorded_count"] == 1

            # 6. Anti-IDOR: Patient B cannot reconcile Patient A's cycle
            session_override_b = _make_session_override("pat_s3_b")
            app.dependency_overrides[require_device_session] = session_override_b
            app.dependency_overrides[verify_client_token] = session_override_b
            idor_res = client.post(
                "/api/v1/vitals/sync-reconcile",
                json={
                    "cycle_id": "cyc_s3_a",
                    "deleted_record_ids": ["hc_shared_id_01"],
                },
            )
            assert idor_res.status_code in (403, 404)
    finally:
        app.dependency_overrides.clear()
        _cleanup_db(engine, db_path)


# ==============================================================================
# TEST 3: END-TO-END DOWNSTREAM CONTRACT COMPATIBILITY
#         (Health Connect S3 -> Wellness Daily -> Athena Daily Journal ->
#          Wellness Weekly -> ATHENA Chat -> Athena Weekly Plan)
#         Strictly via Mock GeminiGateway (0 real Gemini calls)
# ==============================================================================


@pytest.mark.asyncio
async def test_03_end_to_end_downstream_compatibility_wellness_daily_weekly_and_athena(monkeypatch):
    engine, SessionFactory, db_path = _create_isolated_db()
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    db = SessionFactory()

    try:
        cycle_id = "cyc_s3_downstream_01"
        # Anchor: Primary Consilium on 2026-10-18T00:00:00Z -> Day 1 = 2026-10-18..19
        # Let's seed Primary Consilium using the verified Weekly test helper
        await _seed_completed_primary_consilium(
            db,
            cycle_id=cycle_id,
            primary_date="2026-10-18",
        )
        _seed_schedule_anchor(
            db,
            cycle_id=cycle_id,
            anchor_dt=datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc),
        )

        weekly_svc = WeeklyConsiliumService(db=db)
        anchor_dt = weekly_svc.find_schedule_anchor_timestamp(cycle_id)
        assert anchor_dt is not None

        # Set patient timezone to Europe/Moscow (non-UTC)
        w_svc_setup = WellnessDailyService(
            db=db,
            now_provider=lambda: anchor_dt + timedelta(hours=25),
        )
        w_svc_setup.save_patient_timezone(
            cycle_id=cycle_id,
            timezone_name="Europe/Moscow",
            commit=True,
        )

        # Clear any synthetic vitals created by the primary helper so 100% of data is pure Health Connect S3
        db.query(HealthMeasurement).filter(HealthMeasurement.cycle_id == cycle_id).delete()
        db.commit()

        # Ingest S2 historical Baseline Auto-Fill record inside Day 1 window (must NOT double-count!)
        repo = HealthMeasurementRepository(db)
        repo.ingest_single(
            HealthMeasurementCreate(
                cycle_id=cycle_id,
                measured_at=anchor_dt + timedelta(hours=8, minutes=15),
                source=HealthDataSource.WATCH_SENSOR,
                pulse=64,
                spo2=99,
                is_historical=True,
                ingestion_mode=IngestionMode.HISTORICAL,
                phase="historical",
                raw_metadata={
                    "idempotency_key": f"idem_{cycle_id}_s2_baseline_hist",
                    "hc_record_id": "hc_s2_baseline_1",
                },
            ),
            cycle_id=cycle_id,
        )

        # Ingest realistic Health Connect S3 batch TWICE to prove zero double-counting
        s3_items = [
            HealthMeasurementCreate.model_validate(item)
            for item in _build_realistic_health_connect_s3_batch(cycle_id, anchor_dt)
        ]
        _, new_flags_1 = repo.ingest_batch(s3_items, cycle_id=cycle_id)
        assert all(new_flags_1), "All initial S3 records should insert cleanly"

        _, new_flags_2 = repo.ingest_batch(s3_items, cycle_id=cycle_id)
        assert not any(new_flags_2), "Repeated S3 sync must produce 0 duplicates"

        # Soft-delete the erroneous 148 bpm record via DeletionChange reconciliation
        deleted_n = repo.soft_delete_by_external_record_ids(cycle_id, ["hc_rec_to_delete"])
        assert deleted_n == 1

        # ------------------------------------------------------------------
        # A. WELLNESS DAILY (Mock GeminiGateway -> inspect exact model payload)
        # ------------------------------------------------------------------
        daily_recorded_calls: List[Dict[str, Any]] = []

        async def _daily_mock_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            prompt_text = body["contents"][0]["parts"][0]["text"]
            daily_recorded_calls.append({"url": request.url.path, "prompt": prompt_text})
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "internal_analysis": {
                            "summary_for_athena": (
                                "За сутки зафиксированы стабильный ночной пульс 58 bpm, "
                                "пульс в покое 62 bpm, АД 122/78 mmHg, SpO2 97%, сон 7.5 ч и 5550 шагов."
                            ),
                            "observed_trends": [
                                "Ночной сон 7.5 ч со структурой фаз (deep 1.6 ч, REM 1.9 ч).",
                                "Суммарная активность 5550 шагов и 40 мин ходьбы.",
                            ],
                            "limitations_and_gaps": [
                                "Единичные измерения АД и SpO2 требуют продолжения наблюдения."
                            ],
                            "questionable_measurements": [],
                        },
                        "user_report": {
                            "title": "Спокойный ритм и полноценный сон",
                            "summary": "Показатели сна, пульса и шагов за сутки выглядят сбалансированно.",
                            "highlights": ["Сон 7.5 ч", "5550 шагов", "Пульс в покое 62 bpm"],
                            "activity_overview": "Зафиксировано 5550 шагов и 40 минут активной ходьбы.",
                            "sleep_overview": "Продолжительность сна 7.5 ч с фазами глубокого и REM-сна.",
                            "heart_rate_overview": "Ночной пульс 58 bpm, в покое 62 bpm, на прогулке до 124 bpm.",
                            "oxygenation_overview": "Уровень SpO2 97%.",
                            "daily_takeaway": "Сохраняйте стабильный режим сна и умеренную ходьбу.",
                            "coverage_notice": "Данные синхронизированы из Health Connect.",
                        },
                    }
                ),
            )

        daily_gw = GeminiGateway(
            api_key="mock-s3-daily",
            transport=httpx.MockTransport(_daily_mock_handler),
            max_retries=1,
            sleep_func=lambda _: None,
        )
        # Run after Day 1 window completes (anchor + 25h)
        daily_svc = WellnessDailyService(
            db=db,
            gateway=daily_gw,
            now_provider=lambda: anchor_dt + timedelta(hours=25),
        )
        daily_report, _ = await daily_svc.process_wellness_for_day(
            cycle_id=cycle_id,
            calendar_week=1,
            calendar_day=1,
        )
        assert daily_report is not None
        assert len(daily_recorded_calls) == 1, "Dual Wellness Daily must invoke mock Flash once"

        # Verify deterministic factual_summary built from Health Connect S3 records
        fs = daily_report.factual_summary
        assert daily_report.window.user_timezone == "Europe/Moscow"
        assert daily_report.trigger.value == "wake_up"
        assert fs.sources_present == ["watch_sensor"]
        assert fs.has_sensor_data is True
        assert fs.has_manual_input is False
        assert fs.coverage.excluded_historical_count == 1  # S2 baseline excluded cleanly!
        # Soft-deleted 148 bpm pulse MUST NOT appear in HR stats!
        assert fs.heart_rate is not None
        assert fs.heart_rate.max_bpm == 124
        assert fs.heart_rate.min_bpm == 58
        assert fs.heart_rate.resting is not None
        assert fs.heart_rate.resting.median_bpm == 62.0
        assert fs.heart_rate.workout is not None
        assert fs.heart_rate.workout.max_bpm == 124
        # SpO2 & BP
        assert fs.spo2 is not None and fs.spo2.min_spo2 == 97
        assert fs.blood_pressure is not None
        assert fs.blood_pressure.avg_systolic == 122.0
        assert fs.blood_pressure.avg_diastolic == 78.0
        # Sleep + Sleep Stages
        assert fs.sleep is not None
        assert fs.sleep.sleep_hours == 7.5
        assert fs.sleep.phases is not None
        assert fs.sleep.phases.deep_hours == 1.6
        assert fs.sleep.phases.rem_hours == 1.9
        assert fs.sleep.phases.light_hours == 3.7
        assert fs.sleep.phases.awake_hours == 0.3
        assert fs.sleep.awakenings_count == 2
        # Incremental Steps summed accurately (2400 + 3150 = 5550) & Workout 40 min
        assert fs.activity is not None
        assert fs.activity.step_count == 5550
        assert fs.activity.activity_minutes == 40
        assert len(fs.activity.workouts) == 1
        assert fs.activity.workouts[0].workout_type == "walking"
        # Secondary metrics & Calories in extra_metrics (multi-bucket daily sum!)
        assert fs.other_metrics is not None
        assert fs.other_metrics.respiratory_rate_rpm is not None
        assert fs.other_metrics.respiratory_rate_rpm.unit == "breaths/min"
        assert fs.other_metrics.respiratory_rate_rpm.avg_value == 14.5
        assert fs.other_metrics.respiratory_rate_rpm.total_value is None  # Non-additive metric
        assert fs.other_metrics.skin_temperature_c is not None
        assert fs.other_metrics.skin_temperature_c.unit == "C"
        assert fs.other_metrics.skin_temperature_c.avg_value == 35.8
        assert fs.other_metrics.skin_temperature_c.total_value is None
        assert "active_calories_kcal" in fs.other_metrics.additional_metrics
        assert fs.other_metrics.additional_metrics["active_calories_kcal"].unit == "kcal"
        assert fs.other_metrics.additional_metrics["active_calories_kcal"].sample_count == 3
        assert fs.other_metrics.additional_metrics["active_calories_kcal"].total_value == 450.5
        assert "total_calories_kcal" in fs.other_metrics.additional_metrics
        assert fs.other_metrics.additional_metrics["total_calories_kcal"].total_value == 2150.0

        # Inspect ACTUAL prompt payload sent to Mock GeminiGateway for Wellness Daily!
        daily_prompt = daily_recorded_calls[0]["prompt"]
        assert '"user_timezone": "Europe/Moscow"' in daily_prompt
        assert '"sources_present"' in daily_prompt and '"watch_sensor"' in daily_prompt
        assert '"step_count": 5550' in daily_prompt
        assert '"sleep_hours": 7.5' in daily_prompt
        assert '"deep_hours": 1.6' in daily_prompt
        assert '"active_calories_kcal"' in daily_prompt
        assert '"total_value": 450.5' in daily_prompt
        assert '"total_value": 2150.0' in daily_prompt
        assert '"breaths/min"' in daily_prompt
        assert "148" not in daily_prompt  # Soft-deleted record MUST NOT reach Gemini!

        # ------------------------------------------------------------------
        # B. ATHENA DAILY JOURNAL (Mock GeminiGateway -> inspect biometrics + provenance)
        # ------------------------------------------------------------------
        journal_recorded_calls: List[Dict[str, Any]] = []

        async def _journal_mock_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            prompt_text = body["contents"][0]["parts"][0]["text"]
            journal_recorded_calls.append({"url": request.url.path, "prompt": prompt_text})
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "status": "NORMAL",
                        "interpretation": (
                            "Суточные данные Health Connect полны: сон 7.5 ч, 5550 шагов, "
                            "пульс 58-124 bpm, АД 122/78, SpO2 97%."
                        ),
                        "observations": ["Умеренная физическая активность без отклонений."],
                        "relevant_changes": [],
                        "contradictions": [],
                        "uncertainties": [],
                        "red_flags": False,
                    }
                ),
            )

        journal_gw = GeminiGateway(
            api_key="mock-s3-journal",
            transport=httpx.MockTransport(_journal_mock_handler),
            max_retries=1,
            sleep_func=lambda _: None,
        )
        journal_svc = AthenaDailyJournalService(
            db=db,
            gateway=journal_gw,
            now_provider=lambda: anchor_dt + timedelta(hours=25),
        )
        journal_rec, _, _ = await journal_svc.close_daily_journal(
            cycle_id=cycle_id,
            calendar_week=1,
            calendar_day=1,
            as_of=anchor_dt + timedelta(hours=25),
        )
        assert journal_rec is not None
        assert len(journal_recorded_calls) == 1
        j_prompt = journal_recorded_calls[0]["prompt"]
        # Confirm Wellness Daily link, summed steps (both activity_summary and steps_summary), core vitals, and verbatim HC provenance reach Flash!
        assert '"step_count": 5550' in j_prompt
        assert journal_rec.wellness_evidence.biometrics.steps_summary is not None
        assert journal_rec.wellness_evidence.biometrics.steps_summary.get("steps") == 5550
        assert '"hc_record_id": "hc_rec_sleep_1"' in j_prompt
        assert '"hardware_origin_verified": false' in j_prompt
        assert '"hardware_origin_verified": true' in j_prompt
        assert '"ingestion_mode": "sync_backfill"' in j_prompt
        assert "hc_rec_to_delete" not in j_prompt

        # ------------------------------------------------------------------
        # C. WELLNESS WEEKLY (WeeklyConsiliumService Flash + Pro mock payloads)
        #    Also inject 120 standalone non-vital rows AFTER core vitals to prove
        #    WeeklyConsiliumService never evicts core vitals!
        # ------------------------------------------------------------------
        filler_steps = [
            HealthMeasurementCreate(
                cycle_id=cycle_id,
                measured_at=anchor_dt + timedelta(days=2, minutes=i * 5),
                source=HealthDataSource.WATCH_SENSOR,
                is_simulated=False,
                is_historical=False,
                ingestion_mode=IngestionMode.SYNC_BACKFILL,
                phase="standby",
                raw_metadata={
                    "idempotency_key": f"idem_{cycle_id}_filler_steps_{i}",
                    "hc_record_id": f"hc_filler_steps_{i}",
                    "steps": 50,
                    "step_record_id": f"hc:steps:filler_{i}",
                },
            )
            for i in range(125)
        ]
        repo.ingest_batch(filler_steps, cycle_id=cycle_id)

        weekly_recorded_calls: List[Dict[str, Any]] = []
        weekly_gw = _build_weekly_mock_gateway(weekly_recorded_calls)
        weekly_runner = WeeklyConsiliumService(
            db=db,
            gateway=weekly_gw,
            now_provider=lambda: anchor_dt + timedelta(days=8),
        )
        weekly_res = await weekly_runner.run_weekly_consilium(
            cycle_id=cycle_id,
            sprint_id="sprint_w1",
            report_date="2026-10-25",
        )
        assert weekly_res is not None
        assert len(weekly_recorded_calls) == 2  # Flash + Pro

        flash_weekly_prompt = weekly_recorded_calls[0]["prompt"]
        pro_weekly_prompt = weekly_recorded_calls[1]["prompt"]
        # Core vitals from Health Connect MUST survive >125 standalone step rows!
        assert "122/78" in flash_weekly_prompt
        assert "124 bpm" in flash_weekly_prompt or "62 bpm" in flash_weekly_prompt
        assert "97%" in flash_weekly_prompt
        # Day 1 Wellness Daily + Daily Journal evidence MUST reach BOTH Weekly Flash and Weekly Pro!
        assert "5550" in flash_weekly_prompt
        assert "5550" in pro_weekly_prompt
        assert "7.5" in flash_weekly_prompt

        # ------------------------------------------------------------------
        # D. ATHENA CHAT (build_patient_medical_context + send_patient_message mock payload)
        # ------------------------------------------------------------------
        athena_recorded_calls: List[Dict[str, Any]] = []

        async def _athena_mock_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            athena_recorded_calls.append(body)
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    "По данным Health Connect за сутки ваш пульс в покое 62 bpm, сон 7.5 ч и 5550 шагов — динамика спокойная."
                ),
            )

        athena_gw = GeminiGateway(
            api_key="mock-s3-athena",
            transport=httpx.MockTransport(_athena_mock_handler),
            max_retries=1,
            sleep_func=lambda _: None,
        )
        athena_svc = AthenaChatService(
            db=db,
            gateway=athena_gw,
            now_provider=lambda: anchor_dt + timedelta(hours=26),
        )
        medical_ctx = athena_svc.build_patient_medical_context(
            cycle_id=cycle_id,
            as_of=anchor_dt + timedelta(hours=26),
        )
        assert "Europe/Moscow" in medical_ctx
        assert "7.5" in medical_ctx
        assert "5550" in medical_ctx
        assert "122/78" in medical_ctx or "122.0/78.0" in medical_ctx
        assert "97" in medical_ctx

        chat_res = await athena_svc.handle_turn(
            patient_id="pat_s3_downstream",
            cycle_id=cycle_id,
            request=AthenaChatRequest(
                message="Как выглядят мои вчерашние показатели сна и шагов с часов?",
                idempotency_key=f"idem_athena_s3_{uuid.uuid4().hex[:8]}",
            ),
        )
        assert chat_res is not None
        assert len(athena_recorded_calls) == 1
        athena_sys_instr = json.dumps(athena_recorded_calls[0], ensure_ascii=False)
        assert "5550" in athena_sys_instr
        assert "7.5" in athena_sys_instr
        assert "Europe/Moscow" in athena_sys_instr

        # ------------------------------------------------------------------
        # E. ATHENA WEEKLY PLAN (no tombstone leakage, no false normal on standalone rows)
        # ------------------------------------------------------------------
        plan_svc = AthenaWeeklyPlanService(db=db)
        obj_summary = plan_svc._gather_objective_measurements(cycle_id)
        assert "148" not in obj_summary  # Deleted tombstone excluded!
        assert "min 58, max 124 bpm" in obj_summary
        assert "122/78" in obj_summary
        assert "Сатурация SpO2: 99%" in obj_summary  # Latest real baseline/watch SpO2 preserved
    finally:
        db.close()
        _cleanup_db(engine, db_path)


# ==============================================================================
# TEST 4: Missing / Incomplete Health Connect Metrics Never Fabricated
# ==============================================================================


@pytest.mark.asyncio
async def test_04_incomplete_health_connect_data_never_fabricates_missing_metrics():
    engine, SessionFactory, db_path = _create_isolated_db()
    db = SessionFactory()
    try:
        cycle_id = "cyc_s3_partial_01"
        await _seed_completed_primary_consilium(
            db,
            cycle_id=cycle_id,
            primary_date="2026-10-18",
        )
        _seed_schedule_anchor(
            db,
            cycle_id=cycle_id,
            anchor_dt=datetime(2026, 10, 18, 0, 0, 0, tzinfo=timezone.utc),
        )
        weekly_svc = WeeklyConsiliumService(db=db)
        anchor_dt = weekly_svc.find_schedule_anchor_timestamp(cycle_id)
        assert anchor_dt is not None

        # Clear any synthetic vitals created by the primary helper so ONLY standalone steps exist
        db.query(HealthMeasurement).filter(HealthMeasurement.cycle_id == cycle_id).delete()
        db.commit()

        # Ingest ONLY standalone steps (NO pulse, NO SpO2, NO BP, NO sleep, NO calories)
        repo = HealthMeasurementRepository(db)
        repo.ingest_single(
            HealthMeasurementCreate(
                cycle_id=cycle_id,
                measured_at=anchor_dt + timedelta(hours=10),
                source=HealthDataSource.WATCH_SENSOR,
                is_simulated=False,
                is_historical=False,
                ingestion_mode=IngestionMode.SYNC_BACKFILL,
                phase="standby",
                raw_metadata={
                    "idempotency_key": f"idem_{cycle_id}_steps_only",
                    "hc_record_id": "hc_steps_only_1",
                    "steps": 1800,
                    "step_record_id": "hc:steps:only_1",
                },
            ),
            cycle_id=cycle_id,
        )

        # AthenaWeeklyPlanService MUST NOT say "Базовые измерения в норме."
        plan_svc = AthenaWeeklyPlanService(db=db)
        obj_summary = plan_svc._gather_objective_measurements(cycle_id)
        assert "Базовые измерения в норме" not in obj_summary
        gaps = plan_svc._gather_identified_gaps(cycle_id, obj_summary)
        assert any("пульс" in g.lower() for g in gaps)

        # WellnessDailyService deterministic summary MUST keep HR/SpO2/BP/Sleep as None
        recorded: List[str] = []

        async def _mock_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            recorded.append(body["contents"][0]["parts"][0]["text"])
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "internal_analysis": {
                            "summary_for_athena": "Зафиксированы только шаги (1800); пульс, АД, SpO2 и сон отсутствуют.",
                            "observed_trends": [],
                            "limitations_and_gaps": ["Отсутствуют пульс, SpO2, АД и сон."],
                            "questionable_measurements": [],
                        },
                        "user_report": {
                            "title": "Частичные данные активности",
                            "summary": "Зафиксировано 1800 шагов; остальные показатели за сутки отсутствуют.",
                            "highlights": ["1800 шагов"],
                            "activity_overview": "Зафиксировано 1800 шагов за сутки.",
                            "sleep_overview": "Данные сна за сутки не поступали.",
                            "heart_rate_overview": "Данные пульса за сутки не поступали.",
                            "oxygenation_overview": "Данные SpO2 за сутки не поступали.",
                            "daily_takeaway": "Продолжите синхронизацию часов для более полной картины.",
                            "coverage_notice": "Данные пульса, SpO2 и сна не поступали.",
                        },
                    }
                ),
            )

        gw = GeminiGateway(
            api_key="mock-s3-partial",
            transport=httpx.MockTransport(_mock_handler),
            max_retries=1,
            sleep_func=lambda _: None,
        )
        svc = WellnessDailyService(
            db=db,
            gateway=gw,
            now_provider=lambda: anchor_dt + timedelta(hours=25),
        )
        report, _ = await svc.process_wellness_for_day(
            cycle_id=cycle_id,
            calendar_week=1,
            calendar_day=1,
        )
        assert report is not None
        fs = report.factual_summary
        assert fs.heart_rate is None
        assert fs.spo2 is None
        assert fs.blood_pressure is None
        assert fs.sleep is None
        assert fs.activity is not None and fs.activity.step_count == 1800
        assert len(recorded) == 1
    finally:
        db.close()
        _cleanup_db(engine, db_path)
