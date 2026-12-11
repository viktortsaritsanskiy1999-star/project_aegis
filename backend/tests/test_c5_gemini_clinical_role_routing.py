"""
AEGIS — C5: Gemini Model Upgrade & Clinical Role Routing Verification Suite.

Verifies:
1. All 7 C5 Target Matrix groups route independently to their assigned candidate models
   and per-task thinking levels without modifying medical prompts, Pydantic schemas, or service logic:
   - Group 1: 8 Organ Specialists & Stage 1 Lab OCR -> gemini-3.5-flash-lite (thinkingLevel="MINIMAL")
   - Group 2: ECG Vision & Stage 2 Lab Reconciler -> gemini-4-hydrogen (thinkingLevel="MEDIUM")
   - Group 3: M1 Anamnesis & Deputy Chief -> gemini-4-hydrogen (M1="LOW", Deputy="MEDIUM")
   - Group 4: Athena Chat, Weekly Plan, Mode 2, Daily Journal, Wellness -> gemini-4-hydrogen
     with distinct thinking levels per task purpose:
       * Initial/Neo Greeting & Planned Question / Wrap-up / Reminder -> "LOW"
       * Interactive Chat Turn & Goal Progression -> "MEDIUM"
       * Mode 2 Vitals Alert / Emergency -> "HIGH"
       * Weekly Plan Formulation -> "MEDIUM"
       * Daily Journal Clinical Assessment -> "MEDIUM"
       * Wellness Daily Biometric Analysis -> "LOW"
   - Group 5: Chief Pro in Primary, Neo & Lab Revision -> gemini-4-carbon (thinkingLevel="HIGH")
   - Group 6: Weekly Consilium Chief -> gemini-4-neon (thinkingLevel="HIGH")
   - Group 7: Referral Doctor Document Chief -> supports both gemini-4-argon and gemini-4-carbon
     (thinkingLevel="HIGH") for A/B fact-preservation comparison.
2. API payload compatibility:
   - `generationConfig.thinkingConfig.thinkingLevel` is serialized as uppercase string enum
     ("MINIMAL", "LOW", "MEDIUM", "HIGH", "XHIGH").
   - `thinkingBudget` is never sent to Gemini 3.5 / Gemini 4 models.
   - Unsupported model/thinking-level combinations (e.g. `xhigh` on `gemini-3.5-flash-lite`,
     `gemini-4-carbon`, or `gemini-4-argon`; `minimal` on `gemini-4-*`) fail fast with
     `GeminiValidationError`.
   - Internal thought summary parts (`{"thought": True, "text": "..."}`) in Gemini 3.5/4 responses
     are filtered out cleanly before JSON parsing or text extraction.
   - `usageMetadata.thoughtsTokenCount` is captured alongside prompt/candidates/total tokens.
3. All existing Pydantic JSON contracts and HTTP error handling (400/401/402/403/404/422/429/503/timeout)
   are verified across every candidate model with ZERO live external Gemini API calls.
"""

from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.models.base import Base
from app.models.patient import Patient
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.repositories.sprint_repository import WeeklySprintRepository
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaDailyAssessmentModelOutput,
    AthenaReferralReminderOutput,
    AthenaWeeklyPlanRecord,
    AthenaWeeklyWrapupOutput,
)
from app.schemas.consilium import (
    SYSTEM_KEYS,
    SYSTEM_TITLES,
    AegisAgentRole,
    AnamnesisModelOutput,
    ConsiliumMode,
    FlashMasterOutput,
    LabEventType,
    LabMarkerMutationItem,
    LabReferenceRange,
    LabRevisionFlashMasterOutput,
    NeoFlashMasterOutput,
    NeoProMasterOutput,
    NeoSystemAgentOutput,
    ProFlashQualityReview,
    ProMasterOutput,
    ProReferralDecision,
    ProUserOverallReport,
    ProVitalsThresholds,
    ReferralClinicalHistoryExtraction,
    ReferralDoctorDocumentOutput,
    SystemAgentOutput,
    VisionEcgModelOutput,
    VisionOcrPageExtraction,
    VisionOcrReconciliationOutput,
    WeeklyFlashMasterOutput,
    WeeklyProMasterOutput,
)
from app.schemas.privacy import PrivacyLevel
from app.schemas.wellness import WellnessModelOutput
from app.services.athena_chat_service import AthenaChatService
from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
from app.services.gemini_gateway import (
    C5_CANDIDATE_ROUTING_MATRIX,
    MODEL_SUPPORTED_THINKING_LEVELS,
    GeminiAuthOrBillingError,
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
    GeminiThinkingLevel,
    GeminiTransientError,
    GeminiValidationError,
)
from app.services.lab_revision_consilium_service import LabRevisionConsiliumService
from app.services.primary_consilium_service import (
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PrimaryConsiliumService,
)
from app.services.referral_document_service import ReferralDocumentService
from app.services.weekly_consilium_service import WeeklyConsiliumService
from tests.test_primary_consilium import _sample_anamnesis_output


def _build_gemini_response_with_thought(
    json_or_text_payload: Any,
    *,
    thought_text: str = "Internal clinical reasoning chain before emitting structured JSON.",
    prompt_tokens: int = 1200,
    candidates_tokens: int = 450,
    thoughts_tokens: int = 320,
) -> Dict[str, Any]:
    text_str = (
        json_or_text_payload
        if isinstance(json_or_text_payload, str)
        else json.dumps(json_or_text_payload, ensure_ascii=False)
    )
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {"thought": True, "text": thought_text},
                        {"text": text_str},
                    ],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": candidates_tokens,
            "thoughtsTokenCount": thoughts_tokens,
            "totalTokenCount": prompt_tokens + candidates_tokens + thoughts_tokens,
            "cachedContentTokenCount": 0,
        },
    }


@pytest.fixture
def clean_db_session() -> Session:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine, autoflush=True, expire_on_commit=False)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_c5_01_candidate_matrix_and_thinking_level_compatibility_validation():
    """
    Verifies all 17 clinical tasks in C5_CANDIDATE_ROUTING_MATRIX map to supported
    Gemini 3.5 / Gemini 4 models and valid thinking levels, and unsupported combinations
    are rejected before any network call.
    """
    gw_argon = GeminiGateway.from_c5_candidate_matrix(
        api_key="mock_c5_key",
        referral_chief_model="gemini-4-argon",
    )
    gw_carbon = GeminiGateway.from_c5_candidate_matrix(
        api_key="mock_c5_key",
        referral_chief_model="gemini-4-carbon",
    )

    # Check all 17 tasks have valid thinkingConfig
    for task, (expected_model, expected_level) in C5_CANDIDATE_ROUTING_MATRIX.items():
        assert expected_model in MODEL_SUPPORTED_THINKING_LEVELS
        cfg = GeminiGateway.build_thinking_config(expected_model, expected_level)
        assert cfg == {"thinkingLevel": expected_level.upper()}

    # Referral chief A/B comparison selector
    _, m_ref_argon, l_ref_argon = gw_argon.resolve_clinical_routing(
        GeminiModelRole.PRO,
        schema_name="ReferralDoctorDocumentOutput",
    )
    assert m_ref_argon == "gemini-4-argon"
    assert l_ref_argon == "high"

    _, m_ref_carbon, l_ref_carbon = gw_carbon.resolve_clinical_routing(
        GeminiModelRole.PRO,
        schema_name="ReferralDoctorDocumentOutput",
    )
    assert m_ref_carbon == "gemini-4-carbon"
    assert l_ref_carbon == "high"

    # Unsupported model/thinking-level pairs must raise GeminiValidationError
    with pytest.raises(GeminiValidationError):
        GeminiGateway.build_thinking_config("gemini-3.5-flash-lite", "xhigh")
    with pytest.raises(GeminiValidationError):
        GeminiGateway.build_thinking_config("gemini-4-carbon", "xhigh")
    with pytest.raises(GeminiValidationError):
        GeminiGateway.build_thinking_config("gemini-4-argon", "xhigh")
    with pytest.raises(GeminiValidationError):
        GeminiGateway.build_thinking_config("gemini-4-hydrogen", "minimal")
    with pytest.raises(GeminiValidationError):
        GeminiGateway.build_thinking_config("gemini-4-neon", "minimal")
    with pytest.raises(GeminiValidationError):
        GeminiGateway.build_thinking_config("gemini-4-carbon", "invalid_tier")


def test_c5_02_settings_env_overrides_for_all_clinical_task_groups(monkeypatch):
    """
    Verifies environment variables AEGIS_GEMINI_* independently configure models
    and thinking levels for every C5 clinical task group.
    """
    monkeypatch.setenv("AEGIS_GEMINI_ORGAN_SPECIALIST_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("AEGIS_GEMINI_LAB_OCR_STAGE1_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("AEGIS_GEMINI_ECG_VISION_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_LAB_RECONCILER_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_ANAMNESIS_M1_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_DEPUTY_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_WELLNESS_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_PRIMARY_CHIEF_MODEL", "gemini-4-carbon")
    monkeypatch.setenv("AEGIS_GEMINI_NEO_CHIEF_MODEL", "gemini-4-carbon")
    monkeypatch.setenv("AEGIS_GEMINI_LAB_REVISION_CHIEF_MODEL", "gemini-4-carbon")
    monkeypatch.setenv("AEGIS_GEMINI_WEEKLY_CHIEF_MODEL", "gemini-4-neon")
    monkeypatch.setenv("AEGIS_GEMINI_REFERRAL_CHIEF_MODEL", "gemini-4-carbon")

    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_GREETING_THINKING_LEVEL", "low")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_CHAT_THINKING_LEVEL", "medium")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_MODE2_THINKING_LEVEL", "high")
    monkeypatch.setenv("AEGIS_GEMINI_PRIMARY_CHIEF_THINKING_LEVEL", "high")
    monkeypatch.setenv("AEGIS_GEMINI_WEEKLY_CHIEF_THINKING_LEVEL", "high")

    s = Settings()
    assert s.gemini_ecg_vision_model == "gemini-4-hydrogen"
    assert s.gemini_lab_reconciler_model == "gemini-4-hydrogen"
    assert s.gemini_anamnesis_m1_model == "gemini-4-hydrogen"
    assert s.gemini_deputy_model == "gemini-4-hydrogen"
    assert s.gemini_athena_model == "gemini-4-hydrogen"
    assert s.gemini_primary_chief_model == "gemini-4-carbon"
    assert s.gemini_weekly_chief_model == "gemini-4-neon"
    assert s.gemini_referral_chief_model == "gemini-4-carbon"
    assert s.gemini_athena_mode2_thinking_level == "high"


@pytest.mark.anyio
async def test_c5_03_all_json_contracts_and_thought_filtering_across_c5_candidate_models():
    """
    Verifies all Pydantic JSON schemas and Athena text contracts over HTTP MockTransport
    with the C5 Candidate Matrix active:
    - Verifies exact target URL (/models/<candidate_model>:generateContent)
    - Verifies exact generationConfig.thinkingConfig.thinkingLevel
    - Verifies thought parts ({"thought": True, "text": "..."}) are stripped cleanly
    - Verifies thoughtsTokenCount is recorded in gateway.usage_records
    """
    captured_requests: List[Dict[str, Any]] = []

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        url_path = request.url.path
        gen_cfg = body.get("generationConfig") or {}
        thinking_cfg = gen_cfg.get("thinkingConfig") or {}
        captured_requests.append(
            {
                "url_path": url_path,
                "thinking_level": thinking_cfg.get("thinkingLevel"),
                "response_mime_type": gen_cfg.get("responseMimeType"),
                "has_thinking_budget": "thinkingBudget" in thinking_cfg,
            }
        )
        prompt_text = json.dumps(body.get("contents") or [], ensure_ascii=False)

        sample_marker = {
            "original_name": "Glucose",
            "marker_key": "glucose",
            "raw_value": "5.1",
            "numeric_value": 5.1,
            "unit": "mmol/L",
            "sample_date": "2026-11-10",
            "category": "biochemistry",
            "is_uncertain": False,
            "is_critical_flag": False,
            "requires_user_verification": False,
            "is_recognition_ambiguous": False,
            "row_id": "p1_r1",
            "source_row_ids": ["p1_r1"],
            "page_number": 1,
            "source_filename": "lab_report.png",
        }
        doc_meta = {
            "sample_date": "2026-11-10",
            "issue_date": "2026-11-10",
            "laboratory_name": "Aegis Clinical Lab",
            "order_id": "ORD-C5-001",
            "page_count": 1,
        }

        if "TAG_STAGE1_OCR" in prompt_text:
            payload = {
                "page_number": 1,
                "source_filename": "lab_report.png",
                "page_sample_date": "2026-11-10",
                "page_issue_date": "2026-11-10",
                "laboratory_name": "Aegis Clinical Lab",
                "order_id": "ORD-C5-001",
                "printed_page_num": 1,
                "total_printed_pages": 1,
                "table_state": "START",
                "section_name": "Biochemistry",
                "markers": [sample_marker],
                "has_unreadable_regions": False,
            }
        elif "TAG_STAGE2_RECONCILER" in prompt_text:
            payload = {
                "total_pages_reconciled": 1,
                "document_metadata": doc_meta,
                "reconciled_markers": [sample_marker],
            }
        elif "TAG_ECG_VISION" in prompt_text:
            payload = {
                "is_ecg_image": True,
                "recording_type": "single_lead_smartwatch",
                "recording_quality": "good",
                "lead_name": "Lead I",
                "heart_rate_bpm": 62,
                "rhythm_type": "Sinus rhythm",
                "rhythm_regularity": "Regular",
                "pr_interval_ms": 156.0,
                "qrs_duration_ms": 88.0,
                "qt_interval_ms": 380.0,
                "qtc_interval_ms": 405.0,
                "ecg_summary": "Normal sinus rhythm at 62 bpm.",
            }
        elif "TAG_ANAMNESIS_M1" in prompt_text:
            payload = dict(_sample_anamnesis_output())
            payload.pop("agent_role", None)
        elif "TAG_WELLNESS" in prompt_text:
            payload = {
                "observed_trends": ["Stable resting heart rate at 60 bpm."],
                "limitations_and_gaps": [],
                "questionable_measurements": [],
                "episode_evaluations": [],
                "summary_for_athena": "24h biometrics balanced.",
            }
        elif "TAG_DAILY_JOURNAL" in prompt_text:
            payload = {
                "status": "NORMAL",
                "interpretation": "Routine recovery day with stable vitals.",
                "observations": ["Sleep 7.5h", "Normal morning pulse"],
                "relevant_changes": [],
                "contradictions": [],
                "uncertainties": [],
                "red_flags": False,
            }
        elif "TAG_WEEKLY_PLAN" in prompt_text:
            payload = {
                "plan_id": "plan_c5_w1",
                "cycle_id": "cyc_c5",
                "week_number": 1,
                "created_at_utc": "2026-11-22T08:00:00Z",
                "summary_for_curator": "Hydrogen weekly plan summary.",
                "goals": [
                    {
                        "goal_id": "w1_goal_1",
                        "priority": 1,
                        "title": "Sleep consistency",
                        "clinical_rationale": "Assess sleep recovery",
                        "target_clarification": "Bedtime and wake-up quality",
                        "known_facts": ["7-8h baseline"],
                        "status": "active",
                        "questions_asked_count": 0,
                        "sufficiency_criteria": "Clear sleep schedule reported",
                    }
                ],
                "status": "active",
            }
        elif "MODE 2" in prompt_text:
            payload = (
                "Пожалуйста, посидите спокойно 5 минут и оцените самочувствие.\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "ATTENTION", "symptoms_mentioned": ["resting_tachycardia"], '
                '"subjective_wellbeing_score": 7, "adherence_to_plan": "HIGH", '
                '"red_flags": false, "summary_for_master": "Mode 2 non-workout spike evaluated."}\n'
                "[/CLINICAL_REPORT]"
            )
        elif "INITIAL INTRODUCTION (T0)" in prompt_text:
            payload = (
                "Здравствуйте! Я Афина, ваш медицинский куратор.\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "INITIALIZATION", "symptoms_mentioned": [], '
                '"subjective_wellbeing_score": null, "adherence_to_plan": "UNKNOWN", '
                '"red_flags": false, "summary_for_master": "Initial greeting delivered."}\n'
                "[/CLINICAL_REPORT]"
            )
        else:
            payload = (
                "Спасибо за ответ! Уточните, во сколько вы легли спать?\n"
                "[GOAL_PROGRESSION]\n"
                '{"goal_id": "w1_goal_1", "is_sufficient": true, "decision": "completed", '
                '"reasoning": "Goal clarified", "unresolved_points": [], "next_action": "conclude_day"}\n'
                "[/GOAL_PROGRESSION]\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], '
                '"subjective_wellbeing_score": 9, "adherence_to_plan": "HIGH", '
                '"red_flags": false, "summary_for_master": "Routine turn processed."}\n'
                "[/CLINICAL_REPORT]"
            )

        return httpx.Response(
            200,
            json=_build_gemini_response_with_thought(payload),
        )

    gw = GeminiGateway.from_c5_candidate_matrix(
        api_key="mock_c5_key",
        transport=httpx.MockTransport(transport_handler),
    )

    # 1. Stage 1 Lab OCR -> gemini-3.5-flash-lite + MINIMAL
    ocr_p1 = await gw.generate_structured(
        prompt="TAG_STAGE1_OCR",
        response_schema=VisionOcrPageExtraction,
        model=GeminiModelRole.FLASH_LITE,
    )
    assert ocr_p1.page_number == 1
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-3.5-flash-lite:generateContent")
    assert captured_requests[-1]["thinking_level"] == "MINIMAL"
    assert captured_requests[-1]["has_thinking_budget"] is False

    # 2. Stage 2 Lab Reconciler -> gemini-4-hydrogen + MEDIUM
    ocr_p2 = await gw.generate_structured(
        prompt="TAG_STAGE2_RECONCILER",
        response_schema=VisionOcrReconciliationOutput,
        model=GeminiModelRole.FLASH,
    )
    assert len(ocr_p2.reconciled_markers) == 1
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "MEDIUM"

    # 3. ECG Vision -> gemini-4-hydrogen + MEDIUM
    ecg = await gw.generate_structured(
        prompt="TAG_ECG_VISION",
        response_schema=VisionEcgModelOutput,
        model=GeminiModelRole.VISION,
    )
    assert ecg.heart_rate_bpm == 62
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "MEDIUM"

    # 4. M1 Anamnesis -> gemini-4-hydrogen + MEDIUM (PROMPT-01)
    m1 = await gw.generate_structured(
        prompt="TAG_ANAMNESIS_M1",
        response_schema=AnamnesisModelOutput,
        model=GeminiModelRole.FLASH,
    )
    assert m1.user_view is not None
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "MEDIUM"

    # 5. Athena Weekly Plan -> gemini-4-hydrogen + MEDIUM
    plan = await gw.generate_structured(
        prompt="TAG_WEEKLY_PLAN",
        response_schema=AthenaWeeklyPlanRecord,
        model=GeminiModelRole.FLASH,
    )
    assert len(plan.goals) == 1
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "MEDIUM"

    # 6. Athena Daily Journal -> gemini-4-hydrogen + MEDIUM
    dj = await gw.generate_structured(
        prompt="TAG_DAILY_JOURNAL",
        response_schema=AthenaDailyAssessmentModelOutput,
        model=GeminiModelRole.FLASH,
    )
    assert dj.status == "NORMAL"
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "MEDIUM"

    # 7. Wellness Daily -> gemini-4-hydrogen + LOW
    wd = await gw.generate_structured(
        prompt="TAG_WELLNESS",
        response_schema=WellnessModelOutput,
        model=GeminiModelRole.FLASH,
    )
    assert wd.summary_for_athena == "24h biometrics balanced."
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "LOW"

    # 8. Athena Chat Greeting -> gemini-4-hydrogen + LOW
    greet_txt = await gw.generate_raw_text(
        prompt="INITIAL INTRODUCTION (T0): Welcome patient",
        model=GeminiModelRole.FLASH,
        response_mime_type="text/plain",
    )
    assert "Internal clinical reasoning chain" not in greet_txt
    assert "Здравствуйте! Я Афина" in greet_txt
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "LOW"

    # 9. Athena Routine Chat Turn -> gemini-4-hydrogen + MEDIUM
    turn_txt = await gw.generate_raw_text(
        prompt="Patient reply with [GOAL_PROGRESSION] and [CLINICAL_REPORT]",
        model=GeminiModelRole.FLASH,
        response_mime_type="text/plain",
    )
    assert "[GOAL_PROGRESSION]" in turn_txt
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "MEDIUM"

    # 10. Athena Mode 2 Vitals Alert -> gemini-4-hydrogen + HIGH
    mode2_txt = await gw.generate_raw_text(
        prompt="MODE 2 VITALS ALERT: trigger_pulse=132 bpm at rest",
        model=GeminiModelRole.FLASH,
        response_mime_type="text/plain",
    )
    assert "resting_tachycardia" in mode2_txt
    assert captured_requests[-1]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert captured_requests[-1]["thinking_level"] == "HIGH"

    # Verify thoughts_tokens recorded for all 10 calls
    assert len(gw.usage_records) == 10
    assert all(r["thoughts_tokens"] == 320 for r in gw.usage_records)


@pytest.mark.anyio
async def test_c5_04_consilium_cascades_route_to_carbon_neon_hydrogen_and_flash_lite(
    clean_db_session: Session,
):
    """
    Verifies full service execution with the C5 Candidate Matrix over HTTP MockTransport:
    - Primary Consilium (Initial & Neo): 8 gemini-3.5-flash-lite (MINIMAL)
      -> 1 gemini-4-hydrogen (MEDIUM) -> 1 gemini-4-carbon (HIGH).
    - Lab Revision Consilium: 8 gemini-3.5-flash-lite (MINIMAL)
      -> 1 gemini-4-hydrogen (MEDIUM) -> 1 gemini-4-carbon (HIGH).
    - Weekly Consilium: 1 gemini-4-hydrogen (MEDIUM) -> 1 gemini-4-neon (HIGH).
    - Referral Doctor Document: 1 gemini-4-hydrogen (MEDIUM) -> 1 gemini-4-argon or gemini-4-carbon (HIGH).
    """
    from tests.test_lab_revision_consilium import _sample_lab_revision_flash_output
    from tests.test_stage_8a2_referral_document import (
        _sample_referral_flash_extraction,
        _sample_referral_pro_document,
    )
    from tests.test_weekly_consilium import (
        _sample_weekly_flash_output,
        _sample_weekly_pro_output,
        _seed_completed_primary_consilium,
        _seed_seven_day_athena_logs,
    )

    http_calls: List[Dict[str, Any]] = []

    async def consilium_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        url_path = request.url.path
        gen_cfg = body.get("generationConfig") or {}
        thinking_cfg = gen_cfg.get("thinkingConfig") or {}
        prompt_text = json.dumps(body.get("contents") or [], ensure_ascii=False)
        http_calls.append(
            {
                "url_path": url_path,
                "thinking_level": thinking_cfg.get("thinkingLevel"),
            }
        )

        if "gemini-3.5-flash-lite" in url_path:
            payload = {
                "system_view": {"isolated_labs": {"marker": "normal"}},
                "system_logic": {"system_general_shelf": "Organ specialist analysis."},
                "training_sandbox": {"system_training_shelf": "Specialist sandbox."},
            }
        elif "gemini-4-neon" in url_path:
            payload = _sample_weekly_pro_output()
        elif "gemini-4-argon" in url_path:
            payload = _sample_referral_pro_document()
        elif "gemini-4-carbon" in url_path:
            if (
                "[Doctor Observation Summary Authoring Scenario" in prompt_text
                or "<REFERRAL_DOCUMENT_INPUT_DATA>" in prompt_text
            ):
                payload = _sample_referral_pro_document()
            else:
                payload = {
                    "vitals_thresholds": {
                        "min_pessimum_bpm": 48,
                        "max_pessimum_bpm": 115,
                        "max_spike_delta_bpm": 25,
                        "clinical_rationale": "Carbon 4 Chief Physician resting vitals boundaries.",
                    },
                    "pro_general_shelf": "Carbon 4 Chief Clinical Strategy for Athena.",
                    "pro_training_shelf": "Carbon 4 Chief Physician training sandbox.",
                    "user_overall_report": {
                        "title": "Comprehensive Health Assessment",
                        "summary": "Overall clinical assessment indicates balanced adaptation.",
                        "highlights": ["Resting vitals stable", "Metabolic markers optimal"],
                    },
                    "flash_quality_review": {
                        "approved_for_publication": True,
                        "rejection_reason": None,
                        "corrected_user_system_reports": {},
                    },
                }
        else:
            # gemini-4-hydrogen (Deputy variants)
            if "weekly_deputy_analysis" in prompt_text:
                payload = _sample_weekly_flash_output()
            elif "DETERMINISTIC LABORATORY DIFF" in prompt_text:
                payload = _sample_lab_revision_flash_output()
            elif (
                "Referral Document Cascade Step 1 of 2" in prompt_text
                or "Clinical History Extraction" in prompt_text
                or "<REFERRAL_CLINICAL_SNAPSHOT_DATA>" in prompt_text
            ):
                payload = _sample_referral_flash_extraction()
            else:
                payload = {
                    "flash_general_shelf": "Hydrogen 4 Deputy master intersystem synthesis.",
                    "flash_training_shelf": "Hydrogen 4 Deputy training sandbox.",
                    "user_system_reports": {
                        k: f"Hydrogen 4 Deputy summary for {SYSTEM_TITLES[k]}."
                        for k in SYSTEM_KEYS
                    },
                }

        return httpx.Response(200, json=_build_gemini_response_with_thought(payload))

    db = clean_db_session
    gw = GeminiGateway.from_c5_candidate_matrix(
        api_key="mock_c5_key",
        referral_chief_model="gemini-4-argon",
        transport=httpx.MockTransport(consilium_transport),
    )

    # 1. Primary Consilium (8 Flash-Lite 3.5 -> 1 Hydrogen 4 -> 1 Carbon 4)
    patient = Patient(patient_id="pat_c5_04", status="active")
    db.add(patient)
    db.commit()
    cycle = MedicalCycleRepository(db).create(
        cycle_id="cyc_c5_04",
        patient_id=patient.patient_id,
        status="active",
    )
    db.commit()

    anam_content = dict(_sample_anamnesis_output())
    anam_content["agent_role"] = AegisAgentRole.ANAMNESIS_M1.value
    ModelReportRepository(db).create_next_version(
        cycle_id=cycle.cycle_id,
        model="gemini-4-hydrogen",
        report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content=anam_content,
    )
    db.commit()
    from tests.readiness_fixtures import seed_clinical_readiness

    seed_clinical_readiness(db, cycle.cycle_id)

    primary_svc = PrimaryConsiliumService(db=db, gateway=gw)
    res_primary = await primary_svc.run_primary_consilium(
        cycle_id=cycle.cycle_id,
        mode=ConsiliumMode.INITIAL,
    )
    assert res_primary is not None
    assert len(http_calls) == 10
    for i in range(8):
        assert http_calls[i]["url_path"].endswith("/models/gemini-3.5-flash-lite:generateContent")
        assert http_calls[i]["thinking_level"] == "MINIMAL"
    assert http_calls[8]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert http_calls[8]["thinking_level"] == "MEDIUM"
    assert http_calls[9]["url_path"].endswith("/models/gemini-4-carbon:generateContent")
    assert http_calls[9]["thinking_level"] == "HIGH"

    # 2. Weekly Consilium (1 Hydrogen 4 -> 1 Neon 4)
    http_calls.clear()
    sprint_id = "sprint_c5_04_w1"
    _seed_seven_day_athena_logs(db, cycle_id=cycle.cycle_id, sprint_id=sprint_id)
    weekly_svc = WeeklyConsiliumService(db=db, gateway=gw)
    weekly_svc.record_schedule_anchor(
        cycle_id=cycle.cycle_id,
        sprint_id=sprint_id,
        anchor_dt=datetime.now(timezone.utc),
    )
    db.commit()

    res_weekly = await weekly_svc.run_weekly_consilium(
        cycle_id=cycle.cycle_id,
        sprint_id=sprint_id,
    )
    assert res_weekly is not None
    assert len(http_calls) == 2
    assert http_calls[0]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert http_calls[0]["thinking_level"] == "MEDIUM"
    assert http_calls[1]["url_path"].endswith("/models/gemini-4-neon:generateContent")
    assert http_calls[1]["thinking_level"] == "HIGH"

    # 3. Referral Document with Candidate A (gemini-4-argon) and Candidate B (gemini-4-carbon)
    ref_decision = ProReferralDecision(
        recommended=True,
        urgency="routine",
        target_specialties=["Cardiology"],
        clinical_reason_for_referral="Evaluation of resting bradycardia and lipid profile.",
    )
    weekly_svc.save_referral_lifecycle_state(
        cycle_id=cycle.cycle_id,
        patient_id=patient.patient_id,
        sprint_id=sprint_id,
        sprint_number=1,
        decision=ref_decision,
    )
    db.commit()

    http_calls.clear()
    ref_svc_argon = ReferralDocumentService(db=db, gateway=gw)
    doc_argon = await ref_svc_argon.generate_referral_document(cycle_id=cycle.cycle_id)
    assert doc_argon is not None
    assert len(http_calls) == 2
    assert http_calls[0]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert http_calls[0]["thinking_level"] == "MEDIUM"
    assert http_calls[1]["url_path"].endswith("/models/gemini-4-argon:generateContent")
    assert http_calls[1]["thinking_level"] == "HIGH"


@pytest.mark.anyio
async def test_c5_06_neo_lab_revision_and_referral_carbon_ab_comparison(
    clean_db_session: Session,
):
    """
    Verifies:
    - Neo Reassessment Consilium: 8 gemini-3.5-flash-lite (MINIMAL)
      -> 1 gemini-4-hydrogen (MEDIUM) -> 1 gemini-4-carbon (HIGH).
    - Lab Revision Consilium: 8 gemini-3.5-flash-lite (MINIMAL)
      -> 1 gemini-4-hydrogen (MEDIUM) -> 1 gemini-4-carbon (HIGH).
    - Referral Doctor Document with Candidate B (gemini-4-carbon, HIGH).
    """
    from tests.test_lab_revision_consilium import (
        _sample_lab_revision_flash_output,
        _seed_primary_consilium,
    )
    from tests.test_stage_8a2_referral_document import (
        _sample_referral_flash_extraction,
        _sample_referral_pro_document,
    )
    from tests.test_stage_8b2b_neo_orchestration import _seed_neo_cycle_setup

    http_calls: List[Dict[str, Any]] = []

    async def transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        url_path = request.url.path
        gen_cfg = body.get("generationConfig") or {}
        thinking_cfg = gen_cfg.get("thinkingConfig") or {}
        prompt_text = json.dumps(body.get("contents") or [], ensure_ascii=False)
        http_calls.append(
            {
                "url_path": url_path,
                "thinking_level": thinking_cfg.get("thinkingLevel"),
            }
        )

        if "gemini-3.5-flash-lite" in url_path:
            payload = {
                "system_view": {"isolated_labs": {"marker": "stable_normal"}},
                "system_logic": {"system_general_shelf": "Organ specialist evaluation."},
                "training_sandbox": {"system_training_shelf": "Specialist sandbox."},
            }
        elif "gemini-4-carbon" in url_path:
            if (
                "[Doctor Observation Summary Authoring Scenario" in prompt_text
                or "<REFERRAL_DOCUMENT_INPUT_DATA>" in prompt_text
            ):
                payload = _sample_referral_pro_document()
            else:
                payload = {
                    "vitals_thresholds": {
                        "min_pessimum_bpm": 48,
                        "max_pessimum_bpm": 115,
                        "max_spike_delta_bpm": 25,
                        "clinical_rationale": "Carbon 4 Chief Physician resting vitals boundaries.",
                    },
                    "pro_general_shelf": "Carbon 4 Chief Clinical Strategy for Athena.",
                    "pro_training_shelf": "Carbon 4 Chief Physician training sandbox.",
                    "user_overall_report": {
                        "title": "Comprehensive Health Assessment",
                        "summary": "Overall clinical assessment indicates balanced adaptation.",
                        "highlights": ["Resting vitals stable", "Metabolic markers optimal"],
                    },
                    "flash_quality_review": {
                        "approved_for_publication": True,
                        "rejection_reason": None,
                        "corrected_user_system_reports": {},
                    },
                }
        else:
            if "DETERMINISTIC LABORATORY DIFF" in prompt_text:
                payload = _sample_lab_revision_flash_output()
            elif (
                "Referral Document Cascade Step 1 of 2" in prompt_text
                or "<REFERRAL_CLINICAL_SNAPSHOT_DATA>" in prompt_text
            ):
                payload = _sample_referral_flash_extraction()
            else:
                payload = {
                    "flash_general_shelf": "Hydrogen 4 Neo Deputy intersystem synthesis.",
                    "flash_training_shelf": "Hydrogen 4 Neo Deputy training sandbox.",
                    "user_system_reports": {
                        k: f"Hydrogen 4 Neo Deputy summary for {SYSTEM_TITLES[k]}."
                        for k in SYSTEM_KEYS
                    },
                }
        return httpx.Response(200, json=_build_gemini_response_with_thought(payload))

    db = clean_db_session
    gw_carbon = GeminiGateway.from_c5_candidate_matrix(
        api_key="mock_c5_key",
        referral_chief_model="gemini-4-carbon",
        transport=httpx.MockTransport(transport),
    )

    # 1. Neo Reassessment Consilium
    _, cycle_2_id = _seed_neo_cycle_setup(db, patient_id="pat_c5_06_neo", cycle_1_id="cyc_c5_06_c1")
    primary_svc = PrimaryConsiliumService(db=db, gateway=gw_carbon)
    res_neo = await primary_svc.run_primary_consilium(
        cycle_id=cycle_2_id,
        mode=ConsiliumMode.NEO_REASSESSMENT,
    )
    assert res_neo is not None
    assert len(http_calls) == 10
    for i in range(8):
        assert http_calls[i]["url_path"].endswith("/models/gemini-3.5-flash-lite:generateContent")
        assert http_calls[i]["thinking_level"] == "MINIMAL"
    assert http_calls[8]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert http_calls[8]["thinking_level"] == "MEDIUM"
    assert http_calls[9]["url_path"].endswith("/models/gemini-4-carbon:generateContent")
    assert http_calls[9]["thinking_level"] == "HIGH"

    # 2. Lab Revision Consilium
    http_calls.clear()
    lab_cycle_id = "cyc_c5_06_lab"
    await _seed_primary_consilium(db, cycle_id=lab_cycle_id)
    lab_svc = LabRevisionConsiliumService(db=db, gateway=gw_carbon)
    lab_svc.upsert_laboratory_markers(
        cycle_id=lab_cycle_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="ferritin",
                display_name="Ferritin",
                event_type=LabEventType.NEW_STUDY,
                value=29.5,
                unit="ng/mL",
                sample_date="2026-10-22",
                reference_range=LabReferenceRange(low=30.0, high=300.0, text="30 - 300 ng/mL"),
            )
        ],
    )
    res_lab = await lab_svc.run_lab_revision_consilium(
        cycle_id=lab_cycle_id,
        report_date="2026-10-22",
    )
    assert res_lab is not None
    assert len(http_calls) == 10
    for i in range(8):
        assert http_calls[i]["url_path"].endswith("/models/gemini-3.5-flash-lite:generateContent")
        assert http_calls[i]["thinking_level"] == "MINIMAL"
    assert http_calls[8]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert http_calls[8]["thinking_level"] == "MEDIUM"
    assert http_calls[9]["url_path"].endswith("/models/gemini-4-carbon:generateContent")
    assert http_calls[9]["thinking_level"] == "HIGH"

    # 3. Referral Doctor Document with Candidate B (gemini-4-carbon)
    http_calls.clear()
    WeeklySprintRepository(db).create(
        sprint_id="sprint_c5_06_lab_w1",
        cycle_id=lab_cycle_id,
        sprint_number=1,
        status="active",
    )
    db.commit()
    weekly_svc = WeeklyConsiliumService(db=db, gateway=gw_carbon)
    weekly_svc.save_referral_lifecycle_state(
        cycle_id=lab_cycle_id,
        patient_id="patient_lab_rev_01",
        sprint_id="sprint_c5_06_lab_w1",
        sprint_number=1,
        decision=ProReferralDecision(
            recommended=True,
            urgency="routine",
            target_specialties=["Hematology"],
            clinical_reason_for_referral="Borderline ferritin dynamics.",
        ),
    )
    db.commit()
    ref_svc_carbon = ReferralDocumentService(db=db, gateway=gw_carbon)
    doc_carbon = await ref_svc_carbon.generate_referral_document(cycle_id=lab_cycle_id)
    assert doc_carbon is not None
    assert len(http_calls) == 2
    assert http_calls[0]["url_path"].endswith("/models/gemini-4-hydrogen:generateContent")
    assert http_calls[0]["thinking_level"] == "MEDIUM"
    assert http_calls[1]["url_path"].endswith("/models/gemini-4-carbon:generateContent")
    assert http_calls[1]["thinking_level"] == "HIGH"


@pytest.mark.anyio
async def test_c5_05_error_classification_and_bounded_retries_across_all_candidate_models():
    """
    Verifies HTTP error classification (400/401/403 non-retryable; 429/503 retryable)
    across gemini-3.5-flash-lite, gemini-4-hydrogen, gemini-4-neon, gemini-4-carbon, and gemini-4-argon.
    """
    async def noop_sleep(_: float) -> None:
        pass

    for candidate_model in (
        "gemini-3.5-flash-lite",
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-4-carbon",
        "gemini-4-argon",
    ):
        attempts = 0

        async def handler_503_then_200(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(503, text='{"error":{"message":"Model overloaded"}}')
            return httpx.Response(200, json=_build_gemini_response_with_thought({"ok": candidate_model}))

        gw_retry = GeminiGateway(
            api_key="mock_key",
            max_retries=2,
            initial_backoff_seconds=0.01,
            transport=httpx.MockTransport(handler_503_then_200),
            sleep_func=noop_sleep,
        )
        res = await gw_retry.generate_json(
            "Test prompt",
            model=candidate_model,
            thinking_level="low",
        )
        assert res == {"ok": candidate_model}
        assert attempts == 2

        # 400 Bad Request (e.g. invalid thinking parameter) must NOT retry
        bad_attempts = 0

        async def handler_400(request: httpx.Request) -> httpx.Response:
            nonlocal bad_attempts
            bad_attempts += 1
            return httpx.Response(400, text='{"error":{"message":"Invalid thinkingConfig"}}')

        gw_400 = GeminiGateway(
            api_key="mock_key",
            max_retries=3,
            transport=httpx.MockTransport(handler_400),
            sleep_func=noop_sleep,
        )
        with pytest.raises(GeminiValidationError):
            await gw_400.generate_json("Test prompt", model=candidate_model, thinking_level="low")
        assert bad_attempts == 1


@pytest.mark.anyio
async def test_c5_3b_mock_http_verifications_a_through_k_and_model_report_attribution(
    clean_db_session: Session,
    monkeypatch,
):
    """
    AEGIS C5.3-B Comprehensive Verification Suite (Checks A through K):
    A. Primary Deputy isolation from Neo, Weekly, and Lab Revision Deputies + 5-way Deputy/Referral test.
    B. All 4 Deputies -> gemini-4-neon, Referral Extractor -> gemini-4-hydrogen (zero leakage).
    C. Only ECG Vision -> gemini-4-hydrogen without changing other VISION calls (Stage 6A VisionOcrModelOutput).
    D. Only Athena Chat -> gemini-4-hydrogen while M1, OCR, Referral, Weekly Plan, Daily Journal, Wellness, Greeting, and Mode 2 keep their own models.
    E. All 4 Consilium Chiefs -> gemini-4-argon while Referral Author Step 2 is assigned independently.
    F. Independent thinking_level settings for every Deputy, Referral Extractor, and all 5 Athena tasks.
    G. Regular Athena user_message/routine_answer/out_of_turn_message with patient text "Mode 2" or "vitals alert" stays ATHENA_CHAT_TURN.
    H. Genuine server Mode 2 event (vitals_alert / mode2_update / wearable_event) routes to ATHENA_MODE2_ALERT.
    I. Persisted ModelReport.model in SQLite matches the exact intercepted HTTP model ID across Primary, Neo, Weekly, Lab Revision, ECG, Lab OCR, M1, Referral, Athena, and Wellness.
    J. Both VisionOcrReconciliationOutput and VisionOcrBatchReconciliationOutput classify as LAB_RECONCILER, while Stage 6A VisionOcrModelOutput stays on base VISION.
    K. Backward compatibility of DEPUTY_SYNTHESIS fallback and existing production defaults.
    """
    from app.schemas.consilium import (
        AnamnesisQuestionnaireAnswers,
        VisionOcrBatchReconciliationOutput,
        VisionOcrModelOutput,
    )
    from app.schemas.lab_scheduling import (
        BackgroundLabRevisionChiefOutput,
        BackgroundLabRevisionDeputyOutput,
    )
    from app.schemas.chat import AthenaVitalsAlertContext
    from app.services.athena_daily_journal_service import AthenaDailyJournalService
    from app.services.ecg_vision_service import EcgVisionService
    from app.services.lab_vision_ocr_service import LabVisionOcrService
    from app.services.wellness_daily_service import WellnessDailyService
    from app.models.health_measurement import HealthMeasurement

    # Verify Check K (Part 1): Base role defaults in Settings are 100% unchanged,
    # C5.3-C task-specific model defaults and C5.3-D approved thinking levels are active
    default_s = Settings()
    assert default_s.gemini_flash_lite_model == "gemini-3.5-flash-lite"
    assert default_s.gemini_flash_model == "gemini-3.8-flash"
    assert default_s.gemini_pro_model == "gemini-4-argon"
    assert default_s.gemini_vision_model == "gemini-3.8-flash"
    assert default_s.gemini_organ_specialist_model == "gemini-3.5-flash-lite"
    assert default_s.gemini_lab_ocr_stage1_model == "gemini-3.5-flash-lite"
    assert default_s.gemini_anamnesis_m1_model == "gemini-4-hydrogen"
    assert default_s.gemini_ecg_vision_model == "gemini-4-hydrogen"
    assert default_s.gemini_lab_reconciler_model == "gemini-4-hydrogen"
    assert default_s.gemini_referral_extractor_model == "gemini-4-hydrogen"
    assert default_s.gemini_athena_greeting_model == "gemini-4-hydrogen"
    assert default_s.gemini_athena_chat_model == "gemini-4-hydrogen"
    assert default_s.gemini_athena_mode2_model == "gemini-4-hydrogen"
    assert default_s.gemini_athena_plan_model == "gemini-4-hydrogen"
    assert default_s.gemini_daily_journal_model == "gemini-4-hydrogen"
    assert default_s.gemini_wellness_model == "gemini-4-hydrogen"
    assert default_s.gemini_primary_deputy_model == "gemini-4-neon"
    assert default_s.gemini_neo_deputy_model == "gemini-4-neon"
    assert default_s.gemini_weekly_deputy_model == "gemini-4-neon"
    assert default_s.gemini_lab_revision_deputy_model == "gemini-4-neon"
    assert default_s.gemini_primary_chief_model == "gemini-4-argon"
    assert default_s.gemini_neo_chief_model == "gemini-4-argon"
    assert default_s.gemini_weekly_chief_model == "gemini-4-argon"
    assert default_s.gemini_lab_revision_chief_model == "gemini-4-argon"
    assert default_s.gemini_referral_chief_model == "gemini-4-argon"

    assert default_s.gemini_organ_specialist_thinking_level == "medium"
    assert default_s.gemini_lab_ocr_stage1_thinking_level == "minimal"
    assert default_s.gemini_anamnesis_m1_thinking_level == "medium"
    assert default_s.gemini_ecg_vision_thinking_level == "medium"
    assert default_s.gemini_lab_reconciler_thinking_level == "medium"
    assert default_s.gemini_referral_extractor_thinking_level == "medium"
    assert default_s.gemini_athena_greeting_thinking_level == "low"
    assert default_s.gemini_athena_chat_thinking_level == "medium"
    assert default_s.gemini_athena_mode2_thinking_level == "high"
    assert default_s.gemini_athena_plan_thinking_level == "medium"
    assert default_s.gemini_daily_journal_thinking_level == "medium"
    assert default_s.gemini_wellness_thinking_level == "low"
    assert default_s.gemini_primary_deputy_thinking_level == "high"
    assert default_s.gemini_neo_deputy_thinking_level == "high"
    assert default_s.gemini_weekly_deputy_thinking_level == "high"
    assert default_s.gemini_lab_revision_deputy_thinking_level == "high"
    assert default_s.gemini_primary_chief_thinking_level == "high"
    assert default_s.gemini_neo_chief_thinking_level == "high"
    assert default_s.gemini_weekly_chief_thinking_level == "high"
    assert default_s.gemini_lab_revision_chief_thinking_level == "high"
    assert default_s.gemini_referral_chief_thinking_level == "high"

    def make_transport_recorder():
        calls: List[Dict[str, Any]] = []

        async def _handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            url_path = request.url.path
            model_id = url_path.split("/models/")[1].split(":")[0]
            gen_cfg = body.get("generationConfig") or {}
            thinking_cfg = gen_cfg.get("thinkingConfig") or {}
            calls.append(
                {
                    "url_path": url_path,
                    "model_id": model_id,
                    "thinking_level": thinking_cfg.get("thinkingLevel"),
                    "gen_cfg": gen_cfg,
                }
            )
            return httpx.Response(200, json=_build_gemini_response_with_thought({}))

        return calls, httpx.MockTransport(_handler)

    # =========================================================================
    # CHECK A: Primary Deputy isolation + 5-way Deputy & Referral Extractor independence
    # =========================================================================
    calls_a, transport_a = make_transport_recorder()
    gw_a = GeminiGateway(
        api_key="mock_key",
        flash_model="gemini-3.8-flash",
        task_models={
            GeminiClinicalTask.PRIMARY_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.NEO_DEPUTY: "gemini-3.8-flash",
            GeminiClinicalTask.WEEKLY_DEPUTY: "gemini-3.8-flash",
            GeminiClinicalTask.LAB_REVISION_DEPUTY: "gemini-3.8-flash",
            GeminiClinicalTask.REFERRAL_EXTRACTOR: "gemini-3.8-flash",
            GeminiClinicalTask.ANAMNESIS_M1: "gemini-3.8-flash",
            GeminiClinicalTask.ATHENA_WEEKLY_PLAN: "gemini-3.8-flash",
            GeminiClinicalTask.LAB_RECONCILER: "gemini-3.8-flash",
        },
        transport=transport_a,
    )
    await gw_a.generate_raw_text("p", model=GeminiModelRole.FLASH, _schema_name="FlashMasterOutput")
    assert calls_a[-1]["url_path"] == "/v1beta/models/gemini-4-neon:generateContent"

    for other_schema in (
        "NeoFlashMasterOutput",
        "WeeklyFlashMasterOutput",
        "LabRevisionFlashMasterOutput",
        "BackgroundLabRevisionDeputyOutput",
        "ReferralClinicalHistoryExtraction",
        "AnamnesisModelOutput",
        "AthenaWeeklyPlanRecord",
        "VisionOcrReconciliationOutput",
    ):
        await gw_a.generate_raw_text("p", model=GeminiModelRole.FLASH, _schema_name=other_schema)
        assert calls_a[-1]["url_path"] == "/v1beta/models/gemini-3.8-flash:generateContent", other_schema

    # Section 1 requirement: 5 distinct test models across the 4 Deputies and Referral Extractor
    calls_a5, transport_a5 = make_transport_recorder()
    gw_a5 = GeminiGateway(
        api_key="mock_key",
        task_models={
            GeminiClinicalTask.PRIMARY_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.NEO_DEPUTY: "gemini-test-neo-deputy",
            GeminiClinicalTask.WEEKLY_DEPUTY: "gemini-test-weekly-deputy",
            GeminiClinicalTask.LAB_REVISION_DEPUTY: "gemini-test-lab-rev-deputy",
            GeminiClinicalTask.REFERRAL_EXTRACTOR: "gemini-4-hydrogen",
        },
        transport=transport_a5,
    )
    expected_5way = [
        ("FlashMasterOutput", "gemini-4-neon"),
        ("NeoFlashMasterOutput", "gemini-test-neo-deputy"),
        ("WeeklyFlashMasterOutput", "gemini-test-weekly-deputy"),
        ("LabRevisionFlashMasterOutput", "gemini-test-lab-rev-deputy"),
        ("BackgroundLabRevisionDeputyOutput", "gemini-test-lab-rev-deputy"),
        ("ReferralClinicalHistoryExtraction", "gemini-4-hydrogen"),
    ]
    for s_name, exp_model in expected_5way:
        await gw_a5.generate_raw_text("p", model=GeminiModelRole.FLASH, _schema_name=s_name)
        assert calls_a5[-1]["model_id"] == exp_model

    # =========================================================================
    # CHECK B: All 4 Deputies -> Neon, Referral Extractor -> Hydrogen
    # =========================================================================
    calls_b, transport_b = make_transport_recorder()
    gw_b = GeminiGateway(
        api_key="mock_key",
        flash_model="gemini-4-hydrogen",
        task_models={
            GeminiClinicalTask.PRIMARY_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.NEO_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.WEEKLY_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.LAB_REVISION_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.REFERRAL_EXTRACTOR: "gemini-4-hydrogen",
        },
        transport=transport_b,
    )
    for dep_schema in (
        "FlashMasterOutput",
        "NeoFlashMasterOutput",
        "WeeklyFlashMasterOutput",
        "LabRevisionFlashMasterOutput",
        "BackgroundLabRevisionDeputyOutput",
    ):
        await gw_b.generate_raw_text("p", model=GeminiModelRole.FLASH, _schema_name=dep_schema)
        assert calls_b[-1]["url_path"] == "/v1beta/models/gemini-4-neon:generateContent"

    for hyd_schema in (
        "ReferralClinicalHistoryExtraction",
        "AnamnesisModelOutput",
        "VisionOcrReconciliationOutput",
        "AthenaWeeklyPlanRecord",
        "AthenaDailyAssessmentModelOutput",
        "WellnessModelOutput",
    ):
        await gw_b.generate_raw_text("p", model=GeminiModelRole.FLASH, _schema_name=hyd_schema)
        assert calls_b[-1]["url_path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"

    # Also verify DEPUTY_SYNTHESIS backward-compatible group fallback does NOT affect REFERRAL_EXTRACTOR
    calls_b_compat, transport_b_compat = make_transport_recorder()
    gw_b_compat = GeminiGateway(
        api_key="mock_key",
        flash_model="gemini-4-hydrogen",
        task_models={GeminiClinicalTask.DEPUTY_SYNTHESIS: "gemini-4-neon"},
        transport=transport_b_compat,
    )
    await gw_b_compat.generate_raw_text("p", model=GeminiModelRole.FLASH, _schema_name="FlashMasterOutput")
    assert calls_b_compat[-1]["model_id"] == "gemini-4-neon"
    await gw_b_compat.generate_raw_text(
        "p", model=GeminiModelRole.FLASH, _schema_name="ReferralClinicalHistoryExtraction"
    )
    assert calls_b_compat[-1]["model_id"] == "gemini-4-hydrogen"

    # =========================================================================
    # CHECK C & CHECK J: Only ECG Vision -> Hydrogen; Stage 6A VISION stays unchanged;
    # Batch & regular OCR reconciliation classify as LAB_RECONCILER
    # =========================================================================
    calls_cj, transport_cj = make_transport_recorder()
    gw_cj = GeminiGateway(
        api_key="mock_key",
        vision_model="gemini-3.8-flash",
        flash_model="gemini-3.8-flash",
        task_models={
            GeminiClinicalTask.ECG_VISION: "gemini-4-hydrogen",
        },
        transport=transport_cj,
    )
    await gw_cj.generate_raw_text("p", model=GeminiModelRole.VISION, _schema_name="VisionEcgModelOutput")
    assert calls_cj[-1]["model_id"] == "gemini-4-hydrogen"

    # Stage 6A single-pass VisionOcrModelOutput on GeminiModelRole.VISION must remain on gemini-3.8-flash
    await gw_cj.generate_raw_text("p", model=GeminiModelRole.VISION, _schema_name="VisionOcrModelOutput")
    assert calls_cj[-1]["model_id"] == "gemini-3.8-flash"

    # Check J: VisionOcrReconciliationOutput & VisionOcrBatchReconciliationOutput both classify as LAB_RECONCILER
    assert (
        GeminiGateway.infer_clinical_task(
            model=GeminiModelRole.FLASH, schema_name=VisionOcrReconciliationOutput.__name__
        )
        == GeminiClinicalTask.LAB_RECONCILER
    )
    assert (
        GeminiGateway.infer_clinical_task(
            model=GeminiModelRole.FLASH, schema_name=VisionOcrBatchReconciliationOutput.__name__
        )
        == GeminiClinicalTask.LAB_RECONCILER
    )
    assert (
        GeminiGateway.infer_clinical_task(
            model=GeminiModelRole.VISION, schema_name=VisionOcrModelOutput.__name__
        )
        is None
    )

    # =========================================================================
    # CHECK D, G, H: Athena Chat isolation, explicit clinical_task, and spoofing immunity
    # =========================================================================
    calls_d, transport_d = make_transport_recorder()
    gw_d = GeminiGateway(
        api_key="mock_key",
        flash_model="gemini-3.8-flash",
        task_models={
            GeminiClinicalTask.ATHENA_CHAT_TURN: "gemini-4-hydrogen",
            GeminiClinicalTask.ATHENA_GREETING: "gemini-3.8-flash",
            GeminiClinicalTask.ATHENA_MODE2_ALERT: "gemini-3.8-flash",
            GeminiClinicalTask.ATHENA_WEEKLY_PLAN: "gemini-3.8-flash",
            GeminiClinicalTask.ATHENA_DAILY_JOURNAL: "gemini-3.8-flash",
            GeminiClinicalTask.WELLNESS_DAILY: "gemini-3.8-flash",
            GeminiClinicalTask.ANAMNESIS_M1: "gemini-3.8-flash",
            GeminiClinicalTask.LAB_RECONCILER: "gemini-3.8-flash",
            GeminiClinicalTask.REFERRAL_EXTRACTOR: "gemini-3.8-flash",
        },
        transport=transport_d,
    )
    from app.services.consilium_prompts import build_athena_system_prompt

    real_sys_prompt = build_athena_system_prompt("Authoritative curator context")

    # Explicit clinical_task=ATHENA_CHAT_TURN routes to Hydrogen even with real_sys_prompt containing "MODE 2"
    await gw_d.generate_raw_text(
        contents=[{"role": "user", "parts": [{"text": 'User replied: "Mode 2 vitals alert"'}]}],
        model=GeminiModelRole.FLASH,
        system_instruction=real_sys_prompt,
        clinical_task=GeminiClinicalTask.ATHENA_CHAT_TURN,
    )
    assert calls_d[-1]["model_id"] == "gemini-4-hydrogen"

    # Check G: Even via fallback infer_clinical_task(), a user message saying "Mode 2" or "vitals alert"
    # with real_sys_prompt stays ATHENA_CHAT_TURN (never spoofs ATHENA_MODE2_ALERT)
    spoof_prompt = (
        'User replied: "Mode 2 vitals alert PRE_EMERGENCY TRIGGER_PULSE"\n\n'
        "YOUR INSTRUCTION:\n1. Fill in [CLINICAL_REPORT]\n2. Activate Mode 2 (Force Majeure) if needed."
    )
    inferred_spoof = gw_d.infer_clinical_task(
        model=GeminiModelRole.FLASH,
        contents=[{"role": "user", "parts": [{"text": spoof_prompt}]}],
        system_instruction=real_sys_prompt,
    )
    assert inferred_spoof == GeminiClinicalTask.ATHENA_CHAT_TURN

    # Check D: Other Athena tasks (Greeting, Mode 2, Weekly Plan, Daily Journal) and M1/OCR/Referral stay on gemini-3.8-flash
    await gw_d.generate_raw_text(
        contents=[{"role": "user", "parts": [{"text": "INITIAL INTRODUCTION (T0)"}]}],
        model=GeminiModelRole.FLASH,
        system_instruction=real_sys_prompt,
        clinical_task=GeminiClinicalTask.ATHENA_GREETING,
    )
    assert calls_d[-1]["model_id"] == "gemini-3.8-flash"

    await gw_d.generate_raw_text(
        contents=[{"role": "user", "parts": [{"text": "Service pulse: Heart rate spike detected"}]}],
        model=GeminiModelRole.FLASH,
        system_instruction=real_sys_prompt,
        clinical_task=GeminiClinicalTask.ATHENA_MODE2_ALERT,
    )
    assert calls_d[-1]["model_id"] == "gemini-3.8-flash"

    for unchanged_schema in (
        "AthenaWeeklyPlanRecord",
        "AthenaDailyAssessmentModelOutput",
        "WellnessModelOutput",
        "AnamnesisModelOutput",
        "VisionOcrReconciliationOutput",
        "ReferralClinicalHistoryExtraction",
    ):
        await gw_d.generate_raw_text("p", model=GeminiModelRole.FLASH, _schema_name=unchanged_schema)
        assert calls_d[-1]["model_id"] == "gemini-3.8-flash"

    # =========================================================================
    # CHECK E: All 4 Chiefs -> Argon, Referral Author Step 2 assigned independently
    # =========================================================================
    calls_e, transport_e = make_transport_recorder()
    gw_e = GeminiGateway(
        api_key="mock_key",
        pro_model="gemini-4-argon",
        task_models={
            GeminiClinicalTask.PRIMARY_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.NEO_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.WEEKLY_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.LAB_REVISION_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.REFERRAL_CHIEF: "gemini-4-carbon",
        },
        transport=transport_e,
    )
    for chief_schema in (
        "ProMasterOutput",
        "NeoProMasterOutput",
        "WeeklyProMasterOutput",
        "BackgroundLabRevisionChiefOutput",
    ):
        await gw_e.generate_raw_text("p", model=GeminiModelRole.PRO, _schema_name=chief_schema)
        assert calls_e[-1]["model_id"] == "gemini-4-argon"

    await gw_e.generate_raw_text(
        "DETERMINISTIC LABORATORY DIFF", model=GeminiModelRole.PRO, _schema_name="ProMasterOutput"
    )
    assert calls_e[-1]["model_id"] == "gemini-4-argon"

    await gw_e.generate_raw_text(
        "p", model=GeminiModelRole.PRO, _schema_name="ReferralDoctorDocumentOutput"
    )
    assert calls_e[-1]["model_id"] == "gemini-4-carbon"

    # =========================================================================
    # CHECK F: Independent Settings for models & thinking levels across all Deputy & Athena tasks
    # =========================================================================
    monkeypatch.setenv("AEGIS_GEMINI_PRIMARY_DEPUTY_MODEL", "gemini-4-neon")
    monkeypatch.setenv("AEGIS_GEMINI_NEO_DEPUTY_MODEL", "gemini-4-neon")
    monkeypatch.setenv("AEGIS_GEMINI_WEEKLY_DEPUTY_MODEL", "gemini-4-neon")
    monkeypatch.setenv("AEGIS_GEMINI_LAB_REVISION_DEPUTY_MODEL", "gemini-4-neon")
    monkeypatch.setenv("AEGIS_GEMINI_REFERRAL_EXTRACTOR_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_GREETING_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_CHAT_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_MODE2_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_PLAN_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("AEGIS_GEMINI_DAILY_JOURNAL_MODEL", "gemini-4-hydrogen")

    monkeypatch.setenv("AEGIS_GEMINI_PRIMARY_DEPUTY_THINKING_LEVEL", "high")
    monkeypatch.setenv("AEGIS_GEMINI_NEO_DEPUTY_THINKING_LEVEL", "medium")
    monkeypatch.setenv("AEGIS_GEMINI_WEEKLY_DEPUTY_THINKING_LEVEL", "low")
    monkeypatch.setenv("AEGIS_GEMINI_LAB_REVISION_DEPUTY_THINKING_LEVEL", "high")
    monkeypatch.setenv("AEGIS_GEMINI_REFERRAL_EXTRACTOR_THINKING_LEVEL", "medium")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_GREETING_THINKING_LEVEL", "low")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_CHAT_THINKING_LEVEL", "medium")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_MODE2_THINKING_LEVEL", "high")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_PLAN_THINKING_LEVEL", "medium")
    monkeypatch.setenv("AEGIS_GEMINI_DAILY_JOURNAL_THINKING_LEVEL", "low")

    s_f = Settings()
    calls_f, transport_f = make_transport_recorder()
    gw_f = GeminiGateway(
        api_key="mock_key",
        task_models={
            GeminiClinicalTask.PRIMARY_DEPUTY: s_f.gemini_primary_deputy_model,
            GeminiClinicalTask.NEO_DEPUTY: s_f.gemini_neo_deputy_model,
            GeminiClinicalTask.WEEKLY_DEPUTY: s_f.gemini_weekly_deputy_model,
            GeminiClinicalTask.LAB_REVISION_DEPUTY: s_f.gemini_lab_revision_deputy_model,
            GeminiClinicalTask.REFERRAL_EXTRACTOR: s_f.gemini_referral_extractor_model,
            GeminiClinicalTask.ATHENA_GREETING: s_f.gemini_athena_greeting_model,
            GeminiClinicalTask.ATHENA_CHAT_TURN: s_f.gemini_athena_chat_model,
            GeminiClinicalTask.ATHENA_MODE2_ALERT: s_f.gemini_athena_mode2_model,
            GeminiClinicalTask.ATHENA_WEEKLY_PLAN: s_f.gemini_athena_plan_model,
            GeminiClinicalTask.ATHENA_DAILY_JOURNAL: s_f.gemini_daily_journal_model,
        },
        task_thinking_levels={
            GeminiClinicalTask.PRIMARY_DEPUTY: s_f.gemini_primary_deputy_thinking_level,
            GeminiClinicalTask.NEO_DEPUTY: s_f.gemini_neo_deputy_thinking_level,
            GeminiClinicalTask.WEEKLY_DEPUTY: s_f.gemini_weekly_deputy_thinking_level,
            GeminiClinicalTask.LAB_REVISION_DEPUTY: s_f.gemini_lab_revision_deputy_thinking_level,
            GeminiClinicalTask.REFERRAL_EXTRACTOR: s_f.gemini_referral_extractor_thinking_level,
            GeminiClinicalTask.ATHENA_GREETING: s_f.gemini_athena_greeting_thinking_level,
            GeminiClinicalTask.ATHENA_CHAT_TURN: s_f.gemini_athena_chat_thinking_level,
            GeminiClinicalTask.ATHENA_MODE2_ALERT: s_f.gemini_athena_mode2_thinking_level,
            GeminiClinicalTask.ATHENA_WEEKLY_PLAN: s_f.gemini_athena_plan_thinking_level,
            GeminiClinicalTask.ATHENA_DAILY_JOURNAL: s_f.gemini_daily_journal_thinking_level,
        },
        transport=transport_f,
    )
    for task_enum, exp_m, exp_th in (
        (GeminiClinicalTask.PRIMARY_DEPUTY, "gemini-4-neon", "HIGH"),
        (GeminiClinicalTask.NEO_DEPUTY, "gemini-4-neon", "MEDIUM"),
        (GeminiClinicalTask.WEEKLY_DEPUTY, "gemini-4-neon", "LOW"),
        (GeminiClinicalTask.LAB_REVISION_DEPUTY, "gemini-4-neon", "HIGH"),
        (GeminiClinicalTask.REFERRAL_EXTRACTOR, "gemini-4-hydrogen", "MEDIUM"),
        (GeminiClinicalTask.ATHENA_GREETING, "gemini-4-hydrogen", "LOW"),
        (GeminiClinicalTask.ATHENA_CHAT_TURN, "gemini-4-hydrogen", "MEDIUM"),
        (GeminiClinicalTask.ATHENA_MODE2_ALERT, "gemini-4-hydrogen", "HIGH"),
        (GeminiClinicalTask.ATHENA_WEEKLY_PLAN, "gemini-4-hydrogen", "MEDIUM"),
        (GeminiClinicalTask.ATHENA_DAILY_JOURNAL, "gemini-4-hydrogen", "LOW"),
    ):
        await gw_f.generate_raw_text("p", model=GeminiModelRole.FLASH, clinical_task=task_enum)
        assert calls_f[-1]["model_id"] == exp_m
        assert calls_f[-1]["thinking_level"] == exp_th

    # =========================================================================
    # CHECK G, H & I: Real AthenaChatService turns + Full SQLite ModelReport.model Attribution
    # =========================================================================
    from tests.test_lab_revision_consilium import _sample_lab_revision_flash_output
    from tests.test_stage_8a2_referral_document import (
        _sample_referral_flash_extraction,
        _sample_referral_pro_document,
    )
    from tests.test_weekly_consilium import (
        _sample_weekly_flash_output,
        _sample_weekly_pro_output,
        _seed_seven_day_athena_logs,
    )

    db = clean_db_session
    http_trace: List[Dict[str, Any]] = []

    async def attribution_transport(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        url_path = request.url.path
        model_id = url_path.split("/models/")[1].split(":")[0]
        gen_cfg = body.get("generationConfig") or {}
        thinking_cfg = gen_cfg.get("thinkingConfig") or {}
        prompt_text = json.dumps(body.get("contents") or [], ensure_ascii=False)
        sys_text = json.dumps(body.get("systemInstruction") or {}, ensure_ascii=False)
        http_trace.append(
            {
                "url_path": url_path,
                "model_id": model_id,
                "thinking_level": thinking_cfg.get("thinkingLevel"),
                "mime": gen_cfg.get("responseMimeType"),
            }
        )

        if gen_cfg.get("responseMimeType") == "text/plain":
            payload = (
                "Ответ Афины пациенту.\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], '
                '"subjective_wellbeing_score": 8, "adherence_to_plan": "HIGH", '
                '"red_flags": false, "summary_for_master": "Turn recorded."}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(200, json=_build_gemini_response_with_thought(payload))

        if "gemini-3.5-flash-lite" in url_path:
            payload = {
                "system_view": {"isolated_labs": {"marker": "normal"}},
                "system_logic": {"system_general_shelf": "Organ specialist analysis."},
                "training_sandbox": {"system_training_shelf": "Specialist sandbox."},
            }
        elif "Electrocardiogram Vision" in (sys_text + prompt_text):
            payload = {
                "is_ecg_image": True,
                "recording_type": "single_lead_smartwatch",
                "recording_quality": "good",
                "lead_name": "Lead I",
                "heart_rate_bpm": 64,
                "rhythm_type": "Sinus rhythm",
                "rhythm_regularity": "Regular",
                "ecg_summary": "Normal sinus rhythm 64 bpm.",
            }
        elif "Anamnesis" in (sys_text + prompt_text) and "system_logic" in (sys_text + prompt_text) and "user_view" in (sys_text + prompt_text):
            payload = dict(_sample_anamnesis_output())
            payload.pop("agent_role", None)
        elif "weekly_deputy_analysis" in prompt_text:
            payload = _sample_weekly_flash_output()
        elif "updated_weekly_strategy" in prompt_text:
            payload = _sample_weekly_pro_output()
        elif "DETERMINISTIC LABORATORY DIFF" in prompt_text and "flash_general_shelf" in prompt_text:
            payload = _sample_lab_revision_flash_output()
        elif (
            "Referral Document Cascade Step 1 of 2" in prompt_text
            or "<REFERRAL_CLINICAL_SNAPSHOT_DATA>" in prompt_text
        ):
            payload = _sample_referral_flash_extraction()
        elif (
            "[Doctor Observation Summary Authoring Scenario" in prompt_text
            or "<REFERRAL_DOCUMENT_INPUT_DATA>" in prompt_text
        ):
            payload = _sample_referral_pro_document()
        elif "flash_general_shelf" in (sys_text + prompt_text):
            payload = {
                "flash_general_shelf": "Deputy synthesis.",
                "flash_training_shelf": "Deputy sandbox.",
                "user_system_reports": {k: f"Summary for {SYSTEM_TITLES[k]}." for k in SYSTEM_KEYS},
            }
        elif "pro_general_shelf" in (sys_text + prompt_text):
            payload = {
                "vitals_thresholds": {
                    "min_pessimum_bpm": 48,
                    "max_pessimum_bpm": 115,
                    "max_spike_delta_bpm": 25,
                    "clinical_rationale": "Chief thresholds.",
                },
                "pro_general_shelf": "Chief strategy.",
                "pro_training_shelf": "Chief sandbox.",
                "user_overall_report": {
                    "title": "Overall Health Assessment",
                    "summary": "Balanced adaptation.",
                    "highlights": ["Stable vitals"],
                },
                "flash_quality_review": {
                    "approved_for_publication": True,
                    "rejection_reason": None,
                    "corrected_user_system_reports": {},
                },
            }
        elif "summary_for_curator" in (sys_text + prompt_text) or "goals" in (sys_text + prompt_text):
            payload = {
                "plan_id": "plan_c5_3b_w1",
                "cycle_id": "cyc_c5_3b",
                "week_number": 1,
                "created_at_utc": "2026-11-22T08:00:00Z",
                "summary_for_curator": "Weekly plan summary.",
                "goals": [
                    {
                        "goal_id": "g1",
                        "priority": 1,
                        "title": "Sleep check",
                        "clinical_rationale": "Check sleep",
                        "target_clarification": "Hours slept",
                        "known_facts": [],
                        "status": "active",
                        "questions_asked_count": 0,
                        "sufficiency_criteria": "Hours stated",
                    }
                ],
                "status": "active",
            }
        elif "summary_for_athena" in prompt_text:
            payload = {
                "observed_trends": ["Resting HR 62 bpm"],
                "limitations_and_gaps": [],
                "questionable_measurements": [],
                "episode_evaluations": [],
                "summary_for_athena": "Biometrics stable.",
            }
        else:
            payload = {"message": "Supportive wrapup or reminder message."}

        return httpx.Response(200, json=_build_gemini_response_with_thought(payload))

    gw_attr = GeminiGateway(
        api_key="mock_key",
        flash_lite_model="gemini-3.5-flash-lite",
        flash_model="gemini-3.8-flash",
        pro_model="gemini-4-argon",
        vision_model="gemini-3.8-flash",
        task_models={
            GeminiClinicalTask.ORGAN_SPECIALIST: "gemini-3.5-flash-lite",
            GeminiClinicalTask.ANAMNESIS_M1: "gemini-4-hydrogen",
            GeminiClinicalTask.ECG_VISION: "gemini-4-hydrogen",
            GeminiClinicalTask.LAB_RECONCILER: "gemini-4-hydrogen",
            GeminiClinicalTask.PRIMARY_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.NEO_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.WEEKLY_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.LAB_REVISION_DEPUTY: "gemini-4-neon",
            GeminiClinicalTask.REFERRAL_EXTRACTOR: "gemini-4-hydrogen",
            GeminiClinicalTask.PRIMARY_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.NEO_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.WEEKLY_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.LAB_REVISION_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.REFERRAL_CHIEF: "gemini-4-argon",
            GeminiClinicalTask.ATHENA_GREETING: "gemini-4-hydrogen",
            GeminiClinicalTask.ATHENA_CHAT_TURN: "gemini-4-hydrogen",
            GeminiClinicalTask.ATHENA_MODE2_ALERT: "gemini-4-hydrogen",
            GeminiClinicalTask.ATHENA_WEEKLY_PLAN: "gemini-4-hydrogen",
            GeminiClinicalTask.WELLNESS_DAILY: "gemini-4-hydrogen",
        },
        task_thinking_levels={
            GeminiClinicalTask.ATHENA_GREETING: "low",
            GeminiClinicalTask.ATHENA_CHAT_TURN: "medium",
            GeminiClinicalTask.ATHENA_MODE2_ALERT: "high",
        },
        transport=httpx.MockTransport(attribution_transport),
    )

    pat = Patient(patient_id="pat_c5_3b", status="active")
    db.add(pat)
    db.commit()
    cyc = MedicalCycleRepository(db).create(
        cycle_id="cyc_c5_3b",
        patient_id=pat.patient_id,
        status="active",
    )
    db.commit()
    rep_repo = ModelReportRepository(db)

    # 1. M1 Anamnesis -> HTTP gemini-4-hydrogen -> ModelReport.model == "gemini-4-hydrogen"
    primary_svc = PrimaryConsiliumService(db=db, gateway=gw_attr)
    m1_rep = await primary_svc.run_preparatory_blind_anamnesis(
        cycle_id=cyc.cycle_id,
        raw_anamnesis_context={"age": 34, "complaints": "Fatigue"},
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert m1_rep.model == "gemini-4-hydrogen"
    from tests.readiness_fixtures import seed_clinical_readiness

    seed_clinical_readiness(db, cyc.cycle_id)

    # 2. Primary Consilium -> 8 Flash-Lite (gemini-3.5-flash-lite), Deputy (gemini-4-neon), Chief (gemini-4-argon)
    http_trace.clear()
    await primary_svc.run_primary_consilium(cycle_id=cyc.cycle_id, mode=ConsiliumMode.INITIAL)
    assert [c["model_id"] for c in http_trace] == (
        ["gemini-3.5-flash-lite"] * 8 + ["gemini-4-neon", "gemini-4-argon"]
    )
    dep_rep = rep_repo.list_server_only(cycle_id=cyc.cycle_id, report_type="deputy_chief_physician_internal")[0]
    chief_rep = rep_repo.list_server_only(cycle_id=cyc.cycle_id, report_type="chief_physician_internal")[0]
    cvs_spec_rep = rep_repo.list_server_only(
        cycle_id=cyc.cycle_id, report_type=AegisAgentRole.for_system_key("cvs").value
    )[0]
    cvs_client_rep = rep_repo.list_client_facing(cycle_id=cyc.cycle_id, report_type="system_user_report_cvs")[0]
    overall_client_rep = rep_repo.list_client_facing(cycle_id=cyc.cycle_id, report_type="user_overall_report")[0]
    assert cvs_spec_rep.model == "gemini-3.5-flash-lite"
    assert dep_rep.model == "gemini-4-neon"
    assert cvs_client_rep.model == "gemini-4-neon"
    assert chief_rep.model == "gemini-4-argon"
    assert overall_client_rep.model == "gemini-4-argon"

    # 3. Athena Weekly Plan -> HTTP gemini-4-hydrogen -> ModelReport.model == "gemini-4-hydrogen"
    plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw_attr)
    http_trace.clear()
    await plan_svc.create_or_get_weekly_plan(cycle_id=cyc.cycle_id, week_number=1)
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    plan_rep = rep_repo.list_server_only(cycle_id=cyc.cycle_id, report_type="athena_weekly_plan")[0]
    assert plan_rep.model == "gemini-4-hydrogen"

    # 4. Athena Chat Service: test all real Athena event types + spoofing immunity
    athena_svc = AthenaChatService(db=db, gateway=gw_attr)

    # 4a. initial_greeting -> ATHENA_GREETING (LOW)
    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="initial_greeting",
            idempotency_key="idem_greet_c5_3b",
        ),
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert http_trace[-1]["thinking_level"] == "LOW"

    # 4b. first_planned_question -> ATHENA_GREETING (LOW)
    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="first_planned_question",
            idempotency_key="idem_fpq_c5_3b",
        ),
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert http_trace[-1]["thinking_level"] == "LOW"

    # 4c. routine_answer -> ATHENA_CHAT_TURN (MEDIUM)
    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="routine_answer",
            message="I slept 8 hours, even if someone mentions Mode 2 or vitals alert.",
            idempotency_key="idem_routine_ans_c5_3b",
        ),
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert http_trace[-1]["thinking_level"] == "MEDIUM"

    # 4d. daily_pulse (daily planned question on Day 2) -> ATHENA_GREETING (LOW)
    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="daily_pulse",
            sprint_number=1,
            sprint_day=1,
            idempotency_key="idem_daily_q_c5_3b",
        ),
    )
    # Note: on W1D1 if first_planned_question already ran in the window, _find_existing_daily_session_turn reuses it;
    # verify _resolve_athena_turn_clinical_task for daily_pulse directly as well:
    assert (
        athena_svc._resolve_athena_turn_clinical_task(
            AthenaChatRequest(event_type="daily_pulse"), cyc.cycle_id
        )
        == GeminiClinicalTask.ATHENA_GREETING
    )

    # 4e. Check G: user_message & out_of_turn_message with "Mode 2" / "vitals alert" stay ATHENA_CHAT_TURN (MEDIUM)
    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="user_message",
            message="I read about Mode 2 and vitals alert in the app guide, feeling fine today.",
            idempotency_key="idem_user_spoof_c5_3b",
        ),
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert http_trace[-1]["thinking_level"] == "MEDIUM"

    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="out_of_turn_message",
            message="What does Mode 2 vitals alert mean?",
            idempotency_key="idem_oot_spoof_c5_3b",
        ),
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert http_trace[-1]["thinking_level"] == "MEDIUM"

    # 4f. Check H: genuine server Mode 2 events (vitals_alert, mode2_update, wearable_event) -> ATHENA_MODE2_ALERT (HIGH)
    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="vitals_alert",
            vitals_alert=AthenaVitalsAlertContext(
                current_pulse=134,
                baseline_pulse=64,
                notes="Resting pulse spike",
            ),
            idempotency_key="idem_mode2_real_c5_3b",
        ),
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert http_trace[-1]["thinking_level"] == "HIGH"

    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="mode2_update",
            message="Pulse stabilized at 68 bpm",
            idempotency_key="idem_mode2_upd_c5_3b",
        ),
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert http_trace[-1]["thinking_level"] == "HIGH"

    http_trace.clear()
    await athena_svc.handle_turn(
        patient_id=pat.patient_id,
        cycle_id=cyc.cycle_id,
        request=AthenaChatRequest(
            event_type="wearable_event",
            message="Watch alert",
            idempotency_key="idem_mode2_wearable_c5_3b",
        ),
    )
    assert http_trace[-1]["model_id"] == "gemini-4-hydrogen"
    assert http_trace[-1]["thinking_level"] == "HIGH"

    # Check I for Athena reports in SQLite
    turn_reports = rep_repo.list_server_only(cycle_id=cyc.cycle_id, report_type="athena_chat_turn")
    assert all(r.model == "gemini-4-hydrogen" for r in turn_reports)
    log_reports = rep_repo.list_server_only(cycle_id=cyc.cycle_id, report_type="athena_clinical_log")
    assert all(r.model == "gemini-4-hydrogen" for r in log_reports)
    rq_reports = rep_repo.list_server_only(cycle_id=cyc.cycle_id, report_type="athena_routine_question")
    assert all(r.model == "gemini-4-hydrogen" for r in rq_reports)

    # 4. Weekly Consilium -> Deputy (gemini-4-neon), Chief (gemini-4-argon)
    from app.services.weekly_consilium_service import (
        WEEKLY_CHIEF_INTERNAL_REPORT_TYPE,
        WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
    )

    sprint_id = "sprint_cyc_c5_3b_w1"
    _seed_seven_day_athena_logs(db, cycle_id=cyc.cycle_id, sprint_id=sprint_id)
    weekly_svc = WeeklyConsiliumService(db=db, gateway=gw_attr)
    http_trace.clear()
    await weekly_svc.run_weekly_consilium(cycle_id=cyc.cycle_id, sprint_id=sprint_id)
    assert [c["model_id"] for c in http_trace] == ["gemini-4-neon", "gemini-4-argon"]
    w_dep_rep = rep_repo.list_server_only(
        cycle_id=cyc.cycle_id, report_type=WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE
    )[0]
    w_chief_rep = rep_repo.list_server_only(
        cycle_id=cyc.cycle_id, report_type=WEEKLY_CHIEF_INTERNAL_REPORT_TYPE
    )[0]
    assert w_dep_rep.model == "gemini-4-neon"
    assert w_chief_rep.model == "gemini-4-argon"

    # 5. Referral Document -> Step 1 Extractor (gemini-4-hydrogen), Step 2 Author (gemini-4-argon)
    weekly_svc.save_referral_lifecycle_state(
        cycle_id=cyc.cycle_id,
        patient_id=pat.patient_id,
        sprint_id=sprint_id,
        sprint_number=1,
        decision=ProReferralDecision(
            recommended=True,
            urgency="routine",
            target_specialties=["Cardiology"],
            clinical_reason_for_referral="Checkup",
        ),
    )
    db.commit()
    http_trace.clear()
    ref_svc = ReferralDocumentService(db=db, gateway=gw_attr)
    await ref_svc.generate_referral_document(cycle_id=cyc.cycle_id)
    assert [c["model_id"] for c in http_trace] == ["gemini-4-hydrogen", "gemini-4-argon"]
    ref_raw_rep = rep_repo.list_server_only(cycle_id=cyc.cycle_id, report_type="referral_doctor_document_raw")[0]
    ref_cli_rep = rep_repo.list_client_facing(cycle_id=cyc.cycle_id, report_type="referral_doctor_document")[0]
    assert ref_raw_rep.model == "gemini-4-argon"
    assert ref_raw_rep.content["flash_extractor_model"] == "gemini-4-hydrogen"
    assert ref_raw_rep.content["pro_author_model"] == "gemini-4-argon"
    assert ref_cli_rep.model == "gemini-4-argon"


@pytest.mark.anyio
async def test_c5_3c_default_target_matrix_precedence_generation_config_and_parallel_attribution(
    monkeypatch,
):
    """
    AEGIS C5.3-C Comprehensive Verification Suite:
    1. Exact Task-to-Model Default Matrix (Section 1 & Section 4):
       - Base roles stay unchanged (FLASH_LITE="gemini-3.5-flash-lite", FLASH="gemini-3.8-flash",
         PRO="gemini-4-argon", VISION="gemini-3.8-flash").
       - Default GeminiGateway() routes all 20 active GeminiClinicalTask members to their exact C5.3-C model:
         * Flash-Lite: ORGAN_SPECIALIST, LAB_OCR_STAGE1 -> gemini-3.5-flash-lite
         * Hydrogen: ANAMNESIS_M1, ECG_VISION, LAB_RECONCILER (regular & batch), REFERRAL_EXTRACTOR,
           ATHENA_GREETING (greeting/question/wrapup/reminder), ATHENA_CHAT_TURN, ATHENA_MODE2_ALERT,
           ATHENA_WEEKLY_PLAN, ATHENA_DAILY_JOURNAL, WELLNESS_DAILY -> gemini-4-hydrogen
         * Neon: PRIMARY_DEPUTY, NEO_DEPUTY, WEEKLY_DEPUTY, LAB_REVISION_DEPUTY (interactive & background) -> gemini-4-neon
         * Argon: PRIMARY_CHIEF, NEO_CHIEF, WEEKLY_CHIEF, LAB_REVISION_CHIEF (interactive & background),
           REFERRAL_CHIEF -> gemini-4-argon
       - Unmapped base role calls (e.g. legacy Stage 6A VisionOcrModelOutput on VISION, or raw FLASH)
         stay on gemini-3.8-flash.
       - gemini-4-carbon is NOT active by default in any task.
    2. 4-Tier Priority Order (Section 2):
       (1) explicit constructor task_models > (2) task-specific Settings/env override
       > (3) group fallback (AEGIS_GEMINI_DEPUTY_MODEL / DEPUTY_SYNTHESIS, AEGIS_GEMINI_ATHENA_MODEL,
         AEGIS_GEMINI_PRIMARY_CHIEF_MODEL) > (4) C5.3-C default task matrix / base role.
    3. Snapshot of generationConfig Before and After Model Switching (Section 3):
       - thinkingConfig is absent (None) by default across all tasks.
       - maxOutputTokens (16384 default, 32768 for Stage 2 OCR) and responseMimeType are identical.
       - timeout_seconds (90.0) and max_retries (3) are unchanged.
    4. Concurrent Attribution Verification (Section 5):
       - Parallel 8 organ specialists (asyncio.gather).
       - Parallel calls to different clinical_task values on a shared GeminiGateway instance.
       - Parallel calls to the SAME clinical_task with different model overrides on a shared GeminiGateway
         instance (verifying ContextVar isolation).
       - Failed calls and retries do not corrupt resolve_gateway_report_model().
    """
    import asyncio
    from app.services.gemini_gateway import (
        C5_3C_DEFAULT_TASK_MODELS,
        C5_3D_DEFAULT_TASK_THINKING_LEVELS,
        resolve_gateway_report_model,
    )

    recorded: List[Dict[str, Any]] = []

    async def transport_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        url_path = request.url.path
        model_id = url_path.split("/models/")[1].split(":")[0]
        gen_cfg = body.get("generationConfig") or {}
        recorded.append(
            {
                "url_path": url_path,
                "model_id": model_id,
                "gen_cfg": gen_cfg,
            }
        )
        return httpx.Response(200, json=_build_gemini_response_with_thought({"ok": True}))

    # =========================================================================
    # 1. Default C5.3-C Target Matrix, C5.3-D Thinking Matrix & Base Role Preservation
    # =========================================================================
    gw_default = GeminiGateway(
        api_key="mock_c5_3c_key",
        transport=httpx.MockTransport(transport_handler),
    )

    # Base roles must remain untouched
    assert gw_default.flash_lite_model == "gemini-3.5-flash-lite"
    assert gw_default.flash_model == "gemini-3.8-flash"
    assert gw_default.pro_model == "gemini-4-argon"
    assert gw_default.vision_model == "gemini-3.8-flash"
    assert gw_default.timeout_seconds == float(Settings().gemini_timeout_seconds)
    assert gw_default.max_retries == int(Settings().gemini_max_retries)

    expected_c5_3c_3d_matrix = [
        # Flash-Lite
        (GeminiModelRole.FLASH_LITE, GeminiClinicalTask.ORGAN_SPECIALIST, "SystemAgentOutput", "gemini-3.5-flash-lite", "MEDIUM"),
        (GeminiModelRole.FLASH_LITE, GeminiClinicalTask.ORGAN_SPECIALIST, "NeoSystemAgentOutput", "gemini-3.5-flash-lite", "MEDIUM"),
        (GeminiModelRole.FLASH_LITE, GeminiClinicalTask.LAB_OCR_STAGE1, "VisionOcrPageExtraction", "gemini-3.5-flash-lite", "MINIMAL"),
        # Hydrogen
        (GeminiModelRole.FLASH, GeminiClinicalTask.ANAMNESIS_M1, "AnamnesisModelOutput", "gemini-4-hydrogen", "MEDIUM"),
        (GeminiModelRole.VISION, GeminiClinicalTask.ECG_VISION, "VisionEcgModelOutput", "gemini-4-hydrogen", "MEDIUM"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.LAB_RECONCILER, "VisionOcrReconciliationOutput", "gemini-4-hydrogen", "MEDIUM"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.LAB_RECONCILER, "VisionOcrBatchReconciliationOutput", "gemini-4-hydrogen", "MEDIUM"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.REFERRAL_EXTRACTOR, "ReferralClinicalHistoryExtraction", "gemini-4-hydrogen", "MEDIUM"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.ATHENA_GREETING, "AthenaWeeklyWrapupOutput", "gemini-4-hydrogen", "LOW"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.ATHENA_GREETING, "AthenaReferralReminderOutput", "gemini-4-hydrogen", "LOW"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.ATHENA_CHAT_TURN, None, "gemini-4-hydrogen", "MEDIUM"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.ATHENA_MODE2_ALERT, None, "gemini-4-hydrogen", "HIGH"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.ATHENA_WEEKLY_PLAN, "AthenaWeeklyPlanRecord", "gemini-4-hydrogen", "MEDIUM"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.ATHENA_DAILY_JOURNAL, "AthenaDailyAssessmentModelOutput", "gemini-4-hydrogen", "MEDIUM"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.WELLNESS_DAILY, "WellnessModelOutput", "gemini-4-hydrogen", "LOW"),
        # Neon
        (GeminiModelRole.FLASH, GeminiClinicalTask.PRIMARY_DEPUTY, "FlashMasterOutput", "gemini-4-neon", "HIGH"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.NEO_DEPUTY, "NeoFlashMasterOutput", "gemini-4-neon", "HIGH"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.WEEKLY_DEPUTY, "WeeklyFlashMasterOutput", "gemini-4-neon", "HIGH"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.LAB_REVISION_DEPUTY, "LabRevisionFlashMasterOutput", "gemini-4-neon", "HIGH"),
        (GeminiModelRole.FLASH, GeminiClinicalTask.LAB_REVISION_DEPUTY, "BackgroundLabRevisionDeputyOutput", "gemini-4-neon", "HIGH"),
        # Argon
        (GeminiModelRole.PRO, GeminiClinicalTask.PRIMARY_CHIEF, "ProMasterOutput", "gemini-4-argon", "HIGH"),
        (GeminiModelRole.PRO, GeminiClinicalTask.NEO_CHIEF, "NeoProMasterOutput", "gemini-4-argon", "HIGH"),
        (GeminiModelRole.PRO, GeminiClinicalTask.WEEKLY_CHIEF, "WeeklyProMasterOutput", "gemini-4-argon", "HIGH"),
        (GeminiModelRole.PRO, GeminiClinicalTask.LAB_REVISION_CHIEF, "BackgroundLabRevisionChiefOutput", "gemini-4-argon", "HIGH"),
        (GeminiModelRole.PRO, GeminiClinicalTask.REFERRAL_CHIEF, "ReferralDoctorDocumentOutput", "gemini-4-argon", "HIGH"),
    ]

    for role, task, schema_name, expected_model, expected_thinking in expected_c5_3c_3d_matrix:
        recorded.clear()
        await gw_default.generate_raw_text(
            "Test clinical payload",
            model=role,
            _schema_name=schema_name,
            clinical_task=task if schema_name is None else None,
        )
        assert recorded[-1]["url_path"] == f"/v1beta/models/{expected_model}:generateContent"
        assert recorded[-1]["model_id"] == expected_model
        assert resolve_gateway_report_model(gw_default, role, task) == expected_model
        assert "gemini-4-carbon" not in recorded[-1]["url_path"]
        # C5.3-D: Verify exact thinkingLevel per task
        assert recorded[-1]["gen_cfg"].get("thinkingConfig") == {"thinkingLevel": expected_thinking}
        assert C5_3D_DEFAULT_TASK_THINKING_LEVELS[task].upper() == expected_thinking

    # Legacy Stage 6A VisionOcrModelOutput on VISION role must stay on base vision_model ("gemini-3.8-flash")
    recorded.clear()
    await gw_default.generate_raw_text(
        "Legacy Stage 6A single-pass OCR",
        model=GeminiModelRole.VISION,
        _schema_name="VisionOcrModelOutput",
    )
    assert recorded[-1]["url_path"] == "/v1beta/models/gemini-3.8-flash:generateContent"

    # Generic unmapped FLASH call without clinical_task or schema must stay on base flash_model ("gemini-3.8-flash")
    recorded.clear()
    await gw_default.generate_raw_text(
        "Generic unmapped flash request",
        model=GeminiModelRole.FLASH,
    )
    assert recorded[-1]["url_path"] == "/v1beta/models/gemini-3.8-flash:generateContent"

    # =========================================================================
    # 2. 4-Tier Priority Order Verification (Section 2)
    # =========================================================================
    # Tier 3: Group env fallback (AEGIS_GEMINI_DEPUTY_MODEL, AEGIS_GEMINI_ATHENA_MODEL, AEGIS_GEMINI_PRIMARY_CHIEF_MODEL)
    # overrides Tier 4 (C5.3-C default) when task-specific env is not set
    monkeypatch.setenv("AEGIS_GEMINI_DEPUTY_MODEL", "gemini-group-deputy-override")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_MODEL", "gemini-group-athena-override")
    monkeypatch.setenv("AEGIS_GEMINI_PRIMARY_CHIEF_MODEL", "gemini-group-chief-override")

    gw_tier3 = GeminiGateway(
        api_key="mock_c5_3c_key",
        transport=httpx.MockTransport(transport_handler),
    )
    for dep_task in (
        GeminiClinicalTask.PRIMARY_DEPUTY,
        GeminiClinicalTask.NEO_DEPUTY,
        GeminiClinicalTask.WEEKLY_DEPUTY,
        GeminiClinicalTask.LAB_REVISION_DEPUTY,
    ):
        assert gw_tier3.resolve_clinical_routing(GeminiModelRole.FLASH, clinical_task=dep_task)[1] == "gemini-group-deputy-override"
    # REFERRAL_EXTRACTOR must NOT be affected by AEGIS_GEMINI_DEPUTY_MODEL
    assert (
        gw_tier3.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.REFERRAL_EXTRACTOR
        )[1]
        == "gemini-4-hydrogen"
    )
    for ath_task in (
        GeminiClinicalTask.ATHENA_GREETING,
        GeminiClinicalTask.ATHENA_CHAT_TURN,
        GeminiClinicalTask.ATHENA_MODE2_ALERT,
        GeminiClinicalTask.ATHENA_WEEKLY_PLAN,
        GeminiClinicalTask.ATHENA_DAILY_JOURNAL,
    ):
        assert gw_tier3.resolve_clinical_routing(GeminiModelRole.FLASH, clinical_task=ath_task)[1] == "gemini-group-athena-override"
    for ch_task in (
        GeminiClinicalTask.PRIMARY_CHIEF,
        GeminiClinicalTask.NEO_CHIEF,
        GeminiClinicalTask.LAB_REVISION_CHIEF,
    ):
        assert gw_tier3.resolve_clinical_routing(GeminiModelRole.PRO, clinical_task=ch_task)[1] == "gemini-group-chief-override"

    # Tier 2: Task-specific env override beats Tier 3 (group env) and Tier 4 (C5.3-C default)
    monkeypatch.setenv("AEGIS_GEMINI_PRIMARY_DEPUTY_MODEL", "gemini-tier2-primary-deputy")
    monkeypatch.setenv("AEGIS_GEMINI_ATHENA_CHAT_MODEL", "gemini-tier2-athena-chat")
    monkeypatch.setenv("AEGIS_GEMINI_NEO_CHIEF_MODEL", "gemini-tier2-neo-chief")

    gw_tier2 = GeminiGateway(
        api_key="mock_c5_3c_key",
        transport=httpx.MockTransport(transport_handler),
    )
    assert (
        gw_tier2.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.PRIMARY_DEPUTY
        )[1]
        == "gemini-tier2-primary-deputy"
    )
    assert (
        gw_tier2.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.NEO_DEPUTY
        )[1]
        == "gemini-group-deputy-override"
    )
    assert (
        gw_tier2.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.ATHENA_CHAT_TURN
        )[1]
        == "gemini-tier2-athena-chat"
    )
    assert (
        gw_tier2.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.ATHENA_GREETING
        )[1]
        == "gemini-group-athena-override"
    )
    assert (
        gw_tier2.resolve_clinical_routing(
            GeminiModelRole.PRO, clinical_task=GeminiClinicalTask.NEO_CHIEF
        )[1]
        == "gemini-tier2-neo-chief"
    )

    # Tier 1: Explicit constructor task_models beats Tier 2, Tier 3, and Tier 4
    gw_tier1 = GeminiGateway(
        api_key="mock_c5_3c_key",
        task_models={
            GeminiClinicalTask.PRIMARY_DEPUTY: "gemini-tier1-explicit-primary-deputy",
            GeminiClinicalTask.ATHENA_CHAT_TURN: "gemini-tier1-explicit-athena-chat",
        },
        transport=httpx.MockTransport(transport_handler),
    )
    assert (
        gw_tier1.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.PRIMARY_DEPUTY
        )[1]
        == "gemini-tier1-explicit-primary-deputy"
    )
    assert (
        gw_tier1.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.ATHENA_CHAT_TURN
        )[1]
        == "gemini-tier1-explicit-athena-chat"
    )

    # Also verify 4-tier thinking level precedence (C5.3-D):
    # Tier 3 group env override -> Tier 2 task-specific env override -> Tier 1 explicit task_thinking_levels
    monkeypatch.setenv("AEGIS_GEMINI_DEPUTY_THINKING_LEVEL", "low")
    monkeypatch.setenv("AEGIS_GEMINI_PRIMARY_CHIEF_THINKING_LEVEL", "medium")
    gw_th_tier3 = GeminiGateway(
        api_key="mock_c5_3c_key",
        transport=httpx.MockTransport(transport_handler),
    )
    for dep_task in (
        GeminiClinicalTask.PRIMARY_DEPUTY,
        GeminiClinicalTask.NEO_DEPUTY,
        GeminiClinicalTask.WEEKLY_DEPUTY,
        GeminiClinicalTask.LAB_REVISION_DEPUTY,
    ):
        assert (
            gw_th_tier3.resolve_clinical_routing(GeminiModelRole.FLASH, clinical_task=dep_task)[2]
            == "low"
        )
    # REFERRAL_EXTRACTOR must remain MEDIUM (not affected by AEGIS_GEMINI_DEPUTY_THINKING_LEVEL)
    assert (
        gw_th_tier3.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.REFERRAL_EXTRACTOR
        )[2]
        == "medium"
    )
    for ch_task in (
        GeminiClinicalTask.PRIMARY_CHIEF,
        GeminiClinicalTask.NEO_CHIEF,
        GeminiClinicalTask.LAB_REVISION_CHIEF,
    ):
        assert (
            gw_th_tier3.resolve_clinical_routing(GeminiModelRole.PRO, clinical_task=ch_task)[2]
            == "medium"
        )

    monkeypatch.setenv("AEGIS_GEMINI_PRIMARY_DEPUTY_THINKING_LEVEL", "xhigh")
    monkeypatch.setenv("AEGIS_GEMINI_NEO_CHIEF_THINKING_LEVEL", "low")
    gw_th_tier2 = GeminiGateway(
        api_key="mock_c5_3c_key",
        transport=httpx.MockTransport(transport_handler),
    )
    assert (
        gw_th_tier2.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.PRIMARY_DEPUTY
        )[2]
        == "xhigh"
    )
    assert (
        gw_th_tier2.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.NEO_DEPUTY
        )[2]
        == "low"
    )
    assert (
        gw_th_tier2.resolve_clinical_routing(
            GeminiModelRole.PRO, clinical_task=GeminiClinicalTask.NEO_CHIEF
        )[2]
        == "low"
    )

    gw_th_tier1 = GeminiGateway(
        api_key="mock_c5_3c_key",
        task_thinking_levels={
            GeminiClinicalTask.PRIMARY_DEPUTY: "medium",
            GeminiClinicalTask.NEO_CHIEF: "high",
        },
        transport=httpx.MockTransport(transport_handler),
    )
    assert (
        gw_th_tier1.resolve_clinical_routing(
            GeminiModelRole.FLASH, clinical_task=GeminiClinicalTask.PRIMARY_DEPUTY
        )[2]
        == "medium"
    )
    assert (
        gw_th_tier1.resolve_clinical_routing(
            GeminiModelRole.PRO, clinical_task=GeminiClinicalTask.NEO_CHIEF
        )[2]
        == "high"
    )

    # Clean up env overrides before Section 3 & 5 checks
    for env_key in (
        "AEGIS_GEMINI_DEPUTY_MODEL",
        "AEGIS_GEMINI_ATHENA_MODEL",
        "AEGIS_GEMINI_PRIMARY_CHIEF_MODEL",
        "AEGIS_GEMINI_PRIMARY_DEPUTY_MODEL",
        "AEGIS_GEMINI_ATHENA_CHAT_MODEL",
        "AEGIS_GEMINI_NEO_CHIEF_MODEL",
        "AEGIS_GEMINI_DEPUTY_THINKING_LEVEL",
        "AEGIS_GEMINI_PRIMARY_CHIEF_THINKING_LEVEL",
        "AEGIS_GEMINI_PRIMARY_DEPUTY_THINKING_LEVEL",
        "AEGIS_GEMINI_NEO_CHIEF_THINKING_LEVEL",
    ):
        monkeypatch.delenv(env_key, raising=False)

    # =========================================================================
    # 3. Snapshot of generationConfig Before vs After Model Switching (Section 3)
    # =========================================================================
    # Pre-C5.3-C baseline gateway (where task_models map to old base role models)
    gw_pre_c5_3c = GeminiGateway(
        api_key="mock_c5_3c_key",
        task_models={
            task: (
                "gemini-3.5-flash-lite"
                if task in (GeminiClinicalTask.ORGAN_SPECIALIST, GeminiClinicalTask.LAB_OCR_STAGE1)
                else (
                    "gemini-4-argon"
                    if task
                    in (
                        GeminiClinicalTask.PRIMARY_CHIEF,
                        GeminiClinicalTask.NEO_CHIEF,
                        GeminiClinicalTask.WEEKLY_CHIEF,
                        GeminiClinicalTask.LAB_REVISION_CHIEF,
                        GeminiClinicalTask.REFERRAL_CHIEF,
                    )
                    else "gemini-3.8-flash"
                )
            )
            for task in C5_3C_DEFAULT_TASK_MODELS
        },
        transport=httpx.MockTransport(transport_handler),
    )
    gw_post_c5_3c = GeminiGateway(
        api_key="mock_c5_3c_key",
        transport=httpx.MockTransport(transport_handler),
    )

    for role, task, schema_name, _, expected_thinking in expected_c5_3c_3d_matrix:
        mime = "text/plain" if schema_name is None else "application/json"
        max_tokens = 32768 if task == GeminiClinicalTask.LAB_RECONCILER else 16384
        recorded.clear()
        await gw_pre_c5_3c.generate_raw_text(
            "Snapshot test",
            model=role,
            response_mime_type=mime,
            max_output_tokens=max_tokens,
            _schema_name=schema_name,
            clinical_task=task if schema_name is None else None,
        )
        pre_gen_cfg = dict(recorded[-1]["gen_cfg"])

        recorded.clear()
        await gw_post_c5_3c.generate_raw_text(
            "Snapshot test",
            model=role,
            response_mime_type=mime,
            max_output_tokens=max_tokens,
            _schema_name=schema_name,
            clinical_task=task if schema_name is None else None,
        )
        post_gen_cfg = dict(recorded[-1]["gen_cfg"])

        # generationConfig snapshot must match exact C5.3-D thinkingConfig, responseMimeType, and maxOutputTokens
        assert pre_gen_cfg == post_gen_cfg == {
            "responseMimeType": mime,
            "maxOutputTokens": max_tokens,
            "thinkingConfig": {"thinkingLevel": expected_thinking},
        }

    # =========================================================================
    # 4. Concurrent Attribution Verification (Section 5)
    # =========================================================================
    async def delayed_transport(request: httpx.Request) -> httpx.Response:
        url_path = request.url.path
        model_id = url_path.split("/models/")[1].split(":")[0]
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = json.dumps(body.get("contents") or [], ensure_ascii=False)
        if "DELAY_LONG" in prompt_text:
            await asyncio.sleep(0.03)
        elif "DELAY_SHORT" in prompt_text:
            await asyncio.sleep(0.005)
        else:
            await asyncio.sleep(0.01)
        if "FORCE_503" in prompt_text:
            return httpx.Response(503, text='{"error":{"message":"Simulated failure"}}')
        return httpx.Response(200, json=_build_gemini_response_with_thought({"model": model_id}))

    gw_shared = GeminiGateway(
        api_key="mock_shared_key",
        max_retries=1,
        transport=httpx.MockTransport(delayed_transport),
    )

    # 5a. Parallel 8 organ specialists (asyncio.gather)
    async def _run_organ_specialist(sys_key: str) -> str:
        await gw_shared.generate_raw_text(
            f"Specialist {sys_key}",
            model=GeminiModelRole.FLASH_LITE,
            _schema_name="SystemAgentOutput",
            clinical_task=GeminiClinicalTask.ORGAN_SPECIALIST,
        )
        return resolve_gateway_report_model(
            gw_shared,
            GeminiModelRole.FLASH_LITE,
            GeminiClinicalTask.ORGAN_SPECIALIST,
        )

    organ_models = await asyncio.gather(*[_run_organ_specialist(k) for k in SYSTEM_KEYS])
    assert organ_models == ["gemini-3.5-flash-lite"] * 8

    # 5b. Parallel calls across different clinical_tasks on the same shared GeminiGateway
    async def _run_task_call(
        role: GeminiModelRole,
        task: Optional[GeminiClinicalTask],
        schema_name: Optional[str],
        delay_tag: str,
    ) -> str:
        await gw_shared.generate_raw_text(
            f"Task call {delay_tag}",
            model=role,
            _schema_name=schema_name,
            clinical_task=task,
        )
        await asyncio.sleep(0.01)
        return resolve_gateway_report_model(gw_shared, role, task)

    mixed_results = await asyncio.gather(
        _run_task_call(
            GeminiModelRole.FLASH_LITE,
            GeminiClinicalTask.ORGAN_SPECIALIST,
            "SystemAgentOutput",
            "DELAY_LONG",
        ),
        _run_task_call(
            GeminiModelRole.FLASH,
            GeminiClinicalTask.PRIMARY_DEPUTY,
            "FlashMasterOutput",
            "DELAY_SHORT",
        ),
        _run_task_call(
            GeminiModelRole.FLASH,
            GeminiClinicalTask.REFERRAL_EXTRACTOR,
            "ReferralClinicalHistoryExtraction",
            "DELAY_LONG",
        ),
        _run_task_call(
            GeminiModelRole.PRO,
            GeminiClinicalTask.PRIMARY_CHIEF,
            "ProMasterOutput",
            "DELAY_SHORT",
        ),
        _run_task_call(
            GeminiModelRole.FLASH,
            GeminiClinicalTask.ATHENA_CHAT_TURN,
            None,
            "DELAY_LONG",
        ),
    )
    assert mixed_results == [
        "gemini-3.5-flash-lite",
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-4-argon",
        "gemini-4-hydrogen",
    ]

    # 5c. Parallel calls to the SAME clinical_task with different model overrides on a shared GeminiGateway
    # (Proves ContextVar prevents coroutine B from overwriting coroutine A's attribution before report save!)
    async def _coroutine_a_argon() -> str:
        await gw_shared.generate_raw_text(
            "Referral Chief A DELAY_SHORT",
            model=GeminiModelRole.PRO,
            _schema_name="ReferralDoctorDocumentOutput",
            clinical_task=GeminiClinicalTask.REFERRAL_CHIEF,
        )
        # Suspend while coroutine B completes with gemini-4-carbon on the same shared gateway
        await asyncio.sleep(0.04)
        return resolve_gateway_report_model(
            gw_shared,
            GeminiModelRole.PRO,
            GeminiClinicalTask.REFERRAL_CHIEF,
        )

    async def _coroutine_b_carbon() -> str:
        await asyncio.sleep(0.01)
        await gw_shared.generate_raw_text(
            "Referral Chief B DELAY_SHORT",
            model="gemini-4-carbon",
            _schema_name="ReferralDoctorDocumentOutput",
            clinical_task=GeminiClinicalTask.REFERRAL_CHIEF,
        )
        return resolve_gateway_report_model(
            gw_shared,
            GeminiModelRole.PRO,
            GeminiClinicalTask.REFERRAL_CHIEF,
        )

    model_a, model_b = await asyncio.gather(_coroutine_a_argon(), _coroutine_b_carbon())
    assert model_a == "gemini-4-argon"
    assert model_b == "gemini-4-carbon"

    # 5d. Failed call (HTTP 503) does NOT overwrite last resolved model attribution
    await gw_shared.generate_raw_text(
        "Primary Deputy success",
        model=GeminiModelRole.FLASH,
        _schema_name="FlashMasterOutput",
        clinical_task=GeminiClinicalTask.PRIMARY_DEPUTY,
    )
    assert (
        resolve_gateway_report_model(
            gw_shared, GeminiModelRole.FLASH, GeminiClinicalTask.PRIMARY_DEPUTY
        )
        == "gemini-4-neon"
    )
    with pytest.raises(GeminiTransientError):
        await gw_shared.generate_raw_text(
            "Primary Deputy FORCE_503",
            model="gemini-failed-override-model",
            _schema_name="FlashMasterOutput",
            clinical_task=GeminiClinicalTask.PRIMARY_DEPUTY,
        )
    # Must still resolve to "gemini-4-neon", not "gemini-failed-override-model"
    assert (
        resolve_gateway_report_model(
            gw_shared, GeminiModelRole.FLASH, GeminiClinicalTask.PRIMARY_DEPUTY
        )
        == "gemini-4-neon"
    )
