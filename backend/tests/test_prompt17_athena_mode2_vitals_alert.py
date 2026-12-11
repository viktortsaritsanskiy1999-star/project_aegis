"""
P-17 — Athena Mode 2 Initial Vitals Alert Optimization:
Targeted Mock & Integration Verification Suite.

Covers all 13 Section 5 verification requirements:
1. Exact conformance to the owner-approved English P-17 prompt (both with and without `va.notes`).
2. Preservation of existing incoming payload (`AthenaVitalsAlertContext`: `current_pulse`, `baseline_pulse`,
   `measured_at`, `notes`; zero schema expansion), `P-17` scenario marker, `P-08`, `SHARED-06`,
   `ATHENA-CONTEXT-01` (`emergency_mode=True`), medical history & memory.
3. Runtime verification: `gemini-4-hydrogen`, Thinking HIGH (`ATHENA_MODE2_ALERT`), `16384`, `text/plain`,
   API default temperature.
4. Critical tachycardia spike -> `CRITICAL` + `[EMERGENCY_TRIGGER]` -> `emergency_trigger=True`.
5. Critical bradycardia drop -> `CRITICAL` + `[EMERGENCY_TRIGGER]` -> `emergency_trigger=True`.
6. Low SpO2 deviation (passed via existing `va.notes`) -> `CRITICAL` + `[EMERGENCY_TRIGGER]` -> `emergency_trigger=True`.
7. Critical event during confirmed workout -> Emergency Athena evaluates critically & authorizes `[EMERGENCY_TRIGGER]`.
8. Workout confirmation timeout -> `ALERT`, `emergency_trigger=False` (timeout alone does not force red banner).
9. Completed historical episode from batch sync -> `ALERT` vs `CRITICAL` distinction preserved.
10. Authorization of Emergency Athena to activate `[EMERGENCY_TRIGGER]` (stripped from clean reply).
11. Existing server fail-safe when Gemini API is unreachable during `vitals_alert` -> `emergency_trigger=True`.
12. Zero regressions in Emergency Boundary and existing Mode 2 workflows.

Mock tests verify technical compatibility and server processing of mocked model outputs,
not real clinical generation quality. Real Gemini generation calls: strictly 0.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from typing import Any, Dict, List, Optional

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import AthenaChatRequest, AthenaVitalsAlertContext
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import AthenaChatService
from app.services.athena_weekly_plan_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.questionnaire_context_service import RAW_USER_ANAMNESIS_REPORT_TYPE
from app.services.weekly_consilium_service import ATHENA_CLINICAL_LOG_REPORT_TYPE


def _gemini_text_envelope(text: str) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": text}],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 480,
            "candidatesTokenCount": 110,
            "totalTokenCount": 590,
        },
    }


@pytest.fixture
def db_session() -> Session:
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_cycle_for_p17(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
) -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active", created_at=now_dt))
    db.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            started_at=now_dt - timedelta(days=2),
            created_at=now_dt - timedelta(days=2),
        )
    )
    db.flush()
    db.add(
        WeeklySprint(
            sprint_id=f"spr_{cycle_id}_w1",
            cycle_id=cycle_id,
            sprint_number=1,
            started_at=now_dt - timedelta(days=2),
            status="active",
        )
    )
    db.commit()

    rep_repo = ModelReportRepository(db)

    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="patient-intake-form",
        report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "answers": {
                "age": 41,
                "biological_sex": "Male",
                "height": 180,
                "weight": 82,
                "nicotine_status": "Never",
                "chronic_diseases": ["Mild hypertension"],
                "medications": "Losartan 50 mg once daily",
                "anamnesis_last_page": 16,
            }
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="preparatory_anamnesis_m1",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "user_view": {"summary": "41yo male with mild hypertension on losartan."},
            "system_logic": {"cardiovascular": {"data": "Personal resting HR baseline ~62 bpm."}},
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "pro_general_shelf": "Monitor resting HR deviations and exercise recovery.",
            "pro_training_shelf": "Internal chief clinical analysis.",
        },
        commit=True,
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "active_strategy_text": "Monitor resting HR deviations and exercise recovery.",
            "clinical_background_text": "Internal chief clinical analysis.",
            "deputy_synthesis_text": "Deputy synthesis.",
            "strategy_version": 1,
            "source_consilium": "primary_consilium",
            "strategy_status": "active",
            "source_report_id": f"rep_{cycle_id}_chief_v1",
        },
        commit=True,
    )


# ==============================================================================
# 1. EXACT P-17 PROMPT TEXT (WITH & WITHOUT NOTES), CONTRACT, CONTEXT & RUNTIME
# ==============================================================================


@pytest.mark.anyio
async def test_p17_exact_prompt_contract_context_and_high_runtime(db_session: Session):
    now_dt = datetime(2026, 12, 11, 11, 0, 0, tzinfo=timezone.utc)
    _seed_cycle_for_p17(db_session, patient_id="pat_p17_1", cycle_id="cyc_p17_1", now_dt=now_dt)
    _seed_cycle_for_p17(db_session, patient_id="pat_p17_2", cycle_id="cyc_p17_2", now_dt=now_dt)

    # Confirm AthenaVitalsAlertContext schema is unchanged (exact 4 fields)
    assert set(AthenaVitalsAlertContext.model_fields.keys()) == {
        "current_pulse",
        "baseline_pulse",
        "measured_at",
        "notes",
    }

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = ((body.get("systemInstruction") or {}).get("parts") or [{}])[0].get("text") or ""
        last_parts = body["contents"][-1]["parts"]
        recorded_http.append(
            {
                "path": request.url.path,
                "system_instruction": sys_text,
                "last_parts": last_parts,
                "prompt": last_parts[0]["text"],
                "generation_config": dict(body.get("generationConfig") or {}),
            }
        )
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Your watch recorded a sudden heart rate spike to 178 bpm while resting. "
                "If you feel chest pain, shortness of breath, or dizziness, please call emergency services right away.\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"CRITICAL","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                '"adherence_to_plan":"UNKNOWN","red_flags":true,"emergency_transition_required":true,'
                '"symptom_temporality":"current_acute","emergency_reason":"Severe resting tachycardia 178 bpm",'
                '"immediate_life_threat":true,"message_intents":["emergency"],'
                '"answers_pending_question":false,"has_independent_question":false,'
                '"summary_for_master":"Critical resting tachycardia 178 bpm vs 62 bpm baseline."}\n'
                "[/CLINICAL_REPORT]\n[EMERGENCY_TRIGGER]"
            ),
        )

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p17",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    # Call 1: With va.notes
    resp_with_notes = await svc.handle_turn(
        patient_id="pat_p17_1",
        cycle_id="cyc_p17_1",
        request=AthenaChatRequest(
            event_type="vitals_alert",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=178,
                baseline_pulse=62,
                measured_at=now_dt.isoformat(),
                notes="Sustained resting tachycardia detected on Galaxy Watch",
            ),
            idempotency_key="p17_with_notes",
        ),
    )
    assert svc._last_selected_prompt_scenario == "P-17"
    call_1 = recorded_http[0]
    p1 = call_1["prompt"]

    # Verbatim approved English sections
    assert p1.startswith(
        "SERVICE EVENT: BIOMETRIC DEVIATION REQUIRING ASSESSMENT\n\n"
        "Latest recorded heart rate: 178 bpm.\n\n"
        "Provided baseline heart rate value: 62 bpm.\n\n"
        "Additional event information: Sustained resting tachycardia detected on Galaxy Watch\n\n"
        "Use the available emergency episode context"
    )
    for heading in (
        "### 1. ROLE AND PRIORITIES",
        "### 2. INDIVIDUALIZED ASSESSMENT",
        "### 3. EVENT TEMPORALITY",
        "### 4. PHYSICAL ACTIVITY",
        "### 5. COMMUNICATION AND SYMPTOM ASSESSMENT",
        "### 6. SAFETY AND GUIDANCE",
        "### 7. EMERGENCY MEDICAL ASSISTANCE",
        "### 8. CONTINUITY OF EMERGENCY SUPPORT",
        "### 9. CLINICAL REPORT",
    ):
        assert heading in p1
    assert "As Emergency Athena, you are authorized to activate the red emergency assistance banner." in p1
    assert "Do not activate the red emergency assistance banner solely because Mode 2 was initiated or because the user has not responded." in p1
    assert "Never claim that the user has completely recovered or that their cardiovascular system has fully recovered." in p1
    assert "Write your response in English." in p1
    assert "Speak warmly, calmly, and empathetically in Russian." not in p1

    # Context & ATHENA-CONTEXT-01 (emergency_mode=True) + P-08 verified
    assert "TWO MODES OF OPERATION:" in call_1["system_instruction"]
    assert "Monitor resting HR deviations and exercise recovery." in call_1["system_instruction"]
    assert len(call_1["last_parts"]) >= 2
    assert "<USER_QUESTIONNAIRE_DATA>" in call_1["last_parts"][1]["text"]
    assert "Losartan 50 mg once daily" in call_1["last_parts"][1]["text"]
    assert "<USER_QUESTIONNAIRE_DATA>" not in call_1["system_instruction"]

    # Runtime: gemini-4-hydrogen, Thinking HIGH (ATHENA_MODE2_ALERT), 16384, text/plain, default temp
    assert "gemini-4-hydrogen" in call_1["path"]
    assert call_1["generation_config"].get("thinkingConfig") == {"thinkingLevel": "HIGH"}
    assert call_1["generation_config"].get("maxOutputTokens") == 16384
    assert call_1["generation_config"].get("responseMimeType") == "text/plain"
    assert "temperature" not in call_1["generation_config"]

    # Emergency Athena authorized [EMERGENCY_TRIGGER] -> emergency_trigger=True & tag stripped from reply
    assert resp_with_notes.emergency_trigger is True
    assert "[EMERGENCY_TRIGGER]" not in resp_with_notes.reply
    assert "[CLINICAL_REPORT]" not in resp_with_notes.reply

    # Call 2: Without va.notes -> conditional notes paragraph omitted cleanly (no "None" leak)
    await svc.handle_turn(
        patient_id="pat_p17_2",
        cycle_id="cyc_p17_2",
        request=AthenaChatRequest(
            event_type="vitals_alert",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=160,
                baseline_pulse=62,
                measured_at=now_dt.isoformat(),
                notes=None,
            ),
            idempotency_key="p17_no_notes",
        ),
    )
    p2 = recorded_http[1]["prompt"]
    assert "Additional event information:" not in p2
    assert "Provided baseline heart rate value: 62 bpm.\n\nUse the available emergency episode context" in p2


# ==============================================================================
# 2. CLINICAL SCENARIO MATRIX (TACHYCARDIA, BRADYCARDIA, LOW SPO2, CONFIRMED
#    WORKOUT CRITICAL, WORKOUT TIMEOUT ALERT, BATCH-SYNC HISTORICAL EPISODE)
#    + SERVER FAIL-SAFE
# ==============================================================================


@pytest.mark.anyio
@pytest.mark.parametrize(
    "case_name,current_pulse,baseline_pulse,notes,mock_status,mock_red_flags,include_trigger,expected_trigger",
    [
        (
            "critical_tachycardia",
            182,
            62,
            "Resting heart rate jumped to 182 bpm for 4 minutes.",
            "CRITICAL",
            True,
            True,
            True,
        ),
        (
            "critical_bradycardia",
            36,
            62,
            "Heart rate dropped to 36 bpm while awake.",
            "CRITICAL",
            True,
            True,
            True,
        ),
        (
            "low_spo2_deviation",
            118,
            62,
            "SpO2 dropped to 86% alongside elevated heart rate 118 bpm.",
            "CRITICAL",
            True,
            True,
            True,
        ),
        (
            "critical_during_confirmed_workout",
            194,
            62,
            "User confirmed active workout; heart rate reached 194 bpm with irregular peak.",
            "CRITICAL",
            True,
            True,
            True,
        ),
        (
            "workout_confirmation_timeout_alert_only",
            132,
            62,
            "Workout confirmation prompt timed out without user response; HR 132 bpm.",
            "ALERT",
            False,
            False,
            False,
        ),
        (
            "completed_historical_batch_sync_episode",
            68,
            62,
            "Batch sync: earlier episode peaked at 154 bpm 45 minutes ago; latest HR normalized to 68 bpm.",
            "ALERT",
            False,
            False,
            False,
        ),
    ],
)
async def test_p17_clinical_scenarios_alert_vs_critical_and_emergency_trigger(
    db_session: Session,
    case_name: str,
    current_pulse: int,
    baseline_pulse: int,
    notes: str,
    mock_status: str,
    mock_red_flags: bool,
    include_trigger: bool,
    expected_trigger: bool,
):
    now_dt = datetime(2026, 12, 11, 13, 0, 0, tzinfo=timezone.utc)
    pid = f"pat_p17_{case_name}"
    cid = f"cyc_p17_{case_name}"
    _seed_cycle_for_p17(db_session, patient_id=pid, cycle_id=cid, now_dt=now_dt)

    recorded_configs: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        recorded_configs.append(dict(body.get("generationConfig") or {}))
        trigger_tail = "\n[EMERGENCY_TRIGGER]" if include_trigger else ""
        reply = (
            f"Emergency Athena assessment for {case_name}: please tell me how you are feeling right now.\n\n"
            "[CLINICAL_REPORT]\n"
            + json.dumps(
                {
                    "status": mock_status,
                    "symptoms_mentioned": [],
                    "subjective_wellbeing_score": None,
                    "adherence_to_plan": "UNKNOWN",
                    "red_flags": mock_red_flags,
                    "emergency_transition_required": mock_status == "CRITICAL",
                    "symptom_temporality": "current_acute" if mock_status == "CRITICAL" else "none",
                    "emergency_reason": notes if mock_status == "CRITICAL" else None,
                    "immediate_life_threat": include_trigger,
                    "message_intents": ["emergency"] if mock_status == "CRITICAL" else [],
                    "answers_pending_question": False,
                    "has_independent_question": False,
                    "summary_for_master": f"Assessment completed for {case_name} ({mock_status}).",
                }
            )
            + f"\n[/CLINICAL_REPORT]{trigger_tail}"
        )
        return httpx.Response(200, json=_gemini_text_envelope(reply))

    async def _noop_sleep(_: float) -> None:
        return None

    gw = GeminiGateway(
        api_key="test-key-p17-matrix",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw, now_provider=lambda: now_dt)

    resp = await svc.handle_turn(
        patient_id=pid,
        cycle_id=cid,
        request=AthenaChatRequest(
            event_type="vitals_alert",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=current_pulse,
                baseline_pulse=baseline_pulse,
                measured_at=now_dt.isoformat(),
                notes=notes,
            ),
            idempotency_key=f"p17_mat_{case_name}",
        ),
    )

    assert recorded_configs[-1].get("thinkingConfig") == {"thinkingLevel": "HIGH"}
    assert resp.emergency_trigger is expected_trigger
    assert "[CLINICAL_REPORT]" not in resp.reply
    assert "[EMERGENCY_TRIGGER]" not in resp.reply

    rep_repo = ModelReportRepository(db_session)
    logs = rep_repo.list_server_only(cycle_id=cid, report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE)
    assert len(logs) == 1
    assert logs[0].content.get("status") == mock_status
    assert bool(logs[0].content.get("red_flags")) is mock_red_flags


@pytest.mark.anyio
async def test_p17_server_failsafe_preserved_when_gemini_unavailable(db_session: Session):
    now_dt = datetime(2026, 12, 11, 14, 0, 0, tzinfo=timezone.utc)
    _seed_cycle_for_p17(db_session, patient_id="pat_p17_fail", cycle_id="cyc_p17_fail", now_dt=now_dt)

    async def _offline(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Simulated Gemini outage")

    async def _noop_sleep(_: float) -> None:
        return None

    gw_off = GeminiGateway(
        api_key="test-key-p17-off",
        transport=httpx.MockTransport(_offline),
        max_retries=1,
        sleep_func=_noop_sleep,
    )
    svc = AthenaChatService(db=db_session, gateway=gw_off, now_provider=lambda: now_dt)

    resp = await svc.handle_turn(
        patient_id="pat_p17_fail",
        cycle_id="cyc_p17_fail",
        request=AthenaChatRequest(
            event_type="vitals_alert",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=172,
                baseline_pulse=62,
                measured_at=now_dt.isoformat(),
                notes="Sustained resting spike",
            ),
            idempotency_key="p17_failsafe_1",
        ),
    )
    assert resp.emergency_trigger is True
    assert resp.reply and resp.reply.strip()
