"""
Targeted verification suite for P-30 (Weekly Deputy Chief Physician — Prompt Optimization
& Output Token Budget WEEKLY_DEPUTY_MAX_OUTPUT_TOKENS = 65536).

Real Gemini generation calls = 0 (strictly mocked httpx.MockTransport).
"""

import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.schemas.consilium import (
    SYSTEM_KEYS,
    WeeklyFlashMasterOutput,
    WeeklyProMasterOutput,
)
from app.schemas.privacy import PrivacyLevel
from app.services.consilium_prompts import build_weekly_flash_prompt
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
)
from app.services.weekly_consilium_service import (
    WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
    WEEKLY_DEPUTY_MAX_OUTPUT_TOKENS,
    WeeklyConsiliumService,
)


def _create_file_db(db_file: Path):
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_weekly_ready_cycle(session, patient_id: str, cycle_id: str, t0: datetime) -> None:
    session.add(Patient(patient_id=patient_id, status="active", created_at=t0 - timedelta(days=2)))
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
            model="gemini-4-argon",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING.value,
            version=1,
            content={
                "title": "Primary Baseline",
                "summary": "Initial health overview.",
                "metrics": {
                    "min_pessimum_bpm": 48,
                    "max_pessimum_bpm": 120,
                    "max_spike_delta_bpm": 35,
                },
            },
            created_at=t0 - timedelta(hours=2),
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_deputy_v1",
            cycle_id=cycle_id,
            model="gemini-4-neon",
            report_type="deputy_chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "flash_general_shelf": "Primary deputy synthesis: stable baseline.",
                "flash_training_shelf": "No acute deficits.",
            },
            created_at=t0 - timedelta(hours=2),
        )
    )
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_chief_v1",
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "pro_general_shelf": "Continue preventive observation of sleep and resting HR.",
                "pro_training_shelf": "Baseline preventive monitoring profile.",
                "vitals_thresholds": {
                    "min_pessimum_bpm": 48,
                    "max_pessimum_bpm": 120,
                    "max_spike_delta_bpm": 35,
                },
                "flash_quality_review": {
                    "approved_for_publication": True,
                    "review_notes": "Approved",
                    "corrected_user_system_reports": {},
                },
            },
            created_at=t0 - timedelta(hours=2),
        )
    )
    for idx, sys_key in enumerate(SYSTEM_KEYS, start=1):
        session.add(
            ModelReport(
                report_id=f"rep_{cycle_id}_sys_{sys_key}_v1",
                cycle_id=cycle_id,
                model="gemini-4-neon",
                report_type=f"system_user_report_{sys_key}",
                privacy_level=PrivacyLevel.CLIENT_FACING.value,
                version=1,
                content={
                    "title": f"{sys_key} Overview",
                    "summary": f"Baseline summary for {sys_key}.",
                    "report_date": "2026-11-01",
                    "system_key": sys_key,
                    "has_changes": False,
                    "entries": [
                        {
                            "date": "2026-11-01",
                            "summary": f"Baseline summary for {sys_key}.",
                            "has_changes": False,
                        }
                    ],
                },
                created_at=t0 - timedelta(hours=2) + timedelta(seconds=idx),
            )
        )
    session.commit()


def _sample_weekly_flash_dict() -> Dict[str, Any]:
    return {
        "weekly_deputy_analysis": (
            "1. Overall clinical assessment of the week: Stable physiological status.\n"
            "2. Dynamics: Resting HR 61-65 bpm, good sleep consistency.\n"
            "3. Laboratory data dynamics: Background Lab Revision reviewed; ferritin stable.\n"
            "4. Risks and uncertainties: No acute risks identified.\n"
            "5. Strategy proposal: Continue current preventive monitoring strategy.\n"
            "6. Investigations/consultations: Insufficient grounds for additional investigations."
        ),
        "user_system_reports": {
            sys_key: {
                "summary": f"Friendly weekly observation update for {sys_key} without unverified claims.",
                "has_changes": sys_key == "cvs",
            }
            for sys_key in SYSTEM_KEYS
        },
    }


def _sample_weekly_pro_dict() -> Dict[str, Any]:
    return {
        "updated_weekly_strategy": "Continue current preventive monitoring strategy for Week 2.",
        "strategy_status": "continued",
        "weekly_overall_report": {
            "title": "Week 1 Summary",
            "summary": "Overall weekly observations remained stable across all monitored metrics.",
            "highlights": ["Stable resting heart rate", "Consistent sleep routine"],
        },
        "flash_quality_review": {
            "approved_for_publication": True,
            "rejection_reason": None,
            "corrected_user_system_reports": {},
        },
    }


def test_p30_01_prompt_contract_verbatim_sections_dynamic_context_and_json_example():
    initial_ctx = "PRIMARY STRATEGY: Maintain preventive monitoring of sleep and HR."
    athena_diary = "DAY 1-7 SUMMARY: Patient reported stable energy and restorative sleep."
    lab_rev_ctx = "BACKGROUND LAB REVISION v2: Ferritin 68 ng/mL (stable)."

    # 1. With Background Lab Revision context
    rendered_with_lab = build_weekly_flash_prompt(
        initial_context=initial_ctx,
        athena_diary=athena_diary,
        lab_revision_context=lab_rev_ctx,
    )
    assert "PARALLEL LAB REVISION INPUT & LABORATORY STATUS:\n" + lab_rev_ctx in rendered_with_lab
    assert initial_ctx in rendered_with_lab
    assert athena_diary in rendered_with_lab

    # 2. Without Background Lab Revision context
    rendered_no_lab = build_weekly_flash_prompt(
        initial_context=initial_ctx,
        athena_diary=athena_diary,
        lab_revision_context=None,
    )
    assert "PARALLEL LAB REVISION INPUT & LABORATORY STATUS:" not in rendered_no_lab
    assert initial_ctx in rendered_no_lab
    assert athena_diary in rendered_no_lab

    # 3. Verify all 11 approved sections & key instructions verbatim
    expected_fragments = [
        "### 1. ROLE AND PURPOSE",
        "You are the Deputy Chief Physician and senior clinical analyst of the AEGIS expert medical system.",
        "AEGIS is not a hospital but a personal health monitoring and preventive support system.",
        "Normal physiological functioning, stable health status, and the absence of clinically significant changes are valid analytical outcomes.",
        "### 2. AVAILABLE CLINICAL CONTEXT",
        "INITIAL PATIENT STATUS AND ACTIVE MONITORING STRATEGY:",
        "ATHENA'S WEEKLY DIARY AND OBSERVATIONS:",
        "### 3. COMPREHENSIVE CLINICAL ASSESSMENT",
        "Do not treat previous AI-generated conclusions as established medical facts.",
        "Missing information is not evidence of either normal or pathological functioning.",
        "### 4. WEEKLY DYNAMICS ASSESSMENT",
        "Do not treat non-adherence or missing information as independent evidence of deteriorating health.",
        "### 5. LABORATORY DYNAMICS",
        "Background Lab Revision reports are advisory analytical inputs and do not replace independent assessment.",
        "### LABORATORY RECENCY AND PREVENTIVE UPDATES",
        "Assess the clinical recency of each relevant laboratory result using its specimen collection date, not the document upload date.",
        "- Under 4 months: interpret results according to their clinical relevance and the user's current condition.",
        "- From 4 to under 6 months: pay increased attention to laboratory recency. Consider repeat investigations or specialist consultation if justified by symptoms, objective trends, anamnesis, or other clinical evidence.",
        "- From 6 to 12 months: consider routine renewal of clinically relevant outdated laboratory results. If the user's condition is stable and no additional clinical concerns are identified, recommend non-urgent renewal without automatically initiating an in-person referral.",
        "- Over 12 months: recommend routine renewal of clinically relevant outdated laboratory results and consider a preventive medical document supporting the required investigations.",
        "Provide the Chief Physician with evidence-based proposals for laboratory renewal, identifying the relevant outdated results, clinical justification, and appropriate urgency. When results are over 12 months old, propose routine preventive documentation for clinically relevant investigations. Do not activate the referral mechanism yourself.",
        "### 6. ANALYTICAL PROPOSALS FOR THE CHIEF PHYSICIAN",
        "Do not assume that the strategy must change after every completed week.",
        "### 7. ADDITIONAL INVESTIGATIONS AND SPECIALIST CONSULTATIONS",
        "Avoid unnecessary investigations and consultations without clinical justification.",
        "### 8. PROPORTIONALITY OF MONITORING AND QUALITY OF LIFE",
        "In the absence of clinical reasons for intensified monitoring, prefer minimal interference with the user's daily life.",
        "### 9. AUTHORITY BOUNDARIES",
        "The final analytical decision within the Weekly Consilium belongs to the Chief Physician.",
        "### 10. WEEKLY USER-FACING ATLAS REPORTS",
        "Never claim that the user's health is guaranteed unchanged.",
        "All eight user-facing conclusions are preliminary and require Chief Physician review before publication.",
        "### 11. MANDATORY RESPONSE FORMAT",
        "MANDATORY JSON RESPONSE FORMAT:",
        "The illustrated `has_changes` values are examples of the response format only. Determine actual values individually based on the available clinical evidence.",
    ]
    for fragment in expected_fragments:
        assert fragment in rendered_with_lab, f"Missing approved P-30 fragment: {fragment}"

    # 4. JSON example in Section 11 parses cleanly into WeeklyFlashMasterOutput with all 8 Atlas keys
    json_segment = (
        rendered_with_lab.split("MANDATORY JSON RESPONSE FORMAT:", 1)[1]
        .split("The illustrated `has_changes` values", 1)[0]
        .strip()
    )
    parsed = json.loads(json_segment)
    validated = WeeklyFlashMasterOutput.model_validate(parsed)
    assert set(validated.user_system_reports.to_dict().keys()) == set(SYSTEM_KEYS)


def test_p30_02_token_budget_constant_and_gateway_default_unchanged():
    assert WEEKLY_DEPUTY_MAX_OUTPUT_TOKENS == 65536
    sig = inspect.signature(GeminiGateway.generate_structured)
    assert sig.parameters["max_output_tokens"].default == 16384


@pytest.mark.anyio
async def test_p30_03_weekly_consilium_http_runtime_65536_for_p30_and_32768_for_p31(
    tmp_path: Path,
):
    """
    End-to-end HTTP mock verification of Weekly Consilium:
    - P-30 (WEEKLY_DEPUTY): gemini-4-neon, HIGH, application/json, maxOutputTokens=65536,
      API default temperature (omitted), SERVER_ONLY weekly_deputy_internal persisted.
    - P-31 (WEEKLY_CHIEF): gemini-4-argon, HIGH, application/json, maxOutputTokens=32768
      (WEEKLY_CHIEF_MAX_OUTPUT_TOKENS), receives P-30 weekly_deputy_analysis and all 8 draft Atlas reports.
    """
    db_file = tmp_path / "p30_runtime.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    captured_http: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_http.append({"url": str(request.url), "body": body})
        prompt_text = "\n".join(
            p.get("text", "") for p in body["contents"][0]["parts"] if isinstance(p, dict)
        )
        if "You are the Chief Physician of the AEGIS expert medical system." in prompt_text:
            payload = _sample_weekly_pro_dict()
        else:
            payload = _sample_weekly_flash_dict()
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": json.dumps(payload)}], "role": "model"},
                        "finishReason": "STOP",
                    }
                ]
            },
        )

    gw = GeminiGateway(transport=httpx.MockTransport(handler))
    gw._api_key = "dummy-p30-http-key"

    # Confirm routing table directly
    t_dep, m_dep, th_dep = gw.resolve_clinical_routing(
        GeminiModelRole.FLASH,
        schema_name=WeeklyFlashMasterOutput.__name__,
        stage="weekly_consilium_deputy",
    )
    assert (t_dep, m_dep, th_dep) == (GeminiClinicalTask.WEEKLY_DEPUTY, "gemini-4-neon", "high")

    t_chief, m_chief, th_chief = gw.resolve_clinical_routing(
        GeminiModelRole.PRO,
        schema_name=WeeklyProMasterOutput.__name__,
        stage="weekly_consilium_chief",
    )
    assert (t_chief, m_chief, th_chief) == (GeminiClinicalTask.WEEKLY_CHIEF, "gemini-4-argon", "high")

    with SessionFactory() as session:
        _seed_weekly_ready_cycle(session, "pat_p30", "cyc_p30", t0)
        svc = WeeklyConsiliumService(
            db=session,
            gateway=gw,
            now_provider=lambda: t0 + timedelta(days=7, minutes=5),
        )
        resp = await svc.run_weekly_consilium(
            cycle_id="cyc_p30",
            sprint_id="sprint_cyc_p30_w1",
            report_date="2026-11-08",
        )
        assert resp.cycle_id == "cyc_p30"
        assert set(resp.system_reports.keys()) == set(SYSTEM_KEYS)

        # Strictly 2 HTTP calls: [0] P-30 Weekly Deputy, [1] P-31 Weekly Chief
        assert len(captured_http) == 2

        p30_req = captured_http[0]
        assert "gemini-4-neon" in p30_req["url"]
        p30_cfg = p30_req["body"]["generationConfig"]
        assert p30_cfg["responseMimeType"] == "application/json"
        assert p30_cfg["maxOutputTokens"] == 65536
        assert "temperature" not in p30_cfg
        assert p30_cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
        p30_text = "\n".join(p.get("text", "") for p in p30_req["body"]["contents"][0]["parts"])
        assert "### 1. ROLE AND PURPOSE" in p30_text
        assert "### 11. MANDATORY RESPONSE FORMAT" in p30_text

        p31_req = captured_http[1]
        assert "gemini-4-argon" in p31_req["url"]
        p31_cfg = p31_req["body"]["generationConfig"]
        assert p31_cfg["responseMimeType"] == "application/json"
        assert p31_cfg["maxOutputTokens"] == 32768
        assert "temperature" not in p31_cfg
        assert p31_cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
        p31_text = "\n".join(p.get("text", "") for p in p31_req["body"]["contents"][0]["parts"])
        assert "Stable physiological status." in p31_text

        # Confirm SERVER_ONLY weekly_deputy_internal persisted
        dep_row = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_p30",
                ModelReport.report_type == WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
            )
            .first()
        )
        assert dep_row is not None
        assert dep_row.privacy_level == PrivacyLevel.SERVER_ONLY.value
        assert dep_row.model == "gemini-4-neon"
    engine.dispose()
