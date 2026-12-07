"""
HR-05 Phase 2 — Lossless Telemetry Storage Acceptance & Regression Suite.

Covers all 12 Owner Acceptance Criteria on strictly isolated SQLite databases
(zero access to protected vaults, zero Gemini API calls, zero live network):
  1. 100% lossless round-trip of BPM, microsecond/ms timestamps, IBI, sensor_status,
     quality_flags, RMSSD, full provenance, external/idempotency IDs, workout/session/phase,
     ingestion_mode, and arbitrary custom/nested/absent metadata.
  2. Zero plaintext min/max/avg BPM columns and zero plaintext PHI leakage in raw DB/WAL bytes.
  3. Single source of truth: live operational watch HR stored ONLY in `telemetry_hr_chunks`;
     HR-04 13 virtual shelves, manual BP, SpO2, historical baseline, and simulated rows stay
     in `health_measurements` without double-counting.
  4. Per-measurement idempotency across exact replay, partially overlapping batches,
     shifted batch boundaries (5x60s vs 1x300s), cross-timestamp 409 conflicts, and
     +/-2s cross-pipeline dedup with Health Connect / Samsung Health Data SDK.
  5. Late/out-of-order/backfill chunks and mixed-session batches preserve chronological
     ordering and exact session filtering.
  6. Patient/cycle/session isolation + AEAD AAD transplant rejection across patient,
     cycle, and chunk_uuid.
  7. Fail-closed decoding on bitflip ciphertext corruption, truncated magic, unknown
     codec_version, corrupted GZIP, plaintext chunk when encryption active, and missing keys.
  8. Atomic persistence & rollback on mid-batch 409 conflict (0 chunks, 0 chunk_keys)
     and HTTP 201/200/409 ACK parity.
  9. Reversible Alembic 0010 upgrade -> downgrade -> upgrade, composite range indexes,
     safe removal of 13 duplicate PK indexes + ciphertext index, preservation of UNIQUE/FK.
 10. SQLite WAL + synchronous=FULL + checkpoint_sqlite_wal + backup/restore + crash rollback.
 11. Exact functional equivalence of downstream medical consumers between legacy rows and
     chunked HR storage (Wellness Daily, Primary Consilium, Clinical Dossier, Athena Weekly
     Plan, Vitals API).
 12. Encryption inventory, verification, and k1->k2 key rotation (rekey) on `telemetry_hr_chunks`.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.database as app_db  # noqa: F401,E402
from app.config import settings  # noqa: E402
from app.database import get_db, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models.health_measurement import HealthMeasurement  # noqa: E402
from app.models.medical_cycle import MedicalCycle  # noqa: E402
from app.models.model_report import ModelReport  # noqa: E402
from app.models.patient import Patient  # noqa: E402
from app.models.telemetry_hr_chunk import TelemetryHrChunk, TelemetryHrChunkKey  # noqa: E402
from app.models.workout_session import WorkoutSession  # noqa: E402
from app.repositories.measurement_repository import (  # noqa: E402
    HealthMeasurementRepository,
    IdempotencyKeyConflictError,
)
from app.routers.vitals import get_server_now_provider  # noqa: E402
from app.schemas.health import HealthMeasurementCreate  # noqa: E402
from app.security.auth import DeviceSession, verify_client_token  # noqa: E402
from app.security.encryption import (  # noqa: E402
    BINARY_AEAD_MAGIC_V1,
    EncryptionConfigurationError,
    EncryptionDecryptionError,
    EncryptionFormatError,
)
from app.security.orm_encryption import (  # noqa: E402
    get_active_encryption_service,
    reset_encryption_service_cache,
)
from app.services.audit_trail_service import AuditTrailService  # noqa: E402
from app.services.backup_service import (  # noqa: E402
    checkpoint_sqlite_wal,
    create_sqlite_backup,
    restore_sqlite_backup,
)
from app.services.clinical_dossier_service import ClinicalDossierService  # noqa: E402
from app.services.encryption_migration_service import (  # noqa: E402
    inspect_database_encryption_state,
    run_encryption_migration,
    verify_database_fully_encrypted,
)
from app.services.primary_consilium_service import PrimaryConsiliumService  # noqa: E402
from app.services.telemetry_hr_codec import (  # noqa: E402
    CODEC_VERSION_V1,
    HrChunkSampleInput,
    PLAINTEXT_BLOB_MAGIC_V1,
    TelemetryChunkCodecError,
    build_telemetry_chunk_aad_context,
    decode_telemetry_hr_chunk,
    encode_telemetry_hr_chunk,
)
from app.services.wellness_daily_service import WellnessDailyService  # noqa: E402


def _b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _configure_encryption(
    monkeypatch: pytest.MonkeyPatch,
    *,
    aes_keys: Dict[str, str],
    active_aes: str,
    bidx_keys: Dict[str, str],
    active_bidx: str,
    require_enc: bool = True,
    allow_legacy: bool = False,
) -> None:
    monkeypatch.setattr(settings, "data_encryption_keys", json.dumps(aes_keys))
    monkeypatch.setattr(settings, "active_encryption_kid", active_aes)
    monkeypatch.setattr(settings, "blind_index_keys", json.dumps(bidx_keys))
    monkeypatch.setattr(settings, "active_blind_index_kid", active_bidx)
    monkeypatch.setattr(settings, "require_data_encryption", require_enc)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", allow_legacy)
    reset_encryption_service_cache()


def _create_isolated_db(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    init_db(engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionLocal


def _seed_patient_cycle(
    SessionLocal,
    patient_id: str,
    cycle_id: str,
    t0: datetime,
    *,
    with_completed_consilium: bool = False,
) -> None:
    with SessionLocal() as db:
        db.add(Patient(patient_id=patient_id, status="active", created_at=t0, updated_at=t0))
        db.add(
            MedicalCycle(
                cycle_id=cycle_id,
                patient_id=patient_id,
                status="active",
                started_at=t0 - timedelta(days=1),
                created_at=t0 - timedelta(days=1),
                updated_at=t0 - timedelta(days=1),
            )
        )
        if with_completed_consilium:
            db.add(
                ModelReport(
                    report_id=f"rep_m1_{cycle_id}",
                    cycle_id=cycle_id,
                    model="gemini-2.5-flash",
                    report_type="preparatory_anamnesis_m1",
                    privacy_level="internal",
                    version=1,
                    content={"status": "ready", "baseline_resting_hr": 66},
                    created_at=t0 - timedelta(hours=12),
                )
            )
            db.add(
                ModelReport(
                    report_id=f"rep_strat_{cycle_id}",
                    cycle_id=cycle_id,
                    model="gemini-2.5-pro",
                    report_type="athena_active_strategy",
                    privacy_level="internal",
                    version=1,
                    content={
                        "patient_friendly_summary": "Plan ready",
                        "clinical_strategy": "Monitor HR",
                        "daily_monitoring_targets": {
                            "resting_hr_baseline_bpm": 66,
                            "high_hr_threshold_bpm": 115,
                            "low_hr_threshold_bpm": 46,
                        },
                    },
                    created_at=t0 - timedelta(hours=11),
                )
            )
        db.commit()


def _make_alembic_cfg(db_path: Path) -> AlembicConfig:
    cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    return cfg


def _make_sample(t: datetime, pulse: int, **kwargs: Any) -> HrChunkSampleInput:
    return HrChunkSampleInput(
        measured_at=t,
        ingested_at=kwargs.get("ingested_at", t),
        pulse=pulse,
        source=kwargs.get("source", "watch_sensor"),
        phase=kwargs.get("phase", "standby"),
        note=kwargs.get("note", ""),
        raw_metadata=kwargs.get("raw_metadata"),
        session_id=kwargs.get("session_id"),
        is_deleted=kwargs.get("is_deleted", False),
    )


def test_01_lossless_roundtrip_all_fields_metadata_and_zero_plaintext_leakage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criteria 1 & 2:
    100% lossless preservation of BPM, microsecond/ms timestamps, IBIs, sensor_status,
    quality_flags, RMSSD, provenance, IDs, session/phase, ingestion_mode, custom/absent
    keys, plus ZERO plaintext min/max/avg columns and ZERO plaintext canary leakage in DB/WAL.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_01_lossless.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_lossless", "cyc_lossless", t0)

    try:
        # Schema invariant: NO plaintext min/max/avg BPM columns on telemetry_hr_chunks
        insp = inspect(engine)
        chunk_cols = {c["name"] for c in insp.get_columns("telemetry_hr_chunks")}
        for forbidden in ("min_bpm", "max_bpm", "avg_bpm", "median_bpm", "mean_bpm", "pulse"):
            assert forbidden not in chunk_cols

        with SessionLocal() as db:
            db.add(
                WorkoutSession(
                    session_id="ws_lossless_1",
                    cycle_id="cyc_lossless",
                    anomaly_detected_at=t0 - timedelta(minutes=2),
                    activity_confirmed_at=t0 - timedelta(minutes=1),
                    status="active",
                )
            )
            db.commit()

        canary_note = "CANARY_HR05_NOTE_SECRET_991"
        canary_dev = "CANARY_WATCH_GW7_SERIAL_882"
        canary_flush = "CANARY_FLUSH_CYCLE_773"

        inputs = [
            HealthMeasurementCreate(
                cycle_id="cyc_lossless",
                session_id="ws_lossless_1",
                phase="workout",
                measured_at=t0 + timedelta(milliseconds=123, microseconds=456),
                source="watch_sensor",
                pulse=128,
                note=canary_note,
                ingestion_mode="scheduled_batch",
                raw_metadata={
                    "idempotency_key": "wsdk:hr:pat_lossless:0:128",
                    "external_id": "wsdk:hr:pat_lossless:0:128",
                    "transport_origin": "samsung_health_sensor_sdk",
                    "measured_at_original_utc": "2026-12-06T10:00:00.123456Z",
                    "sdk_callback_at_utc_ms": 1796551200250,
                    "ibis_ms": [468, 471, 465],
                    "ibi_status": [0, 0, 0],
                    "sensor_status": 1,
                    "quality_flags": {"contact": True, "motion_artifact": False, "confidence": 0.98},
                    "rmssd_ms": 34.62,
                    "wear_device_id": canary_dev,
                    "flush_cycle_id": canary_flush,
                    "watch_battery_pct": 87,
                    "shared_nested_flags": {"sdk_v": 1, "tags": ["a", "b"]},
                    "optional_only_first": "present_only_in_0",
                    "explicit_none_key": None,
                },
            ),
            HealthMeasurementCreate(
                cycle_id="cyc_lossless",
                session_id="ws_lossless_1",
                phase="workout",
                measured_at=t0 + timedelta(seconds=1, milliseconds=5),
                source="watch_sensor",
                pulse=131,
                note="",
                ingestion_mode="scheduled_batch",
                raw_metadata={
                    "idempotency_key": "wsdk:hr:pat_lossless:1:131",
                    "external_id": "ext_custom_diff_from_idem_1",
                    "transport_origin": "samsung_health_sensor_sdk",
                    "sdk_callback_at_utc_ms": 1796551201250,
                    "ibis_ms": [458, 459],
                    "sensor_status": 1,
                    "quality_flags": {"contact": True, "motion_artifact": True, "confidence": 0.82},
                    "rmssd_ms": 29.15,
                    "wear_device_id": canary_dev,
                    "flush_cycle_id": canary_flush,
                    "watch_battery_pct": 87,
                    "shared_nested_flags": {"sdk_v": 1, "tags": ["a", "b"]},
                    "optional_only_second": [1, {"nested": "ok"}],
                },
            ),
            HealthMeasurementCreate(
                cycle_id="cyc_lossless",
                session_id="ws_lossless_1",
                phase="workout",
                measured_at=t0 + timedelta(seconds=2, microseconds=999000),
                source="watch_sensor",
                pulse=134,
                note="",
                raw_metadata=None,
            ),
        ]

        with SessionLocal() as db:
            repo = HealthMeasurementRepository(db)
            recs, flags, soft_del, replaced = repo.ingest_batch_with_reconcile(
                cycle_id="cyc_lossless", measurements=inputs
            )
            assert sum(1 for f in flags if f) == 3
            assert sum(1 for f in flags if not f) == 0
            assert len(recs) == 3
            assert soft_del == 0 and replaced == 0

            # Verify stored strictly in telemetry_hr_chunks (0 rows in health_measurements)
            assert db.query(HealthMeasurement).filter_by(cycle_id="cyc_lossless").count() == 0
            chunks = db.scalars(select(TelemetryHrChunk).where(TelemetryHrChunk.cycle_id == "cyc_lossless")).all()
            assert len(chunks) == 1
            assert chunks[0].is_encrypted is True
            assert chunks[0].encryption_kid == "k1"
            assert bytes(chunks[0].payload_blob).startswith(BINARY_AEAD_MAGIC_V1)
            assert chunks[0].sample_count == 3
            assert chunks[0].codec_version == CODEC_VERSION_V1

            # Verify exact bit-for-bit reconstruction via list_by_cycle
            loaded = repo.list_by_cycle("cyc_lossless", limit=0)
            assert len(loaded) == 3

            # Record 0
            assert loaded[0].pulse == 128
            assert loaded[0].measured_at == (t0 + timedelta(milliseconds=123, microseconds=456)).replace(tzinfo=None)
            assert loaded[0].session_id == "ws_lossless_1"
            assert loaded[0].phase == "workout"
            assert loaded[0].note == canary_note
            assert loaded[0].source == "watch_sensor"
            assert loaded[0].is_historical is False
            assert loaded[0].is_simulated is False
            assert loaded[0].raw_metadata == {
                "idempotency_key": "wsdk:hr:pat_lossless:0:128",
                "external_id": "wsdk:hr:pat_lossless:0:128",
                "transport_origin": "samsung_health_sensor_sdk",
                "measured_at_original_utc": "2026-12-06T10:00:00.123456Z",
                "sdk_callback_at_utc_ms": 1796551200250,
                "ibis_ms": [468, 471, 465],
                "ibi_status": [0, 0, 0],
                "sensor_status": 1,
                "quality_flags": {"contact": True, "motion_artifact": False, "confidence": 0.98},
                "rmssd_ms": 34.62,
                "wear_device_id": canary_dev,
                "flush_cycle_id": canary_flush,
                "watch_battery_pct": 87,
                "shared_nested_flags": {"sdk_v": 1, "tags": ["a", "b"]},
                "optional_only_first": "present_only_in_0",
                "explicit_none_key": None,
                "ingestion_mode": "scheduled_batch",
            }
            assert "optional_only_second" not in loaded[0].raw_metadata

            # Record 1
            assert loaded[1].pulse == 131
            assert loaded[1].measured_at == (t0 + timedelta(seconds=1, milliseconds=5)).replace(tzinfo=None)
            assert loaded[1].raw_metadata["external_id"] == "ext_custom_diff_from_idem_1"
            assert loaded[1].raw_metadata["optional_only_second"] == [1, {"nested": "ok"}]
            assert "optional_only_first" not in loaded[1].raw_metadata
            assert "explicit_none_key" not in loaded[1].raw_metadata

            # Record 2 (raw_metadata=None preserved as None)
            assert loaded[2].pulse == 134
            assert loaded[2].measured_at == (t0 + timedelta(seconds=2, microseconds=999000)).replace(tzinfo=None)
            assert loaded[2].raw_metadata is None

            # Carbon MEDIUM-1 guard: mutating shared mutable dict/list in sample 0 MUST NOT alias sample 1
            loaded[0].raw_metadata["shared_nested_flags"]["tags"].append("mutated_in_0")
            loaded[0].raw_metadata["shared_nested_flags"]["sdk_v"] = 999
            assert loaded[1].raw_metadata["shared_nested_flags"] == {"sdk_v": 1, "tags": ["a", "b"]}

        # Raw disk + WAL forensic scan: zero plaintext canary bytes anywhere
        engine.dispose()
        raw_bytes = db_path.read_bytes()
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                raw_bytes += sidecar.read_bytes()
        for canary in (
            canary_note.encode(),
            canary_dev.encode(),
            canary_flush.encode(),
            b"wsdk:hr:pat_lossless:0:128",
            b"34.62",
            b"present_only_in_0",
        ):
            assert canary not in raw_bytes
    finally:
        engine.dispose()


def test_02_single_source_of_truth_and_non_hr_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criterion 3:
    Live operational watch HR goes ONLY to telemetry_hr_chunks; HR-04 virtual shelves,
    manual BP, SpO2, historical baseline, and simulated rows stay in health_measurements.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_02_ssot.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 11, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_ssot", "cyc_ssot", t0)

    try:
        with SessionLocal() as db:
            repo = HealthMeasurementRepository(db)
            batch = [
                # 1. Live watch HR -> chunk
                HealthMeasurementCreate(
                    cycle_id="cyc_ssot",
                    measured_at=t0,
                    source="watch_sensor",
                    pulse=74,
                    raw_metadata={"idempotency_key": "ssot:watch_hr:1", "transport_origin": "samsung_health_sensor_sdk"},
                ),
                # 2. Watch SpO2 -> health_measurements
                HealthMeasurementCreate(
                    cycle_id="cyc_ssot",
                    measured_at=t0 + timedelta(seconds=5),
                    source="watch_sensor",
                    spo2=98,
                    raw_metadata={"idempotency_key": "ssot:watch_spo2:1"},
                ),
                # 3. Manual BP -> health_measurements
                HealthMeasurementCreate(
                    cycle_id="cyc_ssot",
                    measured_at=t0 + timedelta(seconds=10),
                    source="manual_input",
                    systolic=122,
                    diastolic=78,
                    pulse=71,
                ),
                # 4. HR-04 Samsung Health Data SDK virtual shelf -> health_measurements
                HealthMeasurementCreate(
                    cycle_id="cyc_ssot",
                    measured_at=t0 + timedelta(seconds=15),
                    source="watch_sensor",
                    raw_metadata={
                        "idempotency_key": "ssot:shds:sleep:1",
                        "transport_origin": "samsung_health_data_sdk",
                        "canonical_metric": "sleep",
                        "sleep_hours": 7.5,
                        "steps": 8200,
                    },
                ),
                # 5. Historical watch HR baseline -> health_measurements
                HealthMeasurementCreate(
                    cycle_id="cyc_ssot",
                    measured_at=t0 - timedelta(hours=6),
                    source="watch_sensor",
                    pulse=62,
                    is_historical=True,
                    raw_metadata={"idempotency_key": "ssot:hist:1"},
                ),
                # 6. Simulated watch HR -> health_measurements
                HealthMeasurementCreate(
                    cycle_id="cyc_ssot",
                    measured_at=t0 + timedelta(seconds=20),
                    source="watch_sensor",
                    pulse=145,
                    is_simulated=True,
                    raw_metadata={"idempotency_key": "ssot:sim:1"},
                ),
            ]
            recs, flags, _, _ = repo.ingest_batch_with_reconcile(
                cycle_id="cyc_ssot", measurements=batch
            )
            assert sum(1 for f in flags if f) == 6
            assert len(recs) == 6

            # Single source of truth counts
            assert db.query(TelemetryHrChunk).filter_by(cycle_id="cyc_ssot").count() == 1
            assert db.query(HealthMeasurement).filter_by(cycle_id="cyc_ssot").count() == 5

            # Unified genuine live query (is_historical=False, is_simulated=False)
            live_genuine = repo.list_by_cycle(
                "cyc_ssot", is_historical=False, is_simulated=False, limit=0
            )
            assert len(live_genuine) == 4
            assert sum(1 for r in live_genuine if r.source == "watch_sensor" and r.pulse == 74) == 1

            # Unified full query returns all 6 with zero double-counting
            all_rows = repo.list_by_cycle("cyc_ssot", limit=0)
            assert len(all_rows) == 6
    finally:
        engine.dispose()


def test_03_idempotency_replay_overlap_shifted_boundaries_conflict_and_cross_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criterion 4:
    - Exact 300-sample batch replay
    - Partially overlapping batches [0..299] + [250..349]
    - Shifted packet boundaries (5x60s chunks then 1x300s replay)
    - Cross-timestamp idempotency_key conflict -> IdempotencyKeyConflictError
    - Cross-pipeline +/-2s dedup between chunked Sensor SDK and Health Connect/SHDS
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_03_idempotency.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_idem", "cyc_idem", t0)

    try:
        with SessionLocal() as db:
            repo = HealthMeasurementRepository(db)

            # A) 5 x 60s chunks (300 samples total)
            all_300 = [
                HealthMeasurementCreate(
                    cycle_id="cyc_idem",
                    measured_at=t0 + timedelta(seconds=i),
                    source="watch_sensor",
                    pulse=70 + (i % 15),
                    ingestion_mode="scheduled_batch",
                    raw_metadata={
                        "idempotency_key": f"wsdk:hr:pat_idem:{i}:{70 + (i % 15)}",
                        "transport_origin": "samsung_health_sensor_sdk",
                    },
                )
                for i in range(300)
            ]
            for start_idx in range(0, 300, 60):
                _, flags, _, _ = repo.ingest_batch_with_reconcile(
                    cycle_id="cyc_idem",
                    measurements=all_300[start_idx : start_idx + 60],
                )
                assert sum(1 for f in flags if f) == 60
                assert sum(1 for f in flags if not f) == 0
            assert db.query(TelemetryHrChunk).filter_by(cycle_id="cyc_idem").count() == 5

            # B) Shifted batch boundary replay: 1 x 300s covering exact same 300 samples
            _, flags_shift, _, _ = repo.ingest_batch_with_reconcile(
                cycle_id="cyc_idem", measurements=all_300
            )
            assert sum(1 for f in flags_shift if f) == 0
            assert sum(1 for f in flags_shift if not f) == 300
            assert db.query(TelemetryHrChunk).filter_by(cycle_id="cyc_idem").count() == 5

            # C) Partial overlap: [250..349] -> 50 deduped, 50 new
            overlap_batch = all_300[250:300] + [
                HealthMeasurementCreate(
                    cycle_id="cyc_idem",
                    measured_at=t0 + timedelta(seconds=i),
                    source="watch_sensor",
                    pulse=70 + (i % 15),
                    ingestion_mode="scheduled_batch",
                    raw_metadata={
                        "idempotency_key": f"wsdk:hr:pat_idem:{i}:{70 + (i % 15)}",
                        "transport_origin": "samsung_health_sensor_sdk",
                    },
                )
                for i in range(300, 350)
            ]
            _, flags_ov, _, _ = repo.ingest_batch_with_reconcile(
                cycle_id="cyc_idem", measurements=overlap_batch
            )
            assert sum(1 for f in flags_ov if f) == 50
            assert sum(1 for f in flags_ov if not f) == 50
            assert len(repo.list_by_cycle("cyc_idem", limit=0)) == 350

            # D) Cross-timestamp idempotency_key conflict (different pulse & timestamp)
            with pytest.raises(IdempotencyKeyConflictError):
                repo.ingest_single(
                    cycle_id="cyc_idem",
                    m=HealthMeasurementCreate(
                        cycle_id="cyc_idem",
                        measured_at=t0 + timedelta(hours=3),
                        source="watch_sensor",
                        pulse=140,
                        raw_metadata={
                            "idempotency_key": "wsdk:hr:pat_idem:10:80",
                            "transport_origin": "samsung_health_sensor_sdk",
                        },
                    ),
                )

            # E) Cross-pipeline +/-2s dedup: Health Connect record 1s away with same BPM (pulse=70 at t0)
            hc_dup = HealthMeasurementCreate(
                cycle_id="cyc_idem",
                measured_at=t0 + timedelta(seconds=1),
                source="watch_sensor",
                pulse=70,  # matches sample 0 (pulse=70 at t0, 1s delta <= 2s)
                raw_metadata={
                    "idempotency_key": "hc:hr:pat_idem:t0_plus_1:70",
                    "transport_origin": "health_connect",
                },
            )
            _, flags_hc, _, _ = repo.ingest_batch_with_reconcile(
                cycle_id="cyc_idem", measurements=[hc_dup]
            )
            assert sum(1 for f in flags_hc if f) == 0
            assert sum(1 for f in flags_hc if not f) == 1
            assert db.query(HealthMeasurement).filter_by(cycle_id="cyc_idem").count() == 0
    finally:
        engine.dispose()


def test_04_late_out_of_order_backfill_and_mixed_session_batches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criterion 5:
    Out-of-order/late backfill chunks and mixed-session batches preserve chronological
    UTC sorting, exact bounded limit=N tail selection, and strict session filtering.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_04_ordering.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 13, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_ord", "cyc_ord", t0)

    try:
        with SessionLocal() as db:
            db.add(
                WorkoutSession(
                    session_id="ws_mix_1",
                    cycle_id="cyc_ord",
                    anomaly_detected_at=t0 + timedelta(minutes=5),
                    activity_confirmed_at=t0 + timedelta(minutes=6),
                    status="active",
                )
            )
            db.commit()

            repo = HealthMeasurementRepository(db)
            # 1. Newer batch arrives FIRST (T+10m .. T+10m+9s)
            newer = [
                HealthMeasurementCreate(
                    cycle_id="cyc_ord",
                    measured_at=t0 + timedelta(minutes=10, seconds=i),
                    source="watch_sensor",
                    pulse=80 + i,
                    raw_metadata={"idempotency_key": f"ord:new:{i}"},
                )
                for i in range(10)
            ]
            repo.ingest_batch_with_reconcile(cycle_id="cyc_ord", measurements=newer)

            # 2. Late backfill batch arrives SECOND (T+0m .. T+0m+9s)
            older = [
                HealthMeasurementCreate(
                    cycle_id="cyc_ord",
                    measured_at=t0 + timedelta(seconds=i),
                    source="watch_sensor",
                    pulse=60 + i,
                    ingestion_mode="sync_backfill",
                    raw_metadata={"idempotency_key": f"ord:old:{i}"},
                )
                for i in range(10)
            ]
            repo.ingest_batch_with_reconcile(cycle_id="cyc_ord", measurements=older)

            # 3. Mixed-session batch arrives THIRD (both ws_mix_1 and standby in one batch)
            mixed = [
                HealthMeasurementCreate(
                    cycle_id="cyc_ord",
                    session_id="ws_mix_1",
                    phase="workout",
                    measured_at=t0 + timedelta(minutes=6, seconds=i),
                    source="watch_sensor",
                    pulse=130 + i,
                    raw_metadata={"idempotency_key": f"ord:ws:{i}"},
                )
                for i in range(5)
            ] + [
                HealthMeasurementCreate(
                    cycle_id="cyc_ord",
                    session_id=None,
                    phase="standby",
                    measured_at=t0 + timedelta(minutes=11, seconds=i),
                    source="watch_sensor",
                    pulse=95 + i,
                    raw_metadata={"idempotency_key": f"ord:tail:{i}"},
                )
                for i in range(3)
            ]
            repo.ingest_batch_with_reconcile(cycle_id="cyc_ord", measurements=mixed)

            # Full chronological order
            all_rows = repo.list_by_cycle("cyc_ord", limit=0)
            assert len(all_rows) == 28
            times = [r.measured_at for r in all_rows]
            assert times == sorted(times)

            # Bounded tail limit=5 returns exact 5 newest (2 from T+10m + 3 from T+11m)
            tail5 = repo.list_by_cycle("cyc_ord", limit=5)
            assert [r.pulse for r in tail5] == [88, 89, 95, 96, 97]

            # Strict session filtering
            ws_rows = repo.list_by_session("ws_mix_1")
            assert len(ws_rows) == 5
            assert [r.pulse for r in ws_rows] == [130, 131, 132, 133, 134]
            assert all(r.session_id == "ws_mix_1" and r.phase == "workout" for r in ws_rows)
    finally:
        engine.dispose()


def test_05_isolation_and_aead_aad_transplant_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criterion 6:
    Strict patient/cycle isolation + AEAD AAD binding rejects blob transplant across
    patient_id, cycle_id, or chunk_uuid.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_05_aad.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 14, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_A", "cyc_A", t0)
    _seed_patient_cycle(SessionLocal, "pat_B", "cyc_B", t0)

    try:
        with SessionLocal() as db:
            repo = HealthMeasurementRepository(db)
            repo.ingest_single(
                cycle_id="cyc_A",
                m=HealthMeasurementCreate(
                    cycle_id="cyc_A",
                    measured_at=t0,
                    source="watch_sensor",
                    pulse=72,
                    raw_metadata={"idempotency_key": "iso:A:1"},
                ),
            )
            repo.ingest_single(
                cycle_id="cyc_B",
                m=HealthMeasurementCreate(
                    cycle_id="cyc_B",
                    measured_at=t0,
                    source="watch_sensor",
                    pulse=88,
                    raw_metadata={"idempotency_key": "iso:B:1"},
                ),
            )
            assert [r.pulse for r in repo.list_by_cycle("cyc_A", limit=0)] == [72]
            assert [r.pulse for r in repo.list_by_cycle("cyc_B", limit=0)] == [88]

            ch_a = db.scalars(select(TelemetryHrChunk).where(TelemetryHrChunk.cycle_id == "cyc_A")).one()
            ch_b = db.scalars(select(TelemetryHrChunk).where(TelemetryHrChunk.cycle_id == "cyc_B")).one()

            # 1. Cross-patient/cycle transplant: copy A's payload_blob into B
            orig_b_blob = ch_b.payload_blob
            ch_b.payload_blob = ch_a.payload_blob
            with pytest.raises(EncryptionDecryptionError):
                decode_telemetry_hr_chunk(ch_b)
            ch_b.payload_blob = orig_b_blob

            # 2. Same cycle, tampered chunk_uuid -> AAD mismatch
            orig_uuid = ch_a.chunk_uuid
            ch_a.chunk_uuid = "tampered-chunk-uuid-999"
            with pytest.raises(EncryptionDecryptionError):
                decode_telemetry_hr_chunk(ch_a)
            ch_a.chunk_uuid = orig_uuid

            # 3. Tampered patient_id -> AAD mismatch
            orig_pid = ch_a.patient_id
            ch_a.patient_id = "pat_B"
            with pytest.raises(EncryptionDecryptionError):
                decode_telemetry_hr_chunk(ch_a)
            ch_a.patient_id = orig_pid

            # Untampered decodes cleanly
            assert decode_telemetry_hr_chunk(ch_a)[0].pulse == 72
    finally:
        engine.dispose()


def test_06_fail_closed_corruption_unknown_codec_and_key_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Acceptance Criterion 7:
    Fail-closed on bitflip corruption, invalid magic, unknown codec_version,
    corrupted GZIP, plaintext chunk under active encryption, and missing keys.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    t0 = datetime(2026, 12, 6, 15, 0, 0)
    chunk = encode_telemetry_hr_chunk(
        cycle_id="cyc_fc",
        patient_id="pat_fc",
        session_id=None,
        samples=[_make_sample(t0, 75)],
    )
    chunk.id = 1

    # 1. Bitflip in ciphertext/tag
    tampered = bytearray(chunk.payload_blob)
    tampered[-1] ^= 0xFF
    bad_ct = TelemetryHrChunk(
        id=1,
        chunk_uuid=chunk.chunk_uuid,
        patient_id=chunk.patient_id,
        cycle_id=chunk.cycle_id,
        source=chunk.source,
        codec_version=chunk.codec_version,
        sample_count=chunk.sample_count,
        start_measured_at=chunk.start_measured_at,
        end_measured_at=chunk.end_measured_at,
        ingested_at=chunk.ingested_at,
        is_encrypted=True,
        encryption_kid=chunk.encryption_kid,
        payload_blob=bytes(tampered),
    )
    with pytest.raises(EncryptionDecryptionError):
        decode_telemetry_hr_chunk(bad_ct)

    # 2. Invalid/truncated binary magic
    bad_ct.payload_blob = b"BADMAGIC"
    with pytest.raises(EncryptionFormatError):
        decode_telemetry_hr_chunk(bad_ct)

    # 3. Unknown codec_version
    bad_ver = TelemetryHrChunk(
        id=1,
        chunk_uuid=chunk.chunk_uuid,
        patient_id=chunk.patient_id,
        cycle_id=chunk.cycle_id,
        source=chunk.source,
        codec_version=99,
        sample_count=chunk.sample_count,
        start_measured_at=chunk.start_measured_at,
        end_measured_at=chunk.end_measured_at,
        ingested_at=chunk.ingested_at,
        is_encrypted=True,
        encryption_kid=chunk.encryption_kid,
        payload_blob=chunk.payload_blob,
    )
    with pytest.raises(TelemetryChunkCodecError):
        decode_telemetry_hr_chunk(bad_ver)

    # 4. Valid AEAD wrapper around corrupted GZIP payload -> TelemetryChunkCodecError
    svc = get_active_encryption_service()
    assert svc is not None
    aad_ctx = build_telemetry_chunk_aad_context(
        chunk_uuid=chunk.chunk_uuid, cycle_id=chunk.cycle_id, patient_id=chunk.patient_id
    )
    corrupt_gz_blob, kid = svc.encrypt_binary_blob(b"NOT_VALID_GZIP_BYTES", context=aad_ctx)
    bad_gz = TelemetryHrChunk(
        id=1,
        chunk_uuid=chunk.chunk_uuid,
        patient_id=chunk.patient_id,
        cycle_id=chunk.cycle_id,
        source=chunk.source,
        codec_version=CODEC_VERSION_V1,
        sample_count=1,
        start_measured_at=t0,
        end_measured_at=t0,
        ingested_at=t0,
        is_encrypted=True,
        encryption_kid=kid,
        payload_blob=corrupt_gz_blob,
    )
    with pytest.raises(TelemetryChunkCodecError):
        decode_telemetry_hr_chunk(bad_gz)

    # 5. Plaintext chunk rejected when encryption is active & allow_plaintext_legacy_read=False
    plain_chunk = TelemetryHrChunk(
        id=1,
        chunk_uuid=chunk.chunk_uuid,
        patient_id=chunk.patient_id,
        cycle_id=chunk.cycle_id,
        source=chunk.source,
        codec_version=CODEC_VERSION_V1,
        sample_count=1,
        start_measured_at=t0,
        end_measured_at=t0,
        ingested_at=t0,
        is_encrypted=False,
        encryption_kid=None,
        payload_blob=PLAINTEXT_BLOB_MAGIC_V1 + gzip.compress(b"{}"),
    )
    with pytest.raises(EncryptionFormatError):
        decode_telemetry_hr_chunk(plain_chunk)

    # 6. Missing encryption key when require_data_encryption=True -> EncryptionConfigurationError
    monkeypatch.setattr(settings, "data_encryption_keys", "")
    monkeypatch.setattr(settings, "active_encryption_kid", "")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    reset_encryption_service_cache()
    with pytest.raises(EncryptionConfigurationError):
        encode_telemetry_hr_chunk(
            cycle_id="cyc_fc",
            patient_id="pat_fc",
            session_id=None,
            samples=[_make_sample(t0, 75)],
        )


def test_07_atomic_batch_rollback_on_conflict_and_http_ack_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criterion 8:
    Mid-batch 409 conflict rolls back the entire transaction (0 chunks, 0 chunk_keys),
    and HTTP 201 / 200 / 409 ACK parity is preserved.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_07_atomic_http.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 16, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_http", "cyc_http", t0, with_completed_consilium=True)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[verify_client_token] = lambda: DeviceSession(
        device_id="dev_hr05_http",
        patient_id="pat_http",
        jti="jti_hr05_http",
        family_id="fam_hr05_http",
        scope="vitals:read vitals:write cycle:read",
        scopes=frozenset({"vitals:read", "vitals:write", "cycle:read"}),
        issued_at=t0 - timedelta(minutes=5),
        expires_at=t0 + timedelta(hours=2),
    )
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: t0 + timedelta(minutes=5))
    client = TestClient(app)

    try:
        # 1. Initial batch -> 201 Created
        r1 = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_http",
                "measurements": [
                    {
                        "cycle_id": "cyc_http",
                        "measured_at": (t0 + timedelta(seconds=i)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": 70 + (i % 5),
                        "ingestion_mode": "scheduled_batch",
                        "raw_metadata": {"idempotency_key": f"http:init:{i}"},
                    }
                    for i in range(10)
                ],
            },
        )
        assert r1.status_code == 201, r1.text
        assert r1.json()["recorded_count"] == 10
        assert r1.json()["deduplicated_count"] == 0
        assert r1.json()["persisted_count"] == 10

        # 2. Exact replay -> 200 OK
        r2 = client.post(
            "/api/v1/vitals/batch",
            json={
                "cycle_id": "cyc_http",
                "measurements": [
                    {
                        "cycle_id": "cyc_http",
                        "measured_at": (t0 + timedelta(seconds=i)).isoformat(),
                        "source": "watch_sensor",
                        "pulse": 70 + (i % 5),
                        "ingestion_mode": "scheduled_batch",
                        "raw_metadata": {"idempotency_key": f"http:init:{i}"},
                    }
                    for i in range(10)
                ],
            },
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["recorded_count"] == 0
        assert r2.json()["deduplicated_count"] == 10
        assert r2.json()["persisted_count"] == 10

        # 3. Batch with 20 NEW records + 1 conflicting idempotency_key at the end -> 409 + FULL rollback
        bad_batch = [
            {
                "cycle_id": "cyc_http",
                "measured_at": (t0 + timedelta(minutes=1, seconds=i)).isoformat(),
                "source": "watch_sensor",
                "pulse": 76,
                "ingestion_mode": "scheduled_batch",
                "raw_metadata": {"idempotency_key": f"http:should_rollback:{i}"},
            }
            for i in range(20)
        ] + [
            {
                "cycle_id": "cyc_http",
                "measured_at": (t0 + timedelta(minutes=2)).isoformat(),
                "source": "watch_sensor",
                "pulse": 149,  # conflicts with http:init:0 (pulse=70)
                "ingestion_mode": "scheduled_batch",
                "raw_metadata": {"idempotency_key": "http:init:0"},
            }
        ]
        r3 = client.post(
            "/api/v1/vitals/batch",
            json={"cycle_id": "cyc_http", "measurements": bad_batch},
        )
        assert r3.status_code == 409, r3.text

        with SessionLocal() as db:
            # Must still have ONLY the initial 1 chunk and 10 chunk_keys!
            assert db.query(TelemetryHrChunk).filter_by(cycle_id="cyc_http").count() == 1
            assert db.query(TelemetryHrChunkKey).count() == 10
            assert len(HealthMeasurementRepository(db).list_by_cycle("cyc_http", limit=0)) == 10
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_08_alembic_0010_reversible_upgrade_downgrade_and_index_cleanup(tmp_path: Path) -> None:
    """
    Acceptance Criterion 9:
    Alembic 0010 upgrades cleanly from 0009, creates chunk tables + composite indexes,
    drops 13 redundant PK indexes + ciphertext index while preserving blind_index/UNIQUE/FK,
    and downgrades cleanly back to 0009 then re-upgrades to 0010.
    """
    db_path = tmp_path / "test_08_alembic.db"
    cfg = _make_alembic_cfg(db_path)

    redundant_14 = (
        "ix_patients_patient_id",
        "ix_medical_cycles_cycle_id",
        "ix_weekly_sprints_sprint_id",
        "ix_workout_sessions_session_id",
        "ix_model_reports_report_id",
        "ix_anamnesis_drafts_draft_id",
        "ix_clinical_ai_audit_reviews_review_id",
        "ix_devices_device_id",
        "ix_pairing_codes_code_id",
        "ix_device_refresh_tokens_token_id",
        "ix_patient_google_identities_id",
        "ix_beta_access_whitelist_id",
        "ix_auth_rate_limits_bucket_key",
        "ix_beta_access_whitelist_identifier_value",
    )

    alembic_command.upgrade(cfg, "0009_measurement_dedup_and_deletion")
    conn = sqlite3.connect(str(db_path))
    try:
        idx_0009 = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "ix_patients_patient_id" in idx_0009
        assert "ix_beta_access_whitelist_identifier_value" in idx_0009
        assert "ix_beta_access_whitelist_identifier_blind_index" in idx_0009
    finally:
        conn.close()

    # Upgrade to 0010
    alembic_command.upgrade(cfg, "0010_telemetry_hr_chunks_and_indexes")
    conn = sqlite3.connect(str(db_path))
    try:
        tables_0010 = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "telemetry_hr_chunks" in tables_0010
        assert "telemetry_hr_chunk_keys" in tables_0010

        # Verify WITHOUT ROWID on telemetry_hr_chunk_keys
        ddl_keys = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='telemetry_hr_chunk_keys'"
        ).fetchone()[0]
        assert "WITHOUT ROWID" in ddl_keys.upper()

        idx_0010 = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        # New composite indexes present
        assert "ix_health_measurements_cycle_del_time" in idx_0010
        assert "ix_telemetry_hr_chunks_cycle_time" in idx_0010
        assert "ix_telemetry_hr_chunks_session_time" in idx_0010
        assert "ix_telemetry_hr_chunks_patient_cycle" in idx_0010

        # All 13 duplicate PK indexes + ciphertext index removed
        for dropped in redundant_14:
            assert dropped not in idx_0010

        # Blind index and UNIQUE constraints preserved
        assert "ix_beta_access_whitelist_identifier_blind_index" in idx_0010
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    # Downgrade back to 0009
    alembic_command.downgrade(cfg, "0009_measurement_dedup_and_deletion")
    conn = sqlite3.connect(str(db_path))
    try:
        tables_back = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "telemetry_hr_chunks" not in tables_back
        assert "telemetry_hr_chunk_keys" not in tables_back
        idx_back = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "ix_patients_patient_id" in idx_back
        assert "ix_beta_access_whitelist_identifier_value" in idx_back
        assert "ix_health_measurements_cycle_del_time" not in idx_back
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    # Re-upgrade cleanly to 0010
    alembic_command.upgrade(cfg, "0010_telemetry_hr_chunks_and_indexes")
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_08b_alembic_0010_downgrade_fail_closed_on_non_empty_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    HR-05 Phase 2 Final Acceptance Clarification #1:
    Alembic 0010 downgrade MUST fail closed (raising RuntimeError without modifying schema,
    alembic_version, or medical rows) whenever telemetry_hr_chunks contains any data.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_08b_downgrade_guard.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 15, 30, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_dg", "cyc_dg", t0)

    try:
        with SessionLocal() as db:
            repo = HealthMeasurementRepository(db)
            repo.ingest_batch_with_reconcile(
                cycle_id="cyc_dg",
                measurements=[
                    HealthMeasurementCreate(
                        cycle_id="cyc_dg",
                        measured_at=t0 + timedelta(seconds=i),
                        source="watch_sensor",
                        pulse=72 + i,
                        raw_metadata={"idempotency_key": f"dg:hr:{i}"},
                    )
                    for i in range(3)
                ],
            )
            assert db.query(TelemetryHrChunk).count() == 1
            assert db.query(TelemetryHrChunkKey).count() == 3
    finally:
        engine.dispose()

    cfg = _make_alembic_cfg(db_path)
    with pytest.raises(RuntimeError, match="Refusing to downgrade Alembic revision 0010"):
        alembic_command.downgrade(cfg, "0009_measurement_dedup_and_deletion")

    # Verify schema version stayed at 0010, tables/indexes untouched, and telemetry 100% intact
    conn = sqlite3.connect(str(db_path))
    try:
        rev = conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert rev == "0010_telemetry_hr_chunks_and_indexes"
        assert conn.execute("SELECT COUNT(*) FROM telemetry_hr_chunks").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM telemetry_hr_chunk_keys").fetchone()[0] == 3
        idx_names = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "ix_health_measurements_cycle_del_time" in idx_names
        assert "ix_patients_patient_id" not in idx_names
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    # Verify encrypted medical telemetry is still 100% readable via repository
    eng2 = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
    S2 = sessionmaker(autocommit=False, autoflush=False, bind=eng2)
    try:
        with S2() as db2:
            rows = HealthMeasurementRepository(db2).list_by_cycle("cyc_dg", limit=0)
            assert [r.pulse for r in rows] == [72, 73, 74]
    finally:
        eng2.dispose()


def test_09_sqlite_wal_synchronous_full_checkpoint_backup_and_crash_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criterion 10:
    File SQLite enforces WAL + synchronous=FULL + foreign_keys=ON + secure_delete=ON,
    checkpoint_sqlite_wal works cleanly, backup/restore preserves chunks 100%, and
    uncommitted transaction rollback leaves zero partial state.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_09_wal.db"
    backup_dir = tmp_path / "backups"
    restored_path = tmp_path / "restored.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 17, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_wal", "cyc_wal", t0)

    try:
        # Check live PRAGMAs on SQLAlchemy file engine
        with engine.connect() as conn:
            jm = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
            sync = conn.exec_driver_sql("PRAGMA synchronous").scalar()
            fk = conn.exec_driver_sql("PRAGMA foreign_keys").scalar()
            sd = conn.exec_driver_sql("PRAGMA secure_delete").scalar()
            auto_cp = conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar()
            assert str(jm).lower() == "wal"
            assert int(sync) == 2  # FULL
            assert int(fk) == 1
            assert int(sd) == 1
            assert int(auto_cp) == 1000

        # Persist committed chunk
        with SessionLocal() as db:
            repo = HealthMeasurementRepository(db)
            repo.ingest_batch_with_reconcile(
                cycle_id="cyc_wal",
                measurements=[
                    HealthMeasurementCreate(
                        cycle_id="cyc_wal",
                        measured_at=t0 + timedelta(seconds=i),
                        source="watch_sensor",
                        pulse=70 + i,
                        raw_metadata={"idempotency_key": f"wal:ok:{i}"},
                    )
                    for i in range(15)
                ],
            )

        # Simulate crash / aborted transaction mid-write (explicit rollback without commit)
        with SessionLocal() as db:
            repo = HealthMeasurementRepository(db)
            repo._persist_hr_chunk_in_tx(
                cycle_id="cyc_wal",
                patient_id="pat_wal",
                session_id=None,
                samples=[_make_sample(t0.replace(tzinfo=None) + timedelta(minutes=5), 140)],
            )
            db.rollback()

        # Verify only committed 15 samples survived
        with SessionLocal() as db:
            rows = HealthMeasurementRepository(db).list_by_cycle("cyc_wal", limit=0)
            assert len(rows) == 15
            assert db.query(TelemetryHrChunk).count() == 1

        # Explicit WAL checkpoint + online backup + restore
        busy, _log_frames, _chk_frames = checkpoint_sqlite_wal(db_path, mode="TRUNCATE")
        assert busy == 0
        bk_path = create_sqlite_backup(db_path, backup_dir=backup_dir)
        assert bk_path.exists()
        restore_sqlite_backup(bk_path, restored_path)

        restored_engine = create_engine(
            f"sqlite:///{restored_path.as_posix()}",
            connect_args={"check_same_thread": False},
        )
        RestoredSession = sessionmaker(autocommit=False, autoflush=False, bind=restored_engine)
        try:
            with RestoredSession() as rdb:
                restored_rows = HealthMeasurementRepository(rdb).list_by_cycle("cyc_wal", limit=0)
                assert [r.pulse for r in restored_rows] == [70 + i for i in range(15)]
        finally:
            restored_engine.dispose()
    finally:
        engine.dispose()


def test_10_consumer_equivalence_legacy_rows_vs_chunked_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criterion 11:
    Exact equivalence of medical aggregates and downstream readers between legacy
    health_measurements storage and chunked telemetry_hr_chunks storage.
    """
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": _b64_key()},
        active_aes="k1",
        bidx_keys={"h1": _b64_key()},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_10_equiv.db"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 8, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_leg", "cyc_leg", t0, with_completed_consilium=True)
    _seed_patient_cycle(SessionLocal, "pat_chk", "cyc_chk", t0, with_completed_consilium=True)

    pulses = [62, 64, 65, 68, 72, 75, 78, 84, 92, 110, 74, 67]

    try:
        with SessionLocal() as db:
            # Seed Cycle L directly in legacy health_measurements
            for idx, bpm in enumerate(pulses):
                db.add(
                    HealthMeasurement(
                        cycle_id="cyc_leg",
                        measured_at=(t0 + timedelta(minutes=idx * 5)).replace(tzinfo=None),
                        source="watch_sensor",
                        pulse=bpm,
                        is_historical=False,
                        is_simulated=False,
                        raw_metadata={
                            "idempotency_key": f"equiv:hr:{idx}:{bpm}",
                            "transport_origin": "samsung_health_sensor_sdk",
                        },
                    )
                )
            db.add(
                HealthMeasurement(
                    cycle_id="cyc_leg",
                    measured_at=(t0 + timedelta(hours=1)).replace(tzinfo=None),
                    source="manual_input",
                    systolic=120,
                    diastolic=78,
                    spo2=98,
                    is_historical=False,
                    is_simulated=False,
                )
            )
            db.commit()

            # Seed Cycle C via repository -> HR in telemetry_hr_chunks, BP/SpO2 in health_measurements
            repo = HealthMeasurementRepository(db)
            repo.ingest_batch_with_reconcile(
                cycle_id="cyc_chk",
                measurements=[
                    HealthMeasurementCreate(
                        cycle_id="cyc_chk",
                        measured_at=t0 + timedelta(minutes=idx * 5),
                        source="watch_sensor",
                        pulse=bpm,
                        raw_metadata={
                            "idempotency_key": f"equiv:hr:{idx}:{bpm}",
                            "transport_origin": "samsung_health_sensor_sdk",
                        },
                    )
                    for idx, bpm in enumerate(pulses)
                ]
                + [
                    HealthMeasurementCreate(
                        cycle_id="cyc_chk",
                        measured_at=t0 + timedelta(hours=1),
                        source="manual_input",
                        systolic=120,
                        diastolic=78,
                        spo2=98,
                    )
                ],
            )
            assert db.query(TelemetryHrChunk).filter_by(cycle_id="cyc_chk").count() == 1
            assert db.query(HealthMeasurement).filter_by(cycle_id="cyc_chk").count() == 1

            # 1) Wellness Daily factual biometrics summary equivalence
            wellness = WellnessDailyService(db=db)
            pts_leg = wellness.gather_genuine_measurements(
                "cyc_leg", start_dt=t0 - timedelta(minutes=5), end_dt=t0 + timedelta(hours=2)
            )
            pts_chk = wellness.gather_genuine_measurements(
                "cyc_chk", start_dt=t0 - timedelta(minutes=5), end_dt=t0 + timedelta(hours=2)
            )
            sum_leg = wellness.build_factual_biometrics_summary(pts_leg)
            sum_chk = wellness.build_factual_biometrics_summary(pts_chk)
            assert sum_leg.model_dump() == sum_chk.model_dump()
            assert sum_chk.heart_rate is not None
            assert sum_chk.heart_rate.min_bpm == 62
            assert sum_chk.heart_rate.max_bpm == 110
            assert sum_chk.heart_rate.sample_count == len(pulses)

            # 2) Primary Consilium latest vitals stream equivalence
            p_svc = PrimaryConsiliumService(db=db)
            stream_leg = p_svc._load_latest_vitals_stream("cyc_leg", ecg_summary="Sinus")
            stream_chk = p_svc._load_latest_vitals_stream("cyc_chk", ecg_summary="Sinus")
            assert stream_leg == stream_chk
            assert stream_chk["heart_rate"] == "67 bpm"
            assert stream_chk["blood_pressure"] == "120/78 mmHg"

            # 3) Clinical Dossier objective_measurements equivalence
            dossier_svc = ClinicalDossierService(
                db=db,
                audit_service=AuditTrailService(storage_dir=tmp_path / "audit_equiv"),
            )
            d_leg = dossier_svc.build_patient_cycle_dossier(
                patient_id="pat_leg", cycle_id="cyc_leg"
            )
            d_chk = dossier_svc.build_patient_cycle_dossier(
                patient_id="pat_chk", cycle_id="cyc_chk"
            )
            obj_leg = d_leg["sections"]["A_patient_clinical_facts"]["objective_measurements"]
            obj_chk = d_chk["sections"]["A_patient_clinical_facts"]["objective_measurements"]
            assert obj_leg["total_count"] == obj_chk["total_count"] == len(pulses) + 1
            assert obj_leg["sources"] == obj_chk["sources"]
            assert obj_leg["pulse_range_bpm"] == obj_chk["pulse_range_bpm"] == {"min": 62, "max": 110}
            assert obj_leg["bp_range_mmhg"] == obj_chk["bp_range_mmhg"]
            assert obj_leg["spo2_range_pct"] == obj_chk["spo2_range_pct"] == {"min": 98, "max": 98}
            strip_uuid = lambda items: [{k: v for k, v in it.items() if k != "record_uuid"} for it in items]
            assert strip_uuid(obj_leg["latest_samples"]) == strip_uuid(obj_chk["latest_samples"])
    finally:
        engine.dispose()


def test_11_encryption_migration_inventory_verify_and_rekey_for_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Acceptance Criterion 12:
    inspect_database_encryption_state, verify_database_fully_encrypted, and
    run_encryption_migration(rekey=True) handle telemetry_hr_chunks seamlessly (k1 -> k2).
    """
    k1, k2 = _b64_key(), _b64_key()
    h1, h2 = _b64_key(), _b64_key()
    _configure_encryption(
        monkeypatch,
        aes_keys={"k1": k1},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
    )
    db_path = tmp_path / "test_11_rekey.db"
    backup_dir = tmp_path / "backups"
    engine, SessionLocal = _create_isolated_db(db_path)
    t0 = datetime(2026, 12, 6, 18, 0, 0, tzinfo=timezone.utc)
    _seed_patient_cycle(SessionLocal, "pat_rk", "cyc_rk", t0)

    try:
        with SessionLocal() as db:
            HealthMeasurementRepository(db).ingest_batch_with_reconcile(
                cycle_id="cyc_rk",
                measurements=[
                    HealthMeasurementCreate(
                        cycle_id="cyc_rk",
                        measured_at=t0 + timedelta(seconds=i),
                        source="watch_sensor",
                        pulse=71 + i,
                        raw_metadata={"idempotency_key": f"rk:{i}", "rmssd_ms": 40.5},
                    )
                    for i in range(5)
                ],
            )
        engine.dispose()

        inv1 = inspect_database_encryption_state(db_path)
        assert inv1.is_fully_encrypted is True
        assert inv1.tables["telemetry_hr_chunks"].encrypted == 1
        assert inv1.tables["telemetry_hr_chunks"].plaintext == 0
        verify_database_fully_encrypted(db_path, check_orm_decryption=True, require_active_kid=True)

        # Rotate to k2 / h2
        _configure_encryption(
            monkeypatch,
            aes_keys={"k1": k1, "k2": k2},
            active_aes="k2",
            bidx_keys={"h1": h1, "h2": h2},
            active_bidx="h2",
        )
        res = run_encryption_migration(db_path, backup_dir, rekey=True)
        assert res.table_stats["telemetry_hr_chunks"].rekeyed == 1
        assert res.post_inventory.is_fully_encrypted is True
        assert res.post_inventory.all_on_active_kid is True

        # Verify k1/h1 removal STILL decodes, deduplicates replays, AND rejects 409 conflicts using k2/h2 only!
        _configure_encryption(
            monkeypatch,
            aes_keys={"k2": k2},
            active_aes="k2",
            bidx_keys={"h2": h2},
            active_bidx="h2",
        )
        eng2 = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
        S2 = sessionmaker(autocommit=False, autoflush=False, bind=eng2)
        try:
            with S2() as db2:
                repo2 = HealthMeasurementRepository(db2)
                rows = repo2.list_by_cycle("cyc_rk", limit=0)
                assert [r.pulse for r in rows] == [71, 72, 73, 74, 75]
                assert all(r.raw_metadata["rmssd_ms"] == 40.5 for r in rows)
                ch = db2.scalars(select(TelemetryHrChunk)).one()
                assert ch.encryption_kid == "k2"

                # Carbon HIGH-1 regression: post-retirement replay MUST deduplicate (including whitespace-stripped key)
                _, rep_flags, _, _ = repo2.ingest_batch_with_reconcile(
                    cycle_id="cyc_rk",
                    measurements=[
                        HealthMeasurementCreate(
                            cycle_id="cyc_rk",
                            measured_at=t0,
                            source="watch_sensor",
                            pulse=71,
                            raw_metadata={"idempotency_key": "  rk:0  ", "rmssd_ms": 40.5},
                        )
                    ],
                )
                assert rep_flags == [False]
                assert db2.query(TelemetryHrChunk).count() == 1

                # Carbon HIGH-1 regression: post-retirement cross-timestamp conflict MUST raise 409
                with pytest.raises(IdempotencyKeyConflictError):
                    repo2.ingest_single(
                        cycle_id="cyc_rk",
                        m=HealthMeasurementCreate(
                            cycle_id="cyc_rk",
                            measured_at=t0 + timedelta(hours=2),
                            source="watch_sensor",
                            pulse=142,
                            raw_metadata={"idempotency_key": "rk:0"},
                        ),
                    )
        finally:
            eng2.dispose()

        # Also verify HMAC-blind-index-only rotation (h2 -> h3 while AES key k2 stays unchanged!)
        h3 = _b64_key()
        _configure_encryption(
            monkeypatch,
            aes_keys={"k2": k2},
            active_aes="k2",
            bidx_keys={"h2": h2, "h3": h3},
            active_bidx="h3",
        )
        res_hmac_only = run_encryption_migration(db_path, backup_dir, rekey=True)
        assert res_hmac_only.table_stats["telemetry_hr_chunks"].rekeyed == 1

        _configure_encryption(
            monkeypatch,
            aes_keys={"k2": k2},
            active_aes="k2",
            bidx_keys={"h3": h3},
            active_bidx="h3",
        )
        eng3 = create_engine(f"sqlite:///{db_path.as_posix()}", connect_args={"check_same_thread": False})
        S3 = sessionmaker(autocommit=False, autoflush=False, bind=eng3)
        try:
            with S3() as db3:
                repo3 = HealthMeasurementRepository(db3)
                with pytest.raises(IdempotencyKeyConflictError):
                    repo3.ingest_single(
                        cycle_id="cyc_rk",
                        m=HealthMeasurementCreate(
                            cycle_id="cyc_rk",
                            measured_at=t0 + timedelta(hours=3),
                            source="watch_sensor",
                            pulse=149,
                            raw_metadata={"idempotency_key": "rk:0"},
                        ),
                    )
        finally:
            eng3.dispose()
    finally:
        engine.dispose()
