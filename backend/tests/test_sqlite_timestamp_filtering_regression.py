"""
Regression tests for SQLite Timestamp Bug #18 in HealthMeasurementRepository.list_by_cycle.

Verifies format-agnostic UTC filtering, exact microsecond [gte, lt) boundaries,
mixed ISO-8601 ('T', 'Z', +/-HH:MM) and SQLite space-separated timestamps,
chronological sorting, O(limit) chunked limiting, multi-day non-overlapping windows,
Baseline Vitals resolution, PostgreSQL native-SQL dialect preservation, and
post-0007->0008 AES-256-GCM migration WellnessDailyService integrity.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Tuple

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.models.base import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.models.workout_session import WorkoutSession
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.services.encryption_migration_service import run_encryption_migration
from app.services.primary_consilium_service import PrimaryConsiliumService
from app.services.wellness_daily_service import WellnessDailyService
from tests.test_encryption_migration_stage32c import (
    _configure_keys,
    _create_0007_plaintext_db,
    _gen_b64_key,
)


@pytest.fixture
def sqlite_db() -> Session:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = LocalSession()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _seed_cycle(db: Session, patient_id: str, cycle_id: str) -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active"))
    if db.get(MedicalCycle, cycle_id) is None:
        db.add(MedicalCycle(cycle_id=cycle_id, patient_id=patient_id, status="active"))
    db.commit()


def _insert_raw_measurement(
    db: Session,
    *,
    cycle_id: str,
    raw_measured_at: str,
    pulse: int,
    systolic: int | None = None,
    diastolic: int | None = None,
    spo2: int | None = None,
    source: str = "watch_sensor",
    note: str = "",
    session_id: str | None = None,
    is_historical: int = 0,
    is_simulated: int = 0,
) -> int:
    res = db.execute(
        text(
            """
            INSERT INTO health_measurements (
                cycle_id, session_id, pulse, systolic, diastolic, spo2,
                source, is_simulated, is_historical, measured_at, ingested_at,
                phase, note
            )
            VALUES (
                :cycle_id, :session_id, :pulse, :systolic, :diastolic, :spo2,
                :source, :is_simulated, :is_historical, :measured_at, :ingested_at,
                'standby', :note
            )
            """
        ),
        {
            "cycle_id": cycle_id,
            "session_id": session_id,
            "pulse": pulse,
            "systolic": systolic,
            "diastolic": diastolic,
            "spo2": spo2,
            "source": source,
            "is_simulated": is_simulated,
            "is_historical": is_historical,
            "measured_at": raw_measured_at,
            "ingested_at": raw_measured_at,
            "note": note,
        },
    )
    db.commit()
    return int(res.lastrowid)


def test_01_iso_t_space_and_mixed_same_day_timestamps_never_dropped(sqlite_db: Session):
    """
    Core Bug #18 reproduction:
    Legacy ISO-8601 rows with 'T' separator ('2026-10-20T08:00:00+00:00') and
    SQLAlchemy space-separated rows ('2026-10-20 09:00:00.000000') in the same day
    MUST both be returned by list_by_cycle([06:00, 10:05)) in strict UTC order.
    """
    _seed_cycle(sqlite_db, "pat_ts_01", "cyc_ts_01")

    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_01", raw_measured_at="2026-10-20T08:00:00+00:00", pulse=64, note="iso_t_08"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_01", raw_measured_at="2026-10-20 08:30:00.000000", pulse=68, note="space_0830"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_01", raw_measured_at="2026-10-20T09:15:00Z", pulse=70, note="iso_z_0915"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_01", raw_measured_at="2026-10-20 09:45:00", pulse=72, note="space_nosec_0945"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_01", raw_measured_at="2026-10-20T10:00:00+00:00", pulse=74, note="iso_t_1000"
    )
    # Out-of-window rows (before start and after end)
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_01", raw_measured_at="2026-10-20T05:59:59+00:00", pulse=55, note="before"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_01", raw_measured_at="2026-10-20T10:05:00+00:00", pulse=99, note="at_upper_excl"
    )

    repo = HealthMeasurementRepository(sqlite_db)
    start_dt = datetime(2026, 10, 20, 6, 0, 0, tzinfo=timezone.utc)
    end_dt = datetime(2026, 10, 20, 10, 5, 0, tzinfo=timezone.utc)

    rows_unbounded = repo.list_by_cycle(
        "cyc_ts_01", limit=0, measured_at_gte=start_dt, measured_at_lt=end_dt
    )
    rows_limited = repo.list_by_cycle(
        "cyc_ts_01", limit=100, measured_at_gte=start_dt, measured_at_lt=end_dt
    )

    expected_notes = ["iso_t_08", "space_0830", "iso_z_0915", "space_nosec_0945", "iso_t_1000"]
    assert [r.note for r in rows_unbounded] == expected_notes
    assert [r.note for r in rows_limited] == expected_notes
    assert [r.pulse for r in rows_unbounded] == [64, 68, 70, 72, 74]


def test_02_utc_offsets_and_cross_midnight_normalization(sqlite_db: Session):
    """
    Verifies timestamps with diverse positive/negative UTC offsets (+03:00, +05:30,
    -05:00, -08:00, Z, naive UTC) including cross-midnight conversions sort and filter
    strictly on the unified UTC timeline.
    """
    _seed_cycle(sqlite_db, "pat_ts_02", "cyc_ts_02")

    # All 5 rows fall on 2026-10-20 in UTC, despite different local calendar dates:
    # 1) 2026-10-19T20:30:00-05:00 == 2026-10-20 01:30:00 UTC
    # 2) 2026-10-20T11:00:00+03:00 == 2026-10-20 08:00:00 UTC
    # 3) 2026-10-20T14:00:00+05:30 == 2026-10-20 08:30:00 UTC
    # 4) 2026-10-20 09:00:00.000000 == 2026-10-20 09:00:00 UTC
    # 5) 2026-10-21T01:30:00+03:00 == 2026-10-20 22:30:00 UTC
    # Outside window:
    # - 2026-10-20T02:59:59+03:00 == 2026-10-19 23:59:59 UTC (before)
    # - 2026-10-20T16:00:00-08:00 == 2026-10-21 00:00:00 UTC (exact lt -> excluded)
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_02", raw_measured_at="2026-10-21T01:30:00+03:00", pulse=75, note="utc_2230"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_02", raw_measured_at="2026-10-20T14:00:00+05:30", pulse=73, note="utc_0830"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_02", raw_measured_at="2026-10-19T20:30:00-05:00", pulse=71, note="utc_0130"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_02", raw_measured_at="2026-10-20 09:00:00.000000", pulse=74, note="utc_0900"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_02", raw_measured_at="2026-10-20T11:00:00+03:00", pulse=72, note="utc_0800"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_02", raw_measured_at="2026-10-20T02:59:59+03:00", pulse=60, note="prev_day_utc"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_02", raw_measured_at="2026-10-20T16:00:00-08:00", pulse=90, note="next_day_exact_lt"
    )

    repo = HealthMeasurementRepository(sqlite_db)
    # Query bounds passed with non-UTC tzinfo (+02:00) representing exact UTC day [2026-10-20 00:00, 2026-10-21 00:00)
    tz_plus2 = timezone(timedelta(hours=2))
    start_dt = datetime(2026, 10, 20, 2, 0, 0, tzinfo=tz_plus2)
    end_dt = datetime(2026, 10, 21, 2, 0, 0, tzinfo=tz_plus2)

    rows = repo.list_by_cycle("cyc_ts_02", limit=0, measured_at_gte=start_dt, measured_at_lt=end_dt)
    assert [r.note for r in rows] == ["utc_0130", "utc_0800", "utc_0830", "utc_0900", "utc_2230"]


def test_03_exact_microsecond_half_open_boundaries_gte_inclusive_lt_exclusive(sqlite_db: Session):
    """
    Proves microsecond-exact [gte, lt) semantics despite SQLite julianday's ~1ms resolution.
    """
    _seed_cycle(sqlite_db, "pat_ts_03", "cyc_ts_03")

    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20T07:59:59.999999+00:00", pulse=60, note="gte_minus_1us"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20T08:00:00.000000+00:00", pulse=61, note="gte_exact_iso"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20 08:00:00.000001", pulse=62, note="gte_plus_1us"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20T10:59:59.999999+03:00", pulse=63, note="gte_minus_1us_offset"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20T11:00:00.000000+03:00", pulse=64, note="gte_exact_offset"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20 08:59:59.999999", pulse=65, note="lt_minus_1us_space"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20T08:59:59.999999Z", pulse=66, note="lt_minus_1us_z"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20 09:00:00.000000", pulse=67, note="lt_exact_space"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20T09:00:00.000000+00:00", pulse=68, note="lt_exact_iso"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_03", raw_measured_at="2026-10-20T09:00:00.000001+00:00", pulse=69, note="lt_plus_1us"
    )

    repo = HealthMeasurementRepository(sqlite_db)
    start_dt = datetime(2026, 10, 20, 8, 0, 0, tzinfo=timezone.utc)
    end_dt = datetime(2026, 10, 20, 9, 0, 0, tzinfo=timezone.utc)

    for lim in (0, 50):
        rows = repo.list_by_cycle(
            "cyc_ts_03", limit=lim, measured_at_gte=start_dt, measured_at_lt=end_dt
        )
        assert [r.note for r in rows] == [
            "gte_exact_iso",
            "gte_exact_offset",
            "gte_plus_1us",
            "lt_minus_1us_space",
            "lt_minus_1us_z",
        ]

    # Empty/inverted window [t, t) must return []
    assert repo.list_by_cycle("cyc_ts_03", limit=10, measured_at_gte=start_dt, measured_at_lt=start_dt) == []
    assert repo.list_by_cycle("cyc_ts_03", limit=10, measured_at_gte=end_dt, measured_at_lt=start_dt) == []


def test_04_sorting_limit_cushion_overflow_and_baseline_vitals_latest(sqlite_db: Session):
    """
    Verifies:
    1. limit=N is applied AFTER exact UTC filtering & ordering (even when >N rows
       sit inside the coarse [lt, lt+500ms] cushion outside the exact window).
    2. Microsecond tie-breaking at the limit boundary returns the exact top N in
       chronological ascending order.
    3. PrimaryConsiliumService._resolve_cycle_baseline_vitals_metrics picks the TRUE
       latest vitals even when an older record has ISO 'T' and a newer record has ' '.
    4. list_by_session returns strict UTC chronological order across mixed formats.
    """
    _seed_cycle(sqlite_db, "pat_ts_04", "cyc_ts_04")

    # Insert 5 valid rows inside [10:00, 11:00) using alternating 'T', ' ', and offsets
    valid_specs: List[Tuple[str, int, str]] = [
        ("2026-10-20T10:00:00.000001+00:00", 61, "v1"),
        ("2026-10-20 10:10:00.000000", 62, "v2"),
        ("2026-10-20T13:20:00.000002+03:00", 63, "v3"),  # 10:20:00.000002 UTC
        ("2026-10-20 10:20:00.000005", 64, "v4"),        # 3 microseconds AFTER v3!
        ("2026-10-20T05:30:00-05:00", 65, "v5"),         # 10:30:00 UTC
    ]
    for ts, pulse, note in valid_specs:
        _insert_raw_measurement(
            sqlite_db, cycle_id="cyc_ts_04", raw_measured_at=ts, pulse=pulse, note=note
        )

    # Insert 80 out-of-window rows inside [11:00:00.000000, 11:00:00.500000] (coarse cushion!)
    # A naive SQL LIMIT before exact filtering would starve the valid rows.
    for idx in range(80):
        _insert_raw_measurement(
            sqlite_db,
            cycle_id="cyc_ts_04",
            raw_measured_at=f"2026-10-20 11:00:00.{idx * 5000:06d}",
            pulse=95,
            note=f"cushion_{idx}",
        )

    repo = HealthMeasurementRepository(sqlite_db)
    start_dt = datetime(2026, 10, 20, 10, 0, 0, tzinfo=timezone.utc)
    end_dt = datetime(2026, 10, 20, 11, 0, 0, tzinfo=timezone.utc)

    # Request latest 3 inside [10:00, 11:00): must be [v3, v4, v5] in ascending UTC order!
    top3 = repo.list_by_cycle(
        "cyc_ts_04", limit=3, measured_at_gte=start_dt, measured_at_lt=end_dt
    )
    assert [r.note for r in top3] == ["v3", "v4", "v5"]

    # Request latest 2: must be [v4, v5] (proving 3us ordering between v3 and v4)
    top2 = repo.list_by_cycle(
        "cyc_ts_04", limit=2, measured_at_gte=start_dt, measured_at_lt=end_dt
    )
    assert [r.note for r in top2] == ["v4", "v5"]

    # Baseline Vitals latest selection across mixed 'T' (older) vs ' ' (newer)
    _seed_cycle(sqlite_db, "pat_ts_bv", "cyc_ts_bv")
    _insert_raw_measurement(
        sqlite_db,
        cycle_id="cyc_ts_bv",
        raw_measured_at="2026-10-20T08:00:00+00:00",
        systolic=140,
        diastolic=90,
        pulse=85,
        spo2=95,
        source="manual_input",
        note="old_iso_t",
    )
    _insert_raw_measurement(
        sqlite_db,
        cycle_id="cyc_ts_bv",
        raw_measured_at="2026-10-20 12:00:00.000000",
        systolic=118,
        diastolic=76,
        pulse=64,
        spo2=99,
        source="manual_input",
        note="new_space",
    )
    p_svc = PrimaryConsiliumService(db=sqlite_db)
    resolved = p_svc._resolve_cycle_baseline_vitals_metrics("cyc_ts_bv")
    assert resolved == {"systolic": 118, "diastolic": 76, "pulse": 64, "spo2": 99}

    # list_by_session chronological order across mixed formats
    ws = WorkoutSession(
        session_id="sess_ts_04",
        cycle_id="cyc_ts_04",
        anomaly_detected_at=datetime(2026, 10, 20, 10, 0, 0, tzinfo=timezone.utc),
        activity_confirmed_at=datetime(2026, 10, 20, 10, 1, 0, tzinfo=timezone.utc),
    )
    sqlite_db.add(ws)
    sqlite_db.commit()
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_04", session_id="sess_ts_04", raw_measured_at="2026-10-20T10:15:00+00:00", pulse=130, note="s2"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_04", session_id="sess_ts_04", raw_measured_at="2026-10-20 10:20:00.000000", pulse=135, note="s3"
    )
    _insert_raw_measurement(
        sqlite_db, cycle_id="cyc_ts_04", session_id="sess_ts_04", raw_measured_at="2026-10-20T13:10:00+03:00", pulse=125, note="s1"
    )
    sess_rows = repo.list_by_session("sess_ts_04")
    assert [r.note for r in sess_rows] == ["s1", "s2", "s3"]


def test_05_multi_day_windows_and_patient_cycle_isolation(sqlite_db: Session):
    """
    Verifies contiguous 3-day observation windows [D0, D1), [D1, D2), [D2, D3) with mixed
    formats experience zero data loss, zero duplication across boundaries, and strict
    cycle/patient isolation.
    """
    _seed_cycle(sqlite_db, "pat_ts_a", "cyc_ts_a")
    _seed_cycle(sqlite_db, "pat_ts_b", "cyc_ts_b")

    d0 = datetime(2026, 10, 20, 8, 0, 0, tzinfo=timezone.utc)
    # Day 1: [Oct 20 08:00, Oct 21 08:00)
    _insert_raw_measurement(sqlite_db, cycle_id="cyc_ts_a", raw_measured_at="2026-10-20T08:00:00+00:00", pulse=60, note="d1_a")
    _insert_raw_measurement(sqlite_db, cycle_id="cyc_ts_a", raw_measured_at="2026-10-20 20:00:00.000000", pulse=66, note="d1_b")
    # Day 2: [Oct 21 08:00, Oct 22 08:00)
    _insert_raw_measurement(sqlite_db, cycle_id="cyc_ts_a", raw_measured_at="2026-10-21 08:00:00.000000", pulse=62, note="d2_a")
    _insert_raw_measurement(sqlite_db, cycle_id="cyc_ts_a", raw_measured_at="2026-10-22T02:00:00+03:00", pulse=68, note="d2_b")  # Oct 21 23:00 UTC
    # Day 3: [Oct 22 08:00, Oct 23 08:00)
    _insert_raw_measurement(sqlite_db, cycle_id="cyc_ts_a", raw_measured_at="2026-10-22T08:00:00Z", pulse=64, note="d3_a")
    _insert_raw_measurement(sqlite_db, cycle_id="cyc_ts_a", raw_measured_at="2026-10-22 23:59:59.999999", pulse=70, note="d3_b")

    # Patient B noise in same time windows (must never leak into Patient A)
    _insert_raw_measurement(sqlite_db, cycle_id="cyc_ts_b", raw_measured_at="2026-10-20T12:00:00+00:00", pulse=140, note="pat_b_noise")
    _insert_raw_measurement(sqlite_db, cycle_id="cyc_ts_b", raw_measured_at="2026-10-21 12:00:00.000000", pulse=142, note="pat_b_noise2")

    repo = HealthMeasurementRepository(sqlite_db)
    seen_ids = set()
    per_day_notes = []
    for day in range(3):
        w_start = d0 + timedelta(days=day)
        w_end = d0 + timedelta(days=day + 1)
        day_rows = repo.list_by_cycle(
            "cyc_ts_a", is_historical=False, is_simulated=False, limit=0,
            measured_at_gte=w_start, measured_at_lt=w_end,
        )
        assert all(r.cycle_id == "cyc_ts_a" for r in day_rows)
        for r in day_rows:
            assert r.id not in seen_ids, f"Duplicate measurement across day boundaries: {r.id}"
            seen_ids.add(r.id)
        per_day_notes.append([r.note for r in day_rows])

    assert per_day_notes == [["d1_a", "d1_b"], ["d2_a", "d2_b"], ["d3_a", "d3_b"]]
    assert len(seen_ids) == 6


def test_06_post_0007_to_0008_migration_mixed_wellness_integrity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    End-to-end verification after real AES-256-GCM 0007 -> 0008 migration:
    1. Migrated legacy ISO-8601 ('T') encrypted rows AND newly ingested post-migration
       space-separated encrypted rows coexist in the same cycle & same day.
    2. WellnessDailyService.gather_genuine_measurements & build_factual_biometrics_summary
       accurately retrieve and aggregate BOTH sets without losing any measurement.
    """
    db_path = tmp_path / "mixed_0007_0008_wellness.db"
    backup_dir = tmp_path / "backups"
    seed_meta = _create_0007_plaintext_db(db_path)

    k1 = _gen_b64_key()
    h1 = _gen_b64_key()
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": k1},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
        allow_legacy=False,
    )
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_path.as_posix()}")

    report = run_encryption_migration(db_path, backup_dir)
    assert report.post_inventory.is_fully_encrypted is True
    assert report.post_inventory.sqlite_integrity_ok is True

    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    try:
        with LocalSession() as s:
            # Ingest an additional post-migration encrypted measurement in the SAME day
            # (stored via SQLAlchemy space-separated format alongside migrated ISO-'T' rows!)
            m_repo = HealthMeasurementRepository(s)
            m_repo.create_batch(
                default_cycle_id="cycle_32c_A",
                measurements=[
                    {
                        "pulse": 78,
                        "systolic": 126,
                        "diastolic": 82,
                        "spo2": 99,
                        "source": "watch_sensor",
                        "measured_at": seed_meta["now"] + timedelta(minutes=2),
                        "is_historical": False,
                        "is_simulated": False,
                        "phase": "standby",
                        "note": "post_migration_space_row",
                    }
                ],
            )

            # Confirm raw SQLite table genuinely holds MIXED 'T' and ' ' rows simultaneously
            raw_timestamps = [
                row[0]
                for row in s.execute(
                    text("SELECT measured_at FROM health_measurements WHERE cycle_id = 'cycle_32c_A'")
                ).all()
            ]
            assert any("T" in ts for ts in raw_timestamps), f"Expected legacy ISO-T rows: {raw_timestamps}"
            assert any(" " in ts and "T" not in ts for ts in raw_timestamps), (
                f"Expected new space-separated row: {raw_timestamps}"
            )

            wellness = WellnessDailyService(db=s)
            live_pts = wellness.gather_genuine_measurements(
                "cycle_32c_A",
                start_dt=seed_meta["now"] - timedelta(hours=4),
                end_dt=seed_meta["now"] + timedelta(minutes=5),
            )
            # 2 migrated ISO-T rows (HR 64, HR 72) + 1 post-migration space row (HR 78) = 3 genuine rows
            assert len(live_pts) == 3
            assert [p.pulse for p in live_pts] == [64, 72, 78]

            summary = wellness.build_factual_biometrics_summary(live_pts)
            assert summary.total_measurements == 3
            assert summary.heart_rate is not None
            assert summary.heart_rate.min_bpm == 64
            assert summary.heart_rate.max_bpm == 78
            assert summary.sleep is not None and summary.sleep.sleep_hours == 8.0
    finally:
        eng.dispose()


def test_07_non_sqlite_postgresql_branch_preserves_native_sql_predicates(sqlite_db: Session, monkeypatch: pytest.MonkeyPatch):
    """
    Verifies PostgreSQL (non-SQLite dialect) retains native SQL DateTime comparisons
    and does NOT emit SQLite-specific julianday() expressions.
    """
    repo = HealthMeasurementRepository(sqlite_db)
    monkeypatch.setattr(repo, "_is_sqlite", lambda: False)

    captured_sql: List[str] = []

    class _FakeScalarResult:
        def all(self):
            return []

    class _FakeExecResult:
        def scalars(self):
            return _FakeScalarResult()

    def _capture_execute(stmt):
        compiled = str(stmt.compile(dialect=postgresql.dialect()))
        captured_sql.append(compiled)
        return _FakeExecResult()

    monkeypatch.setattr(sqlite_db, "execute", _capture_execute)

    start_dt = datetime(2026, 10, 20, 8, 0, 0, tzinfo=timezone.utc)
    end_dt = datetime(2026, 10, 20, 12, 0, 0, tzinfo=timezone.utc)
    result = repo.list_by_cycle(
        "cyc_pg_01", limit=50, measured_at_gte=start_dt, measured_at_lt=end_dt
    )

    assert result == []
    assert len(captured_sql) == 2
    chunk_sql = next(s.lower() for s in captured_sql if "from telemetry_hr_chunks" in s.lower())
    hm_sql = next(s.lower() for s in captured_sql if "from health_measurements" in s.lower())
    assert "julianday" not in chunk_sql
    assert "telemetry_hr_chunks.end_measured_at >=" in chunk_sql
    assert "telemetry_hr_chunks.start_measured_at <" in chunk_sql
    assert "julianday" not in hm_sql
    assert "health_measurements.measured_at >=" in hm_sql
    assert "health_measurements.measured_at <" in hm_sql
    assert "order by health_measurements.measured_at desc, health_measurements.id desc" in hm_sql
    assert "limit" in hm_sql
