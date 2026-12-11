"""
Deterministic Zero-Live-API Mock Transport for AEGIS Stage 1 Full System Mock Simulation.

Intercepts EVERY GeminiGateway HTTP call at the httpx.AsyncBaseTransport boundary so that:
- Real GeminiGateway routing, Pydantic schema validation, retries, and DB persistence run untouched.
- Real Google Gemini APIs are NEVER contacted (verified via network transport guard).
- Every AI invocation is recorded with virtual timestamp, resolved model, clinical role,
  patient_id, cycle_id, and outcome for the Stage 1 Model Invocation Matrix & Event Trace.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import httpx

from app.services.gemini_gateway import get_current_audit_context


CANONICAL_BACKEND_SYSTEM_KEYS = (
    "cvs",
    "gi_tract",
    "respiratory",
    "nervous",
    "musculoskeletal",
    "kidneys",
    "immune",
    "endocrine",
)

INITIAL_CHIEF_DASHBOARD_STATUSES: Dict[str, str] = {
    "nervous": "optimal",
    "respiratory": "optimal",
    "gi_tract": "attention",
    "immune_blood": "optimal",
    "endocrine": "noData",
    "cardiovascular": "attention",
    "renal": "optimal",
    "musculoskeletal": "priority",
}

NEO_CHIEF_DASHBOARD_STATUSES: Dict[str, str] = {
    "nervous": "optimal",
    "respiratory": "optimal",
    "gi_tract": "optimal",
    "immune_blood": "optimal",
    "endocrine": "optimal",
    "cardiovascular": "optimal",
    "renal": "optimal",
    "musculoskeletal": "attention",
}


class VirtualClock:
    """Deterministic event-driven virtual UTC clock for 7-day & accelerated simulations."""

    def __init__(self, start_utc: datetime) -> None:
        if start_utc.tzinfo is None:
            start_utc = start_utc.replace(tzinfo=timezone.utc)
        self._now = start_utc

    def now(self) -> datetime:
        return self._now

    def set(self, dt: datetime) -> datetime:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        self._now = dt
        return self._now

    def advance(self, delta) -> datetime:
        self._now = self._now + delta
        return self._now

    def iso(self) -> str:
        return self._now.isoformat().replace("+00:00", "Z")


@dataclass
class ModelInvocationRecord:
    seq: int
    virtual_timestamp: str
    resolved_model: str
    inferred_role: str
    stage: Optional[str]
    patient_id: Optional[str]
    cycle_id: Optional[str]
    mime_type: str
    thinking_level: Optional[str]
    status_code: int
    outcome: str


def _wrap_gemini_text_response(text: str) -> Dict[str, Any]:
    """Wraps text/JSON in canonical Gemini generateContent HTTP response (no usageMetadata to avoid file I/O)."""
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": text}],
                },
                "finishReason": "STOP",
            }
        ]
    }


def _extract_system_instruction_text(body: Dict[str, Any]) -> str:
    chunks: List[str] = []
    sys_inst = body.get("systemInstruction")
    if isinstance(sys_inst, dict):
        for p in sys_inst.get("parts") or []:
            if isinstance(p, dict) and p.get("text"):
                chunks.append(str(p["text"]))
    return "\n".join(chunks)


def _has_inline_image(body: Dict[str, Any]) -> bool:
    for c in body.get("contents") or []:
        if isinstance(c, dict):
            for p in c.get("parts") or []:
                if isinstance(p, dict) and p.get("inlineData"):
                    return True
    return False


def _extract_full_prompt_text(body: Dict[str, Any]) -> str:
    chunks: List[str] = []
    sys_inst = body.get("systemInstruction")
    if isinstance(sys_inst, dict):
        for p in sys_inst.get("parts") or []:
            if isinstance(p, dict) and p.get("text"):
                chunks.append(str(p["text"]))
    for c in body.get("contents") or []:
        if isinstance(c, dict):
            for p in c.get("parts") or []:
                if isinstance(p, dict) and p.get("text"):
                    chunks.append(str(p["text"]))
    return "\n".join(chunks)


def _extract_last_user_text(body: Dict[str, Any]) -> str:
    contents = body.get("contents") or []
    for c in reversed(contents):
        if isinstance(c, dict):
            parts = c.get("parts") or []
            texts = [str(p["text"]) for p in parts if isinstance(p, dict) and p.get("text")]
            if texts:
                return "\n".join(texts)
    return ""


def _build_8_user_system_reports(
    *,
    report_date: str,
    prefix: str,
    structured_update_mode: bool = False,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for sys_key in CANONICAL_BACKEND_SYSTEM_KEYS:
        if sys_key == "endocrine" and prefix == "INITIAL":
            summary = "Insufficient endocrine laboratory markers in this baseline cycle."
        else:
            summary = (
                f"{prefix} synthetic Neon clinical synthesis for {sys_key}: "
                f"structured observations integrated from baseline vitals and laboratory ledger ({report_date})."
            )
        if structured_update_mode:
            changed = sys_key in ("cvs", "musculoskeletal")
            if not changed:
                summary = (
                    f"{prefix} update for {sys_key} ({report_date}): available new data does not provide "
                    "sufficient grounds to change the previous assessment; no changes observed."
                )
            out[sys_key] = {
                "summary": summary,
                "has_changes": changed,
            }
        else:
            out[sys_key] = summary
    return out


def _default_ocr_markers(report_date: str) -> List[Dict[str, Any]]:
    return [
        {
            "original_name": "LDL Cholesterol",
            "marker_key": "ldl_cholesterol",
            "raw_value": "3.4",
            "numeric_value": 3.4,
            "unit": "mmol/L",
            "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0"},
            "sample_date": report_date,
            "category_id": "lipids",
            "category": "lipids",
            "is_uncertain": False,
            "is_critical_flag": False,
            "requires_user_verification": False,
            "is_recognition_ambiguous": False,
            "row_id": "r1",
            "source_row_ids": ["r1"],
            "page_number": 1,
        },
        {
            "original_name": "Fasting Glucose",
            "marker_key": "fasting_glucose",
            "raw_value": "5.1",
            "numeric_value": 5.1,
            "unit": "mmol/L",
            "reference_range": {"low": 3.9, "high": 5.6, "text": "3.9 - 5.6"},
            "sample_date": report_date,
            "category_id": "biochemistry",
            "category": "biochemistry",
            "is_uncertain": False,
            "is_critical_flag": False,
            "requires_user_verification": False,
            "is_recognition_ambiguous": False,
            "row_id": "r2",
            "source_row_ids": ["r2"],
            "page_number": 1,
        },
        {
            "original_name": "hs-CRP",
            "marker_key": "hs_crp",
            "raw_value": "2.4",
            "numeric_value": 2.4,
            "unit": "mg/L",
            "reference_range": {"low": 0.0, "high": 1.0, "text": "< 1.0"},
            "sample_date": report_date,
            "category_id": "inflammation_immune",
            "category": "inflammation_immune",
            "is_uncertain": False,
            "is_critical_flag": False,
            "requires_user_verification": False,
            "is_recognition_ambiguous": False,
            "row_id": "r3",
            "source_row_ids": ["r3"],
            "page_number": 1,
        },
        {
            "original_name": "Creatinine",
            "marker_key": "creatinine",
            "raw_value": "82",
            "numeric_value": 82.0,
            "unit": "umol/L",
            "reference_range": {"low": 62.0, "high": 106.0, "text": "62 - 106"},
            "sample_date": report_date,
            "category_id": "biochemistry",
            "category": "biochemistry",
            "is_uncertain": False,
            "is_critical_flag": False,
            "requires_user_verification": False,
            "is_recognition_ambiguous": False,
            "row_id": "r4",
            "source_row_ids": ["r4"],
            "page_number": 1,
        },
        {
            "original_name": "Hemoglobin",
            "marker_key": "hemoglobin",
            "raw_value": "148",
            "numeric_value": 148.0,
            "unit": "g/L",
            "reference_range": {"low": 132.0, "high": 173.0, "text": "132 - 173"},
            "sample_date": report_date,
            "category_id": "cbc",
            "category": "cbc",
            "is_uncertain": False,
            "is_critical_flag": False,
            "requires_user_verification": False,
            "is_recognition_ambiguous": False,
            "row_id": "r5",
            "source_row_ids": ["r5"],
            "page_number": 1,
        },
    ]


class Stage1DeterministicMockTransport(httpx.AsyncBaseTransport):
    """
    Deterministic MockTransport handling ALL 28 Backend AI call paths with real Pydantic
    schema validation and configurable fault injection.
    """

    def __init__(
        self,
        clock: VirtualClock,
        *,
        weekly_referral_recommended: bool = True,
        initial_statuses: Optional[Dict[str, str]] = None,
        neo_statuses: Optional[Dict[str, str]] = None,
    ) -> None:
        self.clock = clock
        self.weekly_referral_recommended = weekly_referral_recommended
        self.initial_statuses = dict(initial_statuses or INITIAL_CHIEF_DASHBOARD_STATUSES)
        self.neo_statuses = dict(neo_statuses or NEO_CHIEF_DASHBOARD_STATUSES)
        self.invocations: List[ModelInvocationRecord] = []
        self._seq = 0

        # Configurable per-call or per-role fault injection for resilience tests
        self.fault_queue_by_role: Dict[str, List[str]] = {}
        # Dynamic Athena chat directives
        self.next_athena_visit_confirmed: bool = False
        self.next_athena_conversational_emergency: bool = False
        self.next_athena_test_only_sos: bool = False
        self.lab_ocr_marker_overrides: Optional[List[Dict[str, Any]]] = None

    def enqueue_fault(self, role_key: str, fault_type: str) -> None:
        """fault_type in ('http_500', 'timeout', 'malformed_json', 'schema_violation')."""
        self.fault_queue_by_role.setdefault(role_key, []).append(fault_type)

    def role_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for rec in self.invocations:
            counts[rec.inferred_role] = counts.get(rec.inferred_role, 0) + 1
        return counts

    def _infer_role(
        self,
        *,
        resolved_model: str,
        mime_type: str,
        thinking_level: Optional[str],
        sys_prompt: str,
        full_prompt: str,
        has_inline_image: bool,
        stage: Optional[str],
    ) -> str:
        sys_low = sys_prompt.lower()
        low = full_prompt.lower()
        st = (stage or "").lower()
        # Use systemInstruction primarily so embedded prior reports/ECG/labs in contents never misroute!
        primary = sys_low if sys_low.strip() else low

        if mime_type == "application/json":
            # 1. Multimodal Vision (inline image present)
            if has_inline_image:
                if "ecg_summary" in primary or "qtc_interval_ms" in primary or "ecg" in primary or "ecg_vision" in st:
                    return "ECG_VISION"
                return "LAB_OCR_STAGE1"

            # 2. Referral document pipeline (100% unambiguous step markers)
            if (
                "referral document cascade step 1 of 2" in primary
                or "referral document cascade step 1 of 2" in low
                or "clinical history extractor" in low
                or "health observation history extractor" in primary
                or "<referral_clinical_snapshot_data>" in low
            ):
                return "REFERRAL_EXTRACTOR"
            if (
                "referral document cascade step 2 of 2" in primary
                or "referral document cascade step 2 of 2" in low
                or "health observation document author" in primary
                or "<referral_document_input_data>" in low
                or "informational_disclaimer" in primary
                or "questions_and_examinations_for_clinician" in primary
            ):
                return "REFERRAL_CHIEF"

            # 3. Lab Reconciler (no inline image)
            if "reconciled_markers" in primary or "study_linkages" in primary or "lab_reconciler" in st:
                return "LAB_RECONCILER"
            if "lab_ocr" in st:
                return "LAB_OCR_STAGE1"
            if "ecg_vision" in st:
                return "ECG_VISION"

            # 4. Background Lab Revision Deputy & Chief
            if "background comparative lab-revision" in primary or "background comparative lab-revision" in low or ("deputy_synthesis" in low and "specialist_discrepancies" in low):
                return "LAB_REVISION_DEPUTY_BG"
            if "supreme analytical lab-revision" in primary or "supreme analytical lab-revision" in low or ("analytical_summary" in low and "cascade_quality_audit" in low):
                return "LAB_REVISION_CHIEF_BG"

            # 5. Weekly Consilium Deputy & Chief
            if "weekly_deputy_analysis" in primary:
                return "WEEKLY_DEPUTY"
            if "updated_weekly_strategy" in primary and "weekly_overall_report" in primary:
                return "WEEKLY_CHIEF"

            # 6. Primary / Neo Organ Specialists (8x parallel)
            if "system_view" in primary and "system_logic" in primary and "training_sandbox" in primary:
                if "neo" in st or ("reassessment" in primary and "previous_cycle" in low):
                    return "NEO_ORGAN_SPECIALIST"
                return "ORGAN_SPECIALIST"

            # 7. Anamnesis M1
            if "user_view" in primary and "system_logic" in primary and "training_sandbox" in primary:
                return "ANAMNESIS_M1"

            # 8. Primary / Neo / Manual Lab Revision Chief vs Deputy (resolved_model separates Pro/Argon Chief vs Flash/Neon Deputy 100% unambiguously!)
            is_chief_model = any(k in resolved_model.lower() for k in ("pro", "argon", "carbon"))
            if is_chief_model and ("vitals_thresholds" in primary or "pro_general_shelf" in primary or "vitals_thresholds" in low):
                if "neo" in st or "neo reassessment" in primary or "reassessment" in primary:
                    return "NEO_CHIEF"
                if "lab_revision" in st or "lab revision" in primary or "lab-revision" in primary or "lab-revision" in low:
                    return "LAB_REVISION_CHIEF"
                return "PRIMARY_CHIEF"

            # 9. Primary / Neo / Manual Lab Revision Deputy
            if "flash_general_shelf" in primary and "user_system_reports" in primary:
                if "neo" in st or "neo reassessment" in primary or "reassessment" in primary:
                    return "NEO_DEPUTY"
                if "lab_revision" in st or "lab revision" in primary or "lab-revision" in primary or "has_changes" in primary:
                    return "LAB_REVISION_DEPUTY"
                return "PRIMARY_DEPUTY"

            # 10. Athena Weekly Plan, Daily Journal, Wellness, Weekly Wrapup, Referral Reminder
            if "summary_for_curator" in primary or "sufficiency_criteria" in primary:
                return "ATHENA_WEEKLY_PLAN"
            if "interpretation" in primary and "contradictions" in primary and "uncertainties" in primary:
                return "ATHENA_DAILY_JOURNAL"
            if "dual-audience completed-day wellness" in primary or ("internal_analysis" in primary and "user_report" in primary):
                return "WELLNESS_DUAL_DAILY"
            if "aegis personal wellness reporter" in primary or ("activity_overview" in primary and "daily_takeaway" in primary):
                return "WELLNESS_USER_DAILY"
            if "summary_for_athena" in primary and ("observed_trends" in primary or "coverage_and_data_quality" in primary):
                return "WELLNESS_DAILY"
            if "referral follow-up reminder formulation" in primary or "referral follow-up reminder formulation" in low or "referral_reminder" in st or ("referral" in primary and "168" in low):
                return "ATHENA_REFERRAL_REMINDER"
            if "weekly_wrapup" in st or "weekly wrap" in primary or "wrap-up" in primary:
                return "ATHENA_WEEKLY_WRAPUP"
            if "referral" in primary and '"message"' in primary:
                return "ATHENA_REFERRAL_REMINDER"
            if '"message"' in primary:
                return "ATHENA_WEEKLY_WRAPUP"

            # Secondary fallback against full prompt (in case schema instructions were placed in user prompt)
            if "informational_disclaimer" in low and "questions_and_examinations_for_clinician" in low:
                return "REFERRAL_CHIEF"
            if "observation_period_summary" in low:
                return "REFERRAL_EXTRACTOR"
            if "summary_for_curator" in low and "sufficiency_criteria" in low:
                return "ATHENA_WEEKLY_PLAN"
            if "interpretation" in low and "contradictions" in low and "uncertainties" in low:
                return "ATHENA_DAILY_JOURNAL"
            if "dual-audience completed-day wellness" in low or ("internal_analysis" in low and "user_report" in low):
                return "WELLNESS_DUAL_DAILY"
            if "aegis personal wellness reporter" in low or ("activity_overview" in low and "daily_takeaway" in low):
                return "WELLNESS_USER_DAILY"
            if "summary_for_athena" in low and ("observed_trends" in low or "coverage_and_data_quality" in low):
                return "WELLNESS_DAILY"
            if "weekly_deputy_analysis" in low:
                return "WEEKLY_DEPUTY"
            if "updated_weekly_strategy" in low and "weekly_overall_report" in low:
                return "WEEKLY_CHIEF"
            if "deputy_synthesis" in low and "specialist_discrepancies" in low:
                return "LAB_REVISION_DEPUTY_BG"
            if "analytical_summary" in low and "cascade_quality_audit" in low:
                return "LAB_REVISION_CHIEF_BG"
            if "system_view" in low and "system_general_shelf" in low:
                return "ORGAN_SPECIALIST"
            if "vitals_thresholds" in low and "pro_general_shelf" in low:
                if "lab-revision" in low or "lab revision" in low:
                    return "LAB_REVISION_CHIEF"
                return "PRIMARY_CHIEF"
            if "flash_general_shelf" in low and "user_system_reports" in low:
                if "has_changes" in low or "lab-revision" in low or "lab revision" in low:
                    return "LAB_REVISION_DEPUTY"
                return "PRIMARY_DEPUTY"
            if '"message"' in low and "referral" in low:
                return "ATHENA_REFERRAL_REMINDER"
            if '"message"' in low:
                return "ATHENA_WEEKLY_WRAPUP"

            return f"UNKNOWN_JSON_{resolved_model}"

        # Plain-text Athena chat calls (use case-insensitive thinking_level & stage!)
        tl = (thinking_level or "").lower()
        if tl == "high" or "mode2" in st or "emergency" in st or "sos" in st:
            return "ATHENA_MODE2_ALERT"
        if tl == "low" or "greeting" in st or "first_planned_question" in st or "daily_planned_question" in st or "initial_greeting" in low or "first_planned_question" in low:
            return "ATHENA_GREETING_OR_PULSE"
        if "vitals_alert" in st or "mode2" in st:
            return "ATHENA_MODE2_ALERT"
        return "ATHENA_CHAT_TURN"

    def _build_payload(self, role: str, full_prompt: str, last_user_text: str, cycle_id: Optional[str]) -> str:
        report_date = self.clock.now().strftime("%Y-%m-%d")
        now_iso = self.clock.iso()
        eff_cycle = cycle_id or "cycle_sim"

        if role == "ANAMNESIS_M1":
            return json.dumps({
                "user_view": {
                    "summary": (
                        "Synthetic Stage 1 male patient (age 38, 180 cm, 82 kg) with mild resting BP "
                        "elevation, family history of hypertension, and occasional knee discomfort after running."
                    ),
                },
                "system_logic": {
                    sys_key: {
                        "data": f"Baseline structured anamnesis facts for {sys_key} (synthetic Stage 1 profile).",
                        "internal_comment": f"Initial triage focus noted for {sys_key}.",
                    }
                    for sys_key in CANONICAL_BACKEND_SYSTEM_KEYS
                },
                "training_sandbox": {
                    "raw_diagnostic_hypothesis": "Synthetic borderline cardiovascular and musculoskeletal monitoring profile.",
                    "data_gap_analysis": "Endocrine thyroid panel not yet provided.",
                    "error_probability": "low",
                },
            })

        if role == "LAB_OCR_STAGE1":
            markers = self.lab_ocr_marker_overrides or _default_ocr_markers(report_date)
            return json.dumps({
                "page_number": 1,
                "page_sample_date": report_date,
                "page_issue_date": report_date,
                "laboratory_name": "Synthetic Diagnostics Lab",
                "order_id": f"ORD-{report_date}",
                "table_state": "complete",
                "section_name": "Biochemistry & Lipids",
                "markers": markers,
                "has_unreadable_regions": False,
            })

        if role == "LAB_RECONCILER":
            markers = self.lab_ocr_marker_overrides or _default_ocr_markers(report_date)
            return json.dumps({
                "total_pages_reconciled": 1,
                "document_metadata": {
                    "sample_date": report_date,
                    "issue_date": report_date,
                    "laboratory_name": "Synthetic Diagnostics Lab",
                    "order_id": f"ORD-{report_date}",
                },
                "reconciled_markers": markers,
                "study_linkages": [],
                "reconciliation_notes": "Single-page synthetic lab reconciliation completed cleanly.",
            })

        if role == "ECG_VISION":
            return json.dumps({
                "ecg_summary": "Normal sinus rhythm at 72 bpm with no acute ST-T deviations.",
                "recording_type": "single_lead_watch",
                "recording_quality": "good",
                "lead_name": "Lead I",
                "heart_rate_bpm": 72,
                "rhythm_type": "sinus",
                "rhythm_regularity": "regular",
                "pr_interval_ms": 156,
                "qrs_duration_ms": 88,
                "qt_interval_ms": 390,
                "qtc_interval_ms": 412,
                "st_segment_findings": "isoelectric",
                "t_wave_findings": "normal upright",
                "limitations": ["Single-lead wearable strip cannot exclude focal ischemia."],
                "uncertainties": [],
                "potential_urgent_warning": None,
            })

        if role in ("ORGAN_SPECIALIST", "NEO_ORGAN_SPECIALIST"):
            prefix = "NEO" if role == "NEO_ORGAN_SPECIALIST" else "INITIAL"
            return json.dumps({
                "system_view": {
                    "isolated_labs": {"ldl_cholesterol": 3.4, "hs_crp": 2.4},
                },
                "system_logic": {
                    "system_general_shelf": f"{prefix} specialist clinical reasoning and cross-check notes.",
                },
                "training_sandbox": {
                    "system_training_shelf": f"{prefix} synthetic hypothesis with moderate confidence.",
                },
            })

        if role in ("PRIMARY_DEPUTY", "NEO_DEPUTY", "LAB_REVISION_DEPUTY"):
            prefix = "NEO" if role == "NEO_DEPUTY" else ("LAB_REV" if role == "LAB_REVISION_DEPUTY" else "INITIAL")
            return json.dumps({
                "flash_general_shelf": f"{prefix} Deputy synthesis across all 8 organ systems.",
                "flash_training_shelf": f"{prefix} Deputy internal cross-system audit notes.",
                "user_system_reports": _build_8_user_system_reports(
                    report_date=report_date,
                    prefix=prefix,
                    structured_update_mode=(role == "LAB_REVISION_DEPUTY"),
                ),
            })

        if role in ("PRIMARY_CHIEF", "NEO_CHIEF", "LAB_REVISION_CHIEF"):
            is_neo = role == "NEO_CHIEF"
            prefix = "NEO" if is_neo else ("LAB_REV" if role == "LAB_REVISION_CHIEF" else "INITIAL")
            statuses = self.neo_statuses if is_neo else self.initial_statuses
            return json.dumps({
                "vitals_thresholds": {
                    "min_pessimum_bpm": 46,
                    "max_pessimum_bpm": 112,
                    "max_spike_delta_bpm": 28,
                    "clinical_rationale": f"{prefix} personalized resting corridor calibrated from baseline 72 bpm and normal sinus ECG.",
                },
                "pro_general_shelf": (
                    f"{prefix} Chief Physician integral strategy: monitor resting BP, aerobic zone-2 conditioning, "
                    "and track musculoskeletal recovery."
                ),
                "pro_training_shelf": f"{prefix} Chief internal audit & longitudinal synthesis notes.",
                "user_overall_report": {
                    "title": f"{prefix} Clinical Overview",
                    "summary": (
                        f"{prefix} Chief Physician summary: baseline physiology reviewed across 8 systems "
                        "with personalized vitals thresholds established."
                    ),
                    "highlights": [
                        f"{prefix} personalized resting heart-rate bounds calibrated (46-112 bpm).",
                        "Cardiovascular and musculoskeletal tracking prioritized.",
                    ],
                },
                "flash_quality_review": {
                    "approved_for_publication": True,
                    "rejection_reason": None,
                    "corrected_user_system_reports": {},
                },
                "system_statuses": statuses,
            })

        if role == "WEEKLY_DEPUTY":
            return json.dumps({
                "weekly_deputy_analysis": (
                    "7-day Deputy synthesis: normal daytime adherence, healthy Day 3 workout recovery, "
                    "Day 4 self-resolving tachycardia episode, and mildly elevated LDL/hs-CRP."
                ),
                "user_system_reports": _build_8_user_system_reports(
                    report_date=report_date,
                    prefix="WEEKLY",
                    structured_update_mode=True,
                ),
            })

        if role == "WEEKLY_CHIEF":
            ref_decision = (
                {
                    "recommended": True,
                    "urgency": "routine",
                    "target_specialties": ["Cardiology", "Internal Medicine"],
                    "clinical_reason_for_referral": (
                        "Recurring resting tachycardia episode (Day 4) alongside mild LDL and hs-CRP elevation "
                        "warrants planned in-person cardiology review."
                    ),
                    "observed_syndromes_or_trends": [
                        "Transient non-exertional tachycardia episode on Day 4 (152 bpm, resolved).",
                        "Mildly elevated LDL cholesterol (3.4 mmol/L) and hs-CRP (2.4 mg/L).",
                    ],
                    "recommended_workup_for_doctor_discussion": [
                        "12-lead resting ECG and 24-hour Holter rhythm evaluation",
                        "Repeat fasting lipid panel and high-sensitivity CRP",
                    ],
                }
                if self.weekly_referral_recommended
                else {
                    "recommended": False,
                    "urgency": "none",
                    "target_specialties": [],
                    "clinical_reason_for_referral": "",
                    "observed_syndromes_or_trends": [],
                    "recommended_workup_for_doctor_discussion": [],
                }
            )
            return json.dumps({
                "updated_weekly_strategy": (
                    "Week 2 Strategy: continue daily resting BP/HR monitoring, avoid abrupt high-intensity spikes, "
                    "and prepare for planned cardiology discussion."
                ),
                "strategy_status": "updated",
                "weekly_overall_report": {
                    "title": "Week 1 Clinical Synthesis",
                    "summary": (
                        "Week 1 review completed: steady recovery after Day 3 running session, Day 4 tachycardia "
                        "episode resolved cleanly, and routine cardiology follow-up is recommended."
                    ),
                    "highlights": [
                        "Day 3 exercise recovery returned to resting baseline cleanly.",
                        "Day 4 transient tachycardia episode resolved without acute red flags.",
                        "Planned cardiology consultation document queued for your physician.",
                    ],
                },
                "flash_quality_review": {
                    "approved_for_publication": True,
                    "rejection_reason": None,
                    "corrected_user_system_reports": {},
                },
                "referral_decision": ref_decision,
            })

        if role == "LAB_REVISION_DEPUTY_BG":
            return json.dumps({
                "deputy_synthesis": (
                    "Background Lab Revision Deputy synthesis: new laboratory update reflects improved hs-CRP "
                    "with persistent mild LDL elevation."
                ),
                "specialist_discrepancies": [],
                "clinical_correlations": ["Lipid trend correlates with baseline cardiovascular risk focus."],
                "data_limitations": ["Thyroid panel remains absent."],
                "draft_hypotheses": ["Gradual inflammatory improvement with ongoing lipid follow-up needed."],
            })

        if role == "LAB_REVISION_CHIEF_BG":
            return json.dumps({
                "analytical_summary": (
                    "Background Lab Revision Chief audit: laboratory changes integrated analytically for the "
                    "upcoming Weekly Consilium without modifying active vitals thresholds."
                ),
                "observed_facts": ["Updated fasting markers ingested into Laboratory Ledger."],
                "clinical_hypotheses": ["Low-grade inflammatory trend stabilizing."],
                "uncertainties_and_data_deficits": ["Longitudinal repeat lipid trend pending."],
                "questions_for_weekly_consilium": ["Re-evaluate cardiovascular referral urgency at Day 7."],
                "cascade_quality_audit": "All 8 specialists and Deputy synthesis verified consistent.",
            })

        if role == "REFERRAL_EXTRACTOR":
            return json.dumps({
                "observation_period_start": report_date,
                "observation_period_end": report_date,
                "observation_period_summary": "7-day continuous wearable, lab, and Athena observation cycle.",
                "anamnesis_and_baseline_facts": [
                    {
                        "date_or_period": report_date,
                        "category": "anamnesis",
                        "finding": "Baseline blood pressure 132/84 mmHg, resting heart rate 72 bpm, SpO2 98%.",
                        "value_and_unit": "132/84 mmHg",
                        "source_attribution": "Baseline Anamnesis & Vitals",
                        "is_patient_self_reported": False,
                    }
                ],
                "objective_measurements_and_labs": [
                    {
                        "date_or_period": report_date,
                        "category": "laboratory",
                        "finding": "LDL cholesterol mildly elevated above reference upper bound.",
                        "value_and_unit": "3.4 mmol/L",
                        "source_attribution": "Laboratory Ledger",
                        "is_patient_self_reported": False,
                    }
                ],
                "ecg_and_examination_findings": [
                    {
                        "date_or_period": report_date,
                        "category": "ecg_or_exam",
                        "finding": "Wearable single-lead ECG: normal sinus rhythm at 72 bpm.",
                        "value_and_unit": "72 bpm",
                        "source_attribution": "Preparatory ECG Vision",
                        "is_patient_self_reported": False,
                    }
                ],
                "patient_reported_complaints": [
                    {
                        "date_or_period": report_date,
                        "category": "patient_reported_symptom",
                        "finding": "Transient mild dizziness during Day 4 resting heart rate elevation.",
                        "value_and_unit": None,
                        "source_attribution": "Athena Emergency Thread",
                        "is_patient_self_reported": True,
                    }
                ],
                "wellness_and_mode2_events": [
                    {
                        "date_or_period": report_date,
                        "category": "mode2_episode",
                        "finding": "Day 4 Mode 2 biometric tachycardia episode (152 bpm -> normalized to 78 bpm).",
                        "value_and_unit": "152 bpm",
                        "source_attribution": "Mode 2 Biometric Monitor",
                        "is_patient_self_reported": False,
                    }
                ],
                "observed_changes_and_recurring_patterns": [
                    "Resting heart rate generally stable except one isolated Day 4 spike."
                ],
                "prior_chief_physician_conclusions": [
                    {
                        "date_or_period": report_date,
                        "category": "chief_physician_conclusion",
                        "finding": "Weekly Chief recommended routine cardiology and internal medicine consultation.",
                        "value_and_unit": None,
                        "source_attribution": "Weekly Chief Consilium",
                        "is_patient_self_reported": False,
                    }
                ],
                "approved_referral_reason_summary": (
                    "Planned cardiology evaluation for transient Day 4 resting tachycardia and mild LDL/hs-CRP elevation."
                ),
                "data_gaps_and_uncertainties": [
                    "12-lead clinical ECG and thyroid function markers not yet available."
                ],
            })

        if role == "REFERRAL_CHIEF":
            return json.dumps({
                "document_title": "AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR",
                "informational_disclaimer": (
                    "This document is an informational health observation summary prepared by the Aegis Health "
                    "Observation System solely to assist discussion between the patient and a licensed healthcare "
                    "professional. It is not an official medical discharge summary, prescription, or confirmed diagnosis."
                ),
                "recommended_specialties": ["Cardiology", "Internal Medicine"],
                "consultation_urgency": "routine",
                "executive_summary_for_patient": (
                    "Your 7-day observation summary highlights one self-resolving resting tachycardia episode "
                    "on Day 4 alongside mildly elevated LDL cholesterol and hs-CRP, supporting a routine visit "
                    "with a cardiologist."
                ),
                "patient_and_observation_period": (
                    f"Observation period concluding {report_date}: 7-day continuous digital health tracking "
                    "covering baseline anamnesis, wearable vitals, laboratory markers, and Athena logs."
                ),
                "reason_for_in_person_consultation": (
                    "Routine in-person cardiology evaluation is recommended to assess a transient Day 4 "
                    "non-exertional tachycardia episode (152 bpm) and mild atherogenic/inflammatory lab elevations."
                ),
                "objective_measurements_and_examination_results": [
                    "Baseline BP 132/84 mmHg, resting HR 72 bpm, SpO2 98%.",
                    "LDL cholesterol 3.4 mmol/L, hs-CRP 2.4 mg/L, fasting glucose 5.1 mmol/L, creatinine 82 umol/L.",
                    "Single-lead wearable ECG: regular sinus rhythm, 72 bpm.",
                ],
                "timeline_of_reported_symptoms_and_changes": [
                    "Day 1-2: Asymptomatic baseline with regular daily adherence.",
                    "Day 3: Running session (peak HR 128 bpm) with full recovery to resting baseline.",
                    "Day 4: Isolated resting HR spike to 152 bpm with brief mild dizziness; normalized to 78 bpm.",
                ],
                "important_patterns_and_unresolved_concerns": [
                    "Isolated non-exertional tachycardia spike warrants rhythm confirmation.",
                    "Mildly elevated LDL cholesterol and hs-CRP persist across baseline observations.",
                ],
                "ai_observations_requiring_verification": [
                    "Verify wearable heart-rate excursion against clinical 12-lead ECG / Holter monitoring.",
                    "Confirm fasting lipid profile and inflammatory markers in accredited lab follow-up.",
                ],
                "questions_and_examinations_for_clinician": [
                    "Would a 24-hour Holter monitor or resting 12-lead ECG be appropriate?",
                    "Should thyroid function (TSH/free T4) and repeat lipid panel be evaluated?",
                ],
            })

        if role == "ATHENA_WEEKLY_PLAN":
            # Detect week number from prompt if present
            m_week = re.search(r"week[\s_#]*(\d+)", full_prompt, re.IGNORECASE)
            week_num = int(m_week.group(1)) if m_week else 1
            return json.dumps({
                "plan_id": f"plan_{eff_cycle}_w{week_num}",
                "cycle_id": eff_cycle,
                "week_number": week_num,
                "created_at_utc": now_iso,
                "summary_for_curator": (
                    f"Week {week_num} observation plan focusing on cardiovascular steadiness, "
                    "sleep/recovery quality, and knee load tolerance."
                ),
                "goals": [
                    {
                        "goal_id": f"goal_w{week_num}_1",
                        "title": "Morning Blood Pressure & Energy Baseline",
                        "clinical_rationale": "Assess morning resting cardiovascular feel and fatigue.",
                        "priority": 1,
                        "known_facts": ["Baseline BP 132/84 mmHg"],
                        "target_clarification": "Morning energy level and any headache or palpitations.",
                        "sufficiency_criteria": "Patient describes morning wellbeing and confirms absence/presence of symptoms.",
                        "status": "active",
                    },
                    {
                        "goal_id": f"goal_w{week_num}_2",
                        "title": "Exercise Tolerance & Knee Comfort",
                        "clinical_rationale": "Track musculoskeletal symptoms during physical activity.",
                        "priority": 2,
                        "known_facts": ["Periodic running"],
                        "target_clarification": "Knee discomfort during or after walking/running.",
                        "sufficiency_criteria": "Patient reports activity tolerance and knee comfort.",
                        "status": "active",
                    },
                ],
                "status": "active",
            })

        if role == "WELLNESS_DAILY":
            return json.dumps({
                "coverage_and_data_quality": (
                    f"Verified telemetry window reviewed on {report_date}; sensor and manual entries separated."
                ),
                "cardiovascular_findings": (
                    "Observed daily heart rate median, minimum, maximum, and resting distribution stayed within expected personal corridor."
                ),
                "heart_rate_event_analysis": [],
                "oxygenation_findings": "Measured SpO2 values remained stable within available spot/nighttime coverage.",
                "sleep_and_recovery": "Recorded sleep duration and recovery indicators reviewed with consumer-device estimate caveats.",
                "physical_activity": "Deduplicated steps and active intervals reviewed without fabricated workout assumptions.",
                "other_available_metrics": "Additional watch metrics (HRV, respiratory rate, skin temperature, stress) not present unless explicitly recorded.",
                "longitudinal_patterns": "Compared against available prior valid days in the active cycle.",
                "mode2_episode_evaluations": [],
                "important_observations": [
                    "Stable daytime heart rate distribution and adequate sleep window."
                ],
                "limitations_and_uncertainties": [],
                "possible_follow_up_context": [
                    "Continue routine wear consistency for fuller multi-day baseline comparison."
                ],
                "summary_for_athena": (
                    f"VERIFIED MEASUREMENTS ({report_date}): objective wearable metrics reviewed; "
                    "sleep duration and resting pulse remained within expected personal corridor. "
                    "CONTEXTUAL INTERPRETATIONS: no unexplained resting deviations observed. "
                    "UNCONFIRMED HYPOTHESES: none. MISSING INFORMATION: unmeasured secondary sensors noted explicitly."
                ),
                "observed_trends": [
                    "Stable daytime heart rate distribution and adequate sleep window."
                ],
                "limitations_and_gaps": [],
                "questionable_measurements": [],
                "episode_evaluations": [],
            })

        if role == "WELLNESS_USER_DAILY":
            return json.dumps({
                "title": "Balanced Daily Activity & Recovery",
                "summary": (
                    f"Your measured day on {report_date} showed steady heart rate patterns alongside recorded daily activity and rest."
                ),
                "highlights": [
                    "Verified daily heart rate and activity metrics were captured and reviewed.",
                    "No sustained unexpected pulse excursions were confirmed during rest.",
                ],
                "metrics": {},
                "activity_overview": "Recorded steps and movement intervals reflect your measured daily activity.",
                "sleep_overview": "Recorded sleep information is summarized as reported by your device (consumer estimate).",
                "heart_rate_overview": "Your daily median, minimum, and maximum pulse readings stayed consistent across measured periods.",
                "oxygenation_overview": "Measured SpO2 readings are summarized according to available spot or nighttime coverage.",
                "daily_takeaway": "Keep wearing your watch consistently to build a clearer picture of your daily rhythms.",
                "coverage_notice": (
                    "Only verified measurements received during this completed day are included; "
                    "missing categories are declared openly. This summary is informational only and not a medical diagnosis."
                ),
            })

        if role == "WELLNESS_DUAL_DAILY":
            return json.dumps({
                "internal_analysis": {
                    "coverage_and_data_quality": (
                        f"Completed 24-hour observation window audited on {report_date}; sensor purity verified."
                    ),
                    "cardiovascular_findings": (
                        "Observed heart rate median, min/max, and contextual breakdown reviewed against configured observation bounds."
                    ),
                    "heart_rate_event_analysis": [],
                    "oxygenation_findings": "Measured daytime and nighttime SpO2 reviewed with monitoring-mode qualification.",
                    "sleep_and_recovery": "Deduplicated sleep duration and recovery indicators evaluated with device estimate caveats.",
                    "physical_activity": "Deduplicated step totals, active minutes, and verified workouts analyzed.",
                    "other_available_metrics": "Conditional secondary watch metrics analyzed only where verified in input.",
                    "longitudinal_patterns": "Multi-day comparison restricted to verified prior days in the active cycle.",
                    "mode2_episode_evaluations": [],
                    "important_observations": [
                        "Stable daytime heart rate distribution and adequate sleep window."
                    ],
                    "limitations_and_uncertainties": [],
                    "possible_follow_up_context": [
                        "Maintain consistent overnight and daytime sensor coverage."
                    ],
                    "observed_trends": [
                        "Stable daytime heart rate distribution and adequate sleep window."
                    ],
                    "limitations_and_gaps": [],
                    "questionable_measurements": [],
                    "episode_evaluations": [],
                    "summary_for_athena": (
                        f"VERIFIED MEASUREMENTS ({report_date}): completed 24-hour wearable telemetry reviewed; "
                        "sleep duration and resting pulse remained within expected personal corridor. "
                        "CONTEXTUAL INTERPRETATIONS: stable physiological day. "
                        "UNCONFIRMED HYPOTHESES: none. MISSING INFORMATION: unmeasured categories explicitly listed."
                    ),
                },
                "user_report": {
                    "title": "Balanced Daily Activity & Recovery",
                    "summary": (
                        f"Your completed day on {report_date} showed steady heart rate patterns alongside your measured activity and rest."
                    ),
                    "highlights": [
                        "Completed 24-hour observation period summarized from verified measurements.",
                        "Daily heart rate and movement balance remained steady across recorded hours.",
                    ],
                    "metrics": {},
                    "activity_overview": "Recorded steps and movement intervals reflect your measured daily activity.",
                    "sleep_overview": "Recorded sleep information is summarized as reported by your device (consumer estimate).",
                    "heart_rate_overview": "Your daily median, minimum, and maximum pulse readings stayed consistent across measured periods.",
                    "oxygenation_overview": "Measured SpO2 readings are summarized according to available spot or nighttime coverage.",
                    "daily_takeaway": "Consistent daily wear helps make your day-to-day wellness trends easier to follow.",
                    "coverage_notice": (
                        "This summary reflects only verified measurements recorded during the completed 24-hour day "
                        "and is informational only, not a medical diagnosis."
                    ),
                },
            })

        if role == "ATHENA_DAILY_JOURNAL":
            return json.dumps({
                "status": "NORMAL",
                "interpretation": (
                    f"Daily clinical journal synthesis ({report_date}): patient dialogue, wearable wellness "
                    "trends, and exceptional events reconciled cleanly."
                ),
                "observations": ["Patient adherence and biometric trajectory documented."],
                "relevant_changes": [],
                "contradictions": [],
                "uncertainties": [],
                "red_flags": False,
            })

        if role == "ATHENA_WEEKLY_WRAPUP":
            return json.dumps({
                "message": (
                    "Week 1 has concluded! Your clinical synthesis has been updated, and your doctor "
                    "observation summary is being prepared in your Vault. We will continue fresh in Week 2."
                )
            })

        if role == "ATHENA_REFERRAL_REMINDER":
            return json.dumps({
                "message": (
                    "Friendly check-in: your cardiology observation summary is ready in your Vault. "
                    "Have you had a chance to schedule or complete your visit with the doctor?"
                )
            })

        # Plain-text Athena chat roles (ATHENA_GREETING_OR_PULSE, ATHENA_CHAT_TURN, ATHENA_MODE2_ALERT)
        if role == "ATHENA_GREETING_OR_PULSE":
            if "initial_greeting" in full_prompt.lower():
                return (
                    "Welcome! I am Athena. The consilium has completed your baseline clinical map across "
                    "all eight systems. I will walk you through your priorities step by step."
                )
            return (
                "How are your morning energy levels feeling today, and have you noticed any palpitations "
                "or knee discomfort since yesterday?"
            )

        if role == "ATHENA_MODE2_ALERT":
            is_test_only = self.next_athena_test_only_sos
            self.next_athena_test_only_sos = False
            clinical_block = {
                "status": "NORMAL" if is_test_only else "ATTENTION",
                "symptoms_mentioned": [] if is_test_only else ["elevated_heart_rate"],
                "subjective_wellbeing_score": 8 if is_test_only else 5,
                "adherence_to_plan": "FOLLOWING",
                "red_flags": False,
                "summary_for_master": (
                    "User confirmed SOS was a test-only check."
                    if is_test_only
                    else "Mode 2 biometric/emergency evaluation recorded; monitoring active."
                ),
                "is_test_only_sos": is_test_only,
            }
            reply = (
                "Understood — glad this was just a test check. Closing the test emergency episode."
                if is_test_only
                else "I noticed a significant heart-rate elevation. Please sit down, breathe slowly, "
                "and let me know if you feel chest pain, shortness of breath, or dizziness."
            )
            return f"{reply}\n\n[CLINICAL_REPORT]\n{json.dumps(clinical_block)}\n[/CLINICAL_REPORT]"

        # Regular ATHENA_CHAT_TURN
        visit_event = "NONE"
        if self.next_athena_visit_confirmed or "visited the cardiologist" in last_user_text.lower() or "completed my doctor visit" in last_user_text.lower():
            visit_event = "COMPLETED_VISIT"
            self.next_athena_visit_confirmed = False

        conv_emergency = self.next_athena_conversational_emergency
        self.next_athena_conversational_emergency = False

        clinical_block = {
            "status": "CRITICAL" if conv_emergency else "NORMAL",
            "symptoms_mentioned": ["severe_chest_pain"] if conv_emergency else ["mild_fatigue"],
            "subjective_wellbeing_score": 2 if conv_emergency else 8,
            "adherence_to_plan": "FOLLOWING",
            "red_flags": conv_emergency,
            "summary_for_master": (
                "Acute chest pain reported; immediate transfer to Emergency Athena required."
                if conv_emergency
                else (
                    "Patient confirmed completed cardiology visit."
                    if visit_event == "COMPLETED_VISIT"
                    else "Patient reported steady wellbeing and answered daily check-in."
                )
            ),
            "referral_visit_event": visit_event,
            "emergency_transition_required": conv_emergency,
            "symptom_temporality": "current_acute" if conv_emergency else "none",
            "emergency_reason": "Acute chest pain with radiation" if conv_emergency else None,
            "answers_pending_question": True,
            "has_independent_question": False,
        }
        goal_block = {
            "goal_id": "goal_w1_1",
            "is_sufficient": True,
            "decision": "completed",
            "reasoning": "Patient provided clear update.",
            "unresolved_points": [],
            "next_action": "conclude_day",
        }
        user_reply = (
            "Please stop all exertion immediately and call emergency services (112 / 911) if chest pain persists. "
            "Transferring you to Emergency Athena right now."
            if conv_emergency
            else (
                "Thank you for confirming your completed cardiology visit! I have updated your care timeline."
                if visit_event == "COMPLETED_VISIT"
                else "Thank you for the clear update — I have logged your daily status and will keep monitoring your metrics."
            )
        )
        return (
            f"{user_reply}\n\n"
            f"[CLINICAL_REPORT]\n{json.dumps(clinical_block)}\n[/CLINICAL_REPORT]\n"
            f"[GOAL_PROGRESSION]\n{json.dumps(goal_block)}\n[/GOAL_PROGRESSION]"
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self._seq += 1
        seq = self._seq
        url_str = str(request.url)
        m_model = re.search(r"/models/([^:]+):generateContent", url_str)
        resolved_model = m_model.group(1) if m_model else "unknown_model"

        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        gen_cfg = body.get("generationConfig") or {}
        mime_type = str(gen_cfg.get("responseMimeType") or "text/plain")
        thinking_cfg = gen_cfg.get("thinkingConfig") or {}
        thinking_level = thinking_cfg.get("thinkingLevel")

        audit_ctx = get_current_audit_context()
        stage = audit_ctx.stage if audit_ctx else None
        patient_id = audit_ctx.patient_id if audit_ctx else None
        cycle_id = audit_ctx.cycle_id if audit_ctx else None

        sys_prompt = _extract_system_instruction_text(body)
        full_prompt = _extract_full_prompt_text(body)
        last_user = _extract_last_user_text(body)
        has_img = _has_inline_image(body)
        role = self._infer_role(
            resolved_model=resolved_model,
            mime_type=mime_type,
            thinking_level=thinking_level,
            sys_prompt=sys_prompt,
            full_prompt=full_prompt,
            has_inline_image=has_img,
            stage=stage,
        )

        # Check fault injection queue
        fault_queue = self.fault_queue_by_role.get(role) or self.fault_queue_by_role.get("ANY")
        if fault_queue:
            fault = fault_queue.pop(0)
            if fault == "timeout":
                self.invocations.append(
                    ModelInvocationRecord(
                        seq=seq,
                        virtual_timestamp=self.clock.iso(),
                        resolved_model=resolved_model,
                        inferred_role=role,
                        stage=stage,
                        patient_id=patient_id,
                        cycle_id=cycle_id,
                        mime_type=mime_type,
                        thinking_level=thinking_level,
                        status_code=0,
                        outcome="injected_timeout",
                    )
                )
                raise httpx.ReadTimeout("Injected deterministic Mock timeout")
            if fault == "http_500":
                self.invocations.append(
                    ModelInvocationRecord(
                        seq=seq,
                        virtual_timestamp=self.clock.iso(),
                        resolved_model=resolved_model,
                        inferred_role=role,
                        stage=stage,
                        patient_id=patient_id,
                        cycle_id=cycle_id,
                        mime_type=mime_type,
                        thinking_level=thinking_level,
                        status_code=500,
                        outcome="injected_http_500",
                    )
                )
                return httpx.Response(
                    status_code=500,
                    json={"error": {"code": 500, "message": "Injected transient 500"}},
                    request=request,
                )
            if fault == "malformed_json":
                self.invocations.append(
                    ModelInvocationRecord(
                        seq=seq,
                        virtual_timestamp=self.clock.iso(),
                        resolved_model=resolved_model,
                        inferred_role=role,
                        stage=stage,
                        patient_id=patient_id,
                        cycle_id=cycle_id,
                        mime_type=mime_type,
                        thinking_level=thinking_level,
                        status_code=200,
                        outcome="injected_malformed_json",
                    )
                )
                return httpx.Response(
                    status_code=200,
                    json=_wrap_gemini_text_response("{not valid json ::: broken"),
                    request=request,
                )
            if fault == "schema_violation":
                self.invocations.append(
                    ModelInvocationRecord(
                        seq=seq,
                        virtual_timestamp=self.clock.iso(),
                        resolved_model=resolved_model,
                        inferred_role=role,
                        stage=stage,
                        patient_id=patient_id,
                        cycle_id=cycle_id,
                        mime_type=mime_type,
                        thinking_level=thinking_level,
                        status_code=200,
                        outcome="injected_schema_violation",
                    )
                )
                return httpx.Response(
                    status_code=200,
                    json=_wrap_gemini_text_response(json.dumps({"unexpected_invalid_key": 12345})),
                    request=request,
                )

        payload_text = self._build_payload(role, full_prompt, last_user, cycle_id)
        self.invocations.append(
            ModelInvocationRecord(
                seq=seq,
                virtual_timestamp=self.clock.iso(),
                resolved_model=resolved_model,
                inferred_role=role,
                stage=stage,
                patient_id=patient_id,
                cycle_id=cycle_id,
                mime_type=mime_type,
                thinking_level=thinking_level,
                status_code=200,
                outcome="ok",
            )
        )
        return httpx.Response(
            status_code=200,
            json=_wrap_gemini_text_response(payload_text),
            request=request,
        )
