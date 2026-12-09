"""
WEAR-UI-01 Final Remediation — Virtual-time Backend verification of the 90-minute
repeat non-critical "Exercising?" interval during an active WorkoutSession.

Covers:
1. Initial workout detection unchanged (0 AI calls, immediate PENDING_CONFIRMATION).
2. Repeat non-critical spike after normalization at < 90m (+30m, +60m, +89m) is suppressed.
3. Passing 90m with normal HR does NOT auto-create a prompt.
4. Next qualifying non-critical spike at >= 90m (+91m) opens PENDING_CONFIRMATION with
   `mode == "mode2"`, `workout_session_active == True`, `active_session_id == session_id`,
   preserving the active WorkoutSession and making 0 AI calls.
5. Confirming YES restarts the 90m window and survives Backend restart (fresh DB session
   + fresh Mode2VitalsMonitoringService instance).
6. Critical HR (>= 140 bpm) inside the 90m window immediately escalates to ACTIVE Mode 2
   and closes the workout (`workout_session_active == False`).
7. Red-flag dangerous symptoms inside the 90m window immediately escalate to ACTIVE Mode 2
   (never gated by 90m interval).
8. 3-hour max workout timeout remains intact.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.patient_repository import PatientRepository
from app.schemas.mode2 import Mode2EpisodeStatus
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    Mode2VitalsMonitoringService,
    WORKOUT_RECONFIRMATION_MIN_INTERVAL,
)
from app.services.weekly_consilium_service import WeeklyConsiliumService
from tests.hr03a_test_helpers import (
    seed_athena_two_stage_activation,
    seed_authoritative_hr_baseline,
)


class _VirtualClock:
    def __init__(self, start: datetime):
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now


def _create_isolated_db(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _build_mock_gateway(call_counter: dict) -> GeminiGateway:
    async def _handler(request: httpx.Request) -> httpx.Response:
        call_counter["count"] += 1
        chat_text = (
            "Экстренный протокол ATHENA: прекратите нагрузку и оцените симптомы.\n\n"
            "[CLINICAL_REPORT]\n"
            '{"status": "ALERT", "symptoms_mentioned": [], "subjective_wellbeing_score": 3, '
            '"adherence_to_plan": "HIGH", "red_flags": true, "summary_for_master": "Emergency"}\n'
            "[/CLINICAL_REPORT]"
        )
        envelope = {
            "candidates": [
                {
                    "content": {"parts": [{"text": chat_text}], "role": "model"},
                    "finishReason": "STOP",
                    "index": 0,
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 0,
                "candidatesTokenCount": 0,
                "totalTokenCount": 0,
            },
        }
        return httpx.Response(200, json=envelope)

    return GeminiGateway(
        api_key="test-key-mock",
        transport=httpx.MockTransport(_handler),
    )


def _seed_cycle(db, *, patient_id: str, cycle_id: str, t0: datetime):
    PatientRepository(db).create(patient_id=patient_id, status="active")
    MedicalCycleRepository(db).create(
        cycle_id=cycle_id,
        patient_id=patient_id,
        status="active",
    )
    WeeklyConsiliumService(db=db, now_provider=lambda: t0).record_schedule_anchor(
        cycle_id, t0
    )
    seed_athena_two_stage_activation(
        db, cycle_id, at_time=t0, include_chief_if_missing=True, commit=True
    )
    seed_authoritative_hr_baseline(
        db, patient_id, cycle_id, baseline_bpm=68, at_time=t0
    )


async def _record_and_process(
    db,
    svc: Mode2VitalsMonitoringService,
    *,
    patient_id: str,
    cycle_id: str,
    pulse: int,
    spo2: int = 98,
    measured_at: datetime,
    phase: str | None = None,
    session_id: str | None = None,
):
    HealthMeasurementRepository(db).create(
        cycle_id=cycle_id,
        measured_at=measured_at,
        source="watch_sensor",
        pulse=pulse,
        spo2=spo2,
        phase=phase,
        session_id=session_id,
        is_simulated=False,
        is_historical=False,
    )
    return await svc.process_measurement(
        cycle_id=cycle_id,
        pulse=pulse,
        spo2=spo2,
        phase=phase,
        session_id=session_id,
        measured_at=measured_at,
    )


@pytest.mark.anyio
async def test_90m_repeat_reconfirm_window_and_restart_persistence(tmp_path: Path):
    assert WORKOUT_RECONFIRMATION_MIN_INTERVAL == timedelta(minutes=90)

    db_file = tmp_path / "reconfirm_90m.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    t0 = datetime(2026, 7, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = _VirtualClock(t0)
    calls = {"count": 0}
    gw = _build_mock_gateway(calls)
    cycle_id = "cyc_reconf_90m"
    patient_id = "pat_reconf_90m"

    with SessionFactory() as db:
        _seed_cycle(db, patient_id=patient_id, cycle_id=cycle_id, t0=t0)
        svc = Mode2VitalsMonitoringService(db=db, gateway=gw, now_provider=clock.now)

        # 1. Initial resting + non-critical spike -> immediate PENDING_CONFIRMATION (unchanged)
        clock.advance(minutes=1)
        assert (
            await _record_and_process(
                db, svc, patient_id=patient_id, cycle_id=cycle_id, pulse=70, measured_at=clock.now()
            )
            is None
        )

        clock.advance(minutes=1)
        ep1 = await _record_and_process(
            db, svc, patient_id=patient_id, cycle_id=cycle_id, pulse=126, measured_at=clock.now()
        )
        assert ep1 is not None
        assert ep1.status == Mode2EpisodeStatus.PENDING_CONFIRMATION
        assert calls["count"] == 0

        # Confirm YES -> WorkoutSession starts at t_confirm1
        clock.advance(minutes=1)
        t_confirm1 = clock.now()
        conf1 = await svc.handle_user_statement(
            cycle_id=cycle_id,
            user_text="Да, тренируюсь",
            is_workout=True,
            session_id="ws_reconf_90m",
            as_of=t_confirm1,
        )
        assert conf1.status == Mode2EpisodeStatus.CLOSED
        assert conf1.closure_reason == "confirmed_workout_transition"
        assert calls["count"] == 0

        d_start = svc.build_watch_monitoring_directive(cycle_id, as_of=clock.now())
        assert d_start["mode"] == "workout"
        assert d_start["workout_session_active"] is True
        assert d_start["active_session_id"] == "ws_reconf_90m"

        # 2. Sustained normalization (+10m, +12m) followed by non-critical spikes at +30m, +60m, +89m
        #    MUST ALL BE SUPPRESSED by the 90-minute rule.
        for offset_m, bpm in [
            (10, 72), (12, 71), (30, 128),
            (45, 74), (47, 73), (60, 130),
            (75, 72), (77, 70), (89, 132),
        ]:
            clock._now = t_confirm1 + timedelta(minutes=offset_m)
            ep_sub = await _record_and_process(
                db,
                svc,
                patient_id=patient_id,
                cycle_id=cycle_id,
                pulse=bpm,
                phase="workout",
                session_id="ws_reconf_90m",
                measured_at=clock.now(),
            )
            assert ep_sub is None, f"Unexpected prompt at +{offset_m}m ({bpm} bpm)"
            d_sub = svc.build_watch_monitoring_directive(cycle_id, as_of=clock.now())
            assert d_sub["mode"] == "workout"
            assert d_sub["workout_session_active"] is True
            assert d_sub["workout_confirmation"] is None
            assert calls["count"] == 0

        # 3. At exactly +90m with a normal reading (74 bpm): NO automatic prompt is created!
        clock._now = t_confirm1 + timedelta(minutes=90)
        ep_90_norm = await _record_and_process(
            db,
            svc,
            patient_id=patient_id,
            cycle_id=cycle_id,
            pulse=74,
            phase="workout",
            session_id="ws_reconf_90m",
            measured_at=clock.now(),
        )
        assert ep_90_norm is None
        d_90_norm = svc.build_watch_monitoring_directive(cycle_id, as_of=clock.now())
        assert d_90_norm["mode"] == "workout"
        assert d_90_norm["workout_confirmation"] is None

        # 4. At +91m with a qualifying non-critical HR deviation (129 bpm):
        #    Prompt IS permitted, workout stays active (`workout_session_active == True`), 0 AI calls.
        clock._now = t_confirm1 + timedelta(minutes=91)
        ep2 = await _record_and_process(
            db,
            svc,
            patient_id=patient_id,
            cycle_id=cycle_id,
            pulse=129,
            phase="workout",
            session_id="ws_reconf_90m",
            measured_at=clock.now(),
        )
        assert ep2 is not None
        assert ep2.status == Mode2EpisodeStatus.PENDING_CONFIRMATION
        assert ep2.session_id == "ws_reconf_90m"
        assert calls["count"] == 0

        d_rep = svc.build_watch_monitoring_directive(cycle_id, as_of=clock.now())
        assert d_rep["mode"] == "mode2"
        assert d_rep["workout_session_active"] is True
        assert d_rep["active_session_id"] == "ws_reconf_90m"
        assert d_rep["workout_confirmation"]["status"] == "pending"
        assert d_rep["workout_confirmation"]["session_id"] == "ws_reconf_90m"

        # 5. User answers YES at +92m -> resets 90-minute repeat window on Backend!
        clock._now = t_confirm1 + timedelta(minutes=92)
        t_confirm2 = clock.now()
        conf2 = await svc.handle_user_statement(
            cycle_id=cycle_id,
            user_text="Да, продолжаю тренировку",
            is_workout=True,
            session_id="ws_reconf_90m",
            as_of=t_confirm2,
        )
        assert conf2.status == Mode2EpisodeStatus.CLOSED
        assert conf2.closure_reason == "confirmed_workout_transition"
        assert calls["count"] == 0

    # 6. Simulate Backend restart: brand new DB session + brand new service instance!
    with SessionFactory() as db_restarted:
        svc_restarted = Mode2VitalsMonitoringService(
            db=db_restarted, gateway=gw, now_provider=clock.now
        )
        # Normalize again (+10m, +12m after 2nd confirm), then spike at +45m after 2nd confirm
        # (total 137m into workout < 180m timeout, but only 45m since 2nd confirm < 90m) -> MUST BE BLOCKED!
        for offset_after_c2, bpm in [(10, 72), (12, 71), (45, 131)]:
            clock._now = t_confirm2 + timedelta(minutes=offset_after_c2)
            ep_after_restart = await _record_and_process(
                db_restarted,
                svc_restarted,
                patient_id=patient_id,
                cycle_id=cycle_id,
                pulse=bpm,
                phase="workout",
                session_id="ws_reconf_90m",
                measured_at=clock.now(),
            )
            assert ep_after_restart is None, (
                f"After restart, repeat prompt at +{offset_after_c2}m after 2nd confirm must stay blocked!"
            )

        # 7. Verify 3-hour max workout duration still expires cleanly at > 180m from original start
        clock._now = t_confirm1 + timedelta(hours=3, minutes=1)
        assert svc_restarted.get_active_workout_session(cycle_id, as_of=clock.now()) is None
        d_timeout = svc_restarted.build_watch_monitoring_directive(cycle_id, as_of=clock.now())
        assert d_timeout["workout_session_active"] is False
        assert d_timeout["mode"] == "recovery"
        assert d_timeout["workout_completion_reason"] == "timeout"

    engine.dispose()


@pytest.mark.anyio
async def test_critical_vitals_and_red_flags_not_blocked_inside_90m_window(tmp_path: Path):
    db_file = tmp_path / "critical_inside_90m.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    t0 = datetime(2026, 7, 2, 9, 0, 0, tzinfo=timezone.utc)
    clock = _VirtualClock(t0)
    calls = {"count": 0}
    gw = _build_mock_gateway(calls)

    with SessionFactory() as db:
        # Case A: Critical tachycardia (>= 140 bpm) at +15m inside active workout
        _seed_cycle(db, patient_id="pat_crit_90m", cycle_id="cyc_crit_90m", t0=t0)
        svc = Mode2VitalsMonitoringService(db=db, gateway=gw, now_provider=clock.now)

        clock.advance(minutes=1)
        await _record_and_process(
            db, svc, patient_id="pat_crit_90m", cycle_id="cyc_crit_90m", pulse=68, measured_at=clock.now()
        )
        clock.advance(minutes=1)
        await _record_and_process(
            db, svc, patient_id="pat_crit_90m", cycle_id="cyc_crit_90m", pulse=125, measured_at=clock.now()
        )
        clock.advance(minutes=1)
        await svc.handle_user_statement(
            cycle_id="cyc_crit_90m",
            user_text="Да, тренируюсь",
            is_workout=True,
            session_id="ws_crit_90m",
            as_of=clock.now(),
        )
        assert calls["count"] == 0

        # +15m: critical spike 148 bpm -> MUST immediately escalate!
        clock.advance(minutes=15)
        ep_crit = await _record_and_process(
            db,
            svc,
            patient_id="pat_crit_90m",
            cycle_id="cyc_crit_90m",
            pulse=148,
            phase="workout",
            session_id="ws_crit_90m",
            measured_at=clock.now(),
        )
        assert ep_crit is not None
        assert ep_crit.status == Mode2EpisodeStatus.ACTIVE
        assert ep_crit.emergency_chat_id is not None
        assert calls["count"] == 1
        d_crit = svc.build_watch_monitoring_directive("cyc_crit_90m", as_of=clock.now())
        assert d_crit["mode"] == "mode2"
        assert d_crit["workout_session_active"] is False
        assert d_crit["workout_completion_reason"] == "emergency_escalation"

        # Case B: Dangerous red-flag symptoms reported at +20m inside active workout
        _seed_cycle(db, patient_id="pat_symp_90m", cycle_id="cyc_symp_90m", t0=t0)
        clock.advance(minutes=1)
        await _record_and_process(
            db, svc, patient_id="pat_symp_90m", cycle_id="cyc_symp_90m", pulse=68, measured_at=clock.now()
        )
        clock.advance(minutes=1)
        await _record_and_process(
            db, svc, patient_id="pat_symp_90m", cycle_id="cyc_symp_90m", pulse=124, measured_at=clock.now()
        )
        clock.advance(minutes=1)
        await svc.handle_user_statement(
            cycle_id="cyc_symp_90m",
            user_text="Да, тренируюсь",
            is_workout=True,
            session_id="ws_symp_90m",
            as_of=clock.now(),
        )
        prev_calls = calls["count"]

        clock.advance(minutes=20)
        ep_symp = await svc.handle_user_statement(
            cycle_id="cyc_symp_90m",
            user_text="Сильная боль в груди и головокружение",
            is_workout=True,
            symptoms="боль в груди, головокружение",
            trigger_pulse=124,
            session_id="ws_symp_90m",
            as_of=clock.now(),
        )
        assert ep_symp is not None
        assert ep_symp.status == Mode2EpisodeStatus.ACTIVE
        assert ep_symp.emergency_chat_id is not None
        assert calls["count"] == prev_calls + 1
        d_symp = svc.build_watch_monitoring_directive("cyc_symp_90m", as_of=clock.now())
        assert d_symp["mode"] == "mode2"
        assert d_symp["workout_session_active"] is False

    engine.dispose()
