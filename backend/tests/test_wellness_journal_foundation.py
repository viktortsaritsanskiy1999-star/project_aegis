"""
Comprehensive Zero-Live-API Mock Test Suite for:
AEGIS — WELLNESS JOURNAL: BACKEND FOUNDATION + WELLNESS DEEP ANALYSIS + DUAL REPORT PROMPTS.

Covers ALL 13 scenarios from Part 1 §9 AND ALL synthetic/edge-case sequences from Part 2 §4:
1. Single-call dual generation (PROMPT A ATHENA SERVER_ONLY + PROMPT B User CLIENT_FACING)
   from identical factual evidence, with Backend-deterministic metrics enforcement.
2. Strict CLIENT_FACING isolation & internal-leak guard rejection.
3. Deterministic median_bpm + avg_bpm + context breakdown (normal mixed resting/workout/recovery HR).
4. Multiple separate elevated-rate observations in one day (non-diagnostic terminology).
5. Repeated low-rate readings during verified sleep.
6. Isolated single-point sensor artifacts (out-of-range & sudden jump) excluded from episodes.
7. Sparse spot SpO2 vs continuous nighttime SpO2 + sustained low-reading episode vs single artifact.
8. Missing sleep / missing activity / NO_DATA day with strictly 0 Gemini calls.
9. Deduplication of duplicate measurements, duplicate sleep sessions, incremental & cumulative steps.
10. Incomplete 24h coverage, gaps, partial-day ATHENA run NEVER published prematurely as complete-day
    User Report, and completed-day finalization after nominal_end.
11. Real vs simulated/test_chip/historical purity & audit counts.
12. Cross-day longitudinal comparison (Day 1 -> Day 2) & missing baseline / fallback thresholds.
13. Week -> Day hierarchy (initial virtual Week 1 Day 1 pending placeholder, completed vs ongoing day,
    multi-week descending ordering).
14. NEO cycle isolation (Week 1 Day 1 pending reset without deleting previous cycle history).
15. Two-patient JWT isolation + SERVER_ONLY anti-IDOR Zero Oracle Leakage on all new endpoints.
16. Repeated worker ticks & API requests idempotency + opt-in user finalization flag default False.
17. Failure isolation: malformed or leaking User Report NEVER breaks ATHENA internal delivery,
    recording `failed_retryable` safely for the user day.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base, get_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_wellness import get_wellness_now_provider
from app.schemas.privacy import PrivacyLevel
from app.schemas.reports import ClientUserWellnessReport
from app.schemas.wellness import (
    FIRST_DAY_PENDING_PLACEHOLDER,
    WellnessDayStatus,
    WellnessStatus,
    WellnessTriggerType,
)
from app.config import settings
from app.models.pairing_code import PairingCode
from app.services.clinical_automation_service import (
    AutomationJobStatus,
    AutomationJobType,
    ClinicalAutomationWorker,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.weekly_consilium_service import ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE
from app.services.wellness_daily_service import (
    USER_WELLNESS_DAILY_REPORT_TYPE,
    WELLNESS_DAILY_REPORT_TYPE,
    WellnessDailyService,
)


class ControlledClock:
    def __init__(self, start_dt: datetime):
        self.current = start_dt

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: Any) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current

    def set(self, dt: datetime) -> datetime:
        self.current = dt
        return self.current


def _create_isolated_db(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 5.0},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA busy_timeout=5000;")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _gemini_json_envelope(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]
                }
            }
        ]
    }


def _make_mock_gateway(handler) -> GeminiGateway:
    return GeminiGateway(
        api_key="test-wellness-foundation-key",
        transport=httpx.MockTransport(handler),
        max_retries=1,
        sleep_func=lambda _: None,
    )


def _seed_patient_cycle(
    session: Session,
    patient_id: str,
    cycle_id: str,
    anchor_dt: Optional[datetime],
    *,
    with_pro_thresholds: bool = True,
    cycle_status: str = "active",
    started_at: Optional[datetime] = None,
) -> None:
    eff_start = started_at or anchor_dt or datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    if session.get(Patient, patient_id) is None:
        session.add(Patient(patient_id=patient_id, status="active", created_at=eff_start))
    session.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status=cycle_status,
            started_at=eff_start,
            created_at=eff_start,
        )
    )
    session.commit()

    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_user_overall_v1",
            cycle_id=cycle_id,
            model="aegis-primary-pro",
            version=1,
            report_type="primary_user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING.value,
            content={"title": "Primary Consilium", "summary": "Baseline assessment completed."},
            created_at=eff_start,
        )
    )
    chief_content: Dict[str, Any] = {
        "pro_general_shelf": "Routine cardiovascular monitoring.",
    }
    if with_pro_thresholds:
        chief_content["vitals_thresholds"] = {
            "min_pessimum_bpm": 46,
            "max_pessimum_bpm": 115,
            "max_spike_delta_bpm": 28,
        }
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_chief_internal_v1",
            cycle_id=cycle_id,
            model="aegis-primary-pro",
            version=1,
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content=chief_content,
            created_at=eff_start,
        )
    )
    if anchor_dt is not None:
        from tests.hr03a_test_helpers import seed_athena_two_stage_activation
        seed_athena_two_stage_activation(
            session,
            cycle_id,
            at_time=anchor_dt,
            commit=False,
        )
        session.add(
            ModelReport(
                report_id=f"rep_{cycle_id}_anchor_v1",
                cycle_id=cycle_id,
                model="aegis-schedule-anchor",
                version=1,
                report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                content={
                    "anchor_timestamp_utc": anchor_dt.isoformat(),
                    "source": "initial_greeting_turn",
                },
                created_at=anchor_dt,
            )
        )
    session.commit()


def _rich_dual_mock_payload(
    *,
    title: str = "Active Day with Steady Recovery",
    summary: str = "You stayed active today with steady resting heart rate and restorative overnight sleep.",
    inject_user_leak: bool = False,
    omit_user_report: bool = False,
    tampered_ai_steps: int = 999999,
) -> Dict[str, Any]:
    internal = {
        "coverage_and_data_quality": "Complete 24-hour window reviewed in UTC; watch sensor telemetry verified; simulated records excluded.",
        "cardiovascular_findings": "Verified resting median HR, daytime range, workout peak, and post-workout recovery analyzed against Pro bounds.",
        "heart_rate_event_analysis": [
            "Workout peak reviewed within confirmed exercise context; non-exercise excursions separated."
        ],
        "oxygenation_findings": "Measured SpO2 distribution reviewed with explicit monitoring mode qualification.",
        "sleep_and_recovery": "Deduplicated sleep duration, timing, stages, and sleep HR/SpO2 reviewed as consumer-device estimates.",
        "physical_activity": "Deduplicated steps, active minutes, and workout session recovery assessed.",
        "other_available_metrics": "HRV and respiratory rate evaluated where verified; unmeasured metrics explicitly omitted.",
        "longitudinal_patterns": "Compared strictly against verified prior days within the same active cycle.",
        "mode2_episode_evaluations": [],
        "important_observations": [
            "Post-workout heart rate recovered smoothly toward resting baseline.",
            "Overnight sleep duration and continuous nighttime SpO2 were captured.",
        ],
        "limitations_and_uncertainties": [
            "Blood pressure was not measured during this window.",
        ],
        "possible_follow_up_context": [
            "Confirm subjective recovery and perceived exertion if workout intensity increases.",
        ],
        "summary_for_athena": (
            "VERIFIED MEASUREMENTS: Complete 24h watch telemetry with resting, workout, recovery, sleep, and SpO2. "
            "CONTEXTUAL INTERPRETATIONS: Expected physiological exertion response during workout with smooth recovery. "
            "UNCONFIRMED HYPOTHESES: None. "
            "MISSING INFORMATION: Blood pressure not measured in this 24h window."
        ),
    }
    if omit_user_report:
        return {"internal_analysis": internal}

    user_summary = (
        "Internal pro_general_shelf and summary_for_athena leaked!"
        if inject_user_leak
        else summary
    )
    user_rep = {
        "title": title,
        "summary": user_summary,
        "highlights": [
            "Steady resting heart rate and smooth post-workout cooldown.",
            "Overnight sleep and daily steps were captured cleanly.",
        ],
        # Deliberately tampered AI metrics -> Backend MUST overwrite with deterministic numbers!
        "metrics": {"steps": tampered_ai_steps, "median_heart_rate_bpm": 12.3},
        "activity_overview": "Recorded steps, active minutes, and your cycling workout show an active day with steady post-exercise recovery.",
        "sleep_overview": "Your watch recorded a full overnight sleep session with reported stages (device estimate).",
        "heart_rate_overview": "Your pulse stayed calm at rest and during sleep, rose as expected during exercise, and cooled down smoothly afterward.",
        "oxygenation_overview": "Nighttime oxygen saturation readings were recorded consistently throughout sleep.",
        "daily_takeaway": "Your balance of daytime movement and overnight rest looked steady across the measured hours.",
        "coverage_notice": (
            "This summary reflects only verified measurements received during this completed day. "
            "Blood pressure was not recorded. Informational only, not a medical diagnosis."
        ),
    }
    return {"internal_analysis": internal, "user_report": user_rep}


def _pair_patient_jwt(client: TestClient, session: Session, patient_id: str, code_plain: str) -> str:
    now_dt = datetime.now(timezone.utc)
    pc = PairingCode(
        code_id=f"pc_{uuid.uuid4().hex[:12]}",
        code_hash=PairingCode.hash_code(code_plain),
        patient_id=patient_id,
        expires_at=now_dt + timedelta(minutes=15),
        created_at=now_dt,
    )
    session.add(pc)
    session.commit()

    resp = client.post(
        "/api/v1/auth/pair",
        json={"pairing_code": code_plain, "device_name": f"TestPhone-{patient_id}", "platform": "android"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["access_token"]


@pytest.fixture
def env(tmp_path: Path):
    db_file = tmp_path / "wellness_foundation_test.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    session = SessionFactory()
    anchor_dt = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(anchor_dt)
    pid = "pat_well_alpha"
    cid = "cyc_well_alpha_1"
    _seed_patient_cycle(session, pid, cid, anchor_dt, with_pro_thresholds=True)

    yield {
        "engine": engine,
        "session_factory": SessionFactory,
        "session": session,
        "patient_id": pid,
        "cycle_id": cid,
        "anchor_dt": anchor_dt,
        "clock": clock,
    }

    session.close()
    engine.dispose()


# ==============================================================================
# TEST 1: SAME FACTUAL EVIDENCE -> DUAL REPORTS IN 1 CALL + DETERMINISTIC METRICS
# ==============================================================================

@pytest.mark.anyio
async def test_01_single_call_dual_reports_and_backend_deterministic_metrics(env):
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    clock = env["clock"]
    m_repo = HealthMeasurementRepository(s)

    # Normal mixed day: resting HR, workout + recovery, overnight sleep with stages, continuous nighttime SpO2, steps, HRV
    # Resting daytime points
    for h, bpm in [(1, 64), (2, 66), (4, 68), (6, 70)]:
        m_repo.create(
            cycle_id=cid,
            pulse=bpm,
            spo2=98,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=h),
            phase="resting",
            raw_metadata={"context": "resting", "steps": 1200, "steps_mode": "incremental", "activity_minutes": 10},
        )
    # Workout + recovery points (create real WorkoutSession row for FK integrity)
    from app.models.workout_session import WorkoutSession
    s.add(
        WorkoutSession(
            session_id="ws_cycle_1",
            cycle_id=cid,
            status="completed",
            anomaly_detected_at=t0 + timedelta(hours=9),
            activity_confirmed_at=t0 + timedelta(hours=9),
            workout_completed_at=t0 + timedelta(hours=9, minutes=30),
        )
    )
    s.commit()
    for m_off, bpm in [(0, 128), (5, 142), (10, 148), (15, 136)]:
        m_repo.create(
            cycle_id=cid,
            pulse=bpm,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=9, minutes=m_off),
            phase="workout",
            session_id="ws_cycle_1",
            raw_metadata={"workout_type": "cycling", "workout_duration_minutes": 30, "activity_minutes": 30},
        )
    for m_off, bpm in [(20, 108), (25, 88), (30, 74)]:
        m_repo.create(
            cycle_id=cid,
            pulse=bpm,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=9, minutes=m_off),
            phase="recovery_0_10",
            session_id="ws_cycle_1",
            raw_metadata={"phase": "recovery"},
        )
    # Overnight sleep (T0+15h to T0+22.5h = 7.5h) + continuous nighttime SpO2 (10 samples every 15 min) + HRV
    sleep_start = t0 + timedelta(hours=15)
    sleep_end = t0 + timedelta(hours=22, minutes=30)
    for i in range(10):
        m_repo.create(
            cycle_id=cid,
            pulse=54 + (i % 3),
            spo2=96 + (i % 2),
            source="watch_sensor",
            measured_at=sleep_start + timedelta(minutes=15 * i),
            phase="sleep",
            raw_metadata={"context": "sleep", "hrv_rmssd_ms": 48.0 + i, "respiratory_rate": 14.0},
        )
    m_repo.create(
        cycle_id=cid,
        pulse=58,
        spo2=97,
        source="watch_sensor",
        measured_at=sleep_end,
        phase="wake_up",
        raw_metadata={
            "event": "wake_up",
            "sleep_start": sleep_start.isoformat(),
            "sleep_end": sleep_end.isoformat(),
            "sleep_hours": 7.5,
            "deep_hours": 1.7,
            "rem_hours": 2.1,
            "light_hours": 3.5,
            "awake_hours": 0.2,
            "awakenings": 1,
            "quality": "good",
            "steps": 1400,
            "steps_mode": "incremental",
        },
    )

    call_count = 0

    def dual_handler(req: httpx.Request):
        nonlocal call_count
        call_count += 1
        return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload(tampered_ai_steps=999999)))

    # Complete the 24-hour day (T0 + 24h 5m)
    clock.set(t0 + timedelta(hours=24, minutes=5))
    svc = WellnessDailyService(db=s, gateway=_make_mock_gateway(dual_handler), now_provider=clock.now)
    internal_rep, is_new = await svc.process_wellness_for_day(cid, 1, 1, as_of=clock.now())

    assert is_new is True
    assert call_count == 1  # Strictly ONE Gemini Flash call produced BOTH reports!
    assert internal_rep.status == WellnessStatus.READY
    assert internal_rep.window_complete is True
    assert internal_rep.is_partial_day is False

    # Verify PROMPT A 13-section ATHENA handoff
    interp = internal_rep.interpretation
    assert interp is not None
    assert interp.coverage_and_data_quality is not None
    assert interp.cardiovascular_findings is not None
    assert interp.oxygenation_findings is not None
    assert interp.sleep_and_recovery is not None
    assert interp.physical_activity is not None
    assert interp.other_available_metrics is not None
    assert interp.longitudinal_patterns is not None
    assert "VERIFIED MEASUREMENTS" in interp.summary_for_athena

    # Verify deterministic factual aggregation
    fs = internal_rep.factual_summary
    assert fs.heart_rate is not None
    assert fs.heart_rate.median_bpm is not None
    assert fs.heart_rate.avg_bpm is not None
    assert fs.heart_rate.resting is not None and fs.heart_rate.resting.median_bpm == 67.0
    assert fs.heart_rate.workout is not None and fs.heart_rate.workout.max_bpm == 148
    assert fs.heart_rate.post_workout_recovery is not None
    assert fs.heart_rate.post_workout_recovery.recovery_min_bpm == 74
    assert fs.heart_rate.post_workout_recovery.bpm_drop_from_peak == 74
    assert fs.heart_rate.sleep is not None and fs.heart_rate.sleep.sample_count == 10
    assert fs.spo2 is not None and fs.spo2.monitoring_mode == "continuous_nighttime"
    assert fs.sleep is not None and fs.sleep.sleep_hours == 7.5 and fs.sleep.phases_source_provided is True
    assert fs.sleep.quality_is_device_estimate is True
    assert fs.activity is not None and fs.activity.step_count == 6200  # 4*1200 + 1400
    assert fs.other_metrics is not None and fs.other_metrics.hrv_rmssd_ms is not None

    # Verify CLIENT_FACING User Wellness Report was stored separately with Backend deterministic metrics (NOT tampered 999999!)
    user_pair = svc.get_user_wellness_report_record(cid, 1, 1)
    assert user_pair is not None
    row, user_rep = user_pair
    assert row.privacy_level == PrivacyLevel.CLIENT_FACING.value
    assert row.report_type == USER_WELLNESS_DAILY_REPORT_TYPE
    assert user_rep.metrics["steps"] == 6200  # Overwrote tampered AI 999999!
    assert user_rep.metrics["median_heart_rate_bpm"] == fs.heart_rate.median_bpm
    assert user_rep.metrics["sleep_hours"] == 7.5
    assert user_rep.data_quality.spo2_monitoring_mode == "continuous_nighttime"
    assert user_rep.data_quality.has_sleep_stages is True
    assert user_rep.data_quality.is_complete_day_period is True

    # Verify SERVER_ONLY vs CLIENT_FACING storage separation
    rep_repo = ModelReportRepository(s)
    client_types = {r.report_type for r in rep_repo.list_client_facing(cid)}
    server_types = {r.report_type for r in rep_repo.list_server_only(cid)}
    assert USER_WELLNESS_DAILY_REPORT_TYPE in client_types
    assert WELLNESS_DAILY_REPORT_TYPE not in client_types
    assert WELLNESS_DAILY_REPORT_TYPE in server_types
    assert USER_WELLNESS_DAILY_REPORT_TYPE not in server_types


# ==============================================================================
# TEST 2: MULTIPLE ELEVATED EVENTS + SLEEP LOW-RATE + SINGLE-POINT ARTIFACTS
# ==============================================================================

def test_02_multiple_hr_episodes_sleep_low_rate_and_artifact_filtering(env):
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    m_repo = HealthMeasurementRepository(s)

    # Normal baseline points + isolated single-point jump artifact (192 bpm surrounded by 68/70 within 2 min)
    m_repo.create(cycle_id=cid, pulse=68, source="watch_sensor", measured_at=t0 + timedelta(minutes=10), phase="resting")
    m_repo.create(cycle_id=cid, pulse=192, source="watch_sensor", measured_at=t0 + timedelta(minutes=12), phase="resting")  # Artifact!
    m_repo.create(cycle_id=cid, pulse=70, source="watch_sensor", measured_at=t0 + timedelta(minutes=14), phase="resting")
    # Out-of-range artifact (235 bpm)
    m_repo.create(cycle_id=cid, pulse=235, source="watch_sensor", measured_at=t0 + timedelta(minutes=30), phase="resting")

    # Elevated Event #1 (morning resting/unknown activity): 3 consecutive readings >= 115 bpm over 6 min
    for m_off, bpm in [(60, 122), (63, 128), (66, 124)]:
        m_repo.create(cycle_id=cid, pulse=bpm, source="watch_sensor", measured_at=t0 + timedelta(minutes=m_off), phase="standby")

    # Normal readings in between
    m_repo.create(cycle_id=cid, pulse=72, source="watch_sensor", measured_at=t0 + timedelta(hours=3), phase="resting")

    # Elevated Event #2 (evening workout): 3 readings >= 115 bpm over 10 min
    for m_off, bpm in [(0, 134), (5, 146), (10, 140)]:
        m_repo.create(
            cycle_id=cid,
            pulse=bpm,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=8, minutes=m_off),
            phase="workout",
            raw_metadata={"workout_type": "running"},
        )

    # Repeated low-rate readings during verified sleep (<= 46 bpm, 4 points over 15 min)
    sl_start = t0 + timedelta(hours=15)
    sl_end = t0 + timedelta(hours=22)
    for m_off, bpm in [(60, 44), (65, 42), (70, 43), (75, 45)]:
        m_repo.create(
            cycle_id=cid,
            pulse=bpm,
            source="watch_sensor",
            measured_at=sl_start + timedelta(minutes=m_off),
            phase="sleep",
            raw_metadata={"context": "sleep"},
        )
    m_repo.create(
        cycle_id=cid,
        pulse=55,
        source="watch_sensor",
        measured_at=sl_end,
        phase="wake_up",
        raw_metadata={"event": "wake_up", "sleep_start": sl_start.isoformat(), "sleep_end": sl_end.isoformat(), "sleep_hours": 7.0},
    )

    svc = WellnessDailyService(db=s, now_provider=env["clock"].now)
    meas = svc.gather_genuine_measurements(cid, t0 - timedelta(minutes=10), t0 + timedelta(hours=24))
    summary = svc.build_factual_biometrics_summary(
        meas,
        window_start=t0,
        window_end=t0 + timedelta(hours=24),
        cycle_id=cid,
    )

    hr = summary.heart_rate
    assert hr is not None
    # Both single-point artifacts excluded from episodes and counted!
    assert hr.isolated_artifact_count == 2
    assert summary.questionable_datapoints_count == 1  # 235 bpm > 210
    # Strictly TWO separate elevated-rate observations (NOT merged, NOT diagnostic 'tachycardia')
    assert len(hr.elevated_rate_episodes) == 2
    assert hr.elevated_rate_episodes[0].direction == "elevated_rate_observation"
    assert hr.elevated_rate_episodes[0].peak_or_nadir_bpm == 128
    assert hr.elevated_rate_episodes[0].context == "daytime_unknown_activity"
    assert hr.elevated_rate_episodes[1].direction == "elevated_rate_observation"
    assert hr.elevated_rate_episodes[1].peak_or_nadir_bpm == 146
    assert hr.elevated_rate_episodes[1].context == "workout"
    # Repeated low-rate readings during sleep detected cleanly with sleep context
    assert len(hr.low_rate_episodes) == 1
    assert hr.low_rate_episodes[0].direction == "low_rate_observation"
    assert hr.low_rate_episodes[0].context == "sleep"
    assert hr.low_rate_episodes[0].peak_or_nadir_bpm == 42
    assert hr.low_rate_episodes[0].sample_count == 4
    # Median resists single-point high artifacts (unlike mean)
    assert hr.median_bpm is not None and hr.median_bpm < hr.avg_bpm


# ==============================================================================
# TEST 3: SPARSE VS CONTINUOUS NIGHTTIME SPO2 + SUSTAINED LOW EPISODE VS ARTIFACT
# ==============================================================================

def test_03_sparse_vs_continuous_spo2_and_low_episodes(env):
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    m_repo = HealthMeasurementRepository(s)
    svc = WellnessDailyService(db=s, now_provider=env["clock"].now)

    # Case A: Sparse spot SpO2 (2 readings, including 1 isolated dip to 91% -> NOT confirmed sustained!)
    m_repo.create(cycle_id=cid, pulse=70, spo2=98, source="watch_sensor", measured_at=t0 + timedelta(hours=2))
    m_repo.create(cycle_id=cid, pulse=72, spo2=91, source="watch_sensor", measured_at=t0 + timedelta(hours=5))
    sparse_meas = svc.gather_genuine_measurements(cid, t0, t0 + timedelta(hours=10))
    sparse_sum = svc.build_factual_biometrics_summary(sparse_meas, window_start=t0, window_end=t0 + timedelta(hours=24))
    assert sparse_sum.spo2 is not None
    assert sparse_sum.spo2.monitoring_mode == "sparse_spot"
    assert len(sparse_sum.spo2.low_reading_episodes) == 0
    assert sparse_sum.spo2.isolated_low_artifacts == 1
    assert any("does NOT represent continuous" in n for n in sparse_sum.spo2.sensor_uncertainty_notes)

    # Case B: Continuous nighttime SpO2 with sustained low-reading episode (3 consecutive <= 93% over 10 min)
    night_start = t0 + timedelta(hours=16)  # 00:00 UTC
    for i in range(10):
        val = 92 if i in (4, 5, 6) else 97
        m_repo.create(
            cycle_id=cid,
            pulse=56,
            spo2=val,
            source="watch_sensor",
            measured_at=night_start + timedelta(minutes=15 * i),
            phase="sleep",
            raw_metadata={"context": "sleep"},
        )
    full_meas = svc.gather_genuine_measurements(cid, t0, t0 + timedelta(hours=24))
    full_sum = svc.build_factual_biometrics_summary(full_meas, window_start=t0, window_end=t0 + timedelta(hours=24))
    assert full_sum.spo2 is not None
    assert full_sum.spo2.monitoring_mode == "continuous_nighttime"
    assert full_sum.spo2.daytime is not None and full_sum.spo2.nighttime is not None
    assert full_sum.spo2.nighttime.min_spo2 == 92
    assert len(full_sum.spo2.low_reading_episodes) == 1
    assert full_sum.spo2.low_reading_episodes[0].sample_count == 3
    assert full_sum.spo2.low_reading_episodes[0].context == "sleep"


# ==============================================================================
# TEST 4: DEDUPLICATION — SLEEP SESSIONS, INCREMENTAL & CUMULATIVE STEPS, SIMULATED
# ==============================================================================

def test_04_deduplication_sleep_cumulative_steps_and_simulated_exclusion(env):
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    m_repo = HealthMeasurementRepository(s)
    svc = WellnessDailyService(db=s, now_provider=env["clock"].now)

    sl_start = (t0 + timedelta(hours=15)).isoformat()
    sl_end = (t0 + timedelta(hours=22)).isoformat()

    # Duplicate sleep session synced twice with different timestamps/pulses -> must NOT sum to 14h!
    m_repo.create(
        cycle_id=cid,
        pulse=60,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=22),
        raw_metadata={"event": "wake_up", "sleep_start": sl_start, "sleep_end": sl_end, "sleep_hours": 7.0},
    )
    m_repo.create(
        cycle_id=cid,
        pulse=62,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=22, minutes=10),
        raw_metadata={"sleep_start": sl_start, "sleep_end": sl_end, "sleep_hours": 7.0},
    )

    # Cumulative daily step counter snapshots: 1500 -> 4200 -> 8150 (must equal 8150, NOT 13850!)
    m_repo.create(
        cycle_id=cid,
        pulse=74,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=3),
        raw_metadata={"steps": 1500, "steps_mode": "cumulative"},
    )
    m_repo.create(
        cycle_id=cid,
        pulse=76,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=7),
        raw_metadata={"steps": 4200, "steps_mode": "cumulative"},
    )
    m_repo.create(
        cycle_id=cid,
        pulse=78,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=12),
        raw_metadata={"daily_steps": 8150},
    )

    # Simulated & historical records inside the same window -> MUST be strictly excluded!
    m_repo.create(
        cycle_id=cid,
        pulse=180,
        source="simulated",
        is_simulated=True,
        measured_at=t0 + timedelta(hours=4),
        raw_metadata={"steps": 50000},
    )
    m_repo.create(
        cycle_id=cid,
        pulse=190,
        source="test_chip",
        is_simulated=True,
        measured_at=t0 + timedelta(hours=5),
    )
    m_repo.create(
        cycle_id=cid,
        pulse=50,
        source="watch_sensor",
        is_historical=True,
        measured_at=t0 + timedelta(hours=6),
    )

    genuine, excl_sim, excl_hist = svc.gather_window_measurement_audit(cid, t0, t0 + timedelta(hours=24))
    assert excl_sim == 2
    assert excl_hist == 1
    summary = svc.build_factual_biometrics_summary(
        genuine,
        window_start=t0,
        window_end=t0 + timedelta(hours=24),
        cycle_id=cid,
        excluded_simulated_count=excl_sim,
        excluded_historical_count=excl_hist,
    )

    assert summary.sleep is not None
    assert summary.sleep.sleep_hours == 7.0  # NOT 14.0!
    assert summary.sleep.duplicate_sessions_ignored == 1
    assert summary.activity is not None
    assert summary.activity.step_count == 8150  # NOT 13850 and NOT 58150!
    assert summary.activity.steps_aggregation_mode == "cumulative_max"
    assert summary.heart_rate is not None
    assert summary.heart_rate.max_bpm == 78  # Simulated 180/190 excluded!
    assert summary.coverage is not None
    assert summary.coverage.excluded_simulated_count == 2
    assert summary.coverage.excluded_historical_count == 1


def test_04b_duplicate_incremental_step_records_not_double_counted(env):
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    m_repo = HealthMeasurementRepository(s)
    svc = WellnessDailyService(db=s, now_provider=env["clock"].now)

    # Duplicate incremental step record with same step_record_id across two different pulse readings
    m_repo.create(
        cycle_id=cid,
        pulse=75,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=2),
        raw_metadata={"steps": 1200, "steps_mode": "incremental", "step_record_id": "sr_001"},
    )
    m_repo.create(
        cycle_id=cid,
        pulse=77,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=2, minutes=1),
        raw_metadata={"steps": 1200, "steps_mode": "incremental", "step_record_id": "sr_001"},
    )
    m_repo.create(
        cycle_id=cid,
        pulse=80,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=4),
        raw_metadata={"steps": 1800, "steps_mode": "incremental", "step_record_id": "sr_002"},
    )

    meas = svc.gather_genuine_measurements(cid, t0, t0 + timedelta(hours=24))
    summary = svc.build_factual_biometrics_summary(meas, window_start=t0, window_end=t0 + timedelta(hours=24))
    assert summary.activity is not None
    assert summary.activity.step_count == 3000  # 1200 + 1800, NOT 4200!
    assert summary.activity.duplicate_step_records_ignored == 1


# ==============================================================================
# TEST 5: PARTIAL DAY NEVER PUBLISHED AS COMPLETE USER REPORT + FINALIZATION
# ==============================================================================

@pytest.mark.anyio
async def test_05_partial_day_not_published_prematurely_then_finalized_after_24h(env):
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    clock = env["clock"]
    m_repo = HealthMeasurementRepository(s)

    # Morning wake-up at T0 + 4h (midday/partial day)
    m_repo.create(
        cycle_id=cid,
        pulse=64,
        spo2=98,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=3),
        raw_metadata={"event": "wake_up", "sleep_hours": 7.2},
    )

    calls: List[str] = []

    def handler(req: httpx.Request):
        body = json.loads(req.content.decode("utf-8"))
        txt = json.dumps(body)
        if "PERSONAL DAILY WELLNESS REPORT REQUEST (PROMPT B" in txt:
            calls.append("PROMPT_B")
            return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()["user_report"]))
        calls.append("PROMPT_A")
        return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()["internal_analysis"]))

    svc = WellnessDailyService(db=s, gateway=_make_mock_gateway(handler), now_provider=clock.now)

    # 1. Run internal ATHENA Wellness at T0 + 4h (partial day!)
    clock.set(t0 + timedelta(hours=4))
    rep_partial, is_new = await svc.process_wellness_for_day(cid, 1, 1, as_of=clock.now())
    assert is_new is True
    assert rep_partial.is_partial_day is True
    assert rep_partial.window_complete is False
    assert calls == ["PROMPT_A"]
    # Strictly NO premature User Wellness Report!
    assert svc.get_user_wellness_report_record(cid, 1, 1) is None

    # Attempting finalization before 24h completes MUST refuse and return PENDING (0 AI calls)
    u_early, u_new_early, u_st_early = await svc.finalize_user_wellness_for_day(cid, 1, 1, as_of=clock.now())
    assert u_early is None and u_new_early is False and u_st_early == WellnessDayStatus.PENDING
    assert len(calls) == 1

    # 2. Evening steps & HR arrive later in Day 1 (T0 + 14h)
    m_repo.create(
        cycle_id=cid,
        pulse=82,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=14),
        raw_metadata={"steps": 6400, "steps_mode": "cumulative"},
    )

    # 3. After full 24h completes (T0 + 24h 5m), finalize full-day User Wellness Report
    clock.set(t0 + timedelta(hours=24, minutes=5))
    u_rep, u_new, u_st = await svc.finalize_user_wellness_for_day(cid, 1, 1, as_of=clock.now())
    assert u_new is True
    assert u_st == WellnessDayStatus.READY
    assert u_rep is not None
    assert u_rep.metrics["steps"] == 6400  # Includes evening activity from full 24h window!
    assert u_rep.metrics["sleep_hours"] == 7.2
    assert u_rep.data_quality.is_complete_day_period is True
    assert calls == ["PROMPT_A", "PROMPT_B"]

    # 4. Repeat finalization is idempotent (0 extra AI calls)
    u_rep2, u_new2, _ = await svc.finalize_user_wellness_for_day(cid, 1, 1, as_of=clock.now())
    assert u_new2 is False
    assert u_rep2 is not None
    assert len(calls) == 2


# ==============================================================================
# TEST 6: MISSING SLEEP / ACTIVITY, NO_DATA (0 AI CALLS), CROSS-DAY & MISSING BASELINE
# ==============================================================================

@pytest.mark.anyio
async def test_06_no_data_zero_ai_missing_categories_cross_day_and_no_baseline(tmp_path: Path):
    db_file = tmp_path / "wellness_edge.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    s = SessionFactory()
    try:
        t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
        clock = ControlledClock(t0)
        pid = "pat_edge"
        cid = "cyc_edge"
        # Seed WITHOUT Pro thresholds to test fallback/unavailable threshold & baseline handling
        _seed_patient_cycle(s, pid, cid, t0, with_pro_thresholds=False)

        ai_calls = 0

        def handler(req: httpx.Request):
            nonlocal ai_calls
            ai_calls += 1
            return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()))

        svc = WellnessDailyService(db=s, gateway=_make_mock_gateway(handler), now_provider=clock.now)
        m_repo = HealthMeasurementRepository(s)

        # Day 1: COMPLETELY NO DATA -> 0 Gemini calls, BOTH internal & user NO_DATA persisted honestly
        clock.set(t0 + timedelta(hours=24, minutes=5))
        d1_rep, d1_new = await svc.process_wellness_for_day(cid, 1, 1, as_of=clock.now())
        assert d1_new is True
        assert ai_calls == 0
        assert d1_rep.status == WellnessStatus.NO_DATA
        u1_pair = svc.get_user_wellness_report_record(cid, 1, 1)
        assert u1_pair is not None
        assert u1_pair[1].status == "no_data"
        assert u1_pair[1].data_quality.completeness_level == "no_data"

        # Day 2: Only HR readings (NO sleep, NO activity, NO SpO2, incomplete coverage with long gaps)
        m_repo.create(cycle_id=cid, pulse=66, source="watch_sensor", measured_at=t0 + timedelta(hours=26), phase="resting")
        m_repo.create(cycle_id=cid, pulse=70, source="watch_sensor", measured_at=t0 + timedelta(hours=34), phase="resting")
        clock.set(t0 + timedelta(hours=48, minutes=5))
        d2_rep, _ = await svc.process_wellness_for_day(cid, 1, 2, as_of=clock.now())
        assert ai_calls == 1
        fs2 = d2_rep.factual_summary
        assert fs2.sleep is None and fs2.activity is None and fs2.spo2 is None
        assert fs2.threshold_context is not None
        assert fs2.threshold_context.source == "fallback"
        assert fs2.threshold_context.baseline_source == "unavailable"
        assert fs2.coverage is not None
        assert set(["sleep", "activity", "spo2"]).issubset(set(fs2.coverage.missing_categories))
        assert len(fs2.coverage.measurement_gaps) >= 2  # Long gaps recorded!
        assert fs2.coverage.coverage_ratio < 0.25

        # Day 3: Higher resting HR -> verify deterministic cross-day longitudinal delta vs Day 2!
        m_repo.create(cycle_id=cid, pulse=80, source="watch_sensor", measured_at=t0 + timedelta(hours=50), phase="resting")
        m_repo.create(cycle_id=cid, pulse=84, source="watch_sensor", measured_at=t0 + timedelta(hours=56), phase="resting")
        clock.set(t0 + timedelta(hours=72, minutes=5))
        d3_rep, _ = await svc.process_wellness_for_day(cid, 1, 3, as_of=clock.now())
        assert ai_calls == 2
        comp = d3_rep.factual_summary.prior_days_comparison
        assert comp is not None
        assert comp.comparable_days_count == 1  # Day 1 was NO_DATA, Day 2 was READY
        assert comp.prior_days_window_labels == ["W1D2"]
        assert comp.median_bpm_delta == 14.0  # 82.0 - 68.0
    finally:
        s.close()
        engine.dispose()


# ==============================================================================
# TEST 7: FAILURE ISOLATION — USER REPORT ERROR/LEAK NEVER BREAKS ATHENA DELIVERY
# ==============================================================================

@pytest.mark.anyio
async def test_07_user_report_failure_or_leak_does_not_break_athena_delivery(env):
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    clock = env["clock"]
    m_repo = HealthMeasurementRepository(s)

    m_repo.create(cycle_id=cid, pulse=68, spo2=98, source="watch_sensor", measured_at=t0 + timedelta(hours=6))

    # Gemini returns a VALID ATHENA internal report but a LEAKING user_report!
    def leaking_handler(req: httpx.Request):
        return httpx.Response(
            200,
            json=_gemini_json_envelope(_rich_dual_mock_payload(inject_user_leak=True)),
        )

    clock.set(t0 + timedelta(hours=24, minutes=5))
    svc = WellnessDailyService(db=s, gateway=_make_mock_gateway(leaking_handler), now_provider=clock.now)
    internal_rep, is_new = await svc.process_wellness_for_day(cid, 1, 1, as_of=clock.now())

    # ATHENA internal report MUST still succeed & be persisted cleanly!
    assert is_new is True
    assert internal_rep.status == WellnessStatus.READY
    assert internal_rep.interpretation is not None
    assert svc.get_daily_wellness_report(cid, 1, 1) is not None

    # Leaking user report MUST be blocked and NEVER stored as CLIENT_FACING!
    assert svc.get_user_wellness_report_record(cid, 1, 1) is None

    # Journal MUST accurately reflect `failed_retryable` for Day 1 (without exposing raw error details)
    journal = svc.build_wellness_journal(cid, as_of=clock.now())
    d1_entry = next(d for d in journal.weeks[-1].days if d.calendar_week == 1 and d.calendar_day == 1)
    assert d1_entry.status == WellnessDayStatus.FAILED_RETRYABLE
    assert "pro_general_shelf" not in (d1_entry.placeholder_text or "")


# ==============================================================================
# TEST 8: WEEK -> DAY HIERARCHY, MULTI-WEEK SORTING, NEO ISOLATION & 2-PATIENT API SECURITY
# ==============================================================================

@pytest.mark.anyio
async def test_08_journal_hierarchy_neo_reset_and_two_patient_http_isolation(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "pairing_secret", "test-wellness-pairing-secret-001")
    monkeypatch.setattr(settings, "jwt_secret", "test-wellness-jwt-secret-002-distinct")
    db_file = tmp_path / "wellness_http_iso.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    s = SessionFactory()
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    def override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_wellness_now_provider] = lambda: clock.now

    try:
        # Patient A (Cycle 1) & Patient B (Cycle B1)
        _seed_patient_cycle(s, "pat_A", "cyc_A_1", t0)
        _seed_patient_cycle(s, "pat_B", "cyc_B_1", t0)

        client = TestClient(app)
        token_a = _pair_patient_jwt(client, s, "pat_A", "111222")
        token_b = _pair_patient_jwt(client, s, "pat_B", "333444")
        hdr_a = {"Authorization": f"Bearer {token_a}"}
        hdr_b = {"Authorization": f"Bearer {token_b}"}

        # 1. First open of new active cycle (T0 + 2h, Day 1 ongoing) -> virtual Week 1 Day 1 pending placeholder!
        clock.set(t0 + timedelta(hours=2))
        r_init = client.get("/api/v1/client/wellness/journal", headers=hdr_a)
        assert r_init.status_code == 200, r_init.text
        j_init = r_init.json()
        assert j_init["cycle_id"] == "cyc_A_1"
        assert j_init["is_initial_empty_cycle"] is True
        assert len(j_init["weeks"]) == 1
        assert j_init["weeks"][0]["week_number"] == 1
        assert len(j_init["weeks"][0]["days"]) == 1
        d1_init = j_init["weeks"][0]["days"][0]
        assert d1_init["calendar_day"] == 1
        assert d1_init["status"] == "pending"
        assert d1_init["is_placeholder"] is True
        assert d1_init["placeholder_text"] == FIRST_DAY_PENDING_PLACEHOLDER

        # 2. Generate completed reports for Week 1 Day 1, Week 1 Day 2, and Week 2 Day 1 (Day 8)
        m_repo = HealthMeasurementRepository(s)
        m_repo.create(cycle_id="cyc_A_1", pulse=68, spo2=98, source="watch_sensor", measured_at=t0 + timedelta(hours=5), raw_metadata={"steps": 4000, "steps_mode": "cumulative"})
        m_repo.create(cycle_id="cyc_A_1", pulse=70, spo2=98, source="watch_sensor", measured_at=t0 + timedelta(days=1, hours=5), raw_metadata={"steps": 5200, "steps_mode": "cumulative"})
        m_repo.create(cycle_id="cyc_A_1", pulse=66, spo2=99, source="watch_sensor", measured_at=t0 + timedelta(days=7, hours=5), raw_metadata={"steps": 7100, "steps_mode": "cumulative"})

        gw = _make_mock_gateway(lambda req: httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload())))
        svc = WellnessDailyService(db=s, gateway=gw, now_provider=clock.now)

        clock.set(t0 + timedelta(days=1, minutes=5))
        rep_w1d1_internal, _ = await svc.process_wellness_for_day("cyc_A_1", 1, 1, as_of=clock.now())
        clock.set(t0 + timedelta(days=2, minutes=5))
        await svc.process_wellness_for_day("cyc_A_1", 1, 2, as_of=clock.now())
        # Advance to Week 2 Day 2 ongoing (Day 8 completed, Day 9 in progress)
        clock.set(t0 + timedelta(days=8, hours=4))
        await svc.process_wellness_for_day("cyc_A_1", 2, 1, as_of=clock.now())

        # Check Week -> Day ordering: Week 2 on top, Week 1 below; inside Week 2 Day 2 (pending) then Day 1 (ready)
        r_multi = client.get("/api/v1/client/wellness/journal", headers=hdr_a)
        assert r_multi.status_code == 200
        j_multi = r_multi.json()
        assert [w["week_number"] for w in j_multi["weeks"]] == [2, 1]
        w2_days = j_multi["weeks"][0]["days"]
        assert [d["calendar_day"] for d in w2_days] == [2, 1]
        assert w2_days[0]["status"] == "pending"  # Ongoing current day -> pending
        assert w2_days[1]["status"] == "ready"    # Completed Day 8 -> ready!
        w1_days = j_multi["weeks"][1]["days"]
        assert [d["calendar_day"] for d in w1_days] == [7, 6, 5, 4, 3, 2, 1]
        # Completed days 3..7 with 0 measurements honestly report `no_data` (NOT infinite pending!)
        assert w1_days[0]["status"] == "no_data"
        assert w1_days[-2]["status"] == "ready"  # Day 2 ready
        assert w1_days[-1]["status"] == "ready"  # Day 1 ready

        # Specific daily report endpoint returns full PROMPT B report with zero SERVER_ONLY leakage
        w2d1_report_id = w2_days[1]["report_id"]
        assert w2d1_report_id is not None
        r_detail = client.get("/api/v1/client/wellness/reports/2/1", headers=hdr_a)
        assert r_detail.status_code == 200
        detail_json = r_detail.json()
        assert detail_json["status"] == "ready"
        assert detail_json["report"]["metrics"]["steps"] == 7100
        assert "summary_for_athena" not in json.dumps(detail_json)
        assert "pro_general_shelf" not in json.dumps(detail_json)

        # Fetch by-id succeeds for Patient A's own CLIENT_FACING report
        r_by_id_ok = client.get(f"/api/v1/client/wellness/reports/by-id/{w2d1_report_id}", headers=hdr_a)
        assert r_by_id_ok.status_code == 200

        # SECURITY 1: Patient A CANNOT fetch SERVER_ONLY internal wellness report by ID -> 403!
        r_server_only = client.get(
            f"/api/v1/client/wellness/reports/by-id/{rep_w1d1_internal.report_id}",
            headers=hdr_a,
        )
        assert r_server_only.status_code == 403

        # SECURITY 2: Patient B CANNOT read Patient A's report by ID -> 403 (Zero Oracle Leakage)!
        r_cross_patient = client.get(
            f"/api/v1/client/wellness/reports/by-id/{w2d1_report_id}",
            headers=hdr_b,
        )
        assert r_cross_patient.status_code == 403
        # Patient B's journal only shows Patient B's own cycle
        r_b_journal = client.get("/api/v1/client/wellness/journal", headers=hdr_b)
        assert r_b_journal.status_code == 200
        assert r_b_journal.json()["cycle_id"] == "cyc_B_1"
        assert r_b_journal.json()["total_ready_reports"] == 0

        # Sync status endpoint returns minimal safe metadata
        r_sync = client.get("/api/v1/client/wellness/sync-status", headers=hdr_a)
        assert r_sync.status_code == 200
        sync_json = r_sync.json()
        assert sync_json["latest_ready_week"] == 2
        assert sync_json["latest_ready_day"] == 1
        assert sync_json["latest_measurement_source"] == "watch_sensor"
        assert sync_json["ready_days_count"] == 3
        assert sync_json["has_retryable_error"] is False

        # 3. NEO CYCLE TRANSITION: complete cyc_A_1, activate cyc_A_2_neo -> Journal resets to Week 1 Day 1 pending
        #    WITHOUT deleting any cyc_A_1 reports from the database!
        neo_start = clock.now()
        old_cycle = s.get(MedicalCycle, "cyc_A_1")
        assert old_cycle is not None
        old_cycle.status = "completed"
        old_cycle.closed_at = neo_start
        s.commit()
        _seed_patient_cycle(s, "pat_A", "cyc_A_2_neo", anchor_dt=None, started_at=neo_start)

        r_neo_journal = client.get("/api/v1/client/wellness/journal", headers=hdr_a)
        assert r_neo_journal.status_code == 200
        j_neo = r_neo_journal.json()
        assert j_neo["cycle_id"] == "cyc_A_2_neo"
        assert j_neo["is_initial_empty_cycle"] is True
        assert len(j_neo["weeks"]) == 1
        assert j_neo["weeks"][0]["week_number"] == 1
        assert len(j_neo["weeks"][0]["days"]) == 1
        assert j_neo["weeks"][0]["days"][0]["status"] == "pending"
        assert j_neo["weeks"][0]["days"][0]["placeholder_text"] == FIRST_DAY_PENDING_PLACEHOLDER

        # Verify previous cycle's reports remain 100% preserved on the server!
        rep_repo = ModelReportRepository(s)
        old_client_reps = rep_repo.list_client_facing("cyc_A_1", report_type=USER_WELLNESS_DAILY_REPORT_TYPE)
        old_server_reps = rep_repo.list_server_only("cyc_A_1", report_type=WELLNESS_DAILY_REPORT_TYPE)
        assert len(old_client_reps) == 3
        assert len(old_server_reps) == 3
        # Old cycle report ID cannot be accessed via active-cycle endpoint once NEO is active
        r_old_id = client.get(f"/api/v1/client/wellness/reports/by-id/{w2d1_report_id}", headers=hdr_a)
        assert r_old_id.status_code == 403
    finally:
        app.dependency_overrides.clear()
        s.close()
        engine.dispose()


# ==============================================================================
# TEST 9: WORKER TICKS IDEMPOTENCY & DEFAULT-OFF USER FINALIZATION FLAG
# ==============================================================================

@pytest.mark.anyio
async def test_09_worker_ticks_idempotent_and_user_finalization_opt_in(env):
    sf = env["session_factory"]
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    clock = env["clock"]
    m_repo = HealthMeasurementRepository(s)

    m_repo.create(
        cycle_id=cid,
        pulse=65,
        spo2=98,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=3),
        raw_metadata={"event": "wake_up", "sleep_hours": 7.4, "steps": 4800, "steps_mode": "cumulative"},
    )

    ai_calls = 0

    def handler(req: httpx.Request):
        nonlocal ai_calls
        body = json.loads(req.content.decode("utf-8"))
        txt = json.dumps(body)
        if "PERSONAL DAILY WELLNESS REPORT REQUEST (PROMPT B" in txt:
            ai_calls += 1
            return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()["user_report"]))
        if "COMPLETED-DAY DUAL WELLNESS ANALYSIS REQUEST" in txt:
            ai_calls += 1
            return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()))
        if "DAILY INTERNAL WELLNESS ANALYSIS REQUEST" in txt:
            ai_calls += 1
            return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()["internal_analysis"]))
        # Non-wellness background jobs (e.g. post_primary_init greeting)
        return httpx.Response(200, json=_gemini_json_envelope({"reply_to_user": "Hello!", "message": "Hello!"}))

    # 1. Partial-day tick at T0 + 4h: runs WELLNESS_DAILY (PROMPT A only), NO user finalization job!
    clock.set(t0 + timedelta(hours=4))
    worker_default = ClinicalAutomationWorker(
        session_factory=sf,
        gateway_factory=lambda: _make_mock_gateway(handler),
        now_provider=clock.now,
        enable_wellness_daily=True,
        # enable_wellness_user_finalization defaults to False!
    )
    ran1 = await worker_default.run_once(discover=True)
    assert len([j for j in ran1 if j.job_type == AutomationJobType.WELLNESS_DAILY]) == 1
    assert len([j for j in ran1 if j.job_type == AutomationJobType.WELLNESS_USER_FINALIZATION]) == 0
    assert ai_calls == 1

    # 2. Advance past 24h (T0 + 24h 5m) with default opt-in flag False -> 0 extra user finalization calls!
    clock.set(t0 + timedelta(hours=24, minutes=5))
    ran2 = await worker_default.run_once(discover=True)
    assert len([j for j in ran2 if j.job_type == AutomationJobType.WELLNESS_USER_FINALIZATION]) == 0
    assert ai_calls == 1

    # 3. With explicit enable_wellness_user_finalization=True -> finalizes Day 1 User Report once!
    worker_with_uf = ClinicalAutomationWorker(
        session_factory=sf,
        gateway_factory=lambda: _make_mock_gateway(handler),
        now_provider=clock.now,
        enable_wellness_daily=True,
        enable_wellness_user_finalization=True,
    )
    ran3 = await worker_with_uf.run_once(discover=True)
    uf_jobs = [j for j in ran3 if j.job_type == AutomationJobType.WELLNESS_USER_FINALIZATION]
    assert len(uf_jobs) == 1
    assert uf_jobs[0].status == AutomationJobStatus.COMPLETED
    assert ai_calls == 2

    # 4. Repeated worker ticks produce 0 duplicate reports and 0 extra AI calls!
    ran4 = await worker_with_uf.run_once(discover=True)
    assert len([j for j in ran4 if j.job_type in (AutomationJobType.WELLNESS_DAILY, AutomationJobType.WELLNESS_USER_FINALIZATION)]) == 0
    assert ai_calls == 2

    with sf() as check_db:
        rep_repo = ModelReportRepository(check_db)
        assert len(rep_repo.list_server_only(cid, report_type=WELLNESS_DAILY_REPORT_TYPE)) == 1
        assert len(rep_repo.list_client_facing(cid, report_type=USER_WELLNESS_DAILY_REPORT_TYPE)) == 1


# ==============================================================================
# CARBON HIGH MUST-FIX & ADVISORY REGRESSION TESTS (TESTS 10-13)
# ==============================================================================

@pytest.mark.anyio
async def test_10_must_fix_1_worker_retries_failed_user_finalization(env):
    """
    Carbon Must-Fix #1:
    When WELLNESS_USER_FINALIZATION hits a transient failure, the worker MUST mark the job
    RETRYABLE_FAILURE (NEVER permanently COMPLETED), and automatically succeed on a later retry tick.
    """
    sf = env["session_factory"]
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    clock = env["clock"]
    m_repo = HealthMeasurementRepository(s)

    m_repo.create(
        cycle_id=cid,
        pulse=66,
        spo2=98,
        source="watch_sensor",
        measured_at=t0 + timedelta(hours=3),
        raw_metadata={"event": "wake_up", "sleep_hours": 7.0, "steps": 3500, "steps_mode": "cumulative"},
    )

    # First run partial internal ATHENA report at T0 + 4h
    clock.set(t0 + timedelta(hours=4))
    internal_gw = _make_mock_gateway(
        lambda req: httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()["internal_analysis"]))
    )
    svc = WellnessDailyService(db=s, gateway=internal_gw, now_provider=clock.now)
    await svc.process_wellness_for_day(cid, 1, 1, as_of=clock.now())

    # Now advance past 24h: first user-finalization attempt fails transiently (503), second succeeds!
    attempt_num = 0

    def flaky_user_handler(req: httpx.Request):
        nonlocal attempt_num
        body = json.loads(req.content.decode("utf-8"))
        txt = json.dumps(body)
        if "PERSONAL DAILY WELLNESS REPORT REQUEST (PROMPT B" in txt:
            attempt_num += 1
            if attempt_num == 1:
                return httpx.Response(503, json={"error": {"message": "Temporary overload"}})
            return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()["user_report"]))
        return httpx.Response(200, json=_gemini_json_envelope({"reply_to_user": "Hello!", "message": "Hello!"}))

    clock.set(t0 + timedelta(hours=24, minutes=5))
    worker = ClinicalAutomationWorker(
        session_factory=sf,
        gateway_factory=lambda: _make_mock_gateway(flaky_user_handler),
        now_provider=clock.now,
        base_backoff_seconds=10,
        enable_wellness_daily=True,
        enable_wellness_user_finalization=True,
    )
    ran_fail = await worker.run_once(discover=True)
    uf_fail = [j for j in ran_fail if j.job_type == AutomationJobType.WELLNESS_USER_FINALIZATION]
    assert len(uf_fail) == 1
    assert uf_fail[0].status == AutomationJobStatus.RETRYABLE_FAILURE

    # Advance past exponential backoff -> worker retries automatically and completes!
    clock.advance(seconds=30)
    ran_ok = await worker.run_once(discover=True)
    uf_ok = [j for j in ran_ok if j.job_type == AutomationJobType.WELLNESS_USER_FINALIZATION]
    assert len(uf_ok) == 1
    assert uf_ok[0].status == AutomationJobStatus.COMPLETED
    assert attempt_num == 2

    with sf() as check_db:
        check_svc = WellnessDailyService(db=check_db, now_provider=clock.now)
        assert check_svc.get_user_wellness_report_record(cid, 1, 1) is not None


@pytest.mark.anyio
async def test_11_must_fix_2_dual_day2_no_double_count_and_canonical_report_date(tmp_path: Path):
    """
    Carbon Must-Fix #2:
    1. Day 1 runs partial at T0+4h; Day 1 afternoon adds 4000 incremental steps (finalized into Day 1 User Report).
       Day 2 adds 2500 incremental steps and runs dual after Day 2 completes:
       Day 2 User Report MUST contain ONLY Day 2's 2500 steps (NOT 6500!) and Day 2's canonical report_date.
    2. When T0 is 00:05 UTC, W1D1's 10-minute backward buffer (23:55 prior day) MUST NOT shift report_date
       back to the previous calendar date.
    """
    db_file = tmp_path / "must_fix_2.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    s = SessionFactory()
    try:
        # T0 at 00:05 UTC to also verify W1D1 10-min backward buffer doesn't shift report_date to Nov 9!
        t0 = datetime(2026, 11, 10, 0, 5, 0, tzinfo=timezone.utc)
        clock = ControlledClock(t0)
        cid = "cyc_mf2"
        _seed_patient_cycle(s, "pat_mf2", cid, t0)
        m_repo = HealthMeasurementRepository(s)

        # Day 1 morning + afternoon
        m_repo.create(
            cycle_id=cid,
            pulse=64,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=2),
            raw_metadata={"event": "wake_up", "sleep_hours": 7.0, "steps": 1000, "steps_mode": "incremental", "step_record_id": "d1_m"},
        )
        m_repo.create(
            cycle_id=cid,
            pulse=74,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=14),
            raw_metadata={"steps": 4000, "steps_mode": "incremental", "step_record_id": "d1_pm"},
        )
        # Day 2 readings (inside [T0+24h, T0+48h))
        m_repo.create(
            cycle_id=cid,
            pulse=68,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=30),
            raw_metadata={"steps": 2500, "steps_mode": "incremental", "step_record_id": "d2_am"},
        )

        def handler(req: httpx.Request):
            body = json.loads(req.content.decode("utf-8"))
            txt = json.dumps(body)
            if "PERSONAL DAILY WELLNESS REPORT REQUEST (PROMPT B" in txt:
                return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()["user_report"]))
            if "COMPLETED-DAY DUAL WELLNESS ANALYSIS REQUEST" in txt:
                return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()))
            return httpx.Response(200, json=_gemini_json_envelope(_rich_dual_mock_payload()["internal_analysis"]))

        svc = WellnessDailyService(db=s, gateway=_make_mock_gateway(handler), now_provider=clock.now)

        # Day 1 partial internal run at T0 + 4h
        clock.set(t0 + timedelta(hours=4))
        await svc.process_wellness_for_day(cid, 1, 1, as_of=clock.now())
        # Finalize Day 1 User Report after T0 + 24h
        clock.set(t0 + timedelta(hours=24, minutes=5))
        d1_user, _, _ = await svc.finalize_user_wellness_for_day(cid, 1, 1, as_of=clock.now())
        assert d1_user is not None
        assert d1_user.report_date == "2026-11-10"  # NOT 2026-11-09 from -10m buffer!
        assert d1_user.metrics["steps"] == 5000     # 1000 + 4000

        # Day 2 runs completed-day dual at T0 + 48h 5m
        clock.set(t0 + timedelta(hours=48, minutes=5))
        await svc.process_wellness_for_day(cid, 1, 2, as_of=clock.now())
        d2_pair = svc.get_user_wellness_report_record(cid, 1, 2)
        assert d2_pair is not None
        _, d2_user = d2_pair
        assert d2_user.report_date == "2026-11-11"  # Strictly Day 2's date (NOT Day 1's date!)
        assert d2_user.metrics["steps"] == 2500     # Strictly Day 2's steps (NO 4000 double-count from Day 1 afternoon!)
        assert d2_user.period_start_utc == (t0 + timedelta(hours=24)).isoformat()
        assert d2_user.period_end_utc == (t0 + timedelta(hours=48)).isoformat()
    finally:
        s.close()
        engine.dispose()


@pytest.mark.anyio
async def test_12_must_fix_3_non_dict_user_report_does_not_abort_athena(env):
    """
    Carbon Must-Fix #3:
    If Gemini returns a valid `internal_analysis` alongside a NON-DICT `user_report` (e.g. a list or string),
    `DualWellnessRawEnvelope` MUST NOT raise inside GeminiGateway; ATHENA's SERVER_ONLY report MUST persist
    and succeed cleanly while User Report is safely isolated as `failed_retryable`.
    """
    s = env["session"]
    cid = env["cycle_id"]
    t0 = env["anchor_dt"]
    clock = env["clock"]
    m_repo = HealthMeasurementRepository(s)

    m_repo.create(cycle_id=cid, pulse=70, spo2=98, source="watch_sensor", measured_at=t0 + timedelta(hours=6))

    bad_non_dict_payload = {
        "internal_analysis": _rich_dual_mock_payload()["internal_analysis"],
        "user_report": ["unexpected", "list", "instead", "of", "dict"],
    }

    clock.set(t0 + timedelta(hours=24, minutes=5))
    svc = WellnessDailyService(
        db=s,
        gateway=_make_mock_gateway(lambda req: httpx.Response(200, json=_gemini_json_envelope(bad_non_dict_payload))),
        now_provider=clock.now,
    )
    internal_rep, is_new = await svc.process_wellness_for_day(cid, 1, 1, as_of=clock.now())
    assert is_new is True
    assert internal_rep.status == WellnessStatus.READY
    assert svc.get_daily_wellness_report(cid, 1, 1) is not None
    assert svc.get_user_wellness_report_record(cid, 1, 1) is None

    journal = svc.build_wellness_journal(cid, as_of=clock.now())
    d1 = next(d for d in journal.weeks[-1].days if d.calendar_week == 1 and d.calendar_day == 1)
    assert d1.status == WellnessDayStatus.FAILED_RETRYABLE


def test_13_must_fix_4_pre_t0_neo_cycle_and_client_artifact_and_leak_hardening(tmp_path: Path):
    """
    Carbon Must-Fix #4 + Advisories #1 & #3:
    1. A newly activated NEO cycle whose `started_at` was created 72h ago BEFORE T0 anchor exists
       MUST still return virtual `Week 1 -> Day 1 -> pending` (`FIRST_DAY_PENDING_PLACEHOLDER`),
       NEVER fabricating 3 elapsed `no_data` days from `cycle.started_at`.
    2. Out-of-range technical artifacts (pulse=235, spo2=45) are excluded from CLIENT_FACING metrics.
    3. Hardened leak guard blocks word-boundary 'Athena' and 'Mode 2' references in CLIENT_FACING reports.
    """
    db_file = tmp_path / "must_fix_4.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    s = SessionFactory()
    try:
        now_dt = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
        old_started_at = now_dt - timedelta(hours=72)
        cid = "cyc_neo_pre_t0"
        _seed_patient_cycle(s, "pat_mf4", cid, anchor_dt=None, started_at=old_started_at)

        svc = WellnessDailyService(db=s, now_provider=lambda: now_dt)
        journal = svc.build_wellness_journal(cid, as_of=now_dt)
        assert journal.is_initial_empty_cycle is True
        assert len(journal.weeks) == 1
        assert journal.weeks[0].week_number == 1
        assert len(journal.weeks[0].days) == 1
        assert journal.weeks[0].days[0].calendar_day == 1
        assert journal.weeks[0].days[0].status == WellnessDayStatus.PENDING
        assert journal.weeks[0].days[0].is_placeholder is True
        assert journal.weeks[0].days[0].placeholder_text == FIRST_DAY_PENDING_PLACEHOLDER

        # Advisory #1: out-of-range technical glitches excluded from CLIENT_FACING metrics
        m_repo = HealthMeasurementRepository(s)
        m_repo.create(cycle_id=cid, pulse=66, spo2=98, source="watch_sensor", measured_at=now_dt - timedelta(hours=4))
        m_repo.create(cycle_id=cid, pulse=70, spo2=97, source="watch_sensor", measured_at=now_dt - timedelta(hours=3))
        m_repo.create(cycle_id=cid, pulse=235, spo2=50, source="watch_sensor", measured_at=now_dt - timedelta(hours=2))
        meas = svc.gather_genuine_measurements(cid, now_dt - timedelta(hours=6), now_dt)
        summary = svc.build_factual_biometrics_summary(meas, window_start=now_dt - timedelta(hours=6), window_end=now_dt)
        client_metrics = svc.build_user_wellness_metrics(summary)
        assert client_metrics["max_heart_rate_bpm"] == 70  # NOT 235!
        assert client_metrics["min_spo2_pct"] == 97        # NOT 50!

        # Advisory #3: hardened leak guard rejects 'Athena' / 'Mode 2' in client report
        with pytest.raises(ValueError, match="Security Violation"):
            ClientUserWellnessReport(
                calendar_week=1,
                calendar_day=1,
                report_date="2026-11-20",
                period_start_utc=(now_dt - timedelta(hours=24)).isoformat(),
                period_end_utc=now_dt.isoformat(),
                title="Daily Summary",
                summary="Athena reviewed your Mode 2 event.",
                activity_overview="Steps recorded.",
                sleep_overview="Sleep recorded.",
                heart_rate_overview="Pulse steady.",
                oxygenation_overview="SpO2 steady.",
                daily_takeaway="Keep going.",
                coverage_notice="Informational only.",
            )
    finally:
        s.close()
        engine.dispose()

