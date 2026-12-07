"""
HR-04 Phase 3 — Backend Virtual Metric Shelves, Atomic Reconcile, Dedup, Cycle Isolation,
Unbounded Fetch, and Wellness Context Verification Suite.

Verifies all 13 approved Virtual Metric Shelves end-to-end using deterministic isolated SQLite
and httpx.MockTransport (ZERO real Gemini API calls; ZERO edits to protected DBs).
"""

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.schemas.health import (
    HealthMeasurementCreate,
    HealthMeasurementCreateBatch,
    VIRTUAL_METRIC_SHELVES,
)
from app.schemas.privacy import PrivacyLevel
from app.schemas.wellness import WellnessStatus, WellnessTriggerType
from app.services.gemini_gateway import GeminiGateway
from app.services.weekly_consilium_service import ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE
from app.services.wellness_daily_service import WellnessDailyService


class _Clock:
    def __init__(self, dt: datetime):
        self.current = dt

    def now(self) -> datetime:
        return self.current

    def set(self, dt: datetime) -> None:
        self.current = dt


def _create_isolated_db(tmp_path: Path, name: str = "hr04_phase3.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 5.0},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _pragmas(conn, _):
        cur = conn.cursor()
        cur.execute("PRAGMA busy_timeout=5000;")
        cur.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _seed_active_cycle(
    session: Session,
    patient_id: str,
    cycle_id: str,
    anchor_dt: datetime,
    *,
    create_patient: bool = True,
) -> None:
    if create_patient:
        session.add(Patient(patient_id=patient_id, status="active", created_at=anchor_dt))
    session.add(MedicalCycle(cycle_id=cycle_id, patient_id=patient_id, status="active", created_at=anchor_dt))
    session.commit()

    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_user_overall",
            cycle_id=cycle_id,
            model="aegis-primary-pro",
            version=1,
            report_type="primary_user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={"title": "Primary Consilium", "summary": "Baseline OK."},
            created_at=anchor_dt,
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_active_strat",
            cycle_id=cycle_id,
            model="aegis-primary-pro",
            version=1,
            report_type="athena_active_strategy",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "active_strategy_text": "Мониторинг сна, активности и кардио-восстановления.",
                "clinical_background_text": "Контроль ЧСС и восстановления.",
                "deputy_synthesis_text": "Пульс покоя 58-72 bpm.",
            },
            created_at=anchor_dt,
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_anchor",
            cycle_id=cycle_id,
            model="aegis-schedule-anchor",
            version=1,
            report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"anchor_timestamp_utc": anchor_dt.isoformat(), "source": "initial_greeting_turn"},
            created_at=anchor_dt,
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_stage1",
            cycle_id=cycle_id,
            model="aegis-athena-mock",
            version=1,
            report_type="athena_chat_turn",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "event_type": "initial_greeting",
                "idempotency_key": f"init_{cycle_id}",
                "message_id": f"m1_{cycle_id}",
                "reply": "Здравствуйте!",
                "created_at": anchor_dt.isoformat(),
            },
            created_at=anchor_dt,
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_stage2",
            cycle_id=cycle_id,
            model="aegis-athena-mock",
            version=2,
            report_type="athena_chat_turn",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "event_type": "first_planned_question",
                "idempotency_key": f"q1_{cycle_id}",
                "message_id": f"m2_{cycle_id}",
                "reply": "Как вы себя чувствуете?",
                "created_at": (anchor_dt + timedelta(seconds=30)).isoformat(),
            },
            created_at=anchor_dt + timedelta(seconds=30),
        )
    )
    session.commit()


def _shds_item(
    cycle_id: str,
    measured_at: datetime,
    canonical_metric: str,
    external_id: str,
    extra_meta: Dict[str, Any],
    *,
    spo2: int | None = None,
    pulse: int | None = None,
    phase: str = "standby",
    update_ver: str = "v1",
) -> HealthMeasurementCreate:
    meta = {
        "ingestion_mode": "sync_backfill",
        "transport_origin": "samsung_health_data_sdk",
        "canonical_metric": canonical_metric,
        "external_record_id": external_id,
        "idempotency_key": f"hr04:{cycle_id}:{external_id}:{update_ver}",
        "source_update_time": measured_at.isoformat(),
        "data_origin": "com.sec.android.app.shealth",
        "hardware_origin_verified": True,
        "replace_by_external_record_id": True,
        **extra_meta,
    }
    return HealthMeasurementCreate(
        cycle_id=cycle_id,
        measured_at=measured_at,
        source="watch_sensor",
        pulse=pulse,
        spo2=spo2,
        is_simulated=False,
        is_historical=False,
        ingestion_mode="sync_backfill",
        phase=phase,
        note=f"samsung_health_data_sdk:{canonical_metric}",
        raw_metadata=meta,
    )


def _build_all_13_shelves_fixtures(cycle_id: str, day_utc: date) -> List[HealthMeasurementCreate]:
    """Synthetic fixture batch covering ALL 13 canonical Virtual Metric Shelves."""
    t = lambda h, m=0: datetime(day_utc.year, day_utc.month, day_utc.day, h, m, tzinfo=timezone.utc)
    sleep_start = datetime(day_utc.year, day_utc.month, day_utc.day, 0, 15, tzinfo=timezone.utc)
    sleep_end = t(7, 45)

    return [
        # 1. sleep_session (+ sleep_score + sleep_end WAKE_UP contract)
        _shds_item(
            cycle_id,
            sleep_end,
            "sleep_session",
            "shds:sleep:uid-sleep-1",
            {
                "event": "sleep_end",
                "status": "completed",
                "is_complete": True,
                "sleep_session_id": "shds:sleep:uid-sleep-1",
                "sleep_start": sleep_start.isoformat(),
                "sleep_end": sleep_end.isoformat(),
                "sleep_hours": 7.2,
                "sleep_score": 86,
                "deep_hours": 1.6,
                "rem_hours": 1.8,
                "light_hours": 3.8,
                "awake_hours": 0.3,
                "awakenings_count": 2,
            },
        ),
        # 2. energy_score
        _shds_item(
            cycle_id,
            t(7, 50),
            "energy_score",
            "shds:energy_score:uid-es-1",
            {"energy_score": 82, "unit": "score_0_100"},
        ),
        # 3. steps (2 hourly buckets -> sum 3400 + 2600 = 6000)
        _shds_item(
            cycle_id,
            t(9, 0),
            "steps",
            f"shds:steps:{day_utc.isoformat()}T08",
            {
                "steps": 3400,
                "step_record_id": f"shds:steps:{day_utc.isoformat()}T08",
                "steps_window_start": t(8, 0).isoformat(),
                "steps_window_end": t(9, 0).isoformat(),
                "bucket_granularity": "hourly",
            },
        ),
        _shds_item(
            cycle_id,
            t(10, 0),
            "steps",
            f"shds:steps:{day_utc.isoformat()}T09",
            {
                "steps": 2600,
                "step_record_id": f"shds:steps:{day_utc.isoformat()}T09",
                "steps_window_start": t(9, 0).isoformat(),
                "steps_window_end": t(10, 0).isoformat(),
                "bucket_granularity": "hourly",
            },
        ),
        # 4. activity_summary (2 hourly buckets -> distance 2400+1600=4000m, active_cal 180+120=300, total_cal 260+200=460, active_time 1200+900=2100s)
        _shds_item(
            cycle_id,
            t(9, 0),
            "activity_summary",
            f"shds:activity_summary:{day_utc.isoformat()}T08",
            {
                "distance_meters": 2400.0,
                "active_time_seconds": 1200,
                "extra_metrics": {
                    "active_calories_kcal": {"value": 180.0, "unit": "kcal"},
                    "total_calories_kcal": {"value": 260.0, "unit": "kcal"},
                },
            },
        ),
        _shds_item(
            cycle_id,
            t(10, 0),
            "activity_summary",
            f"shds:activity_summary:{day_utc.isoformat()}T09",
            {
                "distance_meters": 1600.0,
                "active_time_seconds": 900,
                "extra_metrics": {
                    "active_calories_kcal": {"value": 120.0, "unit": "kcal"},
                    "total_calories_kcal": {"value": 200.0, "unit": "kcal"},
                },
            },
        ),
        # 5. floors_climbed (sum 3.0 + 4.0 = 7.0)
        _shds_item(
            cycle_id,
            t(9, 30),
            "floors_climbed",
            "shds:floors:uid-fl-1",
            {"floors_climbed": 3.0, "unit": "floors"},
        ),
        _shds_item(
            cycle_id,
            t(11, 15),
            "floors_climbed",
            "shds:floors:uid-fl-2",
            {"floors_climbed": 4.0, "unit": "floors"},
        ),
        # 6. exercise_session (+ VO2 max)
        _shds_item(
            cycle_id,
            t(10, 45),
            "exercise_session",
            "shds:exercise:uid-ex-1",
            {
                "workout_session_id": "shds:exercise:uid-ex-1",
                "activity_record_id": "shds:exercise:uid-ex-1",
                "workout_type": "running",
                "workout_duration_minutes": 42,
                "activity_minutes": 42,
                "vo2_max": 48.5,
                "distance_meters": 6200.0,
                "calories_kcal": 410.0,
            },
            phase="workout",
        ),
        # 7. body_composition (all 12 fields)
        _shds_item(
            cycle_id,
            t(8, 5),
            "body_composition",
            "shds:body_composition:uid-bc-1",
            {
                "body_composition": {
                    "weight_kg": 76.4,
                    "height_cm": 180.0,
                    "bmi": 23.6,
                    "basal_metabolic_rate_kcal": 1780,
                    "body_fat_pct": 16.5,
                    "body_fat_mass_kg": 12.6,
                    "fat_free_mass_kg": 63.8,
                    "fat_free_pct": 83.5,
                    "skeletal_muscle_pct": 46.2,
                    "skeletal_muscle_mass_kg": 35.3,
                    "muscle_mass_kg": 60.4,
                    "total_body_water_l": 46.7,
                }
            },
        ),
        # 8. nutrition_intake (2 meals; deliberately omit vitamin_c_mg & iron_mg to test missing vs 0)
        _shds_item(
            cycle_id,
            t(8, 30),
            "nutrition_intake",
            "shds:nutrition:uid-nut-1",
            {
                "nutrition": {
                    "calories_kcal": 550.0,
                    "protein_g": 32.0,
                    "carbohydrate_g": 60.0,
                    "total_fat_g": 18.0,
                    "dietary_fiber_g": 8.5,
                    "sodium_mg": 420.0,
                    "caffeine_mg": 95.0,
                }
            },
        ),
        _shds_item(
            cycle_id,
            t(11, 30),
            "nutrition_intake",
            "shds:nutrition:uid-nut-2",
            {
                "nutrition": {
                    "calories_kcal": 720.0,
                    "protein_g": 45.0,
                    "carbohydrate_g": 75.0,
                    "total_fat_g": 22.0,
                    "dietary_fiber_g": 6.5,
                    "sodium_mg": 680.0,
                }
            },
        ),
        # 9. water_intake (2 entries -> 450 + 550 = 1000 ml)
        _shds_item(
            cycle_id,
            t(8, 15),
            "water_intake",
            "shds:water:uid-w-1",
            {"water_intake_ml": 450.0, "unit": "ml"},
        ),
        _shds_item(
            cycle_id,
            t(11, 0),
            "water_intake",
            "shds:water:uid-w-2",
            {"water_intake_ml": 550.0, "unit": "ml"},
        ),
        # 10. skin_temperature
        _shds_item(
            cycle_id,
            t(5, 30),
            "skin_temperature",
            "shds:skin_temp:uid-st-1",
            {"skin_temperature_c": 35.8, "unit": "celsius"},
        ),
        # 11. body_temperature
        _shds_item(
            cycle_id,
            t(8, 10),
            "body_temperature",
            "shds:body_temp:uid-bt-1",
            {"body_temperature_c": 36.6, "unit": "celsius"},
        ),
        # 12. nocturnal_spo2 (tagged non-substituting for Mode 2)
        _shds_item(
            cycle_id,
            t(4, 30),
            "nocturnal_spo2",
            "shds:spo2:uid-spo2-1",
            {"substitutes_mode2_live_spo2": False, "spo2_min": 94, "spo2_max": 99},
            spo2=97,
        ),
        # 13. blood_glucose
        _shds_item(
            cycle_id,
            t(8, 0),
            "blood_glucose",
            "shds:glucose:uid-bg-1",
            {"blood_glucose_mmol_l": 5.2, "unit": "mmol/L", "meal_status": "FASTING"},
        ),
    ]


def test_all_13_virtual_metric_shelves_ingest_and_aggregate_deterministically(tmp_path: Path):
    """All 13 Virtual Metric Shelves ingest into unified health_measurements & aggregate deterministically."""
    assert len(VIRTUAL_METRIC_SHELVES) == 13
    engine, SessionFactory = _create_isolated_db(tmp_path)
    session = SessionFactory()
    try:
        anchor = datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc)
        _seed_active_cycle(session, "pat_13", "cyc_13", anchor)
        target_day = date(2026, 11, 11)
        items = _build_all_13_shelves_fixtures("cyc_13", target_day)

        batch = HealthMeasurementCreateBatch(
            cycle_id="cyc_13",
            measurements=items,
            replace_existing_external_ids=True,
        )
        repo = HealthMeasurementRepository(session)
        recs, is_new_flags, del_cnt, rep_cnt = repo.ingest_batch_with_reconcile(
            batch.measurements,
            cycle_id="cyc_13",
            deleted_record_ids=batch.deleted_record_ids,
            replace_existing_external_ids=batch.replace_existing_external_ids,
        )
        assert len(recs) == len(items)
        assert sum(1 for f in is_new_flags if f) == len(items)
        assert del_cnt == 0
        assert rep_cnt == 0

        # Deterministic Backend Wellness aggregation over target_day
        svc = WellnessDailyService(db=session, now_provider=lambda: datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc))
        win_start = datetime(2026, 11, 11, 0, 0, tzinfo=timezone.utc)
        win_end = datetime(2026, 11, 12, 0, 0, tzinfo=timezone.utc)
        measurements = svc.gather_genuine_measurements("cyc_13", win_start, win_end)
        summary = svc.build_factual_biometrics_summary(
            measurements,
            window_start=win_start,
            window_end=win_end,
            user_timezone="UTC",
            cycle_id="cyc_13",
        )

        # 1. Sleep + Sleep Score
        assert summary.sleep is not None
        assert summary.sleep.sleep_hours == pytest.approx(7.2)
        assert summary.sleep.sleep_score == pytest.approx(86.0)
        assert summary.sleep.is_confirmed_wake_up is True
        # 2. Energy Score
        assert summary.other_metrics is not None
        em = summary.other_metrics.additional_metrics
        assert em["energy_score"].avg_value == pytest.approx(82.0)
        # 3. Steps (sum of 2 hourly buckets)
        assert summary.activity is not None
        assert summary.activity.step_count == 6000
        # 4. Activity Summary (sum of 2 hourly buckets; exercise distance NOT double-counted!)
        assert summary.activity.active_calories_kcal == pytest.approx(300.0)
        assert summary.activity.total_calories_kcal == pytest.approx(460.0)
        assert summary.activity.distance_meters == pytest.approx(4000.0)
        assert em["active_time_seconds"].total_value == pytest.approx(2100.0)
        # 5. Floors Climbed
        assert summary.activity.floors_climbed == pytest.approx(7.0)
        # 6. Exercise + VO2 max
        assert len(summary.activity.workouts) == 1
        assert summary.activity.workouts[0].duration_minutes == 42
        assert em["vo2_max"].avg_value == pytest.approx(48.5)
        # 7. Body Composition
        assert em["weight_kg"].avg_value == pytest.approx(76.4)
        assert em["body_fat_pct"].avg_value == pytest.approx(16.5)
        assert em["bmi"].avg_value == pytest.approx(23.6)
        assert em["basal_metabolic_rate_kcal"].avg_value == pytest.approx(1780.0)
        assert em["total_body_water_l"].avg_value == pytest.approx(46.7)
        # 8. Nutrition (sum of 2 meals; omitted micronutrients strictly missing, NOT 0!)
        assert em["nutrition_calories_kcal"].total_value == pytest.approx(1270.0)
        assert em["nutrition_protein_g"].total_value == pytest.approx(77.0)
        assert em["nutrition_carbohydrate_g"].total_value == pytest.approx(135.0)
        assert em["nutrition_total_fat_g"].total_value == pytest.approx(40.0)
        assert em["nutrition_caffeine_mg"].total_value == pytest.approx(95.0)
        assert "nutrition_vitamin_c_mg" not in em
        assert "nutrition_iron_mg" not in em
        # 9. Water Intake
        assert em["water_intake_ml"].total_value == pytest.approx(1000.0)
        # 10. Skin Temperature
        assert summary.other_metrics.skin_temperature_c is not None
        assert summary.other_metrics.skin_temperature_c.avg_value == pytest.approx(35.8)
        # 11. Body Temperature
        assert em["body_temperature_c"].avg_value == pytest.approx(36.6)
        # 12. Nocturnal SpO2
        assert summary.spo2 is not None
        assert summary.spo2.avg_spo2 == pytest.approx(97.0)
        assert summary.spo2.min_spo2 == 97
        # 13. Blood Glucose
        assert em["blood_glucose_mmol_l"].avg_value == pytest.approx(5.2)

        # Verify scalar Wellness metrics expose all shelves cleanly & preserve missing vs 0
        metrics_map = svc.build_user_wellness_metrics(summary)
        assert metrics_map["sleep_score"] == pytest.approx(86.0)
        assert metrics_map["energy_score"] == pytest.approx(82.0)
        assert metrics_map["steps"] == 6000
        assert metrics_map["floors_climbed"] == pytest.approx(7.0)
        assert metrics_map["distance_meters"] == pytest.approx(4000.0)
        assert metrics_map["vo2_max"] == pytest.approx(48.5)
        assert metrics_map["water_intake_ml"] == pytest.approx(1000.0)
        assert metrics_map["nutrition_calories_kcal"] == pytest.approx(1270.0)
        assert metrics_map["weight_kg"] == pytest.approx(76.4)
        assert metrics_map["skin_temperature_median_c"] == pytest.approx(35.8)
        assert metrics_map["body_temperature_median_c"] == pytest.approx(36.6)
        assert metrics_map["blood_glucose_median_mmol_l"] == pytest.approx(5.2)
        assert "nutrition_vitamin_c_mg" not in metrics_map
    finally:
        session.close()
        engine.dispose()


def test_idempotency_atomic_bucket_replace_and_atomic_delete_rollback(tmp_path: Path):
    """Re-sync yields 0 duplicates; hourly bucket update replaces atomically; delete-only & tx rollback are atomic."""
    engine, SessionFactory = _create_isolated_db(tmp_path, "hr04_atomic.db")
    session = SessionFactory()
    try:
        anchor = datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc)
        _seed_active_cycle(session, "pat_at", "cyc_at", anchor)
        repo = HealthMeasurementRepository(session)
        ts = datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)

        step_v1 = _shds_item(
            "cyc_at",
            ts,
            "steps",
            "shds:steps:2026-11-11T08",
            {"steps": 500, "step_record_id": "shds:steps:2026-11-11T08"},
            update_ver="fp_500",
        )
        recs1, flags1, del1, rep1 = repo.ingest_batch_with_reconcile(
            [step_v1], cycle_id="cyc_at", replace_existing_external_ids=True
        )
        assert sum(1 for f in flags1 if f) == 1
        assert rep1 == 0

        # Exact re-sync -> idempotent 0 duplicates
        recs2, flags2, del2, rep2 = repo.ingest_batch_with_reconcile(
            [step_v1], cycle_id="cyc_at", replace_existing_external_ids=True
        )
        assert sum(1 for f in flags2 if f) == 0
        assert sum(1 for f in flags2 if not f) == 1

        # Updated hourly bucket (500 -> 850) -> atomic single-tx replace, sum is strictly 850 (NOT 1350!)
        step_v2 = _shds_item(
            "cyc_at",
            ts,
            "steps",
            "shds:steps:2026-11-11T08",
            {"steps": 850, "step_record_id": "shds:steps:2026-11-11T08"},
            update_ver="fp_850",
        )
        recs3, flags3, del3, rep3 = repo.ingest_batch_with_reconcile(
            [step_v2], cycle_id="cyc_at", replace_existing_external_ids=True
        )
        assert sum(1 for f in flags3 if f) == 1
        assert rep3 == 1

        svc = WellnessDailyService(db=session, now_provider=lambda: ts + timedelta(hours=1))
        win_start, win_end = ts - timedelta(hours=2), ts + timedelta(hours=2)
        rows = svc.gather_genuine_measurements("cyc_at", win_start, win_end)
        summary = svc.build_factual_biometrics_summary(rows, window_start=win_start, window_end=win_end, cycle_id="cyc_at")
        assert summary.activity is not None
        assert summary.activity.step_count == 850

        # Simulate DB failure mid-transaction on v3 -> rollback preserves v2 active (ZERO gap!)
        step_v3 = _shds_item(
            "cyc_at",
            ts,
            "steps",
            "shds:steps:2026-11-11T08",
            {"steps": 999, "step_record_id": "shds:steps:2026-11-11T08"},
            update_ver="fp_999",
        )
        with patch.object(session, "commit", side_effect=RuntimeError("simulated mid-tx failure")):
            with pytest.raises(RuntimeError, match="simulated mid-tx failure"):
                repo.ingest_batch_with_reconcile(
                    [step_v3], cycle_id="cyc_at", replace_existing_external_ids=True
                )

        rows_after_fail = svc.gather_genuine_measurements("cyc_at", win_start, win_end)
        assert len(rows_after_fail) == 1
        summary_after_fail = svc.build_factual_biometrics_summary(
            rows_after_fail, window_start=win_start, window_end=win_end, cycle_id="cyc_at"
        )
        assert summary_after_fail.activity.step_count == 850

        # Delete-only batch accepted by schema and removes record from Wellness aggregates
        del_batch = HealthMeasurementCreateBatch(
            cycle_id="cyc_at",
            measurements=[],
            deleted_record_ids=["shds:steps:2026-11-11T08"],
        )
        _, _, del_cnt, _ = repo.ingest_batch_with_reconcile(
            del_batch.measurements,
            cycle_id="cyc_at",
            deleted_record_ids=del_batch.deleted_record_ids,
        )
        assert del_cnt == 1
        rows_after_del = svc.gather_genuine_measurements("cyc_at", win_start, win_end)
        assert len(rows_after_del) == 0
    finally:
        session.close()
        engine.dispose()


def test_three_way_dedup_and_safe_source_switch_zero_double_counting(tmp_path: Path):
    """3-way SpO2 dedup across Sensor SDK / Data SDK / Health Connect + safe source switch without double-summing."""
    engine, SessionFactory = _create_isolated_db(tmp_path, "hr04_dedup.db")
    session = SessionFactory()
    try:
        anchor = datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc)
        _seed_active_cycle(session, "pat_dd", "cyc_dd", anchor)
        repo = HealthMeasurementRepository(session)

        # 1. Three-way +/-2s SpO2 dedup: Sensor SDK -> Data SDK (+1s) -> Health Connect (+2s)
        t_spo2 = datetime(2026, 11, 11, 4, 0, 0, tzinfo=timezone.utc)
        sensor_spo2 = HealthMeasurementCreate(
            cycle_id="cyc_dd",
            measured_at=t_spo2,
            source="watch_sensor",
            spo2=98,
            is_simulated=False,
            is_historical=False,
            ingestion_mode="live",
            raw_metadata={
                "transport_origin": "samsung_health_sensor_sdk",
                "idempotency_key": "wsdk:spo2:1",
            },
        )
        data_sdk_spo2 = _shds_item(
            "cyc_dd",
            t_spo2 + timedelta(seconds=1),
            "nocturnal_spo2",
            "shds:spo2:dup1",
            {"substitutes_mode2_live_spo2": False},
            spo2=98,
        )
        hc_spo2 = HealthMeasurementCreate(
            cycle_id="cyc_dd",
            measured_at=t_spo2 + timedelta(seconds=2),
            source="watch_sensor",
            spo2=98,
            is_simulated=False,
            is_historical=False,
            ingestion_mode="sync_backfill",
            raw_metadata={
                "transport_origin": "health_connect",
                "hc_record_id": "hc-spo2-1",
                "idempotency_key": "hc:spo2:dup1",
            },
        )
        _, flags_spo2, _, _ = repo.ingest_batch_with_reconcile(
            [sensor_spo2, data_sdk_spo2, hc_spo2], cycle_id="cyc_dd"
        )
        assert sum(1 for f in flags_spo2 if f) == 1
        assert sum(1 for f in flags_spo2 if not f) == 2

        # 2. Safe source switch on Nov 11: BOTH Data SDK and Health Connect have steps ->
        #    Wellness MUST prefer Data SDK and NOT double-sum!
        #    On Nov 12 (simulated 2003 fallback day): ONLY Health Connect has steps -> MUST be counted!
        shds_day1_steps = _shds_item(
            "cyc_dd",
            datetime(2026, 11, 11, 10, 0, tzinfo=timezone.utc),
            "steps",
            "shds:steps:2026-11-11T09",
            {"steps": 4000, "step_record_id": "shds:steps:2026-11-11T09"},
        )
        hc_day1_steps = HealthMeasurementCreate(
            cycle_id="cyc_dd",
            measured_at=datetime(2026, 11, 11, 10, 5, tzinfo=timezone.utc),
            source="watch_sensor",
            is_simulated=False,
            is_historical=False,
            ingestion_mode="sync_backfill",
            raw_metadata={
                "transport_origin": "health_connect",
                "canonical_metric": "steps",
                "hc_record_id": "hc-steps-day1",
                "external_record_id": "hc:steps:hc-steps-day1",
                "idempotency_key": "hc:steps:day1:v1",
                "steps": 4000,
                "step_record_id": "hc:steps:hc-steps-day1",
            },
        )
        hc_day2_steps = HealthMeasurementCreate(
            cycle_id="cyc_dd",
            measured_at=datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc),
            source="watch_sensor",
            is_simulated=False,
            is_historical=False,
            ingestion_mode="sync_backfill",
            raw_metadata={
                "transport_origin": "health_connect",
                "canonical_metric": "steps",
                "hc_record_id": "hc-steps-day2",
                "external_record_id": "hc:steps:hc-steps-day2",
                "idempotency_key": "hc:steps:day2:v1",
                "steps": 3250,
                "step_record_id": "hc:steps:hc-steps-day2",
            },
        )
        repo.ingest_batch_with_reconcile(
            [shds_day1_steps, hc_day1_steps, hc_day2_steps], cycle_id="cyc_dd"
        )

        # Also test P-5 physical catch: overlapping SHDS + HC exercise_session on day1 must NOT double-count
        # workouts/active_minutes, while HC-only exercise_session on day2 MUST be preserved!
        shds_day1_ex = _shds_item(
            "cyc_dd",
            datetime(2026, 11, 11, 11, 0, tzinfo=timezone.utc),
            "exercise_session",
            "shds:exercise:day1-walk",
            {
                "workout_session_id": "shds:exercise:day1-walk",
                "activity_record_id": "shds:exercise:day1-walk",
                "workout_type": "walking",
                "workout_duration_minutes": 25,
                "activity_minutes": 25,
            },
            phase="workout",
        )
        hc_day1_ex = HealthMeasurementCreate(
            cycle_id="cyc_dd",
            measured_at=datetime(2026, 11, 11, 11, 0, tzinfo=timezone.utc),
            source="watch_sensor",
            is_simulated=False,
            is_historical=False,
            ingestion_mode="sync_backfill",
            phase="workout",
            raw_metadata={
                "transport_origin": "health_connect",
                "canonical_metric": "exercise_session",
                "hc_record_id": "hc-ex-day1",
                "external_record_id": "hc:exercise:hc-ex-day1",
                "idempotency_key": "hc:ex:day1:v1",
                "workout_session_id": "hc:exercise:hc-ex-day1",
                "activity_record_id": "hc:exercise:hc-ex-day1",
                "workout_type": "walking",
                "workout_duration_minutes": 25,
                "activity_minutes": 25,
            },
        )
        hc_day2_ex = HealthMeasurementCreate(
            cycle_id="cyc_dd",
            measured_at=datetime(2026, 11, 12, 11, 0, tzinfo=timezone.utc),
            source="watch_sensor",
            is_simulated=False,
            is_historical=False,
            ingestion_mode="sync_backfill",
            phase="workout",
            raw_metadata={
                "transport_origin": "health_connect",
                "canonical_metric": "exercise_session",
                "hc_record_id": "hc-ex-day2",
                "external_record_id": "hc:exercise:hc-ex-day2",
                "idempotency_key": "hc:ex:day2:v1",
                "workout_session_id": "hc:exercise:hc-ex-day2",
                "activity_record_id": "hc:exercise:hc-ex-day2",
                "workout_type": "walking",
                "workout_duration_minutes": 30,
                "activity_minutes": 30,
            },
        )
        repo.ingest_batch_with_reconcile(
            [shds_day1_ex, hc_day1_ex, hc_day2_ex], cycle_id="cyc_dd"
        )

        svc = WellnessDailyService(db=session, now_provider=lambda: datetime(2026, 11, 12, 12, 0, tzinfo=timezone.utc))
        d1_start = datetime(2026, 11, 11, 0, 0, tzinfo=timezone.utc)
        d1_end = datetime(2026, 11, 12, 0, 0, tzinfo=timezone.utc)
        rows_d1 = svc.gather_genuine_measurements("cyc_dd", d1_start, d1_end)
        sum_d1 = svc.build_factual_biometrics_summary(
            rows_d1, window_start=d1_start, window_end=d1_end, user_timezone="UTC", cycle_id="cyc_dd"
        )
        assert sum_d1.activity is not None
        assert sum_d1.activity.step_count == 4000  # strictly NOT 8000!
        assert len(sum_d1.activity.workouts) == 1  # strictly NOT 2!
        assert sum_d1.activity.activity_minutes == 25  # strictly NOT 50!

        d2_start = datetime(2026, 11, 12, 0, 0, tzinfo=timezone.utc)
        d2_end = datetime(2026, 11, 13, 0, 0, tzinfo=timezone.utc)
        rows_d2 = svc.gather_genuine_measurements("cyc_dd", d2_start, d2_end)
        sum_d2 = svc.build_factual_biometrics_summary(
            rows_d2, window_start=d2_start, window_end=d2_end, user_timezone="UTC", cycle_id="cyc_dd"
        )
        assert sum_d2.activity is not None
        assert sum_d2.activity.step_count == 3250  # Health Connect fallback fully active!
        assert len(sum_d2.activity.workouts) == 1  # Non-overlapping HC workout preserved!
        assert sum_d2.activity.activity_minutes == 30
    finally:
        session.close()
        engine.dispose()


def test_neo_cycle_isolation_and_delete_scoping(tmp_path: Path):
    """Cycle 1 records never leak into Cycle 2; Cycle 2 deletes cannot touch Cycle 1."""
    engine, SessionFactory = _create_isolated_db(tmp_path, "hr04_neo.db")
    session = SessionFactory()
    try:
        t0 = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
        t1 = datetime(2026, 11, 10, 8, 0, tzinfo=timezone.utc)
        _seed_active_cycle(session, "pat_neo", "cyc_1", t0, create_patient=True)
        repo = HealthMeasurementRepository(session)

        c1_item = _shds_item(
            "cyc_1",
            datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc),
            "steps",
            "shds:steps:shared-ext-id",
            {"steps": 5000, "step_record_id": "shds:steps:shared-ext-id"},
        )
        repo.ingest_batch_with_reconcile([c1_item], cycle_id="cyc_1")

        # Close Cycle 1 and start Cycle 2 (NEO)
        c1 = session.query(MedicalCycle).filter(MedicalCycle.cycle_id == "cyc_1").first()
        c1.status = "completed"
        c1.closed_at = t1
        session.commit()
        _seed_active_cycle(session, "pat_neo", "cyc_2", t1, create_patient=False)

        c2_item = _shds_item(
            "cyc_2",
            datetime(2026, 11, 11, 10, 0, tzinfo=timezone.utc),
            "steps",
            "shds:steps:cyc2-id",
            {"steps": 1200, "step_record_id": "shds:steps:cyc2-id"},
        )
        # Attempt to delete Cycle 1 external ID from Cycle 2 batch -> MUST NOT delete Cycle 1 row!
        _, flags, del_cnt, _ = repo.ingest_batch_with_reconcile(
            [c2_item],
            cycle_id="cyc_2",
            deleted_record_ids=["shds:steps:shared-ext-id"],
            replace_existing_external_ids=True,
        )
        assert sum(1 for f in flags if f) == 1
        assert del_cnt == 0

        svc = WellnessDailyService(db=session, now_provider=lambda: datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc))
        s_all = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        e_all = datetime(2026, 11, 12, 0, 0, tzinfo=timezone.utc)
        c1_rows = svc.gather_genuine_measurements("cyc_1", s_all, e_all)
        c2_rows = svc.gather_genuine_measurements("cyc_2", s_all, e_all)
        assert len(c1_rows) == 1
        assert len(c2_rows) == 1
        sum_c2 = svc.build_factual_biometrics_summary(c2_rows, window_start=s_all, window_end=e_all, cycle_id="cyc_2")
        assert sum_c2.activity.step_count == 1200
    finally:
        session.close()
        engine.dispose()


def test_unbounded_period_fetch_no_200_1000_2000_truncation(tmp_path: Path):
    """2150 continuous HR points + all 13 shelves + 250 prior baseline points -> ZERO truncation."""
    engine, SessionFactory = _create_isolated_db(tmp_path, "hr04_unbounded.db")
    session = SessionFactory()
    try:
        anchor = datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc)
        _seed_active_cycle(session, "pat_ub", "cyc_ub", anchor)

        # Insert 250 prior-baseline resting HR points (Nov 9) to prove _resolve_threshold_context uses limit=0 (not 200)
        prior_base = datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc)
        prior_rows = [
            HealthMeasurement(
                cycle_id="cyc_ub",
                measured_at=prior_base + timedelta(seconds=i * 10),
                pulse=62 + (i % 5),
                source="watch_sensor",
                is_simulated=False,
                is_historical=False,
                raw_metadata={"ingestion_mode": "live", "transport_origin": "samsung_health_sensor_sdk", "idempotency_key": f"prior_hr_{i}"},
            )
            for i in range(250)
        ]
        # Insert 2150 HR points on Nov 11 (exceeding 200, 1000, AND 2000!)
        day_base = datetime(2026, 11, 11, 6, 0, tzinfo=timezone.utc)
        hr_rows = [
            HealthMeasurement(
                cycle_id="cyc_ub",
                measured_at=day_base + timedelta(seconds=i),
                pulse=70 + (i % 10),
                source="watch_sensor",
                is_simulated=False,
                is_historical=False,
                raw_metadata={"ingestion_mode": "live", "transport_origin": "samsung_health_sensor_sdk", "idempotency_key": f"day_hr_{i}"},
            )
            for i in range(2150)
        ]
        session.add_all(prior_rows + hr_rows)
        session.commit()

        # Also ingest all 13 Virtual Metric Shelves on Nov 11
        repo = HealthMeasurementRepository(session)
        shelves = _build_all_13_shelves_fixtures("cyc_ub", date(2026, 11, 11))
        repo.ingest_batch_with_reconcile(shelves, cycle_id="cyc_ub")

        svc = WellnessDailyService(db=session, now_provider=lambda: datetime(2026, 11, 11, 12, 0, tzinfo=timezone.utc))
        win_start = datetime(2026, 11, 11, 0, 0, tzinfo=timezone.utc)
        win_end = datetime(2026, 11, 12, 0, 0, tzinfo=timezone.utc)
        fetched = svc.gather_genuine_measurements("cyc_ub", win_start, win_end)
        assert len(fetched) == 2150 + len(shelves)

        summary = svc.build_factual_biometrics_summary(
            fetched, window_start=win_start, window_end=win_end, user_timezone="UTC", cycle_id="cyc_ub"
        )
        assert summary.heart_rate is not None
        assert summary.heart_rate.sample_count == 2150
        assert summary.activity.step_count == 6000
        assert summary.sleep.sleep_score == pytest.approx(86.0)
        assert summary.other_metrics.additional_metrics["energy_score"].avg_value == pytest.approx(82.0)

        # Verify prior baseline threshold context streams unbounded prior history (never capped at 200/1000/2000!)
        observed_list_limits: List[int] = []
        streamed_legacy_batches = 0
        orig_list_by_cycle = svc.measurement_repo.list_by_cycle
        orig_iter_legacy = svc.measurement_repo.iter_legacy_batches

        def _spy_list_by_cycle(*args, **kwargs):
            observed_list_limits.append(kwargs.get("limit", -1))
            return orig_list_by_cycle(*args, **kwargs)

        def _spy_iter_legacy(*args, **kwargs):
            nonlocal streamed_legacy_batches
            for batch in orig_iter_legacy(*args, **kwargs):
                streamed_legacy_batches += 1
                yield batch

        with patch.object(svc.measurement_repo, "list_by_cycle", side_effect=_spy_list_by_cycle):
            with patch.object(svc.measurement_repo, "iter_legacy_batches", side_effect=_spy_iter_legacy):
                threshold_ctx = svc._resolve_threshold_context("cyc_ub", before_dt=win_start)
        assert threshold_ctx is not None
        assert all(lim == 0 for lim in observed_list_limits)
        assert streamed_legacy_batches >= 1
        assert threshold_ctx.baseline_pulse_bpm == 64
    finally:
        session.close()
        engine.dispose()


@pytest.mark.anyio
async def test_wellness_triggers_mock_ai_context_and_report_immutability(tmp_path: Path):
    """
    Verifies:
    1. Samsung Data SDK SLEEP (`event="sleep_end"`) satisfies WAKE_UP trigger.
    2. Prepared Wellness context passed to mock AI gateway includes ALL 13 Virtual Metric Shelves
       as deterministic Backend aggregates (ZERO raw double-counting).
    3. Already-persisted Wellness report is NEVER auto-recomputed when late records arrive later.
    4. SCHEDULED_MIDDAY (12:00) works cleanly on the next day when no wake-up occurred.
    """
    engine, SessionFactory = _create_isolated_db(tmp_path, "hr04_wellness_ai.db")
    session = SessionFactory()
    captured_requests: List[Dict[str, Any]] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        model_out = {
            "observed_trends": [
                "Сон 7.2 ч (Sleep Score 86), Energy Score 82.",
                "Активность: 6000 шагов, дистанция 4000 м, 7 этажей, бег 42 мин (VO2 max 48.5).",
            ],
            "limitations_and_gaps": ["АД в окне не измерялось."],
            "questionable_measurements": [],
            "summary_for_athena": "Все 13 полок агрегированы детерминированно без двойного счёта.",
        }
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps(model_out, ensure_ascii=False)}]}}
                ]
            },
        )

    try:
        # Anchor T0 = 2026-11-11 00:00 UTC (Day 1 = Nov 11, Day 2 = Nov 12)
        anchor = datetime(2026, 11, 11, 0, 0, tzinfo=timezone.utc)
        _seed_active_cycle(session, "pat_ai", "cyc_ai", anchor)
        repo = HealthMeasurementRepository(session)
        day1 = date(2026, 11, 11)
        repo.ingest_batch_with_reconcile(_build_all_13_shelves_fixtures("cyc_ai", day1), cycle_id="cyc_ai")

        # Add a resting HR inside the wake-up window (before 08:15)
        repo.ingest_batch_with_reconcile(
            [
                HealthMeasurementCreate(
                    cycle_id="cyc_ai",
                    measured_at=datetime(2026, 11, 11, 7, 55, tzinfo=timezone.utc),
                    source="watch_sensor",
                    pulse=61,
                    is_simulated=False,
                    is_historical=False,
                    ingestion_mode="live",
                    phase="resting",
                    raw_metadata={"context": "resting", "idempotency_key": "hr_rest_1"},
                )
            ],
            cycle_id="cyc_ai",
        )

        gateway = GeminiGateway(
            api_key="mock-key",
            transport=httpx.MockTransport(_mock_handler),
            max_retries=1,
            sleep_func=lambda _: None,
        )
        # Evaluate at 11:45 UTC on Day 1 (after all 13 synthetic Day 1 shelves up to 11:30, before 12:00 midday!)
        clock = _Clock(datetime(2026, 11, 11, 11, 45, tzinfo=timezone.utc))
        svc = WellnessDailyService(db=session, gateway=gateway, now_provider=clock.now)

        # 1. Evaluate WAKE_UP trigger from Samsung Health Data SDK SLEEP `sleep_end`
        trigger = svc.evaluate_trigger("cyc_ai", calendar_week=1, calendar_day=1, as_of=clock.now())
        assert trigger == WellnessTriggerType.WAKE_UP

        # 2. Process Wellness report & capture actual prepared factual context sent to AI gateway
        report1, is_new1 = await svc.process_wellness_for_day(
            cycle_id="cyc_ai",
            calendar_week=1,
            calendar_day=1,
            trigger=trigger,
            as_of=clock.now(),
        )
        assert is_new1 is True
        assert report1.status == WellnessStatus.READY
        assert report1.trigger == WellnessTriggerType.WAKE_UP
        assert len(captured_requests) == 1

        prompt_text = json.dumps(captured_requests[0], ensure_ascii=False)
        for expected_snippet in [
            "sleep_score",
            "86",
            "energy_score",
            "82",
            "6000",
            "4000",
            "48.5",
            "76.4",
            "1270",
            "1000",
            "35.8",
            "36.6",
            "5.2",
        ]:
            assert expected_snippet in prompt_text, f"Missing '{expected_snippet}' in prepared Wellness AI context!"

        # 3. Late record arrives for Day 1 -> already-formed report MUST NOT be auto-recomputed!
        late_water = _shds_item(
            "cyc_ai",
            datetime(2026, 11, 11, 11, 50, tzinfo=timezone.utc),
            "water_intake",
            "shds:water:uid-late-1",
            {"water_intake_ml": 500.0},
        )
        repo.ingest_batch_with_reconcile([late_water], cycle_id="cyc_ai")
        clock.set(datetime(2026, 11, 11, 12, 30, tzinfo=timezone.utc))
        report1_again, is_new_again = await svc.process_wellness_for_day(
            cycle_id="cyc_ai",
            calendar_week=1,
            calendar_day=1,
            trigger=WellnessTriggerType.SCHEDULED_MIDDAY,
            as_of=clock.now(),
        )
        assert is_new_again is False
        assert report1_again.report_id == report1.report_id
        assert len(captured_requests) == 1  # ZERO extra AI calls!

        # 4. Day 2 at 12:05 UTC with no sleep_end -> SCHEDULED_MIDDAY fires cleanly
        repo.ingest_batch_with_reconcile(
            [
                _shds_item(
                    "cyc_ai",
                    datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc),
                    "steps",
                    "shds:steps:2026-11-12T09",
                    {"steps": 2200, "step_record_id": "shds:steps:2026-11-12T09"},
                )
            ],
            cycle_id="cyc_ai",
        )
        clock.set(datetime(2026, 11, 12, 12, 5, tzinfo=timezone.utc))
        trigger_d2 = svc.evaluate_trigger("cyc_ai", calendar_week=1, calendar_day=2, as_of=clock.now())
        assert trigger_d2 == WellnessTriggerType.SCHEDULED_MIDDAY
    finally:
        session.close()
        engine.dispose()


def test_high2_hc_fallback_standalone_caffeine_and_vitamins_nutrition_accepted(tmp_path: Path):
    """HIGH-2 regression: HC NutritionRecord with ONLY caffeine_mg / vitamin_a_ug / vitamin_c_mg passes schema & aggregates."""
    engine, SessionFactory = _create_isolated_db(tmp_path, "hr04_high2.db")
    session = SessionFactory()
    try:
        anchor = datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc)
        _seed_active_cycle(session, "pat_h2", "cyc_h2", anchor)
        repo = HealthMeasurementRepository(session)
        ts = datetime(2026, 11, 11, 9, 0, tzinfo=timezone.utc)

        coffee_only = HealthMeasurementCreate(
            cycle_id="cyc_h2",
            measured_at=ts,
            source="watch_sensor",
            is_simulated=False,
            is_historical=False,
            ingestion_mode="sync_backfill",
            raw_metadata={
                "transport_origin": "health_connect",
                "canonical_metric": "nutrition_intake",
                "hc_record_id": "hc-nut-coffee",
                "idempotency_key": "hc:nut:coffee:1",
                "nutrition": {"caffeine_mg": 95.0},
            },
        )
        vitamins_only = HealthMeasurementCreate(
            cycle_id="cyc_h2",
            measured_at=ts + timedelta(minutes=15),
            source="watch_sensor",
            is_simulated=False,
            is_historical=False,
            ingestion_mode="sync_backfill",
            raw_metadata={
                "transport_origin": "health_connect",
                "canonical_metric": "nutrition_intake",
                "hc_record_id": "hc-nut-vit",
                "idempotency_key": "hc:nut:vit:1",
                "nutrition": {"vitamin_a_ug": 450.0, "vitamin_c_mg": 120.0},
            },
        )
        batch = HealthMeasurementCreateBatch(
            cycle_id="cyc_h2",
            measurements=[coffee_only, vitamins_only],
        )
        recs, flags, _, _ = repo.ingest_batch_with_reconcile(batch.measurements, cycle_id="cyc_h2")
        assert sum(1 for f in flags if f) == 2

        svc = WellnessDailyService(db=session, now_provider=lambda: ts + timedelta(hours=1))
        rows = svc.gather_genuine_measurements("cyc_h2", ts - timedelta(hours=1), ts + timedelta(hours=1))
        summary = svc.build_factual_biometrics_summary(
            rows, window_start=ts - timedelta(hours=1), window_end=ts + timedelta(hours=1), cycle_id="cyc_h2"
        )
        em = summary.other_metrics.additional_metrics
        assert em["nutrition_caffeine_mg"].total_value == pytest.approx(95.0)
        assert em["nutrition_vitamin_a_ug"].total_value == pytest.approx(450.0)
        assert em["nutrition_vitamin_c_mg"].total_value == pytest.approx(120.0)
    finally:
        session.close()
        engine.dispose()

