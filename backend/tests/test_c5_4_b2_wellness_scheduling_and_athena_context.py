import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.repositories.sprint_repository import WeeklySprintRepository
from app.schemas.chat import AthenaChatRequest, AthenaVitalsAlertContext
from app.schemas.consilium import ProReferralDecision
from app.schemas.privacy import PrivacyLevel
from app.schemas.wellness import (
    WellnessDailyReport,
    WellnessStatus,
    WellnessTriggerType,
)
from app.services.athena_chat_service import AthenaChatService
from app.services.athena_daily_journal_service import AthenaDailyJournalService
from app.services.gemini_gateway import GeminiGateway
from app.services.referral_document_service import ReferralDocumentService
from app.services.weekly_consilium_service import (
    ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
    WeeklyConsiliumService,
)
from app.services.wellness_daily_service import (
    WELLNESS_DAILY_REPORT_TYPE,
    WellnessDailyService,
)
from tests.test_wellness_daily_stage_3 import ControlledClock, _seed_completed_primary


def _create_isolated_db(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 10.0},
        pool_pre_ping=True,
    )

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.execute("PRAGMA busy_timeout=10000;")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _gemini_envelope(payload: Any) -> Dict[str, Any]:
    text = (
        json.dumps(payload, ensure_ascii=False)
        if isinstance(payload, (dict, list))
        else str(payload)
    )
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": text}],
                    "role": "model",
                },
                "finishReason": "STOP",
            }
        ]
    }


@pytest.mark.anyio
async def test_c5_4_b2_checks_a_b_c_d_e_midday_scheduling_timezones_dst_idempotency_and_no_data(
    tmp_path: Path,
):
    """
    Verifies C5.4-B2 Checks A, B, C, D, and E:
    - A: Window starting BEFORE 12:00 local time triggers SCHEDULED_MIDDAY at 12:00 of the same local date.
    - B: Window starting AFTER 12:00 local time (e.g. 12:05 or 15:00 local time) or AT 12:00 local time
      does NOT trigger prematurely at window start; it selects 12:00 of the next calendar day inside the window.
    - C: Accurate handling of IANA timezones (Europe/Moscow, Asia/Tokyo, America/New_York), calendar date boundaries,
      and DST transitions (Spring-Forward 23h day and Fall-Back 25h day).
    - D: WAKE_UP priority and idempotency: if WAKE_UP runs before 12:00, reaching 12:00 does NOT generate a duplicate
      report or second Gemini call.
    - E: NO_DATA makes strictly 0 Gemini calls.
    """
    db_file = tmp_path / "test_c5_4_b2_sched.db"
    engine, SessionFactory = _create_isolated_db(db_file)

    with SessionFactory() as s:
        # =====================================================================
        # Check A: Window starts BEFORE 12:00 local time (11:00 Europe/Moscow = 08:00 UTC)
        # =====================================================================
        t0_before = datetime(2026, 11, 4, 8, 0, 0, tzinfo=timezone.utc)
        clock = ControlledClock(t0_before)
        _seed_completed_primary(s, "pat_before", "cyc_before_noon", t0_before)
        w_svc = WellnessDailyService(db=s, now_provider=clock.now)
        w_svc.save_patient_timezone("cyc_before_noon", "Europe/Moscow")

        # 11:00 MSK -> same day 12:00 MSK = 09:00 UTC
        midday_before = w_svc.resolve_midday_fallback_utc("cyc_before_noon", 1, 1)
        assert midday_before == datetime(2026, 11, 4, 9, 0, 0, tzinfo=timezone.utc)
        clock.set(datetime(2026, 11, 4, 8, 59, 59, tzinfo=timezone.utc))
        assert w_svc.evaluate_trigger("cyc_before_noon", 1, 1, as_of=clock.now()) is None
        clock.set(datetime(2026, 11, 4, 9, 0, 0, tzinfo=timezone.utc))
        assert (
            w_svc.evaluate_trigger("cyc_before_noon", 1, 1, as_of=clock.now())
            == WellnessTriggerType.SCHEDULED_MIDDAY
        )

        # =====================================================================
        # Check B: Window starts AFTER 12:00 local time (15:00 Europe/Moscow = 12:00 UTC,
        # and 12:05 Europe/Moscow = 09:05 UTC within the 10-min Day-1 buffer)
        # =====================================================================
        t0_after = datetime(2026, 11, 4, 12, 0, 0, tzinfo=timezone.utc)  # 15:00 MSK
        _seed_completed_primary(s, "pat_after", "cyc_after_noon", t0_after)
        w_svc.save_patient_timezone("cyc_after_noon", "Europe/Moscow")

        # Window is [2026-11-04 15:00 MSK, 2026-11-05 15:00 MSK).
        # Valid midday inside window MUST be 2026-11-05 12:00 MSK = 2026-11-05 09:00 UTC!
        midday_after = w_svc.resolve_midday_fallback_utc("cyc_after_noon", 1, 1)
        assert midday_after == datetime(2026, 11, 5, 9, 0, 0, tzinfo=timezone.utc)

        # At window open (15:00 MSK = 12:00 UTC) and throughout the afternoon/night,
        # evaluate_trigger MUST return None (no premature firing!)
        for offset_hours in (0, 1, 5, 12, 20):
            clock.set(t0_after + timedelta(hours=offset_hours))
            assert (
                w_svc.evaluate_trigger("cyc_after_noon", 1, 1, as_of=clock.now()) is None
            ), f"Premature trigger at T0 + {offset_hours}h!"

        # At 2026-11-05 12:00 MSK (09:00 UTC = T0 + 21h), SCHEDULED_MIDDAY fires!
        clock.set(datetime(2026, 11, 5, 9, 0, 0, tzinfo=timezone.utc))
        assert (
            w_svc.evaluate_trigger("cyc_after_noon", 1, 1, as_of=clock.now())
            == WellnessTriggerType.SCHEDULED_MIDDAY
        )

        # Also test boundary at 12:05 MSK (09:05 UTC), where Day 1's 10-min measurement buffer
        # starts at 11:55 MSK, but T0 itself is 12:05 MSK (after noon)
        t0_1205 = datetime(2026, 11, 4, 9, 5, 0, tzinfo=timezone.utc)  # 12:05 MSK
        _seed_completed_primary(s, "pat_1205", "cyc_1205_msk", t0_1205)
        w_svc.save_patient_timezone("cyc_1205_msk", "Europe/Moscow")
        midday_1205 = w_svc.resolve_midday_fallback_utc("cyc_1205_msk", 1, 1)
        assert midday_1205 == datetime(2026, 11, 5, 9, 0, 0, tzinfo=timezone.utc)
        clock.set(t0_1205)
        assert w_svc.evaluate_trigger("cyc_1205_msk", 1, 1, as_of=clock.now()) is None

        # =====================================================================
        # Check C: DST Transitions (America/New_York Spring Forward & Fall Back)
        # =====================================================================
        # 1. Spring Forward: 2026-03-08 (clocks jump 02:00 EST -> 03:00 EDT; UTC-5 -> UTC-4)
        # Window starts 2026-03-07 15:00 EST (20:00 UTC) -> next day noon is 2026-03-08 12:00 EDT (16:00 UTC)
        t0_dst_spring = datetime(2026, 3, 7, 20, 0, 0, tzinfo=timezone.utc)
        _seed_completed_primary(s, "pat_dst_sp", "cyc_dst_spring", t0_dst_spring)
        w_svc.save_patient_timezone("cyc_dst_spring", "America/New_York")
        midday_spring = w_svc.resolve_midday_fallback_utc("cyc_dst_spring", 1, 1)
        assert midday_spring == datetime(2026, 3, 8, 16, 0, 0, tzinfo=timezone.utc)

        # 2. Fall Back: 2026-11-01 (clocks roll back 02:00 EDT -> 01:00 EST; UTC-4 -> UTC-5, 25h local day)
        # Window starts 2026-10-31 12:30 EDT (16:30 UTC). 24h window ends 2026-11-01 16:30 UTC (11:30 EST).
        # Next day 12:00 EST is 17:00 UTC (> window_end 16:30 UTC), so it clamps safely to window_end (16:30 UTC).
        t0_dst_fall = datetime(2026, 10, 31, 16, 30, 0, tzinfo=timezone.utc)
        _seed_completed_primary(s, "pat_dst_fb", "cyc_dst_fall", t0_dst_fall)
        w_svc.save_patient_timezone("cyc_dst_fall", "America/New_York")
        midday_fall = w_svc.resolve_midday_fallback_utc("cyc_dst_fall", 1, 1)
        assert midday_fall == datetime(2026, 11, 1, 16, 30, 0, tzinfo=timezone.utc)
        clock.set(t0_dst_fall + timedelta(hours=1))
        assert w_svc.evaluate_trigger("cyc_dst_fall", 1, 1, as_of=clock.now()) is None

        # =====================================================================
        # Check D & E: WAKE_UP vs SCHEDULED_MIDDAY deduplication, model/thinkingLevel, and NO_DATA 0 calls
        # =====================================================================
        http_calls: List[Dict[str, Any]] = []

        async def wellness_transport(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            gen_cfg = body.get("generationConfig") or {}
            http_calls.append(
                {
                    "url_path": request.url.path,
                    "thinking_cfg": gen_cfg.get("thinkingConfig"),
                }
            )
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    {
                        "observed_trends": ["Восстановительный сон 7.8 ч"],
                        "limitations_and_gaps": [],
                        "questionable_measurements": [],
                        "episode_evaluations": [],
                        "summary_for_athena": "Сон 7.8 ч, утренний пульс 61 уд/мин, SpO2 98%.",
                    }
                ),
            )

        gw = GeminiGateway(api_key="k", transport=httpx.MockTransport(wellness_transport))
        w_svc.gateway = gw

        # Check E: NO_DATA on cyc_after_noon at midday makes 0 Gemini calls
        clock.set(datetime(2026, 11, 5, 9, 0, 0, tzinfo=timezone.utc))
        rep_no_data, is_new_nd = await w_svc.process_wellness_for_day(
            "cyc_after_noon", 1, 1, as_of=clock.now()
        )
        assert is_new_nd is True
        assert rep_no_data.status == WellnessStatus.NO_DATA
        assert len(http_calls) == 0

        # Check D: On cyc_before_noon, patient wakes up at 08:20 UTC (11:20 MSK, before 12:00 MSK)
        m_repo = HealthMeasurementRepository(s)
        m_repo.create(
            cycle_id="cyc_before_noon",
            pulse=61,
            spo2=98,
            source="watch_sensor",
            measured_at=datetime(2026, 11, 4, 8, 20, 0, tzinfo=timezone.utc),
            raw_metadata={"event": "wake_up", "sleep_hours": 7.8, "status": "completed"},
        )
        clock.set(datetime(2026, 11, 4, 8, 25, 0, tzinfo=timezone.utc))
        assert (
            w_svc.evaluate_trigger("cyc_before_noon", 1, 1, as_of=clock.now())
            == WellnessTriggerType.WAKE_UP
        )
        rep_wake, is_new_wake = await w_svc.process_wellness_for_day(
            "cyc_before_noon", 1, 1, as_of=clock.now()
        )
        assert is_new_wake is True
        assert rep_wake.status == WellnessStatus.READY
        assert rep_wake.trigger == WellnessTriggerType.WAKE_UP
        assert len(http_calls) == 1
        assert http_calls[0]["url_path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
        assert http_calls[0]["thinking_cfg"] == {"thinkingLevel": "LOW"}

        # Now clock reaches 12:00 MSK (09:00 UTC): re-running or checking pending windows must NOT duplicate!
        clock.set(datetime(2026, 11, 4, 9, 5, 0, tzinfo=timezone.utc))
        assert w_svc.get_pending_wellness_windows("cyc_before_noon", as_of=clock.now()) == []
        rep_midday_retry, is_new_retry = await w_svc.process_wellness_for_day(
            "cyc_before_noon", 1, 1, as_of=clock.now()
        )
        assert is_new_retry is False
        assert rep_midday_retry.report_id == rep_wake.report_id
        assert len(http_calls) == 1  # Still 1 call!

    engine.dispose()


@pytest.mark.anyio
async def test_c5_4_b2_checks_f_g_h_i_j_athena_live_chat_context_isolation_downstream_and_mode2(
    tmp_path: Path,
):
    """
    Verifies C5.4-B2 Checks F, G, H, I, and J:
    - F: READY WellnessDailyReport (summary_for_athena, observation window timestamps, trigger,
      timezone, objective biometrics, preliminary trends/gaps) is injected into AthenaChatService
      live chat system prompt (ATHENA_CHAT_TURN -> gemini-4-hydrogen, MEDIUM) with 0 extra Gemini calls
      and 0 unsolicited chat messages upon Wellness generation.
    - G: Missing Wellness report and NO_DATA Wellness report are explicitly declared as missing data
      and never framed as normal/healthy biometrics.
    - H: Stale reports (Day 1 when Day 2 exists), future reports (created_at_utc > as_of), and
      reports from other cycles or other patients are strictly excluded.
    - I: AthenaDailyJournalService, WeeklyConsiliumService, and ReferralDocumentService continue
      receiving Wellness data accurately.
    - J: Mode 2 vitals alerts (ATHENA_MODE2_ALERT -> gemini-4-hydrogen, HIGH) work without regression.
    """
    from tests.test_stage_8a2_referral_document import (
        _sample_referral_flash_extraction,
        _sample_referral_pro_document,
    )

    db_file = tmp_path / "test_c5_4_b2_athena_ctx.db"
    engine, SessionFactory = _create_isolated_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    with SessionFactory() as s:
        _seed_completed_primary(s, "pat_main", "cyc_main", t0)
        _seed_completed_primary(s, "pat_other", "cyc_other", t0)

        chat_svc = AthenaChatService(db=s, now_provider=clock.now)
        w_svc = WellnessDailyService(db=s, now_provider=clock.now)
        w_svc.save_patient_timezone("cyc_main", "Europe/Moscow")

        # =====================================================================
        # Check G (Part 1): When no Wellness report exists yet
        # =====================================================================
        ctx_missing = chat_svc.build_patient_medical_context("cyc_main", as_of=clock.now())
        assert "5. DAILY WELLNESS & WEARABLE BIOMETRICS SUMMARY (WELLNESS MODULE):" in ctx_missing
        assert "No daily Wellness report generated yet for this cycle" in ctx_missing
        assert "do NOT assume normal biometric values" in ctx_missing

        # =====================================================================
        # Check G (Part 2): When Day 1 Wellness report is NO_DATA
        # =====================================================================
        clock.set(t0 + timedelta(hours=2))
        rep_d1_nodata, _ = await w_svc.process_wellness_for_day("cyc_main", 1, 1, as_of=clock.now())
        assert rep_d1_nodata.status == WellnessStatus.NO_DATA

        # Verify generating Wellness report did NOT create any unsolicited Athena chat message
        rep_repo = ModelReportRepository(s)
        assert rep_repo.list_client_facing("cyc_main", report_type="athena_chat_history") == []

        ctx_nodata = chat_svc.build_patient_medical_context("cyc_main", as_of=clock.now())
        assert "Status: NO_DATA (Week 1, Day 1" in ctx_nodata
        assert "Absence of data must NOT be interpreted as normal or healthy indicators" in ctx_nodata

        # =====================================================================
        # Check F & H: Day 2 READY report replaces Day 1 NO_DATA in live chat context,
        # while other-cycle, other-patient, and future reports are excluded!
        # =====================================================================
        # 1. Seed a report in another cycle (cyc_other) that MUST NOT leak into cyc_main
        m_repo = HealthMeasurementRepository(s)
        m_repo.create(
            cycle_id="cyc_other",
            pulse=99,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=1),
            raw_metadata={"event": "wake_up", "sleep_hours": 5.0, "status": "completed"},
        )

        async def mock_handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            url_path = request.url.path
            gen_cfg = body.get("generationConfig") or {}
            sys_obj = body.get("systemInstruction") or body.get("system_instruction") or {}
            sys_parts = sys_obj.get("parts") or []
            sys_text = "\n".join(p.get("text", "") for p in sys_parts if isinstance(p, dict))
            user_text = body["contents"][-1]["parts"][0]["text"]
            recorded_http.append(
                {
                    "url_path": url_path,
                    "thinking_cfg": gen_cfg.get("thinkingConfig"),
                    "sys_text": sys_text,
                    "user_text": user_text,
                }
            )
            if gen_cfg.get("responseMimeType") == "application/json":
                if (
                    "Referral Document Cascade Step 1 of 2" in user_text
                    or "<REFERRAL_CLINICAL_SNAPSHOT_DATA>" in user_text
                ):
                    return httpx.Response(200, json=_gemini_envelope(_sample_referral_flash_extraction()))
                if (
                    "Doctor Observation Summary Authoring Scenario" in user_text
                    or "<REFERRAL_DOCUMENT_INPUT_DATA>" in user_text
                ):
                    return httpx.Response(200, json=_gemini_envelope(_sample_referral_pro_document()))
                if '"min_bpm": 99' in user_text or '"avg_bpm": 99' in user_text:
                    return httpx.Response(
                        200,
                        json=_gemini_envelope(
                            {
                                "observed_trends": ["ЧУЖОЙ ЦИКЛ ТРЕНД"],
                                "limitations_and_gaps": [],
                                "questionable_measurements": [],
                                "episode_evaluations": [],
                                "summary_for_athena": "ЧУЖОЙ ОТЧЕТ PAT_OTHER ПУЛЬС 99.",
                            }
                        ),
                    )
                return httpx.Response(
                    200,
                    json=_gemini_envelope(
                        {
                            "observed_trends": ["Устойчивый пульс покоя 58 уд/мин", "Глубокий сон 8.2 ч"],
                            "limitations_and_gaps": ["Вечерний замер АД не проводился"],
                            "questionable_measurements": [],
                            "episode_evaluations": [],
                            "summary_for_athena": "ДЕНЬ_2_ АКТУАЛЬНАЯ_СВОДКА_WELLNESS: сон 8.2 ч, ЧСС покоя 58 уд/мин, АД 116/74, SpO2 99%.",
                        }
                    ),
                )
            # Athena chat / Mode 2 reply
            reply = (
                "Я вижу данные вашего утреннего восстановления и готова помочь!\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"subjective_wellbeing_score":9,'
                '"adherence_to_plan":"HIGH","red_flags":false,"summary_for_master":"Ответ с учётом Wellness"}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(200, json=_gemini_envelope(reply))

        recorded_http: List[Dict[str, Any]] = []
        gw = GeminiGateway(api_key="k", transport=httpx.MockTransport(mock_handler))
        w_svc.gateway = gw
        chat_svc.gateway = gw

        await w_svc.process_wellness_for_day("cyc_other", 1, 1, as_of=clock.now())

        # 2. Generate Day 2 READY report for cyc_main at T0 + 26h
        clock.set(t0 + timedelta(hours=26))
        m_repo.create(
            cycle_id="cyc_main",
            pulse=58,
            systolic=116,
            diastolic=74,
            spo2=99,
            source="watch_sensor",
            measured_at=t0 + timedelta(hours=25, minutes=30),
            raw_metadata={"event": "wake_up", "sleep_hours": 8.2, "status": "completed", "steps": 4500},
        )
        recorded_http.clear()
        rep_d2_ready, is_new_d2 = await w_svc.process_wellness_for_day("cyc_main", 1, 2, as_of=clock.now())
        assert is_new_d2 is True
        assert rep_d2_ready.status == WellnessStatus.READY
        assert len(recorded_http) == 1
        assert recorded_http[0]["url_path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
        assert recorded_http[0]["thinking_cfg"] == {"thinkingLevel": "LOW"}

        # 3. Also inject a spoofed cross-patient report and a future-dated Day 3 report into DB
        spoof_future = rep_d2_ready.model_copy(
            update={
                "report_id": "rep_wellness_future_d3",
                "calendar_day": 3,
                "summary": "БУДУЩИЙ ОТЧЕТ ДЕНЬ 3",
                "created_at_utc": (clock.now() + timedelta(days=1)).isoformat(),
            }
        )
        s.add(
            ModelReport(
                report_id="rep_wellness_future_d3",
                cycle_id="cyc_main",
                model="gemini-4-hydrogen",
                report_type=WELLNESS_DAILY_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=3,
                content=spoof_future.model_dump(),
                created_at=clock.now() + timedelta(days=1),
            )
        )
        spoof_wrong_patient = rep_d2_ready.model_copy(
            update={
                "report_id": "rep_wellness_wrong_pat",
                "patient_id": "pat_other",
                "calendar_day": 4,
                "summary": "ЧУЖОЙ ПАЦИЕНТ В ЦИКЛЕ",
            }
        )
        s.add(
            ModelReport(
                report_id="rep_wellness_wrong_pat",
                cycle_id="cyc_main",
                model="gemini-4-hydrogen",
                report_type=WELLNESS_DAILY_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=4,
                content=spoof_wrong_patient.model_dump(),
                created_at=clock.now(),
            )
        )
        s.commit()

        # 4. Patient sends a live chat message to Athena -> verify exact Wellness context in system_instruction
        recorded_http.clear()
        chat_resp = await chat_svc.handle_turn(
            patient_id="pat_main",
            cycle_id="cyc_main",
            request=AthenaChatRequest(
                event_type="user_message",
                message="Доброе утро, Афина! Как прошло моё восстановление сегодня?",
            ),
        )
        # Exactly 1 Gemini call for the chat turn (0 extra calls for re-analyzing Wellness!)
        assert len(recorded_http) == 1
        assert recorded_http[0]["url_path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
        assert recorded_http[0]["thinking_cfg"] == {"thinkingLevel": "MEDIUM"}

        sys_prompt_sent = recorded_http[0]["sys_text"]
        # Check F: Day 2 READY report details are present
        assert "Status: READY (Week 1, Day 2; trigger: wake_up" in sys_prompt_sent
        assert "timezone: Europe/Moscow" in sys_prompt_sent
        assert "ДЕНЬ_2_ АКТУАЛЬНАЯ_СВОДКА_WELLNESS: сон 8.2 ч, ЧСС покоя 58 уд/мин" in sys_prompt_sent
        assert "Устойчивый пульс покоя 58 уд/мин" in sys_prompt_sent
        assert "Вечерний замер АД не проводился" in sys_prompt_sent
        assert "assistive preliminary observation, NOT a confirmed medical diagnosis" in sys_prompt_sent

        # Check H: Stale Day 1 NO_DATA, other cycle (pat_other), wrong patient, and future Day 3 are NOT in context
        assert "Status: NO_DATA (Week 1, Day 1" not in sys_prompt_sent
        assert "ЧУЖОЙ ОТЧЕТ PAT_OTHER" not in sys_prompt_sent
        assert "БУДУЩИЙ ОТЧЕТ ДЕНЬ 3" not in sys_prompt_sent
        assert "ЧУЖОЙ ПАЦИЕНТ В ЦИКЛЕ" not in sys_prompt_sent

        # Remove spoofed rows before downstream checks
        s.query(ModelReport).filter(
            ModelReport.report_id.in_(["rep_wellness_future_d3", "rep_wellness_wrong_pat"])
        ).delete(synchronize_session=False)
        s.commit()

        # =====================================================================
        # Check I: Downstream AthenaDailyJournalService, WeeklyConsiliumService & ReferralDocumentService
        # =====================================================================
        journal_svc = AthenaDailyJournalService(db=s, gateway=gw, now_provider=clock.now)
        j_d2 = journal_svc.build_daily_journal("cyc_main", 1, 2, as_of=clock.now())
        assert j_d2.wellness_evidence.report_reference.is_available is True
        assert j_d2.wellness_evidence.report_reference.report_id == rep_d2_ready.report_id
        assert "ДЕНЬ_2_ АКТУАЛЬНАЯ_СВОДКА_WELLNESS" in (j_d2.wellness_evidence.wellness_assessment or "")
        journal_svc.save_daily_journal("cyc_main", j_d2, commit=True)

        diary_for_weekly = journal_svc.format_seven_day_journals_for_consilium("cyc_main", sprint_number=1)
        assert diary_for_weekly is not None
        assert "ДЕНЬ_2_ АКТУАЛЬНАЯ_СВОДКА_WELLNESS" in diary_for_weekly

        WeeklySprintRepository(s).create(
            sprint_id="sprint_cyc_main_w1",
            cycle_id="cyc_main",
            sprint_number=1,
            status="active",
        )
        s.commit()
        weekly_svc = WeeklyConsiliumService(db=s, gateway=gw, now_provider=clock.now)
        weekly_svc.save_referral_lifecycle_state(
            cycle_id="cyc_main",
            patient_id="pat_main",
            sprint_id="sprint_cyc_main_w1",
            sprint_number=1,
            decision=ProReferralDecision(
                recommended=True,
                urgency="routine",
                target_specialties=["Cardiology"],
                clinical_reason_for_referral="Routine check",
            ),
        )
        s.commit()
        ref_svc = ReferralDocumentService(db=s, gateway=gw, now_provider=clock.now)
        ref_state = weekly_svc.get_referral_lifecycle_state("cyc_main")
        ref_snapshot = ref_svc._assemble_bounded_clinical_snapshot(
            cycle_id="cyc_main",
            patient_id="pat_main",
            cycle_created_at=t0,
            referral_state=ref_state,
        )
        wellness_block = ref_snapshot.get("wellness_daily_changes") or ref_snapshot.get("wellness_daily_summaries") or {}
        wellness_in_ref = wellness_block.get("daily_summaries") or []
        assert any(r.get("report_id") == rep_d2_ready.report_id for r in wellness_in_ref)
        assert wellness_block.get("no_data_days_count") == 1

        # =====================================================================
        # Check J: Mode 2 vitals alert operates on ATHENA_MODE2_ALERT (Hydrogen, HIGH) without regression
        # =====================================================================
        recorded_http.clear()
        mode2_resp = await chat_svc.handle_turn(
            patient_id="pat_main",
            cycle_id="cyc_main",
            request=AthenaChatRequest(
                event_type="vitals_alert",
                vitals_alert=AthenaVitalsAlertContext(
                    current_pulse=148,
                    baseline_pulse=58,
                    notes="Resting heart rate spike above threshold",
                ),
            ),
        )
        assert mode2_resp.reply
        assert len(recorded_http) == 1
        assert recorded_http[0]["url_path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
        assert recorded_http[0]["thinking_cfg"] == {"thinkingLevel": "HIGH"}
        assert "ДЕНЬ_2_ АКТУАЛЬНАЯ_СВОДКА_WELLNESS" in recorded_http[0]["sys_text"]

    engine.dispose()
