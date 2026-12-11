"""
Targeted verification suite for P-24 (Athena Daily Journal Clinical Assessment Optimization)
and compact P-23 (Wellness Dual Daily) inheritance verification.

Real Gemini generation calls = 0 (strictly mocked GeminiGateway / httpx.MockTransport).
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaDailyAssessmentModelOutput,
)
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import (
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CHAT_TURN_REPORT_TYPE,
    ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    AthenaChatService,
)
from app.services.athena_daily_journal_service import (
    ATHENA_DAILY_JOURNAL_REPORT_TYPE,
    AthenaDailyJournalService,
)
from app.services.consilium_prompts import (
    build_athena_daily_assessment_prompt,
    build_wellness_daily_analysis_prompt,
    build_wellness_dual_daily_analysis_prompt,
    build_wellness_user_daily_report_prompt,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiGatewayError,
    GeminiModelRole,
)
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.weekly_consilium_service import WeeklyConsiliumService


class ControlledClock:
    def __init__(self, initial: datetime):
        self._now = initial

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now

    def set(self, dt: datetime) -> datetime:
        self._now = dt
        return self._now


def _create_file_db(db_file: Path):
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _build_16_card_questionnaire_answers() -> Dict[str, Any]:
    return {
        "birth_year": 1988,
        "biological_sex": "Male",
        "height_cm": 180,
        "weight_kg": 79,
        "smoking_status": "Never",
        "alcohol_frequency": "Rarely",
        "physical_activity_level": "Active runner (4x/week)",
        "sleep_duration_hours": 7.5,
        "diet_pattern": "Mediterranean",
        "stress_level": "Moderate",
        "chronic_diseases": ["None"],
        "regular_medications": "None",
        "allergies": "None",
        "surgeries_history": "None",
        "family_history": "No early cardiovascular disease",
        "additional_notes": "Active runner; occasional late work nights",
    }


def _seed_cycle_with_questionnaire(
    session,
    patient_id: str,
    cycle_id: str,
    t0: datetime,
    include_questionnaire: bool = True,
) -> None:
    session.add(
        Patient(
            patient_id=patient_id,
            status="active",
            created_at=t0 - timedelta(days=2),
        )
    )
    session.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            created_at=t0 - timedelta(days=1),
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_user_overall_v1",
            cycle_id=cycle_id,
            sprint_id=None,
            session_id=None,
            model="aegis-primary-pro",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING.value,
            version=1,
            content={
                "title": "Primary Consilium",
                "summary": "Baseline established",
                "metrics": {
                    "min_pessimum_bpm": 45,
                    "max_pessimum_bpm": 125,
                    "max_spike_delta_bpm": 40,
                },
            },
            created_at=t0 - timedelta(hours=2),
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_chief_physician_internal_v1",
            cycle_id=cycle_id,
            sprint_id=None,
            session_id=None,
            model="gemini-4-argon",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "pro_general_shelf": (
                    "Monitor resting heart rate, sleep quality, and post-workout recovery."
                ),
                "pro_training_shelf": "Preventive baseline profile for active adult runner.",
                "vitals_thresholds": {
                    "min_pessimum_bpm": 45,
                    "max_pessimum_bpm": 125,
                    "max_spike_delta_bpm": 40,
                },
            },
            created_at=t0 - timedelta(hours=2),
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_deputy_internal_v1",
            cycle_id=cycle_id,
            sprint_id=None,
            session_id=None,
            model="gemini-4-neon",
            report_type="deputy_chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={"flash_general_shelf": "Cardiovascular stability priority"},
            created_at=t0 - timedelta(hours=2),
        )
    )
    if include_questionnaire:
        session.add(
            ModelReport(
                report_id=f"rep_{cycle_id}_raw_anamnesis",
                cycle_id=cycle_id,
                sprint_id=None,
                session_id=None,
                model="patient_questionnaire",
                report_type="raw_user_anamnesis",
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={"answers": _build_16_card_questionnaire_answers()},
                created_at=t0 - timedelta(hours=5),
            )
        )
    session.commit()

    w_service = WeeklyConsiliumService(db=session, now_provider=lambda: t0)
    w_service.record_schedule_anchor(
        cycle_id=cycle_id,
        anchor_dt=t0,
        source="post_primary_greeting",
    )


class RecordingDailyMockGateway(GeminiGateway):
    """In-memory mock gateway with zero real network calls."""

    def __init__(
        self,
        assessment_output: Optional[AthenaDailyAssessmentModelOutput] = None,
        fail_structured: bool = False,
        chat_reply: Optional[str] = None,
    ):
        super().__init__()
        self._api_key = "dummy-p24-test-key"
        self.assessment_output = assessment_output or AthenaDailyAssessmentModelOutput(
            status="NORMAL",
            interpretation="Completed day reviewed with individualized context.",
            observations=["Routine observation reviewed."],
            relevant_changes=[],
            contradictions=[],
            uncertainties=[],
            red_flags=False,
        )
        self.fail_structured = fail_structured
        self.chat_reply = chat_reply or (
            "Спасибо, что поделились! "
            "[CLINICAL_REPORT] "
            '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, '
            '"summary_for_master": "Routine turn logged."} '
            "[/CLINICAL_REPORT]"
        )
        self.structured_calls: List[Dict[str, Any]] = []
        self.raw_text_calls: List[Dict[str, Any]] = []

    async def generate_raw_text(self, contents=None, **kwargs) -> str:
        self.raw_text_calls.append({"contents": contents, "kwargs": kwargs})
        return self.chat_reply

    async def generate_structured(
        self,
        prompt: str,
        response_schema: Any,
        model: Any = GeminiModelRole.FLASH,
        system_instruction: Optional[str] = None,
        **kwargs,
    ) -> Any:
        self.structured_calls.append(
            {
                "prompt": prompt,
                "response_schema": response_schema,
                "model": model,
                "system_instruction": system_instruction,
                "kwargs": kwargs,
            }
        )
        if self.fail_structured:
            raise GeminiGatewayError("503 Service Unavailable: simulated Gemini failure")
        return self.assessment_output


# ==============================================================================
# A. PROMPT CONTRACT, RUNTIME & ARCHITECTURE INVARIANTS
# ==============================================================================


def test_p24_01_prompt_contract_verbatim_sections_and_json_example():
    payload = {
        "cycle_id": "cyc_p24_prompt",
        "calendar_week": 1,
        "calendar_day": 1,
        "missing_data_declarations": ["SpO2 not measured"],
    }
    rendered = build_athena_daily_assessment_prompt(payload)

    expected_fragments = [
        "[Internal Daily Clinical Assessment Scenario]:",
        "You are ATHENA, the patient's personal medical AI curator, performing an internal end-of-day clinical assessment for the AEGIS Consilium — Deputy and Chief Physician.",
        "This is a strictly SERVER_ONLY internal assessment, not a patient-facing conversation.",
        "Do not write greetings, ask the patient questions, or include [CLINICAL_REPORT] tags.",
        "COMPLETED OBSERVATION DAY SOURCE EVIDENCE (LAYER 1 — IMMUTABLE):",
        json.dumps(payload, ensure_ascii=False, indent=2),
        "## 1. SOURCE EVIDENCE",
        "## 2. SOURCE EVIDENCE INTEGRITY",
        "## 3. INDIVIDUALIZED CLINICAL ASSESSMENT",
        "## 4. SUBJECTIVE AND OBJECTIVE EVIDENCE COMPARISON",
        "Sleep duration does not establish sleep quality.",
        "An elevated heart rate during confirmed physical activity is not inherently pathological.",
        "Feeling well does not exclude physiological abnormalities. Normal measurements do not exclude symptoms.",
        "## 5. CONDITION DYNAMICS AND MEDICAL STRATEGY",
        "Do not interpret an unanswered question as refusal to follow recommendations or evidence of non-adherence.",
        "## 6. MODE 2 EPISODES AND TEMPORAL CONTEXT",
        "Do not count the same episode more than once when it appears in multiple evidence sources.",
        "Episode closure alone does not establish medical recovery.",
        "## 7. CLINICAL STATUS",
        "Never interpret missing measurements as confirmation of a normal condition.",
        "## 8. UNCERTAINTY",
        "Do not infer causation solely from coinciding events.",
        "## 9. FINAL CLINICAL SYNTHESIS",
        "Do not establish definitive medical diagnoses from insufficient evidence.",
        "## 10. RESPONSE FORMAT",
        "Never use unescaped double quotes inside JSON string values. Use guillemets or single quotes where appropriate.",
        "MANDATORY JSON RESPONSE FORMAT:",
    ]
    for fragment in expected_fragments:
        assert fragment in rendered, f"Missing approved P-24 prompt fragment: {fragment}"

    # Verify JSON example at tail parses cleanly and matches all 7 AthenaDailyAssessmentModelOutput fields
    json_block = rendered.split("MANDATORY JSON RESPONSE FORMAT:", 1)[1].strip()
    parsed = json.loads(json_block)
    assert set(parsed.keys()) == {
        "status",
        "interpretation",
        "observations",
        "relevant_changes",
        "contradictions",
        "uncertainties",
        "red_flags",
    }
    validated = AthenaDailyAssessmentModelOutput.model_validate(parsed)
    assert validated.status == "NORMAL"
    assert validated.contradictions == []
    assert validated.red_flags is False


def test_p24_02_backend_has_no_automatic_contradiction_detector():
    assert not hasattr(AthenaDailyJournalService, "_detect_deterministic_contradictions")


@pytest.mark.anyio
async def test_p24_03_runtime_routing_p08_questionnaire_once_and_no_chat_side_effects(tmp_path: Path):
    """
    Verifies:
    - Exact runtime over httpx.MockTransport: gemini-4-hydrogen, Thinking MEDIUM,
      ATHENA_DAILY_JOURNAL, responseMimeType=application/json, maxOutputTokens=16384,
      API default temperature (omitted), AthenaDailyAssessmentModelOutput.
    - P-08 systemInstruction separated from contents.
    - daily_evidence_payload structure unchanged and 16-card questionnaire passed ONCE
      inside daily_evidence_payload (never duplicated into P-08 systemInstruction).
    - Zero patient-facing messages or routine questions created by daily journal closure.
    """
    db_file = tmp_path / "p24_runtime.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    captured_http: List[Dict[str, Any]] = []

    def mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_http.append({"url": str(request.url), "body": body})
        text_resp = json.dumps(
            {
                "status": "NORMAL",
                "interpretation": "Stable preventive monitoring day.",
                "observations": ["Resting pulse within individual baseline."],
                "relevant_changes": [],
                "contradictions": [],
                "uncertainties": [],
                "red_flags": False,
            }
        )
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": text_resp}], "role": "model"},
                        "finishReason": "STOP",
                    }
                ]
            },
        )

    transport = httpx.MockTransport(mock_handler)
    gateway = GeminiGateway(transport=transport)
    gateway._api_key = "dummy-p24-http-key"

    # Confirm explicit task inference & clinical routing resolution
    resolved_task, resolved_model, resolved_thinking = gateway.resolve_clinical_routing(
        GeminiModelRole.FLASH,
        schema_name=AthenaDailyAssessmentModelOutput.__name__,
        stage="athena_daily_journal",
    )
    assert resolved_task == GeminiClinicalTask.ATHENA_DAILY_JOURNAL
    assert resolved_model == "gemini-4-hydrogen"
    assert resolved_thinking == "medium"

    with SessionFactory() as session:
        _seed_cycle_with_questionnaire(session, "pat_rt", "cyc_rt", t0, include_questionnaire=True)
        chat_gw = RecordingDailyMockGateway()
        chat_svc = AthenaChatService(db=session, gateway=chat_gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_rt",
            cycle_id="cyc_rt",
            request=AthenaChatRequest(
                message="Start",
                event_type="initial_greeting",
                idempotency_key="init_rt",
            ),
        )
        m_repo = HealthMeasurementRepository(session)
        m_repo.create_batch(
            measurements=[
                {
                    "pulse": 64,
                    "systolic": 118,
                    "diastolic": 76,
                    "spo2": 98,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=5),
                }
            ],
            default_cycle_id="cyc_rt",
        )

        # Snapshot chat/question counts before closing daily journal
        pre_chat_turns = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_rt",
                ModelReport.report_type.in_(
                    [ATHENA_CHAT_TURN_REPORT_TYPE, ATHENA_CHAT_HISTORY_REPORT_TYPE]
                ),
            )
            .count()
        )
        pre_routine_qs = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_rt",
                ModelReport.report_type == ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
            )
            .count()
        )

        clock.set(t0 + timedelta(hours=24, minutes=5))
        journal_svc = AthenaDailyJournalService(db=session, now_provider=clock.now, gateway=gateway)
        journal, saved_row, already_closed = await journal_svc.close_daily_journal("cyc_rt", 1, 1)

        assert already_closed is False
        assert saved_row.privacy_level == PrivacyLevel.SERVER_ONLY.value
        assert saved_row.model == "gemini-4-hydrogen"
        assert len(captured_http) == 1

        req_url = captured_http[0]["url"]
        req_body = captured_http[0]["body"]
        assert "gemini-4-hydrogen" in req_url
        gen_cfg = req_body["generationConfig"]
        assert gen_cfg["responseMimeType"] == "application/json"
        assert gen_cfg["maxOutputTokens"] == 16384
        assert "temperature" not in gen_cfg
        assert gen_cfg["thinkingConfig"]["thinkingLevel"].lower() == "medium"

        # P-08 systemInstruction separated from contents
        sys_parts = req_body["systemInstruction"]["parts"]
        sys_text = "\n".join(p.get("text", "") for p in sys_parts)
        user_text = "\n".join(p.get("text", "") for p in req_body["contents"][0]["parts"])

        assert "Athena" in sys_text or "ATHENA" in sys_text
        assert "[Internal Daily Clinical Assessment Scenario]:" in user_text
        assert "complete_user_questionnaire" not in sys_text
        assert user_text.count('"complete_user_questionnaire"') == 1
        assert "Active runner; occasional late work nights" in user_text
        assert "Active runner; occasional late work nights" not in sys_text

        # Verify all expected keys of daily_evidence_payload exist inside prompt JSON
        for key in (
            "cycle_id",
            "calendar_week",
            "calendar_day",
            "window_start_utc",
            "window_end_utc",
            "patient_reported_evidence",
            "wellness_evidence",
            "exceptional_events",
            "existing_athena_clinical_logs",
            "missing_data_declarations",
            "complete_user_questionnaire",
        ):
            assert f'"{key}"' in user_text

        # Zero chat turns or routine questions created
        post_chat_turns = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_rt",
                ModelReport.report_type.in_(
                    [ATHENA_CHAT_TURN_REPORT_TYPE, ATHENA_CHAT_HISTORY_REPORT_TYPE]
                ),
            )
            .count()
        )
        post_routine_qs = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_rt",
                ModelReport.report_type == ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
            )
            .count()
        )
        assert post_chat_turns == pre_chat_turns
        assert post_routine_qs == pre_routine_qs
        assert journal.athena_clinical_assessment.contradictions == []
    engine.dispose()


# ==============================================================================
# B. BACKEND CONTRADICTIONS REMOVED — 4 CORE SCENARIOS + 7 INVARIANT SCENARIOS
# ==============================================================================


@pytest.mark.anyio
async def test_p24_04_poor_sleep_vs_8h_wearable_no_backend_contradiction(tmp_path: Path):
    """Scenario 1: Patient reports poor sleep, wearable recorded 8 hours -> contradictions == []."""
    db_file = tmp_path / "p24_s1.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 11, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    with SessionFactory() as session:
        _seed_cycle_with_questionnaire(session, "pat_s1", "cyc_s1", t0)
        gw = RecordingDailyMockGateway()
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_s1",
            cycle_id="cyc_s1",
            request=AthenaChatRequest(
                message="Start", event_type="initial_greeting", idempotency_key="s1_init"
            ),
        )
        clock.advance(hours=3)
        verbatim = "Плохо спал всю ночь, просыпался разбитым, ужасная бессонница."
        await chat_svc.handle_turn(
            patient_id="pat_s1",
            cycle_id="cyc_s1",
            request=AthenaChatRequest(
                message=verbatim, event_type="routine_answer", idempotency_key="s1_ans"
            ),
        )
        HealthMeasurementRepository(session).create_batch(
            measurements=[
                {
                    "pulse": 60,
                    "systolic": 118,
                    "diastolic": 75,
                    "spo2": 98,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=5),
                    "raw_metadata": {"sleep_hours": 8.0, "quality": "standard"},
                }
            ],
            default_cycle_id="cyc_s1",
        )

        clock.set(t0 + timedelta(hours=24, minutes=5))
        j_svc = AthenaDailyJournalService(db=session, now_provider=clock.now, gateway=gw)
        journal, _, _ = await j_svc.close_daily_journal("cyc_s1", 1, 1)

        assert journal.athena_clinical_assessment.is_available is True
        assert journal.athena_clinical_assessment.contradictions == []
        assert journal.patient_reported_evidence.patient_answers[0].text == verbatim
        assert journal.wellness_evidence.biometrics.sleep_summary["sleep_hours"] == 8.0
    engine.dispose()


@pytest.mark.anyio
async def test_p24_05_palpitations_vs_normal_hr_no_backend_contradiction(tmp_path: Path):
    """Scenario 2: Patient reports palpitations, aggregated HR normal -> contradictions == []."""
    db_file = tmp_path / "p24_s2.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 12, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    with SessionFactory() as session:
        _seed_cycle_with_questionnaire(session, "pat_s2", "cyc_s2", t0)
        gw = RecordingDailyMockGateway()
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_s2",
            cycle_id="cyc_s2",
            request=AthenaChatRequest(
                message="Start", event_type="initial_greeting", idempotency_key="s2_init"
            ),
        )
        clock.advance(hours=3)
        verbatim = "Сегодня днём было заметное сердцебиение и ощущение перебоев."
        await chat_svc.handle_turn(
            patient_id="pat_s2",
            cycle_id="cyc_s2",
            request=AthenaChatRequest(
                message=verbatim, event_type="routine_answer", idempotency_key="s2_ans"
            ),
        )
        HealthMeasurementRepository(session).create_batch(
            measurements=[
                {
                    "pulse": 64,
                    "systolic": 119,
                    "diastolic": 76,
                    "spo2": 99,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=4),
                },
                {
                    "pulse": 70,
                    "systolic": 120,
                    "diastolic": 78,
                    "spo2": 98,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=8),
                },
            ],
            default_cycle_id="cyc_s2",
        )

        clock.set(t0 + timedelta(hours=24, minutes=5))
        j_svc = AthenaDailyJournalService(db=session, now_provider=clock.now, gateway=gw)
        journal, _, _ = await j_svc.close_daily_journal("cyc_s2", 1, 1)

        assert journal.athena_clinical_assessment.is_available is True
        assert journal.athena_clinical_assessment.contradictions == []
        assert journal.patient_reported_evidence.patient_answers[0].text == verbatim
        hr = journal.wellness_evidence.biometrics.heart_rate_summary
        assert hr["avg_bpm"] == 67.0
        assert hr["max_bpm"] == 70
    engine.dispose()


@pytest.mark.anyio
async def test_p24_06_feeling_well_during_confirmed_workout_hr_rise_no_backend_contradiction(
    tmp_path: Path,
):
    """Scenario 3: Patient feels great, HR rose during confirmed workout -> contradictions == []."""
    db_file = tmp_path / "p24_s3.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 13, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    with SessionFactory() as session:
        _seed_cycle_with_questionnaire(session, "pat_s3", "cyc_s3", t0)
        gw = RecordingDailyMockGateway()
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_s3",
            cycle_id="cyc_s3",
            request=AthenaChatRequest(
                message="Start", event_type="initial_greeting", idempotency_key="s3_init"
            ),
        )
        clock.advance(hours=6)
        verbatim = "Чувствую себя отлично, никаких жалоб, после пробежки бодрый."
        await chat_svc.handle_turn(
            patient_id="pat_s3",
            cycle_id="cyc_s3",
            request=AthenaChatRequest(
                message=verbatim, event_type="routine_answer", idempotency_key="s3_ans"
            ),
        )
        HealthMeasurementRepository(session).create_batch(
            measurements=[
                {
                    "pulse": 62,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=2),
                },
                {
                    "pulse": 148,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=5),
                    "raw_metadata": {
                        "workout_type": "running",
                        "workout_avg_bpm": 138,
                        "workout_max_bpm": 148,
                        "recovery_min_bpm": 74,
                        "step_count": 9200,
                    },
                },
            ],
            default_cycle_id="cyc_s3",
        )

        clock.set(t0 + timedelta(hours=24, minutes=5))
        j_svc = AthenaDailyJournalService(db=session, now_provider=clock.now, gateway=gw)
        journal, _, _ = await j_svc.close_daily_journal("cyc_s3", 1, 1)

        assert journal.athena_clinical_assessment.is_available is True
        assert journal.athena_clinical_assessment.contradictions == []
        assert journal.patient_reported_evidence.patient_answers[0].text == verbatim
        assert journal.wellness_evidence.biometrics.heart_rate_summary["max_bpm"] == 148
        assert journal.wellness_evidence.biometrics.activity_summary["workout_type"] == "running"
    engine.dispose()


@pytest.mark.anyio
async def test_p24_07_feeling_better_after_earlier_mode2_event_no_backend_contradiction(
    tmp_path: Path,
):
    """Scenario 4 (+ Scenario 11): Patient feels better after earlier Mode 2 event -> contradictions == []."""
    db_file = tmp_path / "p24_s4.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 14, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    with SessionFactory() as session:
        _seed_cycle_with_questionnaire(session, "pat_s4", "cyc_s4", t0)
        gw = RecordingDailyMockGateway()
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_s4",
            cycle_id="cyc_s4",
            request=AthenaChatRequest(
                message="Start", event_type="initial_greeting", idempotency_key="s4_init"
            ),
        )
        clock.advance(seconds=30)
        await chat_svc.handle_turn(
            patient_id="pat_s4",
            cycle_id="cyc_s4",
            request=AthenaChatRequest(
                message="First planned question",
                event_type="first_planned_question",
                idempotency_key="s4_fpq",
            ),
        )

        # Trigger and later normalize a real Mode 2 episode earlier in the day
        # (also verifies Scenario 11: Mode 2 safety mechanism remains intact!)
        mode2_svc = Mode2VitalsMonitoringService(
            db=session, gateway=gw, now_provider=clock.now
        )
        clock.advance(hours=3)
        ep_open = await mode2_svc.process_measurement(
            cycle_id="cyc_s4",
            pulse=142,
            measured_at=clock.now(),
            source="watch_sensor",
        )
        if ep_open is None:
            # Sustained confirmation reading (60s later) if single-sample guard defers opening
            clock.advance(seconds=60)
            ep_open = await mode2_svc.process_measurement(
                cycle_id="cyc_s4",
                pulse=144,
                measured_at=clock.now(),
                source="watch_sensor",
            )
        assert ep_open is not None
        ep_id = ep_open.episode_id

        # Sustained normal readings to close episode cleanly
        for _ in range(3):
            clock.advance(minutes=6)
            await mode2_svc.process_measurement(
                cycle_id="cyc_s4",
                pulse=72,
                measured_at=clock.now(),
                source="watch_sensor",
            )

        # Hours later, patient reports feeling much better / well
        clock.advance(hours=4)
        verbatim = "После отдыха чувствую себя хорошо, всё в порядке, пульс успокоился."
        await chat_svc.handle_turn(
            patient_id="pat_s4",
            cycle_id="cyc_s4",
            request=AthenaChatRequest(
                message=verbatim, event_type="routine_answer", idempotency_key="s4_ans"
            ),
        )

        clock.set(t0 + timedelta(hours=24, minutes=5))
        j_svc = AthenaDailyJournalService(db=session, now_provider=clock.now, gateway=gw)
        journal, _, _ = await j_svc.close_daily_journal("cyc_s4", 1, 1)

        assert journal.athena_clinical_assessment.is_available is True
        assert journal.athena_clinical_assessment.contradictions == []
        assert journal.patient_reported_evidence.patient_answers[0].text == verbatim
        assert any(ep.episode_id == ep_id for ep in journal.wellness_evidence.mode2_episodes)
        assert any(
            ee.event_type == "mode2_episode" and ee.episode_id == ep_id
            for ee in journal.exceptional_events
        )
    engine.dispose()


@pytest.mark.anyio
async def test_p24_08_athena_contradiction_preserved_and_weekly_consilium_handoff(tmp_path: Path):
    """Scenarios 5 & 10: ATHENA-generated contradiction preserved verbatim and passed to Weekly Consilium."""
    db_file = tmp_path / "p24_s5.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 15, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    substantiated = (
        "Patient reported complete rest all afternoon with no exertion, while continuous watch "
        "telemetry recorded sustained HR 138-145 bpm for 25 minutes during the same window."
    )
    gw = RecordingDailyMockGateway(
        assessment_output=AthenaDailyAssessmentModelOutput(
            status="ALERT",
            interpretation="Sustained afternoon tachycardia discordant with reported rest.",
            observations=["Sustained afternoon HR elevation up to 145 bpm"],
            relevant_changes=["New resting tachycardia episode"],
            contradictions=[substantiated],
            uncertainties=["No concurrent blood pressure recorded during episode."],
            red_flags=False,
        )
    )

    with SessionFactory() as session:
        _seed_cycle_with_questionnaire(session, "pat_s5", "cyc_s5", t0)
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_s5",
            cycle_id="cyc_s5",
            request=AthenaChatRequest(
                message="Start", event_type="initial_greeting", idempotency_key="s5_init"
            ),
        )
        clock.advance(hours=5)
        verbatim = "Весь день спокойно лежал, чувствую себя отлично, никаких нагрузок не было."
        await chat_svc.handle_turn(
            patient_id="pat_s5",
            cycle_id="cyc_s5",
            request=AthenaChatRequest(
                message=verbatim, event_type="routine_answer", idempotency_key="s5_ans"
            ),
        )
        HealthMeasurementRepository(session).create_batch(
            measurements=[
                {
                    "pulse": 145,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=4),
                }
            ],
            default_cycle_id="cyc_s5",
        )

        clock.set(t0 + timedelta(hours=24, minutes=5))
        j_svc = AthenaDailyJournalService(db=session, now_provider=clock.now, gateway=gw)
        journal, _, _ = await j_svc.close_daily_journal("cyc_s5", 1, 1)

        # Strictly ATHENA's single contradiction — no Backend heuristic appended!
        aa = journal.athena_clinical_assessment
        assert aa.contradictions == [substantiated]
        # Missing data declarations still merged into uncertainties (Scenario 7)
        assert any("No concurrent blood pressure" in u for u in aa.uncertainties)
        for decl in journal.wellness_evidence.missing_data_declarations:
            assert decl in aa.uncertainties

        # Weekly Consilium two-layer handoff preserves both Layer 1 and Layer 2
        consilium_text = j_svc.format_seven_day_journals_for_consilium("cyc_s5", 1)
        assert consilium_text is not None
        assert "[LAYER 1: ORIGINAL EVIDENCE]" in consilium_text
        assert "[LAYER 2: ATHENA CLINICAL ASSESSMENT]" in consilium_text
        assert verbatim in consilium_text
        assert substantiated in consilium_text
    engine.dispose()


@pytest.mark.anyio
async def test_p24_09_gemini_unavailable_preserves_layer1_no_auto_contradictions_and_preserves_missing_data(
    tmp_path: Path,
):
    """
    Scenarios 6 & 7:
    - When Gemini is unavailable, Layer 1 is saved, missing AI assessment is honestly declared,
      contradictions == [] (even when sleep/palpitation/HR heuristics would have fired before!),
      and missing_data_declarations remain preserved in uncertainties.
    - Deterministic build_daily_journal also produces contradictions == [].
    """
    db_file = tmp_path / "p24_s6.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 16, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    with SessionFactory() as session:
        _seed_cycle_with_questionnaire(session, "pat_s6", "cyc_s6", t0)
        chat_gw = RecordingDailyMockGateway()
        chat_svc = AthenaChatService(db=session, gateway=chat_gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_s6",
            cycle_id="cyc_s6",
            request=AthenaChatRequest(
                message="Start", event_type="initial_greeting", idempotency_key="s6_init"
            ),
        )
        clock.advance(hours=3)
        verbatim = "Всю ночь не спал, бессонница, но потом чувствую себя отлично."
        await chat_svc.handle_turn(
            patient_id="pat_s6",
            cycle_id="cyc_s6",
            request=AthenaChatRequest(
                message=verbatim, event_type="routine_answer", idempotency_key="s6_ans"
            ),
        )
        HealthMeasurementRepository(session).create_batch(
            measurements=[
                {
                    "pulse": 135,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=5),
                    "raw_metadata": {"sleep_hours": 8.1},
                }
            ],
            default_cycle_id="cyc_s6",
        )

        clock.set(t0 + timedelta(hours=24, minutes=5))
        failing_gw = RecordingDailyMockGateway(fail_structured=True)
        j_svc = AthenaDailyJournalService(db=session, now_provider=clock.now, gateway=failing_gw)

        # Deterministic build_daily_journal also generates zero automatic contradictions
        det_journal = j_svc.build_daily_journal("cyc_s6", 1, 1)
        assert det_journal.athena_clinical_assessment.contradictions == []

        with pytest.raises(GeminiGatewayError):
            await j_svc.close_daily_journal("cyc_s6", 1, 1)

        persisted = j_svc.get_daily_journal("cyc_s6", 1, 1)
        assert persisted is not None
        assert persisted.patient_reported_evidence.patient_answers[0].text == verbatim
        assert persisted.wellness_evidence.biometrics.sleep_summary["sleep_hours"] == 8.1

        aa = persisted.athena_clinical_assessment
        assert aa.is_available is False
        assert aa.label == "NO_ATHENA_ASSESSMENT_AVAILABLE"
        assert aa.contradictions == []
        assert aa.absence_reason is not None and "AI error" in aa.absence_reason
        assert len(persisted.wellness_evidence.missing_data_declarations) >= 1
        for decl in persisted.wellness_evidence.missing_data_declarations:
            assert decl in aa.uncertainties
    engine.dispose()


@pytest.mark.anyio
async def test_p24_10_no_data_zero_ai_calls_and_idempotent_reclose(tmp_path: Path):
    """Scenarios 8 & 9: NO_DATA invokes 0 AI calls; re-closing finalized journal creates no duplicate."""
    db_file = tmp_path / "p24_s89.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 17, 8, 0, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)

    with SessionFactory() as session:
        _seed_cycle_with_questionnaire(session, "pat_s89", "cyc_s89", t0)
        gw = RecordingDailyMockGateway()
        chat_svc = AthenaChatService(db=session, gateway=gw, now_provider=clock.now)
        await chat_svc.handle_turn(
            patient_id="pat_s89",
            cycle_id="cyc_s89",
            request=AthenaChatRequest(
                message="Start", event_type="initial_greeting", idempotency_key="s89_init"
            ),
        )

        # Day 1 has NO substantive evidence -> 0 Gemini calls
        clock.set(t0 + timedelta(hours=24, minutes=5))
        j_svc = AthenaDailyJournalService(db=session, now_provider=clock.now, gateway=gw)
        j_d1, row_d1, already_d1 = await j_svc.close_daily_journal("cyc_s89", 1, 1)
        assert already_d1 is False
        assert len(gw.structured_calls) == 0
        assert j_d1.athena_clinical_assessment.is_available is False
        assert j_d1.athena_clinical_assessment.contradictions == []

        # Day 2 has substantive biometric measurement -> 1 Gemini call, idempotent on re-close
        HealthMeasurementRepository(session).create_batch(
            measurements=[
                {
                    "pulse": 68,
                    "systolic": 120,
                    "diastolic": 78,
                    "spo2": 98,
                    "source": "watch_sensor",
                    "measured_at": t0 + timedelta(hours=30),
                }
            ],
            default_cycle_id="cyc_s89",
        )
        clock.set(t0 + timedelta(hours=48, minutes=5))
        j_d2_first, row_d2_first, already_first = await j_svc.close_daily_journal("cyc_s89", 1, 2)
        assert already_first is False
        assert len(gw.structured_calls) == 1

        j_d2_second, row_d2_second, already_second = await j_svc.close_daily_journal("cyc_s89", 1, 2)
        assert already_second is True
        assert len(gw.structured_calls) == 1
        assert row_d2_second.report_id == row_d2_first.report_id
        assert j_d2_second.journal_id == j_d2_first.journal_id

        day2_rows = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_s89",
                ModelReport.report_type == f"{ATHENA_DAILY_JOURNAL_REPORT_TYPE}_w1_d2",
            )
            .all()
        )
        assert len(day2_rows) == 1
    engine.dispose()


# ==============================================================================
# C. COMPACT P-23 INHERITANCE CHECK (NO PRODUCTION EDITS TO P-23)
# ==============================================================================


def test_p23_compact_inherits_updated_p21_and_p22_system_instructions():
    """
    Confirms P-23 (`build_wellness_dual_daily_analysis_prompt`) automatically inherits
    the approved P-21 (changes A-D) and P-22 (Writing style) system instructions.
    """
    biometrics = {"coverage": {"hours_covered": 24}, "heart_rate": {"avg_bpm": 66}}
    sanitized = {"steps": 7500, "sleep_hours": 7.4}

    p21_sys, _ = build_wellness_daily_analysis_prompt(
        biometrics_summary=biometrics, calendar_week=1, calendar_day=1
    )
    p22_sys, _ = build_wellness_user_daily_report_prompt(
        sanitized_facts=sanitized, calendar_week=1, calendar_day=1
    )
    p23_sys, p23_user = build_wellness_dual_daily_analysis_prompt(
        biometrics_summary=biometrics,
        sanitized_user_facts=sanitized,
        calendar_week=1,
        calendar_day=1,
    )

    assert p21_sys in p23_sys
    assert p22_sys in p23_sys
    # Verify specific approved P-21 (A-D) & P-22 additions are inherited inside P-23
    assert "If the observation window is incomplete, analyze only the data actually available within the supplied observation window." in p23_sys
    assert "Use Backend-generated deterministic statistics as the primary source of numerical evidence." in p23_sys
    assert "A technically admissible wearable measurement does not automatically constitute a clinically confirmed medical finding." in p23_sys
    assert "call the events 'elevated-rate observations' or 'low-rate observations', not confirmed tachycardia or bradycardia." in p23_sys
    assert "In summary_for_athena, prioritize medically relevant changes, trends relative to previous comparable observations" in p23_sys
    assert "If no meaningful changes are identified within the available evidence, state this without artificially generating medical concerns." in p23_sys
    assert "Base the report title, highlights, and daily takeaway on the most meaningful available observations." in p23_sys
    assert "COMPLETED-DAY DUAL WELLNESS ANALYSIS REQUEST" in p23_user
    assert '"internal_analysis"' in p23_user
    assert '"user_report"' in p23_user
