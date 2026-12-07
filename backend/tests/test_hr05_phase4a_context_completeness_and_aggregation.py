"""
HR-05 Phase 4A — Clinical Context Completeness & Efficient Aggregation Acceptance Tests.

Runs strictly on isolated temporary SQLite databases with mocked Gemini transport
(live_network_attempts == 0, ZERO real Gemini API calls, ZERO protected DB access).
"""
from __future__ import annotations

import json
import os
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.privacy import PrivacyLevel
from app.security.encryption import EncryptionService, EnvEncryptionKeyProvider
from app.services.athena_daily_journal_service import AthenaDailyJournalService
from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
from app.services.audit_trail_service import AuditTrailService
from app.services.clinical_baseline_service import ClinicalBaselineService
from app.services.gemini_gateway import GeminiGateway
from app.services.lab_revision_consilium_service import LabRevisionConsiliumService
from app.services.primary_consilium_service import PrimaryConsiliumService
from app.services.referral_document_service import ReferralDocumentService
from app.services.telemetry_aggregation_service import (
    ExactIntMetricHistogram,
    aggregate_hr_exact_stats,
    aggregate_telemetry_window,
)
from app.services.telemetry_hr_codec import HrChunkSampleInput, encode_telemetry_hr_chunk
from app.services.weekly_consilium_service import WeeklyConsiliumService
from app.services.wellness_daily_service import WellnessDailyService


def _create_isolated_db(tmp_path: Path, name: str = "hr05_p4a.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _seed_patient_cycle(db: Session, patient_id: str, cycle_id: str, t0: datetime) -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active"))
    if db.get(MedicalCycle, cycle_id) is None:
        db.add(MedicalCycle(cycle_id=cycle_id, patient_id=patient_id, status="active", started_at=t0))
    db.commit()


def _seed_schedule_anchor(db: Session, cycle_id: str, t0: datetime) -> None:
    ModelReportRepository(db).create_next_version(
        cycle_id=cycle_id,
        model="athena-schedule-engine",
        report_type="athena_schedule_anchor",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={"anchor_timestamp_utc": t0.isoformat(), "event_type": "initial_greeting"},
        created_at=t0,
        commit=True,
    )


def _insert_hr_chunks(
    db: Session,
    *,
    cycle_id: str,
    patient_id: str,
    samples_spec: List[tuple[datetime, int, str]],
    chunk_size: int = 300,
) -> int:
    """Directly inserts CODEC_VERSION_V1 TelemetryHrChunk rows in fast batches."""
    chunks_added = 0
    for off in range(0, len(samples_spec), chunk_size):
        sl = samples_spec[off : off + chunk_size]
        chunk_inputs = [
            HrChunkSampleInput(
                measured_at=dt,
                ingested_at=dt,
                pulse=bpm,
                phase=phase,
                source="watch_sensor",
                note="",
                raw_metadata={"ingestion_mode": "batch_sync"},
            )
            for dt, bpm, phase in sl
        ]
        ch = encode_telemetry_hr_chunk(
            cycle_id=cycle_id,
            patient_id=patient_id,
            session_id=None,
            samples=chunk_inputs,
        )
        db.add(ch)
        chunks_added += 1
    db.commit()
    return chunks_added


def _seed_authoritative_baseline(
    db: Session,
    *,
    cycle_id: str,
    patient_id: str,
    median_bpm: int,
    t0: datetime,
) -> None:
    from app.services.clinical_baseline_service import AUTHORITATIVE_CLINICAL_BASELINE_REPORT_TYPE

    ModelReportRepository(db).create_next_version(
        cycle_id=cycle_id,
        model="aegis-clinical-baseline-engine",
        report_type=AUTHORITATIVE_CLINICAL_BASELINE_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "cycle_id": cycle_id,
            "patient_id": patient_id,
            "status": "ready",
            "origin": "watch_24h_history",
            "median_hr_bpm": median_bpm,
            "median_hr_bpm_exact": float(median_bpm),
            "sample_count": 240,
            "computed_at_utc": t0.isoformat(),
            "measurement_period_start_utc": (t0 - timedelta(hours=24)).isoformat(),
            "measurement_period_end_utc": t0.isoformat(),
        },
        created_at=t0,
        commit=True,
    )


async def _noop_sleep(_: float) -> None:
    return None


def _gemini_json_ok(payload: Dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "candidates": [
                {
                    "content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]},
                    "finishReason": "STOP",
                }
            ]
        },
    )


# ==============================================================================
# 1. 24H 57,600+ SAMPLES — ZERO SILENT TRUNCATION, EXACT STATS, BOUNDED AI INPUT
# ==============================================================================


@pytest.mark.anyio
async def test_01_24h_57600_samples_no_silent_truncation_exact_stats_and_audit(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "day_57600.db")
    t0 = datetime(2026, 11, 15, 0, 0, 0, tzinfo=timezone.utc)
    enc = EncryptionService(EnvEncryptionKeyProvider(keys={"k1": os.urandom(32)}, active_kid="k1"))
    audit_svc = AuditTrailService(storage_dir=tmp_path / "audit_p4a", enabled=True, encryption_service=enc)

    try:
        with SessionFactory() as db:
            pat_id, cyc_id = "pat_57600", "cyc_57600"
            _seed_patient_cycle(db, pat_id, cyc_id, t0)
            _seed_schedule_anchor(db, cyc_id, t0)
            ModelReportRepository(db).create_next_version(
                cycle_id=cyc_id,
                model="gemini-2.5-pro",
                report_type="athena_active_strategy",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "active_strategy_text": "Observe resting HR, sleep, and BP.",
                    "clinical_background_text": "Stable baseline.",
                    "deputy_synthesis_text": "Normal baseline.",
                },
                created_at=t0,
                commit=True,
            )

            # Morning clinical records (at T0 + 1h, well BEFORE the last 2,000 HR samples!)
            m_repo = HealthMeasurementRepository(db)
            m_repo.create_batch(
                measurements=[
                    {
                        "systolic": 122,
                        "diastolic": 78,
                        "spo2": 98,
                        "source": "manual_input",
                        "measured_at": t0 + timedelta(hours=1),
                    },
                    {
                        "source": "watch_sensor",
                        "measured_at": t0 + timedelta(hours=7),
                        "raw_metadata": {
                            "sleep_hours": 7.5,
                            "sleep_start": (t0 + timedelta(minutes=30)).isoformat(),
                            "sleep_end": (t0 + timedelta(hours=7, minutes=30)).isoformat(),
                        },
                    },
                    {
                        "source": "watch_sensor",
                        "measured_at": t0 + timedelta(hours=12),
                        "raw_metadata": {"steps": 8450, "step_record_id": "step_b1"},
                    },
                ],
                default_cycle_id=cyc_id,
            )

            # Insert 57,600 HR samples across full 24h (1 sample every 1.5s = 57,600 samples = 192 chunks)
            all_bpms: List[int] = []
            samples_spec: List[tuple[datetime, int, str]] = []
            for i in range(57600):
                dt = t0 + timedelta(milliseconds=i * 1500)
                if 20000 <= i < 21800:
                    bpm = 135 + (i % 15)  # workout burst
                    phase = "workout"
                elif 21800 <= i < 22400:
                    bpm = 92 + (i % 10)  # recovery
                    phase = "recovery_0_10"
                elif i < 16800:
                    bpm = 55 + (i % 8)  # sleep period
                    phase = "standby"
                else:
                    bpm = 66 + (i % 18)  # ordinary daytime
                    phase = "standby"
                all_bpms.append(bpm)
                samples_spec.append((dt, bpm, phase))

            chunks_inserted = _insert_hr_chunks(
                db, cycle_id=cyc_id, patient_id=pat_id, samples_spec=samples_spec, chunk_size=300
            )
            assert chunks_inserted == 192

            gemini_calls: List[str] = []

            def handler(req: httpx.Request) -> httpx.Response:
                gemini_calls.append(req.content.decode("utf-8"))
                return _gemini_json_ok(
                    {
                        "status": "NORMAL",
                        "interpretation": "Full 24h telemetry aggregated accurately.",
                        "observations": ["complete_24h_coverage"],
                        "relevant_changes": [],
                        "contradictions": [],
                        "uncertainties": [],
                        "red_flags": False,
                    }
                )

            gw = GeminiGateway(
                api_key="test-key-p4a",
                transport=httpx.MockTransport(handler),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )
            dj_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: t0 + timedelta(hours=25))
            journal = dj_svc.build_daily_journal(cyc_id, 1, 1, as_of=t0 + timedelta(hours=25))

            bio = journal.wellness_evidence.biometrics
            # 1) ZERO silent truncation: all 57,600 HR chunks + 3 legacy rows counted!
            assert bio.raw_records_count == 57603
            assert bio.heart_rate_summary is not None
            assert bio.heart_rate_summary["sample_count"] == 57600
            assert bio.heart_rate_summary["min_bpm"] == min(all_bpms)
            assert bio.heart_rate_summary["max_bpm"] == max(all_bpms)
            assert bio.heart_rate_summary["avg_bpm"] == round(sum(all_bpms) / len(all_bpms), 1)
            assert bio.heart_rate_summary["median_bpm_exact"] == float(statistics.median(all_bpms))

            # 2) Morning BP, SpO2, sleep, and steps preserved (NOT lost to HR tail!)
            assert bio.blood_pressure_summary is not None
            assert bio.blood_pressure_summary["min_systolic"] == 122
            assert bio.blood_pressure_summary["min_diastolic"] == 78
            assert bio.spo2_summary is not None
            assert bio.spo2_summary["min_spo2"] == 98
            assert bio.sleep_summary and bio.sleep_summary.get("sleep_hours") == 7.5
            assert bio.steps_summary and bio.steps_summary.get("steps") == 8450

            # 3) Phase separation intact (workout, recovery, sleep, ordinary)
            assert bio.heart_rate_by_phase is not None
            assert bio.heart_rate_by_phase["workout"]["sample_count"] == 1800
            assert bio.heart_rate_by_phase["recovery"]["sample_count"] == 600
            assert bio.heart_rate_by_phase["sleep"]["sample_count"] > 0
            assert bio.heart_rate_by_phase["ordinary"]["sample_count"] > 0

            # 4) Coverage & source references populated
            assert bio.observation_coverage is not None
            assert bio.observation_coverage["covered_hours"] >= 24
            assert bio.observation_coverage["covered_hours"] == bio.observation_coverage["total_window_hours"]
            assert bio.observation_coverage["is_partial_coverage"] is False
            assert bio.source_references is not None
            assert bio.source_references["chunks_scanned"] == 192
            assert bio.source_references["chunk_sample_count"] == 57600
            assert bio.source_references["legacy_sample_count"] == 3

            # 5) Bounded Layer 1 records & Gemini prompt (NEVER sends 57,600 raw HR rows!)
            assert bio.records_truncated_for_bulk_hr is True
            assert len(bio.records) == 3  # Only the 3 clinical/sleep/steps records!

            # 6) Run Layer 2 AI assessment -> exactly 1 Gemini call, compact prompt, full AI audit snapshot!
            assessment = await dj_svc.generate_daily_gemini_assessment(cyc_id, journal)
            assert assessment.is_available is True
            assert len(gemini_calls) == 1
            assert len(gemini_calls[0]) < 30_000  # Compact deterministic aggregates, NOT 57,600 raw rows!

            audit_summaries = audit_svc.list_calls(patient_id=pat_id, cycle_id=cyc_id)
            assert len(audit_summaries) == 1
            audit_rec = audit_svc.get_call(audit_summaries[0].call_id)
            assert audit_rec is not None
            assert "57600" in (audit_rec.prompt or "")
            assert "chunks_scanned" in (audit_rec.prompt or "")
    finally:
        engine.dispose()


# ==============================================================================
# 2. MIXED LEGACY + CHUNKS STORAGE, DEDUP, & ODD/EVEN EXACT MEDIAN
# ==============================================================================


def test_02_mixed_legacy_and_chunks_dedup_and_exact_median_odd_even(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "mixed_dedup.db")
    t0 = datetime(2026, 11, 16, 8, 0, 0, tzinfo=timezone.utc)
    try:
        with SessionFactory() as db:
            pat_id, cyc_id = "pat_mix", "cyc_mix"
            _seed_patient_cycle(db, pat_id, cyc_id, t0)

            # Insert 5 legacy watch HR rows directly into health_measurements
            legacy_bpms = [60, 62, 65, 70, 80]
            for idx, bpm in enumerate(legacy_bpms):
                db.add(
                    HealthMeasurement(
                        cycle_id=cyc_id,
                        source="watch_sensor",
                        pulse=bpm,
                        phase="standby",
                        is_historical=False,
                        is_simulated=False,
                        measured_at=(t0 + timedelta(minutes=idx)).replace(tzinfo=None),
                    )
                )
            db.commit()

            # Insert chunk containing 2 overlapping duplicates (at min 3 & 4) + 3 new samples (even total N=8!)
            chunk_samples = [
                (t0 + timedelta(minutes=3), 70, "standby"),  # exact duplicate of legacy row
                (t0 + timedelta(minutes=4), 80, "standby"),  # exact duplicate of legacy row
                (t0 + timedelta(minutes=10), 82, "standby"),
                (t0 + timedelta(minutes=11), 90, "standby"),
                (t0 + timedelta(minutes=12), 100, "standby"),
            ]
            _insert_hr_chunks(db, cycle_id=cyc_id, patient_id=pat_id, samples_spec=chunk_samples)

            expected_all = [60, 62, 65, 70, 80, 82, 90, 100]  # N=8 (even -> median = (70+80)/2 = 75.0)
            agg = aggregate_telemetry_window(
                db,
                cyc_id,
                expected_patient_id=pat_id,
                window_start=t0,
                window_end=t0 + timedelta(hours=1),
                deduplicate=True,
            )
            assert agg.deduplicated_duplicates_count == 2
            assert agg.heart_rate_summary is not None
            assert agg.heart_rate_summary["sample_count"] == 8
            assert agg.heart_rate_summary["min_bpm"] == 60
            assert agg.heart_rate_summary["max_bpm"] == 100
            assert agg.heart_rate_summary["median_bpm_exact"] == float(statistics.median(expected_all))
            assert agg.heart_rate_summary["avg_bpm"] == round(sum(expected_all) / len(expected_all), 1)

            # Also verify odd N exactness on ExactIntMetricHistogram directly
            h_odd = ExactIntMetricHistogram()
            for v in [51, 99, 64, 71, 68]:
                h_odd.add(v)
            assert h_odd.exact_median == float(statistics.median([51, 99, 64, 71, 68]))
    finally:
        engine.dispose()


# ==============================================================================
# 3. PARTIAL COVERAGE & OUT-OF-ORDER / LATE-ARRIVING RECORDS
# ==============================================================================


def test_03_partial_coverage_and_out_of_order_late_chunks(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "ooo_partial.db")
    t0 = datetime(2026, 11, 17, 0, 0, 0, tzinfo=timezone.utc)
    try:
        with SessionFactory() as db:
            pat_id, cyc_id = "pat_ooo", "cyc_ooo"
            _seed_patient_cycle(db, pat_id, cyc_id, t0)

            # Ingest OUT-OF-ORDER chunks: Hour 18 first, Hour 2 second, overlapping late chunk Hour 2 third!
            c_late_hour = [(t0 + timedelta(hours=18, minutes=m), 74 + (m % 5), "standby") for m in range(30)]
            c_early_hour = [(t0 + timedelta(hours=2, minutes=m), 60 + (m % 4), "standby") for m in range(30)]
            c_overlap_late = [
                (t0 + timedelta(hours=2, minutes=25), 60 + (25 % 4), "standby"),  # duplicate
                (t0 + timedelta(hours=2, minutes=35), 68, "standby"),  # late new point
            ]
            _insert_hr_chunks(db, cycle_id=cyc_id, patient_id=pat_id, samples_spec=c_late_hour)
            _insert_hr_chunks(db, cycle_id=cyc_id, patient_id=pat_id, samples_spec=c_early_hour)
            _insert_hr_chunks(db, cycle_id=cyc_id, patient_id=pat_id, samples_spec=c_overlap_late)

            truth_bpms = [x[1] for x in c_late_hour] + [x[1] for x in c_early_hour] + [68]
            agg = aggregate_telemetry_window(
                db,
                cyc_id,
                expected_patient_id=pat_id,
                window_start=t0,
                window_end=t0 + timedelta(hours=24),
                deduplicate=True,
            )
            assert agg.deduplicated_duplicates_count == 1
            assert agg.heart_rate_summary is not None
            assert agg.heart_rate_summary["sample_count"] == len(truth_bpms)
            assert agg.heart_rate_summary["median_bpm_exact"] == float(statistics.median(truth_bpms))
            assert agg.coverage["covered_hours"] == 2
            assert agg.coverage["is_partial_coverage"] is True
            assert agg.coverage["largest_gap_minutes"] >= 900  # 15+ hour gap between hour 2 and hour 18
            assert any("partial_observation_coverage" in f for f in agg.coverage["missing_data_flags"])
            assert agg.coverage["first_timestamp_utc"] == (t0 + timedelta(hours=2)).isoformat()
            assert agg.coverage["last_timestamp_utc"] == (t0 + timedelta(hours=18, minutes=29)).isoformat()
    finally:
        engine.dispose()


# ==============================================================================
# 4. STRICT PATIENT / CYCLE ISOLATION
# ==============================================================================


def test_04_strict_patient_and_cycle_isolation(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "iso.db")
    t0 = datetime(2026, 11, 18, 0, 0, 0, tzinfo=timezone.utc)
    try:
        with SessionFactory() as db:
            _seed_patient_cycle(db, "pat_A", "cyc_A1", t0)
            _seed_patient_cycle(db, "pat_A", "cyc_A2", t0)
            _seed_patient_cycle(db, "pat_B", "cyc_B1", t0)

            _insert_hr_chunks(
                db, cycle_id="cyc_A1", patient_id="pat_A",
                samples_spec=[(t0 + timedelta(minutes=i), 62, "standby") for i in range(20)],
            )
            _insert_hr_chunks(
                db, cycle_id="cyc_A2", patient_id="pat_A",
                samples_spec=[(t0 + timedelta(minutes=i), 95, "standby") for i in range(20)],
            )
            _insert_hr_chunks(
                db, cycle_id="cyc_B1", patient_id="pat_B",
                samples_spec=[(t0 + timedelta(minutes=i), 145, "workout") for i in range(20)],
            )

            agg_a1 = aggregate_telemetry_window(db, "cyc_A1", expected_patient_id="pat_A", window_start=t0, window_end=t0 + timedelta(hours=2))
            agg_b1 = aggregate_telemetry_window(db, "cyc_B1", expected_patient_id="pat_B", window_start=t0, window_end=t0 + timedelta(hours=2))

            assert agg_a1.heart_rate_summary is not None and agg_a1.heart_rate_summary["min_bpm"] == 62 and agg_a1.heart_rate_summary["max_bpm"] == 62
            assert agg_b1.heart_rate_summary is not None and agg_b1.heart_rate_summary["min_bpm"] == 145 and agg_b1.heart_rate_summary["max_bpm"] == 145
    finally:
        engine.dispose()


# ==============================================================================
# 5. PRIMARY / NEO / LAB REVISION / WEEKLY / ATHENA PLAN / REFERRAL UNDER HR BURST
# ==============================================================================


def test_05_authoritative_baseline_and_bp_spo2_never_shadowed_by_hr_burst(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "burst_shadow.db")
    t0 = datetime(2026, 11, 19, 8, 0, 0, tzinfo=timezone.utc)
    try:
        with SessionFactory() as db:
            pat_id, cyc_id = "pat_burst", "cyc_burst"
            _seed_patient_cycle(db, pat_id, cyc_id, t0)
            _seed_authoritative_baseline(db, cycle_id=cyc_id, patient_id=pat_id, median_bpm=62, t0=t0)

            # Seed manual BP (124/82) & SpO2 (98%) BEFORE a 500-sample HR burst
            m_repo = HealthMeasurementRepository(db)
            m_repo.create_batch(
                measurements=[
                    {
                        "systolic": 124,
                        "diastolic": 82,
                        "spo2": 98,
                        "source": "manual_input",
                        "measured_at": t0 + timedelta(minutes=5),
                        "note": "Morning cuff measurement",
                    }
                ],
                default_cycle_id=cyc_id,
            )

            # Stream 500 operational watch HR samples at 112 bpm into chunks AFTER the manual BP/SpO2!
            _insert_hr_chunks(
                db,
                cycle_id=cyc_id,
                patient_id=pat_id,
                samples_spec=[(t0 + timedelta(minutes=10, seconds=i * 2), 112, "standby") for i in range(500)],
            )

            # 1) Primary / NEO Consilium: authoritative baseline 62 bpm preserved, BP 124/82 & SpO2 98 NOT shadowed!
            prim_svc = PrimaryConsiliumService(db=db, now_provider=lambda: t0 + timedelta(hours=1))
            prim_metrics = prim_svc._resolve_cycle_baseline_vitals_metrics(cyc_id)
            assert prim_metrics["pulse"] == 62
            assert prim_metrics["systolic"] == 124
            assert prim_metrics["diastolic"] == 82
            assert prim_metrics["spo2"] == 98

            # 2) Lab Revision Consilium: authoritative baseline 62 bpm preserved, BP 124/82 & SpO2 98 NOT shadowed!
            lab_rev_svc = LabRevisionConsiliumService(db=db, now_provider=lambda: t0 + timedelta(hours=1))
            lr_vitals = lab_rev_svc._load_preparatory_ecg_and_vitals(cyc_id)
            assert lr_vitals["heart_rate"] == "62 bpm"
            assert lr_vitals["blood_pressure"] == "124/82 mmHg"
            assert lr_vitals["spo2"] == "98%"
            assert lr_vitals["clinical_baseline_hr"]["is_authoritative"] is True
            assert lr_vitals["clinical_baseline_hr"]["median_hr_bpm"] == 62

            # 3) Weekly Consilium latest vital lookup: BP 124/82 & SpO2 98 NOT shadowed!
            latest_v = m_repo.get_latest_vital_metrics(
                cycle_id=cyc_id, is_historical=False, is_simulated=False, measured_at_lt=t0 + timedelta(hours=2)
            )
            assert latest_v["systolic"] == 124
            assert latest_v["diastolic"] == 82
            assert latest_v["spo2"] == 98
            assert latest_v["pulse"] == 112

            # 4) Athena Weekly Plan objective measurements summary (bounded aggregation, zero limit=0 ORM load!)
            plan_svc = AthenaWeeklyPlanService(db=db, now_provider=lambda: t0 + timedelta(hours=1))
            summary_str = plan_svc._gather_objective_measurements(cyc_id)
            assert "112" in summary_str
            assert "124/82" in summary_str
            assert "98%" in summary_str

            # 5) Referral Document clinical snapshot: BP 124/82 & SpO2 98 preserved inside MAX_SNAPSHOT_VITALS=60!
            ref_svc = ReferralDocumentService(db=db, now_provider=lambda: t0 + timedelta(hours=1))
            snap = ref_svc._assemble_bounded_clinical_snapshot(
                cycle_id=cyc_id,
                patient_id=pat_id,
                cycle_created_at=t0,
                referral_state={
                    "referral_id": "ref_burst",
                    "urgency": "routine",
                    "target_specialties": ["Cardiologist"],
                    "clinical_reason_for_referral": "Evaluate palpitations",
                },
            )
            vitals_block = snap["objective_biometric_vitals"]
            assert vitals_block["available"] is True
            assert vitals_block["count"] <= 60
            assert any(
                m.get("blood_pressure", {}).get("formatted") == "124/82 mmHg"
                for m in vitals_block["measurements"]
            )
            assert vitals_block["heart_rate_cycle_summary"]["sample_count"] == 500
            assert vitals_block["clinical_baseline_hr"]["median_hr_bpm"] == 62
    finally:
        engine.dispose()


# ==============================================================================
# 6. WELLNESS DAILY PRIOR BASELINE EXACT EQUIVALENCE (BOUNDED RAM)
# ==============================================================================


def test_06_wellness_daily_prior_baseline_exact_equivalence(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "wellness_eq.db")
    t0 = datetime(2026, 11, 20, 0, 0, 0, tzinfo=timezone.utc)
    try:
        with SessionFactory() as db:
            pat_id, cyc_id = "pat_weq", "cyc_weq"
            _seed_patient_cycle(db, pat_id, cyc_id, t0)

            prior_bpms = [58, 61, 64, 65, 68, 70, 72, 75, 80, 90]
            # Split across legacy + chunks before cutoff (t0 + 24h)
            for idx, bpm in enumerate(prior_bpms[:4]):
                db.add(
                    HealthMeasurement(
                        cycle_id=cyc_id,
                        source="watch_sensor",
                        pulse=bpm,
                        phase="standby",
                        is_historical=False,
                        is_simulated=False,
                        measured_at=(t0 + timedelta(hours=1, minutes=idx)).replace(tzinfo=None),
                    )
                )
            db.commit()
            _insert_hr_chunks(
                db,
                cycle_id=cyc_id,
                patient_id=pat_id,
                samples_spec=[(t0 + timedelta(hours=5, minutes=i), bpm, "standby") for i, bpm in enumerate(prior_bpms[4:])],
            )
            # Also add AFTER cutoff (t0 + 25h) at 140 bpm — MUST NOT contaminate prior baseline!
            _insert_hr_chunks(
                db,
                cycle_id=cyc_id,
                patient_id=pat_id,
                samples_spec=[(t0 + timedelta(hours=25, minutes=i), 140, "workout") for i in range(10)],
            )

            w_svc = WellnessDailyService(db=db, now_provider=lambda: t0 + timedelta(hours=30))
            th_ctx = w_svc._resolve_threshold_context(cyc_id, before_dt=t0 + timedelta(hours=24))
            expected_median = int(round(float(statistics.median(prior_bpms))))
            assert th_ctx.baseline_pulse_bpm == expected_median
            assert th_ctx.baseline_source == "verified_prior_cycle_history"
    finally:
        engine.dispose()


# ==============================================================================
# 7. ENCRYPTED LEGACY + CHUNKED EQUIVALENCE FOR LATEST VITALS & REFERRAL SNAPSHOT
# ==============================================================================


def test_07_encrypted_legacy_and_chunked_latest_vitals_and_referral_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    Proves that under active Stage 3.2B.2 AES-256-GCM encryption (where SQL columns
    pulse/systolic/diastolic/spo2/note are NULL inside `health_measurements`),
    `get_latest_vital_metrics` and `list_recent_non_hr_only_by_cycle` still return
    100% accurate BP, SpO2, notes, and HR without shadowing or missing encrypted rows.
    """
    import base64
    import json as _json
    import os
    from sqlalchemy import text
    from app.config import settings
    from app.security.orm_encryption import reset_encryption_service_cache

    key_b64 = base64.b64encode(os.urandom(32)).decode("ascii")
    bidx_b64 = base64.b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setattr(settings, "data_encryption_keys", _json.dumps({"k1": key_b64}))
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    monkeypatch.setattr(settings, "blind_index_keys", _json.dumps({"h1": bidx_b64}))
    monkeypatch.setattr(settings, "active_blind_index_kid", "h1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    reset_encryption_service_cache()

    engine, SessionFactory = _create_isolated_db(tmp_path, "enc_vitals.db")
    t0 = datetime(2026, 11, 21, 9, 0, 0, tzinfo=timezone.utc)
    try:
        with SessionFactory() as db:
            pat_id, cyc_id = "pat_enc_v", "cyc_enc_v"
            _seed_patient_cycle(db, pat_id, cyc_id, t0)

            # Insert encrypted legacy BP/SpO2 row + 200 encrypted legacy HR rows AFTER it
            db.add(
                HealthMeasurement(
                    cycle_id=cyc_id,
                    source="manual_input",
                    systolic=128,
                    diastolic=84,
                    spo2=97,
                    note="Encrypted cuff reading",
                    is_historical=False,
                    is_simulated=False,
                    measured_at=(t0 + timedelta(minutes=1)).replace(tzinfo=None),
                )
            )
            for i in range(200):
                db.add(
                    HealthMeasurement(
                        cycle_id=cyc_id,
                        source="watch_sensor",
                        pulse=70 + (i % 15),
                        phase="standby",
                        is_historical=False,
                        is_simulated=False,
                        measured_at=(t0 + timedelta(minutes=5, seconds=i * 3)).replace(tzinfo=None),
                    )
                )
            db.commit()

            # Confirm SQL plaintext columns really are NULL on disk (encryption truly active)
            raw_non_null = db.execute(
                text(
                    "SELECT COUNT(*) FROM health_measurements "
                    "WHERE cycle_id = :c AND (systolic IS NOT NULL OR pulse IS NOT NULL)"
                ),
                {"c": cyc_id},
            ).scalar_one()
            assert raw_non_null == 0

            repo = HealthMeasurementRepository(db)
            latest = repo.get_latest_vital_metrics(
                cycle_id=cyc_id, is_historical=False, is_simulated=False
            )
            assert latest["systolic"] == 128
            assert latest["diastolic"] == 84
            assert latest["spo2"] == 97
            assert latest["pulse"] == 70 + (199 % 15)

            non_hr = repo.list_recent_non_hr_only_by_cycle(
                cycle_id=cyc_id, is_historical=False, is_simulated=False, limit=60
            )
            assert len(non_hr) == 1
            assert non_hr[0].systolic == 128
            assert non_hr[0].diastolic == 84
            assert non_hr[0].spo2 == 97
            assert non_hr[0].note == "Encrypted cuff reading"
    finally:
        reset_encryption_service_cache()
        engine.dispose()


# ==============================================================================
# 8. OUT-OF-ORDER SLEEP/STEPS BACKFILL, OVERNIGHT LEGACY SLEEP PHASE & NULL-JD
# ==============================================================================


def test_08_late_sleep_steps_ordering_overnight_legacy_sleep_phase_and_sqlite_null_jd(
    tmp_path: Path,
):
    """
    Regression guard for Carbon High P1-1 and P1-2:
    1) Late backfilled earlier sleep/step records (higher DB id, earlier measured_at)
       must NOT override chronologically latest sleep_records[-1] / step_records[-1].
    2) Overnight legacy/SHDS HR rows (`phase='standby'`, lower DB id) followed by a
       morning-synced sleep interval (`sleep_start..sleep_end`, higher DB id) must
       classify into `heart_rate_by_phase['sleep']`, matching chunked HR identically.
    3) SQLite NULL-julianday rows on Page 1 must NOT trigger premature early-exit in
       `get_latest_vital_metrics` or `list_recent_non_hr_only_by_cycle`.
    """
    from sqlalchemy import text

    engine, SessionFactory = _create_isolated_db(tmp_path, "p1_remediation.db")
    t0 = datetime(2026, 11, 22, 0, 0, 0, tzinfo=timezone.utc)
    try:
        with SessionFactory() as db:
            pat_id, cyc_id = "pat_p1", "cyc_p1"
            _seed_patient_cycle(db, pat_id, cyc_id, t0)

            # 1) Overnight legacy/SHDS HR rows inserted FIRST (lower id, phase='standby')
            for i in range(6):
                db.add(
                    HealthMeasurement(
                        cycle_id=cyc_id,
                        source="watch_sensor",
                        pulse=54 + i,
                        phase="standby",
                        is_historical=False,
                        is_simulated=False,
                        measured_at=(t0 + timedelta(hours=2, minutes=i * 10)).replace(tzinfo=None),
                        raw_metadata={"transport_origin": "samsung_health_data_sdk"},
                    )
                )
            # 2) Evening newer sleep & steps inserted BEFORE late-backfilled morning records
            db.add(
                HealthMeasurement(
                    cycle_id=cyc_id,
                    source="watch_sensor",
                    is_historical=False,
                    is_simulated=False,
                    measured_at=(t0 + timedelta(hours=20)).replace(tzinfo=None),
                    raw_metadata={
                        "sleep_hours": 7.5,
                        "sleep_start": (t0 + timedelta(hours=1)).isoformat(),
                        "sleep_end": (t0 + timedelta(hours=8)).isoformat(),
                        "steps": 9200,
                    },
                )
            )
            db.commit()

            # 3) Late backfill of EARLIER morning steps/sleep (higher DB id, earlier measured_at!)
            db.add(
                HealthMeasurement(
                    cycle_id=cyc_id,
                    source="watch_sensor",
                    is_historical=False,
                    is_simulated=False,
                    measured_at=(t0 + timedelta(hours=9)).replace(tzinfo=None),
                    raw_metadata={
                        "sleep_hours": 4.0,
                        "steps": 1200,
                    },
                )
            )
            db.commit()

            agg = aggregate_telemetry_window(
                db,
                cyc_id,
                expected_patient_id=pat_id,
                window_start=t0,
                window_end=t0 + timedelta(hours=24),
                is_historical=False,
                is_simulated=False,
                deduplicate=True,
            )
            # Chronologically latest sleep (7.5h) & steps (9200) MUST be last!
            assert agg.sleep_records[-1]["sleep_hours"] == 7.5
            assert agg.step_records[-1]["steps"] == 9200

            # Overnight legacy/SHDS HR rows (inserted BEFORE sleep session!) MUST classify as 'sleep'!
            assert "sleep" in agg.heart_rate_by_phase
            assert agg.heart_rate_by_phase["sleep"]["sample_count"] == 6
            assert "ordinary" not in agg.heart_rate_by_phase

            # 4) SQLite NULL-julianday early-exit test across >1 page (page=128)
            cyc_jd = "cyc_null_jd"
            _seed_patient_cycle(db, pat_id, cyc_jd, t0)
            # Insert 140 normal rows spanning 10:00..12:19, with manual BP/SpO2 at 10:01 (on Page 2!)
            for i in range(140):
                dt_i = (t0 + timedelta(hours=10, minutes=i)).replace(tzinfo=None)
                if i == 1:
                    db.add(
                        HealthMeasurement(
                            cycle_id=cyc_jd,
                            source="manual_input",
                            systolic=131,
                            diastolic=86,
                            spo2=99,
                            pulse=68,
                            note="Page 2 clinical vitals",
                            is_historical=False,
                            is_simulated=False,
                            measured_at=dt_i,
                        )
                    )
                else:
                    db.add(
                        HealthMeasurement(
                            cycle_id=cyc_jd,
                            source="watch_sensor",
                            pulse=75,
                            phase="standby",
                            is_historical=False,
                            is_simulated=False,
                            measured_at=dt_i,
                        )
                    )
            # Insert an older row whose raw SQLite measured_at string makes julianday() return NULL
            # (e.g. non-standard timezone format that Python normalizes to an older timestamp, so
            # SQLite puts it at the top of Page 1 via `jd_col.is_(None).desc()`!)
            db.add(
                HealthMeasurement(
                    cycle_id=cyc_jd,
                    source="manual_input",
                    systolic=110,
                    diastolic=70,
                    spo2=95,
                    pulse=60,
                    note="Old NULL-jd row",
                    is_historical=False,
                    is_simulated=False,
                    measured_at=(t0 + timedelta(hours=1)).replace(tzinfo=None),
                )
            )
            db.commit()
            # Rewrite that older row's measured_at to a non-julianday ISO string with explicit '+00:00'
            # and microsecond offset format or '+0000' that SQLite julianday() returns NULL for,
            # while Python datetime.fromisoformat parses it to 2026-11-22 01:00:00!
            db.execute(
                text(
                    "UPDATE health_measurements SET measured_at = '2026-11-22T01:00:00+0000' "
                    "WHERE cycle_id = :c AND note = 'Old NULL-jd row'"
                ),
                {"c": cyc_jd},
            )
            db.commit()
            jd_check = db.execute(
                text(
                    "SELECT julianday(measured_at) FROM health_measurements "
                    "WHERE cycle_id = :c AND note = 'Old NULL-jd row'"
                ),
                {"c": cyc_jd},
            ).scalar_one()
            assert jd_check is None

            repo = HealthMeasurementRepository(db)
            # Must NOT early-exit on Page 1 due to the old 01:00 NULL-jd row;
            # MUST reach Page 2 and find the newer 10:01 BP 131/86 & SpO2 99%!
            latest_jd = repo.get_latest_vital_metrics(
                cycle_id=cyc_jd, is_historical=False, is_simulated=False
            )
            assert latest_jd["systolic"] == 131
            assert latest_jd["diastolic"] == 86
            assert latest_jd["spo2"] == 99

            non_hr_jd = repo.list_recent_non_hr_only_by_cycle(
                cycle_id=cyc_jd, is_historical=False, is_simulated=False, limit=1
            )
            assert len(non_hr_jd) == 1
            assert non_hr_jd[0].systolic == 131
            assert non_hr_jd[0].note == "Page 2 clinical vitals"
    finally:
        engine.dispose()
