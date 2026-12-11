"""
Targeted verification suite for:
- P-31 (Weekly Chief Physician — Compact Production Prompt Optimization & Output Token Budget 32768)
- LAB-FRESHNESS-01 (Laboratory Data Recency in P-06/P-07 and Laboratory Recency & Preventive Updates in P-30/P-31)
- Incoming Context Date Availability (sample_date + minimal server reference dates)
- Existing Referral Trigger, Deduplication, Quality Gate, and Active Monitoring Continuity

NOTE ON MOCK SCENARIOS (Scenarios 1-7):
These tests run strictly offline with mocked Gemini HTTP responses (Real Gemini generation calls = 0).
They verify prompt text compliance, incoming date context, JSON contracts, HTTP runtime budgets,
Quality Gate behavior, active strategy persistence, and downstream referral trigger/deduplication routing.
They do NOT claim to evaluate live Gemini clinical judgment.
"""

import inspect
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.schemas.consilium import (
    SYSTEM_KEYS,
    AegisAgentRole,
    WeeklyFlashMasterOutput,
    WeeklyProMasterOutput,
)
from app.schemas.privacy import PrivacyLevel
from app.services.consilium_prompts import (
    PRIMARY_CHIEF_SYSTEM_PROMPT,
    PRIMARY_DEPUTY_SYSTEM_PROMPT,
    build_flash_master_prompt,
    build_primary_chief_prompt_parts,
    build_primary_deputy_prompt_parts,
    build_pro_master_prompt,
    build_weekly_flash_prompt,
    build_weekly_pro_prompt,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
)
from app.services.lab_context_service import LABORATORY_LEDGER_REPORT_TYPE
from app.services.primary_consilium_service import (
    PRIMARY_CHIEF_MAX_OUTPUT_TOKENS,
    PRIMARY_DEPUTY_MAX_OUTPUT_TOKENS,
    ConsiliumQualityRejectionError,
    PrimaryConsiliumService,
)
from app.services.referral_document_service import (
    REFERRAL_DOCTOR_DOCUMENT_REPORT_TYPE,
)
from app.services.weekly_consilium_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
    WEEKLY_CHIEF_INTERNAL_REPORT_TYPE,
    WEEKLY_CHIEF_MAX_OUTPUT_TOKENS,
    WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
    WEEKLY_DEPUTY_MAX_OUTPUT_TOKENS,
    WeeklyConsiliumService,
)
from tests.test_primary_consilium import (
    _sample_anamnesis_output,
    _sample_flash_output,
    _sample_pro_output,
    _sample_system_agent_output,
)


# ==============================================================================
# APPROVED VERBATIM TEXT BLOCKS (LAB-FRESHNESS-01 & P-31)
# ==============================================================================

APPROVED_PRIMARY_LAB_RECENCY_BLOCK = """### LABORATORY DATA RECENCY

Always consider the specimen collection date and clinical recency of each laboratory result relative to the current assessment. Distinguish historical laboratory findings from evidence reflecting the user's current condition. Do not treat outdated results as definitive evidence of current health. If the collection date is unknown, explicitly acknowledge the uncertainty. Laboratory data age alone is not evidence of health deterioration."""

APPROVED_WEEKLY_SHARED_LAB_RECENCY_BLOCK = """### LABORATORY RECENCY AND PREVENTIVE UPDATES

Assess the clinical recency of each relevant laboratory result using its specimen collection date, not the document upload date.

Apply the following AEGIS preventive monitoring guidelines:

- Under 4 months: interpret results according to their clinical relevance and the user's current condition.
- From 4 to under 6 months: pay increased attention to laboratory recency. Consider repeat investigations or specialist consultation if justified by symptoms, objective trends, anamnesis, or other clinical evidence.
- From 6 to 12 months: consider routine renewal of clinically relevant outdated laboratory results. If the user's condition is stable and no additional clinical concerns are identified, recommend non-urgent renewal without automatically initiating an in-person referral.
- Over 12 months: recommend routine renewal of clinically relevant outdated laboratory results and consider a preventive medical document supporting the required investigations.

These intervals are AEGIS preventive guidelines, not universal medical validity periods. Individual clinical indications take precedence over laboratory data age.

Do not increase referral urgency solely because laboratory results are old. Do not invent diseases, clinical deterioration, or specialist referral indications to justify preventive laboratory renewal.

Normal subjective wellbeing alone does not exclude clinically significant risks.

If the specimen collection date is unknown, acknowledge the uncertainty without inventing a date.

Continue the active monitoring strategy, Athena support, wearable monitoring, and subsequent medical assessments while awaiting updated laboratory results. Incorporate new results through the existing Background Lab Revision and Weekly Consilium mechanisms."""

APPROVED_P30_LAB_RECENCY_ADDENDUM = (
    "Provide the Chief Physician with evidence-based proposals for laboratory renewal, identifying the "
    "relevant outdated results, clinical justification, and appropriate urgency. When results are over "
    "12 months old, propose routine preventive documentation for clinically relevant investigations. "
    "Do not activate the referral mechanism yourself."
)

APPROVED_P31_LAB_RECENCY_ADDENDUM = """Independently determine whether routine laboratory renewal alone is sufficient or whether the available clinical evidence justifies in-person medical evaluation.

When clinically relevant laboratory results are over 12 months old and require renewal, initiate routine preventive documentation through the existing referral mechanism, even if no clinical deterioration is identified. Clearly distinguish preventive laboratory renewal from referral for suspected disease. Do not invent a specialist indication; use an appropriate primary-care consultation when medical coordination is needed.

When clinically justified concerns coexist with older laboratory results, consider activating the referral mechanism with urgency determined by the actual clinical evidence, not laboratory age.

Avoid duplicate preventive documentation when the existing active referral already covers the required investigations."""


# ==============================================================================
# DB & PAYLOAD HELPERS
# ==============================================================================

def _create_file_db(db_file: Path):
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30.0},
    )
    Base.metadata.create_all(bind=engine)
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _gemini_envelope(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": json.dumps(payload, ensure_ascii=False)}],
                    "role": "model",
                },
                "finishReason": "STOP",
            }
        ]
    }


def _seed_dated_ledger_report(
    session,
    *,
    cycle_id: str,
    sample_date: Optional[str],
    recorded_at: datetime,
    marker_key: str = "ferritin",
    value: str = "42",
    unit: str = "ng/mL",
    ref_range: str = "30 - 300",
    version: int = 1,
) -> None:
    obs = {
        "observation_id": f"obs_{cycle_id}_{marker_key}_v{version}",
        "marker_key": marker_key,
        "marker_name": marker_key.capitalize(),
        "value": value,
        "unit": unit,
        "reference_range": ref_range,
        "sample_date": sample_date,
        "recorded_at": recorded_at.isoformat(),
        "source": "ocr_confirmed",
        "event_type": "initial_baseline",
    }
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_ledger_v{version}",
            cycle_id=cycle_id,
            model="system",
            report_type=LABORATORY_LEDGER_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=version,
            content={
                "ledger_version": version,
                "active_markers": {marker_key: obs},
                "shared_labs_table": {marker_key: obs},
                "observations_history": [obs],
                "recorded_at": recorded_at.isoformat(),
            },
            created_at=recorded_at,
        )
    )


def _seed_weekly_ready_cycle(
    session,
    *,
    patient_id: str,
    cycle_id: str,
    t0: datetime,
    sample_date: Optional[str] = "2026-04-10",
    diary_summary: str = "Patient reported stable sleep, energy, and resting pulse throughout the week.",
) -> None:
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
        HealthMeasurement(
            cycle_id=cycle_id,
            measured_at=t0,
            source="watch_sensor",
            pulse=64,
            systolic=120,
            diastolic=78,
            spo2=98,
        )
    )
    _seed_dated_ledger_report(
        session,
        cycle_id=cycle_id,
        sample_date=sample_date,
        recorded_at=t0 - timedelta(hours=3),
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
                "evaluated_ledger_version": 1,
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
                "evaluated_ledger_version": 1,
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
                    "report_date": t0.strftime("%Y-%m-%d"),
                    "system_key": sys_key,
                    "has_changes": False,
                    "entries": [
                        {
                            "date": t0.strftime("%Y-%m-%d"),
                            "summary": f"Baseline summary for {sys_key}.",
                            "has_changes": False,
                        }
                    ],
                },
                created_at=t0 - timedelta(hours=2) + timedelta(seconds=idx),
            )
        )
    # Seed 1 Athena daily summary log inside the 7-day window so Athena diary carries scenario context
    session.add(
        ModelReport(
            report_id=f"rep_{cycle_id}_athena_log_d3",
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type="athena_daily_summary",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={
                "date": (t0 + timedelta(days=3)).strftime("%Y-%m-%d"),
                "summary": diary_summary,
                "logged_at": (t0 + timedelta(days=3, hours=10)).isoformat(),
            },
            created_at=t0 + timedelta(days=3, hours=10),
        )
    )
    session.commit()


def _sample_weekly_flash_dict(deputy_analysis: Optional[str] = None) -> Dict[str, Any]:
    return {
        "weekly_deputy_analysis": deputy_analysis or (
            "1. Overall assessment: Stable physiological observations.\n"
            "2. Weekly dynamics: Consistent resting HR 61-65 bpm and sleep schedule.\n"
            "3. Laboratory recency: Reviewed specimen collection date against observation window.\n"
            "4. Strategy proposal: Continue current preventive monitoring strategy."
        ),
        "user_system_reports": {
            sys_key: {
                "summary": f"Weekly everyday update for {sys_key}: observations remained steady.",
                "has_changes": sys_key == "cvs",
            }
            for sys_key in SYSTEM_KEYS
        },
    }


def _sample_weekly_pro_dict(
    *,
    updated_strategy: str = "Continue current preventive monitoring strategy for Week 2.",
    strategy_status: str = "continued",
    approved_for_publication: bool = True,
    rejection_reason: Optional[str] = None,
    corrected_user_system_reports: Optional[Dict[str, str]] = None,
    referral_decision: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "updated_weekly_strategy": updated_strategy,
        "strategy_status": strategy_status,
        "weekly_overall_report": {
            "title": "Weekly Health Summary",
            "summary": "Overall weekly observations remained consistent with ongoing monitoring.",
            "highlights": ["Resting pulse remained steady", "Sleep routine stayed regular"],
        },
        "flash_quality_review": {
            "approved_for_publication": approved_for_publication,
            "rejection_reason": rejection_reason,
            "corrected_user_system_reports": corrected_user_system_reports or {},
        },
    }
    if referral_decision is not None:
        data["referral_decision"] = referral_decision
    return data


def _extract_contents_text(http_body: Dict[str, Any]) -> str:
    return "\n".join(
        part.get("text", "")
        for part in http_body["contents"][0]["parts"]
        if isinstance(part, dict)
    )


def _extract_system_instruction_text(http_body: Dict[str, Any]) -> str:
    sys_inst = http_body.get("systemInstruction") or {}
    return "\n".join(
        part.get("text", "")
        for part in sys_inst.get("parts", [])
        if isinstance(part, dict)
    )


# ==============================================================================
# 1-3. VERBATIM PROMPT COMPLIANCE, TRUST BOUNDARY & RUNTIME BUDGET CONSTANTS
# ==============================================================================

def test_p31_01_verbatim_lab_freshness_in_p06_p07_and_legacy_untouched():
    # P-06 and P-07 system prompts contain the exact verbatim LABORATORY DATA RECENCY block
    assert APPROVED_PRIMARY_LAB_RECENCY_BLOCK in PRIMARY_DEPUTY_SYSTEM_PROMPT
    assert APPROVED_PRIMARY_LAB_RECENCY_BLOCK in PRIMARY_CHIEF_SYSTEM_PROMPT

    # Trusted systemInstruction remains isolated from dynamic contents
    p06_sys, p06_user = build_primary_deputy_prompt_parts("DYNAMIC_LAB_SAMPLE_DATE_2025_05_01")
    assert APPROVED_PRIMARY_LAB_RECENCY_BLOCK in p06_sys
    assert "DYNAMIC_LAB_SAMPLE_DATE_2025_05_01" not in p06_sys
    assert "DYNAMIC_LAB_SAMPLE_DATE_2025_05_01" in p06_user

    p07_sys, p07_user = build_primary_chief_prompt_parts("DYNAMIC_CHIEF_CONTEXT_2025_05_01")
    assert APPROVED_PRIMARY_LAB_RECENCY_BLOCK in p07_sys
    assert "DYNAMIC_CHIEF_CONTEXT_2025_05_01" not in p07_sys
    assert "DYNAMIC_CHIEF_CONTEXT_2025_05_01" in p07_user

    # Legacy builders untouched
    legacy_flash = build_flash_master_prompt("LEGACY_CTX")
    legacy_pro = build_pro_master_prompt("LEGACY_CTX")
    assert "### LABORATORY DATA RECENCY" not in legacy_flash
    assert "### LABORATORY DATA RECENCY" not in legacy_pro


def test_p31_02_verbatim_p30_and_p31_prompts_and_json_contract():
    # P-30 contains shared block + P-30 proposal addendum, and NOT P-31 referral decision paragraph
    p30 = build_weekly_flash_prompt(
        initial_context="INIT_CTX_TOKEN",
        athena_diary="DIARY_TOKEN",
        lab_revision_context="LAB_REV_TOKEN",
    )
    assert APPROVED_WEEKLY_SHARED_LAB_RECENCY_BLOCK in p30
    assert APPROVED_P30_LAB_RECENCY_ADDENDUM in p30
    assert APPROVED_P31_LAB_RECENCY_ADDENDUM not in p30
    assert "INIT_CTX_TOKEN" in p30
    assert "DIARY_TOKEN" in p30
    assert "PARALLEL LAB REVISION INPUT & LABORATORY STATUS:\nLAB_REV_TOKEN" in p30

    # P-31 contains all 7 approved sections, shared block + P-31 addendum, and all 5 dynamic components
    draft_reports_json = json.dumps(
        {k: {"summary": f"Draft {k}", "has_changes": False} for k in SYSTEM_KEYS}
    )
    p31_with_lab = build_weekly_pro_prompt(
        flash_analysis="DEPUTY_ANALYSIS_HANDOFF_TOKEN",
        athena_diary="ATHENA_DIARY_HANDOFF_TOKEN",
        previous_strategy_context="PREV_STRATEGY_HANDOFF_TOKEN",
        draft_weekly_system_reports_json=draft_reports_json,
        lab_revision_context="LAB_REV_HANDOFF_TOKEN",
    )
    p31_no_lab = build_weekly_pro_prompt(
        flash_analysis="DEPUTY_ANALYSIS_HANDOFF_TOKEN",
        athena_diary="ATHENA_DIARY_HANDOFF_TOKEN",
        previous_strategy_context="PREV_STRATEGY_HANDOFF_TOKEN",
        draft_weekly_system_reports_json=draft_reports_json,
        lab_revision_context=None,
    )

    assert "PARALLEL LAB REVISION INPUT & LABORATORY STATUS:\nLAB_REV_HANDOFF_TOKEN" in p31_with_lab
    assert "PARALLEL LAB REVISION INPUT & LABORATORY STATUS:" not in p31_no_lab
    assert "DEPUTY_ANALYSIS_HANDOFF_TOKEN" in p31_with_lab
    assert "ATHENA_DIARY_HANDOFF_TOKEN" in p31_with_lab
    assert "PREV_STRATEGY_HANDOFF_TOKEN" in p31_with_lab
    assert draft_reports_json in p31_with_lab

    expected_p31_fragments = [
        "### 1. ROLE AND PURPOSE",
        "You are the Chief Physician of the AEGIS expert medical system.",
        "AEGIS is not a hospital but a personal health monitoring and preventive support system.",
        "Normal physiological functioning, stable health status, and the absence of clinically significant changes are valid analytical outcomes.",
        "### 2. AVAILABLE CLINICAL CONTEXT",
        "PREVIOUS ACTIVE STRATEGY AND CLINICAL CONTEXT:",
        "WEEKLY DEPUTY ANALYSIS:",
        "ATHENA'S WEEKLY DIARY AND OBSERVATIONS:",
        "DRAFT EIGHT WEEKLY ATLAS SYSTEM REPORTS:",
        "### 3. INDEPENDENT CLINICAL ASSESSMENT",
        "Distinguish source evidence, subjective statements, wearable estimates, previous AI interpretations, and your own conclusions. Do not treat AI-generated findings as established medical facts.",
        "Independently accept, modify, or reject clinically significant proposals from the Deputy Chief Physician.",
        "Background Lab Revision findings are advisory and do not replace your independent assessment. Evaluate unreviewed laboratory markers directly from the supplied ledger, without extending previous conclusions to newly available results.",
        "Distinguish data corrections from actual longitudinal laboratory changes.",
        APPROVED_WEEKLY_SHARED_LAB_RECENCY_BLOCK,
        APPROVED_P31_LAB_RECENCY_ADDENDUM,
        "### 4. ACTIVE MONITORING STRATEGY AND ATHENA PRIORITIES",
        "Use `strategy_status: continued` when no clinically justified changes are necessary, and `strategy_status: updated` when meaningful changes are required.",
        "Athena must follow the approved Chief Physician strategy. Previous AI findings and unapproved Deputy proposals are clinical context, not independent operational instructions.",
        "Preserve the daily limit of three clarifying questions and one targeted routine question during Daily Pulse. These are maximum limits, not mandatory daily targets.",
        "Do not modify established Goal Progression, emergency rules, monitoring thresholds, or conversational mechanisms.",
        "### 5. MEDICAL REFERRAL DECISION",
        "Only you, as Chief Physician of the Weekly Consilium, may approve the structured `referral_decision` that activates the existing medical document mechanism.",
        "When referral is not indicated, return `recommended: false`, `urgency: none`, and empty remaining fields.",
        "Acute potentially life-threatening conditions require immediate emergency care, not routine or priority weekly referral.",
        "### 6. USER-FACING WEEKLY REPORT AND ATLAS QUALITY GATE",
        "Generate a separate, clear, supportive, individualized `weekly_overall_report` for the user's Vault, containing `title`, `summary`, and `highlights`.",
        "Correct inaccurate summaries, unverified diagnoses, false guarantees of unchanged health, unsupported trends, and disclosure of unapproved clinical proposals through `corrected_user_system_reports`.",
        "Use only the existing eight system keys and string-valued corrections.",
        "### 7. MANDATORY JSON RESPONSE FORMAT",
        "Strictly comply with the existing JSON contract. Never use unescaped double quotes inside string values; use guillemets or single quotes instead.",
        "The illustrated values are examples of the response format only. Determine actual values individually from the available evidence and clinical assessment.",
    ]
    for fragment in expected_p31_fragments:
        assert fragment in p31_with_lab, f"Missing approved P-31 fragment: {fragment}"
    assert APPROVED_P30_LAB_RECENCY_ADDENDUM not in p31_with_lab

    # Section 7 JSON example parses cleanly into WeeklyProMasterOutput
    json_block = (
        p31_with_lab.split(
            "Strictly comply with the existing JSON contract. Never use unescaped double quotes inside string values; use guillemets or single quotes instead.\n\n",
            1,
        )[1]
        .split("\n\nThe illustrated values are examples", 1)[0]
        .strip()
    )
    parsed = json.loads(json_block)
    validated = WeeklyProMasterOutput.model_validate(parsed)
    assert validated.strategy_status == "continued"
    assert validated.flash_quality_review.approved_for_publication is True
    assert validated.referral_decision is not None
    assert validated.referral_decision.recommended is False
    assert validated.referral_decision.urgency == "none"


def test_p31_03_runtime_token_budgets_routing_and_gateway_default():
    assert PRIMARY_DEPUTY_MAX_OUTPUT_TOKENS == 65536
    assert PRIMARY_CHIEF_MAX_OUTPUT_TOKENS == 32768
    assert WEEKLY_DEPUTY_MAX_OUTPUT_TOKENS == 65536
    assert WEEKLY_CHIEF_MAX_OUTPUT_TOKENS == 32768

    sig = inspect.signature(GeminiGateway.generate_structured)
    assert sig.parameters["max_output_tokens"].default == 16384

    gw = GeminiGateway(api_key="dummy-routing-key")
    assert gw.resolve_clinical_routing(
        GeminiModelRole.FLASH, schema_name="FlashMasterOutput", stage="primary_consilium_deputy"
    ) == (GeminiClinicalTask.PRIMARY_DEPUTY, "gemini-4-neon", "high")
    assert gw.resolve_clinical_routing(
        GeminiModelRole.PRO, schema_name="ProMasterOutput", stage="primary_consilium_chief"
    ) == (GeminiClinicalTask.PRIMARY_CHIEF, "gemini-4-argon", "high")
    assert gw.resolve_clinical_routing(
        GeminiModelRole.FLASH, schema_name="WeeklyFlashMasterOutput", stage="weekly_consilium_deputy"
    ) == (GeminiClinicalTask.WEEKLY_DEPUTY, "gemini-4-neon", "high")
    assert gw.resolve_clinical_routing(
        GeminiModelRole.PRO, schema_name="WeeklyProMasterOutput", stage="weekly_consilium_chief"
    ) == (GeminiClinicalTask.WEEKLY_CHIEF, "gemini-4-argon", "high")


# ==============================================================================
# 4. END-TO-END HTTP RUNTIME + DATE AVAILABILITY ACROSS P-06, P-07, P-30, P-31
# ==============================================================================

@pytest.mark.anyio
async def test_p31_04_primary_and_weekly_http_runtime_and_date_availability(tmp_path: Path):
    """
    Confirms actual HTTP runtime parameters and incoming date availability
    (specimen sample_date + server reference date) for all 4 prompts:
    - P-06 (Primary Deputy): Neon HIGH / 65536 / systemInstruction isolated / sample_date + assessment_date
    - P-07 (Primary Chief):  Argon HIGH / 32768 / systemInstruction isolated / sample_date + assessment_date
    - P-30 (Weekly Deputy):  Neon HIGH / 65536 / sample_date + observation_window_end_date
    - P-31 (Weekly Chief):   Argon HIGH / 32768 / sample_date + observation_window_end_date + P-30 handoff
    """
    db_file = tmp_path / "p31_all4_runtime.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    primary_http: List[Dict[str, Any]] = []
    weekly_http: List[Dict[str, Any]] = []

    def primary_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        idx = len(primary_http)
        primary_http.append({"url": str(request.url), "body": body})
        text = _extract_contents_text(body)
        if idx < 8:
            key = SYSTEM_KEYS[idx]
            for k in SYSTEM_KEYS:
                if f'"system_key": "{k}"' in text:
                    key = k
                    break
            return httpx.Response(200, json=_gemini_envelope(_sample_system_agent_output(key)))
        if idx == 8:
            return httpx.Response(200, json=_gemini_envelope(_sample_flash_output()))
        return httpx.Response(200, json=_gemini_envelope(_sample_pro_output()))

    def weekly_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        weekly_http.append({"url": str(request.url), "body": body})
        text = _extract_contents_text(body)
        if "You are the Chief Physician of the AEGIS expert medical system." in text:
            return httpx.Response(200, json=_gemini_envelope(_sample_weekly_pro_dict()))
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _sample_weekly_flash_dict(
                    deputy_analysis="P30_PROPOSAL_MARKER: Consider planned ferritin renewal next cycle."
                )
            ),
        )

    primary_gw = GeminiGateway(api_key="dummy-primary", transport=httpx.MockTransport(primary_handler))
    weekly_gw = GeminiGateway(api_key="dummy-weekly", transport=httpx.MockTransport(weekly_handler))

    with SessionFactory() as session:
        session.add(Patient(patient_id="pat_all4", status="active", created_at=t0 - timedelta(days=2)))
        session.add(
            MedicalCycle(
                cycle_id="cyc_all4",
                patient_id="pat_all4",
                status="active",
                created_at=t0 - timedelta(days=1),
            )
        )
        session.add(
            HealthMeasurement(
                cycle_id="cyc_all4",
                measured_at=t0 - timedelta(hours=1),
                source="watch_sensor",
                pulse=63,
                systolic=121,
                diastolic=77,
                spo2=98,
            )
        )
        session.commit()

        p_svc = PrimaryConsiliumService(db=session, gateway=primary_gw, now_provider=lambda: t0)
        p_svc.save_preparatory_anamnesis_result(
            cycle_id="cyc_all4",
            anamnesis_output=_sample_anamnesis_output(),
        )
        _seed_dated_ledger_report(
            session,
            cycle_id="cyc_all4",
            sample_date="2026-04-10",
            recorded_at=t0 - timedelta(hours=2),
        )
        p_svc.save_preparatory_ecg_summary(
            cycle_id="cyc_all4",
            ecg_summary="Sinus rhythm, HR 63 bpm, no acute ST-T abnormalities.",
        )
        session.commit()

        await p_svc.run_primary_consilium(cycle_id="cyc_all4", report_date="2026-11-01")
        assert len(primary_http) == 10  # 8 specialists + P-06 + P-07

        # Verify P-06 (index 8)
        p06_req = primary_http[8]
        assert "gemini-4-neon" in p06_req["url"]
        p06_cfg = p06_req["body"]["generationConfig"]
        assert p06_cfg["maxOutputTokens"] == 65536
        assert p06_cfg["responseMimeType"] == "application/json"
        assert p06_cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
        assert "temperature" not in p06_cfg
        p06_sys = _extract_system_instruction_text(p06_req["body"])
        p06_usr = _extract_contents_text(p06_req["body"])
        assert APPROVED_PRIMARY_LAB_RECENCY_BLOCK in p06_sys
        assert "2026-04-10" not in p06_sys
        assert '"sample_date": "2026-04-10"' in p06_usr
        assert '"assessment_date": "2026-11-01"' in p06_usr

        # Verify P-07 (index 9)
        p07_req = primary_http[9]
        assert "gemini-4-argon" in p07_req["url"]
        p07_cfg = p07_req["body"]["generationConfig"]
        assert p07_cfg["maxOutputTokens"] == 32768
        assert p07_cfg["responseMimeType"] == "application/json"
        assert p07_cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
        assert "temperature" not in p07_cfg
        p07_sys = _extract_system_instruction_text(p07_req["body"])
        p07_usr = _extract_contents_text(p07_req["body"])
        assert APPROVED_PRIMARY_LAB_RECENCY_BLOCK in p07_sys
        assert "2026-04-10" not in p07_sys
        assert '"sample_date": "2026-04-10"' in p07_usr
        assert '"assessment_date": "2026-11-01"' in p07_usr

        # Run Weekly Consilium on Day 7 (2026-11-08)
        w_svc = WeeklyConsiliumService(
            db=session,
            gateway=weekly_gw,
            now_provider=lambda: t0 + timedelta(days=7, minutes=5),
        )
        w_svc.record_schedule_anchor(cycle_id="cyc_all4", anchor_dt=t0, source="primary_consilium_init", commit=True)
        await w_svc.run_weekly_consilium(
            cycle_id="cyc_all4",
            sprint_id="sprint_cyc_all4_w1",
            report_date="2026-11-08",
        )
        assert len(weekly_http) == 2

        # Verify P-30 (index 0)
        p30_req = weekly_http[0]
        assert "gemini-4-neon" in p30_req["url"]
        p30_cfg = p30_req["body"]["generationConfig"]
        assert p30_cfg["maxOutputTokens"] == 65536
        assert p30_cfg["responseMimeType"] == "application/json"
        assert p30_cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
        assert "temperature" not in p30_cfg
        p30_txt = _extract_contents_text(p30_req["body"])
        assert APPROVED_WEEKLY_SHARED_LAB_RECENCY_BLOCK in p30_txt
        assert APPROVED_P30_LAB_RECENCY_ADDENDUM in p30_txt
        assert '"sample_date": "2026-04-10"' in p30_txt
        assert '"observation_window_end_date": "2026-11-08"' in p30_txt
        assert '"observation_window_end_utc":' in p30_txt

        # Verify P-31 (index 1)
        p31_req = weekly_http[1]
        assert "gemini-4-argon" in p31_req["url"]
        p31_cfg = p31_req["body"]["generationConfig"]
        assert p31_cfg["maxOutputTokens"] == 32768
        assert p31_cfg["responseMimeType"] == "application/json"
        assert p31_cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
        assert "temperature" not in p31_cfg
        p31_txt = _extract_contents_text(p31_req["body"])
        assert APPROVED_WEEKLY_SHARED_LAB_RECENCY_BLOCK in p31_txt
        assert APPROVED_P31_LAB_RECENCY_ADDENDUM in p31_txt
        assert "P30_PROPOSAL_MARKER: Consider planned ferritin renewal next cycle." in p31_txt
        assert '"sample_date": "2026-04-10"' in p31_txt
        assert '"observation_window_end_date": "2026-11-08"' in p31_txt
        assert '"observation_window_end_utc":' in p31_txt
    engine.dispose()


# ==============================================================================
# 5. QUALITY GATE (CORRECTIONS & REJECTION) + ATHENA STRATEGY PERSISTENCE
# ==============================================================================

@pytest.mark.anyio
async def test_p31_05_quality_gate_corrections_rejection_and_athena_strategy_persistence(tmp_path: Path):
    db_file = tmp_path / "p31_quality_gate.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)

    # 5A. Approved with deterministic Chief correction to cvs report + approved Athena strategy persisted
    def handler_corrected(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = _extract_contents_text(body)
        if "You are the Chief Physician of the AEGIS expert medical system." in text:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    _sample_weekly_pro_dict(
                        updated_strategy="APPROVED_WEEK2_STRATEGY: Maintain calm preventive sleep and pulse observation.",
                        strategy_status="updated",
                        approved_for_publication=True,
                        corrected_user_system_reports={
                            "cvs": "CHIEF_CORRECTED_CVS: Everyday heart rate observations remained steady this week."
                        },
                    )
                ),
            )
        return httpx.Response(200, json=_gemini_envelope(_sample_weekly_flash_dict()))

    gw_ok = GeminiGateway(api_key="dummy-qg-ok", transport=httpx.MockTransport(handler_corrected))
    with SessionFactory() as session:
        _seed_weekly_ready_cycle(session, patient_id="pat_qg1", cycle_id="cyc_qg1", t0=t0)
        svc = WeeklyConsiliumService(db=session, gateway=gw_ok, now_provider=lambda: t0 + timedelta(days=7, minutes=5))
        resp = await svc.run_weekly_consilium(
            cycle_id="cyc_qg1",
            sprint_id="sprint_qg1_w1",
            report_date="2026-11-08",
        )
        assert "CHIEF_CORRECTED_CVS" in resp.system_reports["cvs"].content.summary

        strategy_row = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_qg1",
                ModelReport.report_type == ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
            )
            .order_by(ModelReport.version.desc())
            .first()
        )
        assert strategy_row is not None
        assert strategy_row.privacy_level == PrivacyLevel.SERVER_ONLY.value
        assert "APPROVED_WEEK2_STRATEGY" in str(strategy_row.content)
        assert strategy_row.content.get("strategy_status") == "updated"

    # 5B. Rejected by Quality Gate -> publication aborted, no active strategy overwrite
    def handler_rejected(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = _extract_contents_text(body)
        if "You are the Chief Physician of the AEGIS expert medical system." in text:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    _sample_weekly_pro_dict(
                        updated_strategy="SHOULD_NOT_BE_PERSISTED",
                        approved_for_publication=False,
                        rejection_reason="Draft contained unsubstantiated diagnostic speculation.",
                    )
                ),
            )
        return httpx.Response(200, json=_gemini_envelope(_sample_weekly_flash_dict()))

    gw_rej = GeminiGateway(api_key="dummy-qg-rej", transport=httpx.MockTransport(handler_rejected))
    with SessionFactory() as session:
        _seed_weekly_ready_cycle(session, patient_id="pat_qg2", cycle_id="cyc_qg2", t0=t0)
        svc = WeeklyConsiliumService(db=session, gateway=gw_rej, now_provider=lambda: t0 + timedelta(days=7, minutes=5))
        with pytest.raises(ConsiliumQualityRejectionError):
            await svc.run_weekly_consilium(
                cycle_id="cyc_qg2",
                sprint_id="sprint_qg2_w1",
                report_date="2026-11-08",
            )
        strategy_rows = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_qg2",
                ModelReport.report_type == ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
            )
            .all()
        )
        assert len(strategy_rows) == 0
    engine.dispose()


# ==============================================================================
# 6-12. SEVEN TARGETED MOCK SCENARIOS (CONTRACTS, PROMPTS & ROUTING)
# ==============================================================================

async def _run_single_weekly_scenario(
    tmp_path: Path,
    *,
    scenario_tag: str,
    sample_date: Optional[str],
    diary_summary: str,
    p30_analysis: str,
    p31_payload: Dict[str, Any],
) -> Dict[str, Any]:
    db_file = tmp_path / f"{scenario_tag}.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "body": body})
        text = _extract_contents_text(body)
        if "You are the Chief Physician of the AEGIS expert medical system." in text:
            return httpx.Response(200, json=_gemini_envelope(p31_payload))
        return httpx.Response(200, json=_gemini_envelope(_sample_weekly_flash_dict(p30_analysis)))

    gw = GeminiGateway(api_key=f"dummy-{scenario_tag}", transport=httpx.MockTransport(handler))
    with SessionFactory() as session:
        cycle_id = f"cyc_{scenario_tag}"
        _seed_weekly_ready_cycle(
            session,
            patient_id=f"pat_{scenario_tag}",
            cycle_id=cycle_id,
            t0=t0,
            sample_date=sample_date,
            diary_summary=diary_summary,
        )
        svc = WeeklyConsiliumService(
            db=session,
            gateway=gw,
            now_provider=lambda: t0 + timedelta(days=7, minutes=5),
        )
        resp = await svc.run_weekly_consilium(
            cycle_id=cycle_id,
            sprint_id=f"sprint_{scenario_tag}_w1",
            report_date="2026-11-08",
        )
        ref_state = svc.get_referral_lifecycle_state(cycle_id)
        needs_doc = svc.needs_referral_document_generation(cycle_id)
        strategy_row = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
            )
            .order_by(ModelReport.version.desc())
            .first()
        )
        chief_internal = (
            session.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == WEEKLY_CHIEF_INTERNAL_REPORT_TYPE,
            )
            .order_by(ModelReport.version.desc())
            .first()
        )
        result = {
            "resp": resp,
            "captured": captured,
            "p30_text": _extract_contents_text(captured[0]["body"]),
            "p31_text": _extract_contents_text(captured[1]["body"]),
            "ref_state": ref_state,
            "needs_doc": needs_doc,
            "strategy_content": dict(strategy_row.content) if strategy_row else None,
            "chief_internal_content": dict(chief_internal.content) if chief_internal else None,
        }
    engine.dispose()
    return result


@pytest.mark.anyio
async def test_p31_scenario_1_labs_5_months_old_stable_no_referral(tmp_path: Path):
    """Scenario 1 (mock contract/routing): 5-month-old labs + stable observations -> recommended=false, no referral."""
    out = await _run_single_weekly_scenario(
        tmp_path,
        scenario_tag="scen1_5m_stable",
        sample_date="2026-06-08",  # 5 months before 2026-11-08
        diary_summary="Stable energy, restful sleep, resting HR 62 bpm, no symptoms.",
        p30_analysis="Labs from 2026-06-08 (~5 months old) are moderately recent; observations stable; no routine update needed.",
        p31_payload=_sample_weekly_pro_dict(
            updated_strategy="Continue current preventive monitoring; 5-month-old baseline labs remain acceptable.",
            strategy_status="continued",
            referral_decision={
                "recommended": False,
                "urgency": "none",
                "target_specialties": [],
                "clinical_reason_for_referral": "",
                "observed_syndromes_or_trends": [],
                "recommended_workup_for_doctor_discussion": [],
            },
        ),
    )
    assert '"sample_date": "2026-06-08"' in out["p30_text"]
    assert '"sample_date": "2026-06-08"' in out["p31_text"]
    assert '"observation_window_end_date": "2026-11-08"' in out["p31_text"]
    assert out["ref_state"] is None
    assert out["needs_doc"] is False
    assert out["strategy_content"] is not None
    assert out["strategy_content"]["strategy_status"] == "continued"


@pytest.mark.anyio
async def test_p31_scenario_2_labs_8_months_old_planned_non_urgent_no_mandatory_referral(tmp_path: Path):
    """Scenario 2 (mock contract/routing): 8-month-old labs -> planned renewal discussed, no mandatory referral."""
    out = await _run_single_weekly_scenario(
        tmp_path,
        scenario_tag="scen2_8m_planned",
        sample_date="2026-03-08",  # 8 months before 2026-11-08
        diary_summary="Overall stable week with occasional mild afternoon tiredness.",
        p30_analysis="P30_8M_PROPOSAL: Labs from 2026-03-08 (8 months old) are aging; consider planned non-urgent update without mandatory referral.",
        p31_payload=_sample_weekly_pro_dict(
            updated_strategy="Continue preventive monitoring; note planned non-urgent laboratory check-in over coming months.",
            strategy_status="continued",
            referral_decision={
                "recommended": False,
                "urgency": "none",
                "target_specialties": [],
                "clinical_reason_for_referral": "",
                "observed_syndromes_or_trends": [],
                "recommended_workup_for_doctor_discussion": [],
            },
        ),
    )
    assert '"sample_date": "2026-03-08"' in out["p30_text"]
    assert '"sample_date": "2026-03-08"' in out["p31_text"]
    assert "P30_8M_PROPOSAL" in out["p31_text"]
    assert out["ref_state"] is None
    assert out["needs_doc"] is False
    assert out["strategy_content"] is not None


@pytest.mark.anyio
async def test_p31_scenario_3_labs_over_12_months_old_routine_preventive_referral_and_continuity(tmp_path: Path):
    """Scenario 3 (mock contract/routing): >12-month-old labs -> routine preventive referral triggered & monitoring continues."""
    out = await _run_single_weekly_scenario(
        tmp_path,
        scenario_tag="scen3_14m_routine_ref",
        sample_date="2025-09-01",  # >14 months before 2026-11-08
        diary_summary="Asymptomatic week with steady sleep and activity.",
        p30_analysis="P30_14M_PROPOSAL: Baseline labs from 2025-09-01 (>12 months old); propose routine preventive update.",
        p31_payload=_sample_weekly_pro_dict(
            updated_strategy="Continue normal preventive monitoring of sleep and resting HR while awaiting updated routine baseline labs.",
            strategy_status="continued",
            referral_decision={
                "recommended": True,
                "urgency": "routine",
                "target_specialties": ["General Practitioner"],
                "clinical_reason_for_referral": "Existing laboratory baseline is over 12 months old; routine preventive update advised.",
                "observed_syndromes_or_trends": ["Outdated baseline laboratory panel (>12 months)"],
                "recommended_workup_for_doctor_discussion": ["CBC", "Ferritin", "Basic metabolic panel"],
            },
        ),
    )
    assert '"sample_date": "2025-09-01"' in out["p30_text"]
    assert '"sample_date": "2025-09-01"' in out["p31_text"]
    assert "P30_14M_PROPOSAL" in out["p31_text"]

    # Existing referral lifecycle triggered with routine urgency
    assert out["ref_state"] is not None
    assert out["ref_state"]["status"] == "generating_document"
    assert out["ref_state"]["urgency"] == "routine"
    assert out["ref_state"]["target_specialties"] == ["General Practitioner"]
    assert out["needs_doc"] is True

    # Sprint completes and ongoing monitoring strategy continues normally
    assert set(out["resp"].system_reports.keys()) == set(SYSTEM_KEYS)
    assert out["strategy_content"] is not None
    assert "Continue normal preventive monitoring" in str(out["strategy_content"])


@pytest.mark.anyio
async def test_p31_scenario_4_older_labs_with_deterioration_priority_referral(tmp_path: Path):
    """Scenario 4 (mock contract/routing): Older labs + substantiated deterioration -> priority referral triggered."""
    out = await _run_single_weekly_scenario(
        tmp_path,
        scenario_tag="scen4_old_deterioration",
        sample_date="2025-10-01",  # >13 months before 2026-11-08
        diary_summary="Progressive exertional dyspnea, persistent resting HR elevation +14 bpm, and worsening fatigue over 5 days.",
        p30_analysis="Labs from 2025-10-01 are outdated and weekly observations show clinically substantiated deterioration; propose priority specialist assessment.",
        p31_payload=_sample_weekly_pro_dict(
            updated_strategy="Intensify symptom and resting pulse monitoring while prioritizing clinician evaluation.",
            strategy_status="updated",
            referral_decision={
                "recommended": True,
                "urgency": "priority",
                "target_specialties": ["Cardiologist", "General Practitioner"],
                "clinical_reason_for_referral": "Substantiated weekly deterioration with exertional dyspnea and elevated resting HR alongside outdated labs.",
                "observed_syndromes_or_trends": ["Progressive exertional dyspnea", "Sustained resting HR rise"],
                "recommended_workup_for_doctor_discussion": ["12-lead ECG", "CBC", "Ferritin", "TSH", "BNP"],
            },
        ),
    )
    assert '"sample_date": "2025-10-01"' in out["p31_text"]
    assert out["ref_state"] is not None
    assert out["ref_state"]["urgency"] == "priority"
    assert out["ref_state"]["target_specialties"] == ["Cardiologist", "General Practitioner"]
    assert out["needs_doc"] is True
    assert out["strategy_content"]["strategy_status"] == "updated"


@pytest.mark.anyio
async def test_p31_scenario_5_fresh_labs_under_4_months_with_significant_risks_evidence_driven_referral(tmp_path: Path):
    """Scenario 5 (mock contract/routing): Fresh labs (<4m) + significant clinical risks -> evidence-driven referral."""
    out = await _run_single_weekly_scenario(
        tmp_path,
        scenario_tag="scen5_fresh_risk",
        sample_date="2026-10-01",  # ~1.2 months (<4 months) before 2026-11-08
        diary_summary="Recurrent unexplained presyncopal episodes and nocturnal palpitations despite fresh baseline labs.",
        p30_analysis="Baseline labs from 2026-10-01 are fresh (<4 months), but new presyncopal symptoms warrant prioritized cardiological review.",
        p31_payload=_sample_weekly_pro_dict(
            updated_strategy="Maintain close symptom logging and prioritize cardiologist consultation based on new clinical findings.",
            strategy_status="updated",
            referral_decision={
                "recommended": True,
                "urgency": "priority",
                "target_specialties": ["Cardiologist"],
                "clinical_reason_for_referral": "New recurrent presyncopal episodes and palpitations require timely evaluation regardless of recent lab date.",
                "observed_syndromes_or_trends": ["Recurrent presyncope", "Nocturnal palpitations"],
                "recommended_workup_for_doctor_discussion": ["Holter ECG", "Electrolytes"],
            },
        ),
    )
    assert '"sample_date": "2026-10-01"' in out["p30_text"]
    assert '"sample_date": "2026-10-01"' in out["p31_text"]
    assert out["ref_state"] is not None
    assert out["ref_state"]["urgency"] == "priority"
    assert out["ref_state"]["target_specialties"] == ["Cardiologist"]
    assert out["needs_doc"] is True


@pytest.mark.anyio
async def test_p31_scenario_6_unknown_specimen_collection_date_preserved_without_invention(tmp_path: Path):
    """Scenario 6 (mock contract/routing): Unknown specimen collection date -> sample_date stays null, no date invented."""
    out = await _run_single_weekly_scenario(
        tmp_path,
        scenario_tag="scen6_unknown_date",
        sample_date=None,
        diary_summary="Stable week; prior lab printout lacked a specimen collection date.",
        p30_analysis="Specimen collection date is unknown; uncertainty explicitly acknowledged without inventing a date.",
        p31_payload=_sample_weekly_pro_dict(
            updated_strategy="Continue routine preventive monitoring; acknowledge unknown laboratory collection date and clarify date when convenient.",
            strategy_status="continued",
            referral_decision={
                "recommended": False,
                "urgency": "none",
                "target_specialties": [],
                "clinical_reason_for_referral": "",
                "observed_syndromes_or_trends": [],
                "recommended_workup_for_doctor_discussion": [],
            },
        ),
    )
    # sample_date must remain JSON null in both P-30 and P-31 payloads (never fabricated)
    assert '"sample_date": null' in out["p30_text"]
    assert '"sample_date": null' in out["p31_text"]
    assert '"observation_window_end_date": "2026-11-08"' in out["p31_text"]
    assert "If the specimen collection date is unknown, acknowledge the uncertainty without inventing a date." in out["p30_text"]
    assert "If the specimen collection date is unknown, acknowledge the uncertainty without inventing a date." in out["p31_text"]
    assert out["ref_state"] is None
    assert out["needs_doc"] is False


@pytest.mark.anyio
async def test_p31_scenario_7_existing_active_referral_deduplication_no_duplicate_creation(tmp_path: Path):
    """
    Scenario 7 (mock contract/routing): Existing active referral already covers the same recommendations ->
    (A) P-31 avoids duplicate recommendation (recommended=false): existing active referral preserved untouched.
    (B) Even if a subsequent sprint repeats the identical recommended=true decision: existing Backend
        deduplication preserves referral_id & document_report_id without scheduling duplicate regeneration.
    """
    db_file = tmp_path / "scen7_dedup.db"
    engine, SessionFactory = _create_file_db(db_file)
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)

    base_referral = {
        "recommended": True,
        "urgency": "routine",
        "target_specialties": ["General Practitioner"],
        "clinical_reason_for_referral": "Existing laboratory baseline is over 12 months old; routine preventive update advised.",
        "observed_syndromes_or_trends": ["Outdated baseline laboratory panel (>12 months)"],
        "recommended_workup_for_doctor_discussion": ["CBC", "Ferritin"],
    }

    current_pro_response: Dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = _extract_contents_text(body)
        if "You are the Chief Physician of the AEGIS expert medical system." in text:
            return httpx.Response(200, json=_gemini_envelope(current_pro_response))
        return httpx.Response(200, json=_gemini_envelope(_sample_weekly_flash_dict()))

    gw = GeminiGateway(api_key="dummy-scen7", transport=httpx.MockTransport(handler))
    with SessionFactory() as session:
        cycle_id = "cyc_scen7"
        _seed_weekly_ready_cycle(
            session,
            patient_id="pat_scen7",
            cycle_id=cycle_id,
            t0=t0,
            sample_date="2025-09-01",
        )

        # Sprint 1: Initial routine preventive referral triggered
        current_pro_response.clear()
        current_pro_response.update(_sample_weekly_pro_dict(referral_decision=base_referral))
        svc_w1 = WeeklyConsiliumService(
            db=session, gateway=gw, now_provider=lambda: t0 + timedelta(days=7, minutes=5)
        )
        await svc_w1.run_weekly_consilium(
            cycle_id=cycle_id,
            sprint_id="sprint_scen7_w1",
            report_date="2026-11-08",
        )
        state_w1 = svc_w1.get_referral_lifecycle_state(cycle_id)
        assert state_w1 is not None
        orig_referral_id = state_w1["referral_id"]
        assert svc_w1.needs_referral_document_generation(cycle_id) is True

        # Simulate verified CLIENT_FACING referral document already ready in Vault for Sprint 1
        doc_row = ModelReport(
            report_id="rep_scen7_referral_doc_v1",
            cycle_id=cycle_id,
            sprint_id="sprint_scen7_w1",
            model="gemini-4-argon",
            report_type=REFERRAL_DOCTOR_DOCUMENT_REPORT_TYPE,
            privacy_level=PrivacyLevel.CLIENT_FACING.value,
            version=1,
            content={"title": "Routine Preventive Laboratory Referral", "summary": "CBC and Ferritin update."},
            created_at=t0 + timedelta(days=7, minutes=10),
        )
        session.add(doc_row)
        ready_state = dict(state_w1)
        ready_state.update(
            {
                "status": "document_ready",
                "document_report_id": doc_row.report_id,
                "document_ready_at_utc": (t0 + timedelta(days=7, minutes=10)).isoformat(),
                "generated_for_sprint_id": "sprint_scen7_w1",
                "pending_document_sprint_id": None,
                "document_history_report_ids": [doc_row.report_id],
                "document_generation_state": "ready",
            }
        )
        session.add(
            ModelReport(
                report_id="rep_scen7_ref_lifecycle_v2",
                cycle_id=cycle_id,
                sprint_id="sprint_scen7_w1",
                model="gemini-4-argon",
                report_type=REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=2,
                content=ready_state,
                created_at=t0 + timedelta(days=7, minutes=10),
            )
        )
        session.commit()
        assert svc_w1.needs_referral_document_generation(cycle_id) is False

        # Sub-case A (Sprint 2): P-31 sets recommended=false to avoid duplicate referral
        current_pro_response.clear()
        current_pro_response.update(
            _sample_weekly_pro_dict(
                referral_decision={
                    "recommended": False,
                    "urgency": "none",
                    "target_specialties": [],
                    "clinical_reason_for_referral": "",
                    "observed_syndromes_or_trends": [],
                    "recommended_workup_for_doctor_discussion": [],
                }
            )
        )
        svc_w2 = WeeklyConsiliumService(
            db=session, gateway=gw, now_provider=lambda: t0 + timedelta(days=14, minutes=5)
        )
        await svc_w2.run_weekly_consilium(
            cycle_id=cycle_id,
            sprint_id="sprint_scen7_w2",
            report_date="2026-11-15",
        )
        state_w2 = svc_w2.get_referral_lifecycle_state(cycle_id)
        assert state_w2 is not None
        assert state_w2["referral_id"] == orig_referral_id
        assert state_w2["status"] == "document_ready"
        assert state_w2["document_report_id"] == doc_row.report_id
        assert svc_w2.needs_referral_document_generation(cycle_id) is False

        # Sub-case B (Sprint 3): Even if identical recommended=true repeats, Backend deduplication prevents duplicate creation
        current_pro_response.clear()
        current_pro_response.update(_sample_weekly_pro_dict(referral_decision=base_referral))
        svc_w3 = WeeklyConsiliumService(
            db=session, gateway=gw, now_provider=lambda: t0 + timedelta(days=21, minutes=5)
        )
        await svc_w3.run_weekly_consilium(
            cycle_id=cycle_id,
            sprint_id="sprint_scen7_w3",
            report_date="2026-11-22",
        )
        state_w3 = svc_w3.get_referral_lifecycle_state(cycle_id)
        assert state_w3 is not None
        assert state_w3["referral_id"] == orig_referral_id
        assert state_w3["status"] == "document_ready"
        assert state_w3["document_report_id"] == doc_row.report_id
        assert state_w3["document_generation_state"] == "ready"
        assert state_w3["pending_document_sprint_id"] is None
        assert svc_w3.needs_referral_document_generation(cycle_id) is False
    engine.dispose()
