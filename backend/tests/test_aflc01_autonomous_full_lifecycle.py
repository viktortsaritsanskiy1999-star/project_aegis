"""
AFLC-01 — AEGIS Autonomous Full Lifecycle Acceptance Test.

Executes a single continuous, autonomous end-to-end patient lifecycle across
REAL FastAPI routers, services, repositories, SQLite persistence,
ClinicalAutomationWorker scheduler/worker loop, real GeminiGateway (with
httpx.MockTransport intercepting 100% of external AI HTTP calls), and
controlled virtual time (`now_provider`) across Phases A through G:

- PHASE A: Cycle 1 Primary Onboarding -> M1 (P-01) -> Telemetry -> Labs (P-02/P-03) ->
           ECG (P-04) -> Primary Consilium (P-05x8, P-06, P-07) -> Automatic
           post_primary_init (P-09, P-10, T0) -> Automatic T0+30s P-11.
- PHASE B: Cycle 1 Week 1 Observation -> P-11/P-12/P-13/P-14/P-15/P-16 chats,
           multi-day Wellness (P-21/P-22/P-23) & Daily Journal (P-24), Mode 2
           biometric emergency episode (P-17 -> P-18 -> P-20 -> biometric closure),
           mid-cycle Lab Revision (15m debounce, 72h cooldown, P-25x8 -> P-26 -> P-27),
           pre-168h guard, and automatic T0+168h Weekly Consilium (P-30 -> P-31 ->
           P-09 -> P-32 + P-33 + rollover).
- PHASE C: Referral Document (P-34 -> P-35) -> Safe APIs + real PDF (pypdf), DOCX
           (python-docx), MD export verification -> 168h automatic P-36 reminder ->
           lab upload non-confirmation check -> chat visit confirmation -> reminders stop.
- PHASE D: NEO Cycle 2 -> start-neo-reassessment -> prefill + blind M1 (P-01) ->
           auto P-37 Lifetime Memory -> NEO Consilium (P-38x8 -> P-39 -> P-40, full
           historical JSON parity, prepared not activated, no referral) ->
           activate-neo -> auto P-09 + P-41 + T0 + P-11.
- PHASE E: NEO Cycle 2 + Full Week -> 7 virtual days -> Checkpoint #1 automatic
           168h Weekly Consilium completion (Cycle 1 Safe PDF preserved, no bleed).
- PHASE F: NEO Cycle 3 -> second start-neo-reassessment -> Cycle 1 + Cycle 2 both
           preserved in P-37 Lifetime Memory & Cycle 3 P-38/P-39/P-40 historical
           payloads without Cycle 2 overwriting Cycle 1 -> activate-neo -> P-09 + P-41.
- PHASE G: NEO Cycle 3 + Full Week -> 7 virtual days -> Checkpoint #2 automatic
           168h Weekly Consilium completion -> STOP (no Cycle 4).

STRICT INVARIANTS:
- Real Gemini generation calls: strictly 0.
- Zero production code modifications.
- Zero manual DB state fabrication or scheduler substitution.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import docx
import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
from pypdf import PdfReader
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import get_db, init_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.pairing_repository import PairingRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.cascade import (
    get_gemini_gateway as cascade_get_gemini_gateway,
    get_server_now_provider as cascade_get_server_now_provider,
)
from app.routers.client_anamnesis_draft import (
    get_draft_now_provider as draft_get_now_provider,
)
from app.routers.client_cascade import (
    get_gemini_gateway as client_cascade_get_gemini_gateway,
    get_server_now_provider as client_cascade_get_server_now_provider,
)
from app.routers.client_chat import (
    get_gemini_gateway as client_chat_get_gemini_gateway,
    get_server_now_provider as client_chat_get_server_now_provider,
)
from app.routers.client_wellness import (
    get_wellness_now_provider as wellness_get_now_provider,
)
from app.routers.cycles import (
    get_server_now_provider as cycles_get_server_now_provider,
)
from app.routers.vitals import (
    get_gemini_gateway as vitals_get_gemini_gateway,
    get_server_now_provider as vitals_get_server_now_provider,
)
from app.schemas.consilium import (
    REFERRAL_DOCUMENT_CANONICAL_TITLE,
    SYSTEM_KEYS,
    SYSTEM_TITLES,
)
from app.services.audit_trail_service import AuditTrailService
from app.services.clinical_automation_service import (
    AutomationJobRecord,
    AutomationJobStatus,
    AutomationJobType,
    ClinicalAutomationService,
    ClinicalAutomationWorker,
)
from app.services.gemini_gateway import GeminiGateway


# ==============================================================================
# EVIDENCE DIRECTORY (STRICTLY OUTSIDE GIT REPOSITORY)
# ==============================================================================

DEFAULT_EVIDENCE_DIR = Path(
    os.environ.get(
        "AFLC01_EVIDENCE_DIR",
        r"C:\Users\vikto\.gemini\antigravity-cli\brain\9e799fab-4fe8-4669-8528-97a87aab1a49\scratch\aflc01_evidence",
    )
)


# ==============================================================================
# SENTINEL FACTS REGISTRY (12 DISTINCT CONTROL FACTS)
# ==============================================================================

SENTINEL_FACTS: Dict[str, str] = {
    "S01_ANAMNESIS_ALLERGY": "penicillin urticaria reaction (2019)",
    "S02_ANAMNESIS_FAMILY": "maternal coronary artery disease at age 58",
    "S03_ANAMNESIS_LIFESTYLE": "evening herbal chamomile tea ritual at 21:30",
    "S04_LAB_C1_LDL": "4.6",
    "S05_LAB_C1_UNDATED_VITD": "24.5",
    "S06_ECG_C1_PR208": "PR 208 ms",
    "S07_CHAT_C1_ANKLE": "morning ankle stiffness lasting 20 minutes",
    "S08_MODE2_C1_SPIKE146": "146",
    "S09_LAB_C1_REV_TSH": "5.4",
    "S10_REFERRAL_REASON": "nocturnal resting tachycardia and elevated TSH 5.4",
    "S11_NEO2_NORDIC": "Nordic walking 40 minutes three times weekly",
    "S12_NEO2_LDL29": "2.9",
}


# ==============================================================================
# VIRTUAL CLOCK
# ==============================================================================

class VirtualClock:
    def __init__(self, start_utc: datetime) -> None:
        self._now = start_utc.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self._now

    def advance(
        self,
        *,
        days: int = 0,
        hours: int = 0,
        minutes: int = 0,
        seconds: int = 0,
    ) -> datetime:
        self._now = self._now + timedelta(
            days=days, hours=hours, minutes=minutes, seconds=seconds
        )
        return self._now

    def set(self, dt_utc: datetime) -> datetime:
        self._now = dt_utc.astimezone(timezone.utc)
        return self._now

    def iso(self) -> str:
        return self._now.isoformat().replace("+00:00", "Z")


# ==============================================================================
# SYNTHETIC PNG DOCUMENT GENERATORS (REAL VALID PNG BYTES FOR LAB & ECG OCR)
# ==============================================================================

def _make_synthetic_png(label: str, lines: List[str], color: Tuple[int, int, int] = (245, 248, 252)) -> bytes:
    img = Image.new("RGB", (900, 420), color=color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([(15, 15), (885, 405)], outline=(40, 70, 120), width=3)
    draw.text((35, 30), f"AEGIS SYNTHETIC TEST DOCUMENT :: {label}", fill=(15, 30, 60))
    y = 75
    for line in lines:
        draw.text((35, y), line, fill=(25, 25, 25))
        y += 32
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ==============================================================================
# DETERMINISTIC MOCK GEMINI HTTP TRANSPORT (INSIDE REAL GeminiGateway)
# ==============================================================================

@dataclass
class MockCallRecord:
    call_index: int
    virtual_time_utc: str
    phase: str
    cycle_label: str
    url_model: str
    thinking_level: Optional[str]
    max_output_tokens: Optional[int]
    temperature: Optional[float]
    response_mime_type: Optional[str]
    has_system_instruction: bool
    has_inline_image: bool
    system_chars: int
    contents_chars: int
    detected_pid: str
    detected_subvariant: str
    sentinels_present: List[str]
    request_snippet: str


class AFLC01MockGeminiTransport(httpx.AsyncBaseTransport):
    """
    Deterministic in-memory httpx.AsyncBaseTransport plugged directly into the
    REAL `GeminiGateway`. Zero real HTTP/network calls ever leave the process.
    Zero mock-to-mock DB shortcuts: every response uses only deterministic
    scenario templates and data explicitly transmitted in the HTTP request body.
    """

    def __init__(self, clock: VirtualClock) -> None:
        self.clock = clock
        self.phase: str = "INIT"
        self.cycle_label: str = "C1"
        self.calls: List[MockCallRecord] = []
        self.raw_payloads_by_call_index: Dict[int, Dict[str, Any]] = {}

        # Scenario switches controlled strictly by the synthetic patient journey
        self.referral_recommended_in_weekly: bool = True
        self.next_lab_upload_profile: str = "c1_primary"
        self.next_ecg_profile: str = "c1_primary"
        self.p14_turn_counter: Dict[str, int] = {}
        self.visit_confirmation_active: bool = False
        self.neo_historical_payloads: Dict[str, Dict[str, str]] = {}
        self.neo_p38_payloads: Dict[str, List[str]] = {}

    @staticmethod
    def _extract_texts(body: Dict[str, Any]) -> Tuple[str, str, str, bool]:
        sys_parts: List[str] = []
        sys_instr = body.get("systemInstruction")
        if isinstance(sys_instr, dict):
            for p in sys_instr.get("parts") or []:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    sys_parts.append(p["text"])

        content_parts: List[str] = []
        last_turn_parts: List[str] = []
        has_image = False
        turns = body.get("contents") or []
        for idx, turn in enumerate(turns):
            if not isinstance(turn, dict):
                continue
            for p in turn.get("parts") or []:
                if not isinstance(p, dict):
                    continue
                if isinstance(p.get("text"), str):
                    content_parts.append(p["text"])
                    if idx == len(turns) - 1:
                        last_turn_parts.append(p["text"])
                if isinstance(p.get("inlineData"), dict):
                    has_image = True

        return "\n".join(sys_parts), "\n".join(content_parts), "\n".join(last_turn_parts), has_image

    @staticmethod
    def _extract_model_from_url(url: str) -> str:
        m = re.search(r"/models/([^:/?]+):", url)
        return m.group(1) if m else "unknown"

    @staticmethod
    def _detect_sentinels(full_text: str) -> List[str]:
        low = full_text.lower()
        found: List[str] = []
        for sid, needle in SENTINEL_FACTS.items():
            if needle.lower() in low:
                found.append(sid)
        return found

    @staticmethod
    def _detect_system_key(sys_text: str, user_text: str) -> str:
        combined = f"{sys_text}\n{user_text}"
        # Check explicit target organ headers first
        for key in SYSTEM_KEYS:
            title = SYSTEM_TITLES[key]
            if (
                f'"{key}"' in combined
                or f"system_key: {key}" in combined.lower()
                or f"target organ system: {title}".lower() in combined.lower()
                or f"organ system: {title}".lower() in combined.lower()
                or f"specialist: {title}".lower() in combined.lower()
                or f"specializing in {title}".lower() in combined.lower()
                or f"({key})" in combined.lower()
            ):
                return key
        for key, title in SYSTEM_TITLES.items():
            if title.lower() in sys_text.lower():
                return key
        return "cvs"

    def _classify_prompt(
        self,
        sys_text: str,
        user_text: str,
        has_image: bool,
        url_model: str,
        is_json_mode: bool = False,
        last_turn_text: str = "",
    ) -> Tuple[str, str]:
        combined = f"{sys_text}\n{user_text}"
        turn_text = last_turn_text or user_text

        # P-01: Anamnesis M1
        if "You are M1 (Anamnesis)" in sys_text or "You are M1 (Anamnesis)" in user_text:
            return "P-01", "anamnesis_m1"

        # P-02: Lab OCR Stage 1 (page vision)
        if "Page-Level Vision OCR Extractor" in sys_text or "Page-Level Vision OCR Extractor" in user_text:
            return "P-02", self.next_lab_upload_profile

        # P-03: Lab OCR Stage 2 (reconciler)
        if "Master Laboratory Document Reconciler" in sys_text or "Master Laboratory Document Reconciler" in user_text:
            return "P-03", self.next_lab_upload_profile

        # P-04: ECG Vision
        if "Electrocardiogram Vision Digitization" in sys_text or "Electrocardiogram Vision Digitization" in user_text:
            return "P-04", self.next_ecg_profile

        # P-35: Referral Document Author (check sys_text BEFORE P-34!)
        if "Health Observation Document Author" in sys_text:
            return "P-35", "referral_document_author"

        # P-34: Referral History Extractor
        if "Health Observation History Extractor" in sys_text:
            return "P-34", "referral_extractor"

        # P-37: Cycle Archivist (Lifetime Memory)
        if "ATHENA Cycle Archivist" in sys_text or "ATHENA Cycle Archivist" in user_text:
            return "P-37", "cycle_archivist"

        # P-33: Weekly Archivist
        if "ATHENA Conversational Archivist" in sys_text or "ATHENA Conversational Archivist" in user_text:
            return "P-33", "weekly_archivist"

        # P-36: Referral Follow-Up Reminder (strictly structured JSON)
        if is_json_mode and (
            "provide a brief, supportive follow-up reminder" in sys_text.lower()
            or "ATHENA_REFERRAL_REMINDER" in sys_text
        ):
            return "P-36", "referral_followup_reminder"

        # P-32: Athena Weekly Wrap-Up (strictly structured JSON)
        if is_json_mode and (
            "conclude the completed week" in sys_text.lower()
            or "WEEKLY_WRAPUP_INPUT_DATA" in user_text
        ):
            return "P-32", "athena_weekly_wrapup"

        # P-09: Athena Weekly Plan
        if (
            "AthenaWeeklyPlanRecord" in combined
            or ("observation goal" in sys_text.lower() and "weekly" in sys_text.lower() and "goals" in combined.lower() and "sufficiency_criteria" in combined.lower())
            or "structured weekly observation plan" in sys_text.lower()
            or "create a structured observation plan" in sys_text.lower()
        ):
            return "P-09", f"weekly_plan_{self.cycle_label}"

        # P-23: Dual Wellness
        if "DUAL-AUDIENCE COMPLETED-DAY WELLNESS GENERATION" in combined:
            return "P-23", "wellness_dual"

        # P-21: Wellness Internal
        if "AEGIS WELLNESS ANALYZER" in combined:
            return "P-21", "wellness_internal"

        # P-22: Wellness User Narrative
        if "AEGIS PERSONAL WELLNESS REPORTER" in combined:
            return "P-22", "wellness_user"

        # P-24: Athena Daily Journal Clinical Assessment
        if "[Internal Daily Clinical Assessment Scenario]" in combined:
            return "P-24", "athena_daily_journal"

        # P-30: Weekly Deputy (check BEFORE P-25/P-26/P-27 because P-30 receives lab_revision_context!)
        if "You are the Deputy Chief Physician and senior clinical analyst of the AEGIS expert medical system" in combined:
            return "P-30", f"weekly_deputy_{self.cycle_label}"

        # P-31: Weekly Chief (check BEFORE P-25/P-26/P-27!)
        if "You are the Chief Physician of the AEGIS expert medical system" in combined:
            return "P-31", f"weekly_chief_{self.cycle_label}"

        # P-25 / P-26 / P-27: Background Lab Revision Consilium (disambiguated by exact model role)
        if (
            "BACKGROUND COMPARATIVE LAB-REVISION" in combined.upper()
            or "LAB-REVISION" in combined.upper()
            or "LAB_REVISION" in combined.upper()
            or "LABORATORY DIFF" in combined.upper()
        ):
            if url_model == "gemini-3.5-flash-lite":
                return "P-25", f"lab_revision_specialist_{self._detect_system_key(sys_text, user_text)}"
            if url_model == "gemini-4-neon":
                return "P-26", "lab_revision_deputy"
            if url_model == "gemini-4-argon":
                return "P-27", "lab_revision_chief"

        # P-38 / P-05: 8 Organ Specialists
        if "You are an independent medical analyst specializing in one of eight organ systems" in sys_text:
            skey = self._detect_system_key(sys_text, user_text)
            if "designed for longitudinal personalized health observation" in sys_text:
                return "P-38", f"neo_specialist_{skey}"
            return "P-05", f"primary_specialist_{skey}"

        # P-39 / P-06: Primary / NEO Deputy
        if "You are the Deputy Chief Physician of the internal analytical medical consilium of AEGIS" in sys_text:
            if "designed for longitudinal personalized health observation" in sys_text:
                return "P-39", "neo_deputy"
            return "P-06", "primary_deputy"

        # P-40 / P-07: Primary / NEO Chief
        if "You are the Chief Physician of the internal analytical medical consilium of AEGIS" in sys_text:
            if "LONGITUDINAL" in sys_text or "NEO" in sys_text or "returning" in sys_text.lower() or "historical" in user_text.lower() and "prior_cycles" in user_text.lower():
                return "P-40", "neo_chief"
            return "P-07", "primary_chief"

        # Athena Chat Scenarios (P-10 .. P-20, P-41) — classify strictly on exact current-turn production anchors!
        if "Service pulse: NEO REASSESSMENT INTRODUCTION (T0)." in turn_text:
            return "P-41", "athena_neo_greeting"
        if "Service pulse: INITIAL INTRODUCTION (T0)." in turn_text:
            return "P-10", "athena_initial_greeting"
        if "Service pulse: FIRST PLANNED QUESTION (T0 + 30 SECONDS)." in turn_text:
            return "P-11", "athena_first_planned_question"
        if "Service pulse: A NEW DAY HAS COME (ROUTINE MODE)." in turn_text:
            if "Do not invent a weekly observation goal" in turn_text:
                return "P-15", "athena_daily_pulse_no_plan_fallback"
            return "P-12", "athena_daily_pulse_question"
        if "Service pulse: DAILY PULSE (ALL WEEKLY GOALS COMPLETED)." in turn_text:
            return "P-13", "athena_daily_pulse_all_completed"
        if "The user has replied to a planned observation question:" in turn_text:
            return "P-14", "athena_routine_answer"

        # P-17 Mode 2 Initial Vitals Alert
        if "SERVICE EVENT: BIOMETRIC DEVIATION REQUIRING ASSESSMENT" in turn_text:
            return "P-17", "athena_mode2_initial_alert"

        # P-18 Mode 2 Operational Vitals Update
        if "Service pulse: MODE 2 OPERATIONAL VITALS UPDATE:" in turn_text:
            return "P-18", "athena_mode2_update"

        # P-19 Wearable Biometric Event (structured or free-text)
        if "SERVICE EVENT: WEARABLE BIOMETRIC EVENT" in turn_text:
            return "P-19", "athena_wearable_event"

        # P-20 Emergency Athena Active Episode Turn
        if "ACTIVE EMERGENCY EPISODE:" in turn_text:
            return "P-20", "athena_emergency_turn"

        # P-16 Out-of-Turn Inquiry
        if (
            "The user has independently initiated a conversation, asked a question, or shared information outside the planned observation:"
            in turn_text
        ):
            return "P-16", "athena_out_of_turn"

        # P-15 Standard Chat & Routine Answer No-Plan Fallback
        if (
            "The user has sent the following message:" in turn_text
            or "The user has replied to a previously asked observation question:" in turn_text
        ):
            return "P-15", "athena_standard_chat"

        if "Athena" in sys_text or "Афина" in sys_text or "[CLINICAL_REPORT]" in sys_text:
            if is_json_mode and "weekly" in combined.lower() and "wrap" in combined.lower():
                return "P-32", "athena_weekly_wrapup"
            return "P-15", "athena_standard_chat"

        return "UNKNOWN", f"unknown_{url_model}"

    def _build_response_payload(
        self,
        pid: str,
        subvariant: str,
        sys_text: str,
        user_text: str,
        body: Dict[str, Any],
    ) -> Any:
        # ---- P-01: Anamnesis M1 ----
        if pid == "P-01":
            has_nordic = SENTINEL_FACTS["S11_NEO2_NORDIC"].lower() in user_text.lower()
            extra_c2 = f" Also reported: {SENTINEL_FACTS['S11_NEO2_NORDIC']}." if has_nordic else ""
            return {
                "user_view": {
                    "summary": (
                        "Baseline health profile structured from your questionnaire. "
                        f"Key background notes: {SENTINEL_FACTS['S01_ANAMNESIS_ALLERGY']}, "
                        f"{SENTINEL_FACTS['S02_ANAMNESIS_FAMILY']}.{extra_c2}"
                    )
                },
                "system_logic": {
                    "cvs": {
                        "data": (
                            f"Family history: {SENTINEL_FACTS['S02_ANAMNESIS_FAMILY']}. "
                            f"Evening routine includes {SENTINEL_FACTS['S03_ANAMNESIS_LIFESTYLE']}.{extra_c2}"
                        ),
                        "internal_comment": "Monitor resting HR, BP trend, and lipid profile longitudinally.",
                    },
                    "gi_tract": {
                        "data": "Occasional mild postprandial bloating; balanced Mediterranean-style meals.",
                        "internal_comment": "No red-flag GI symptoms reported in questionnaire.",
                    },
                    "kidneys": {
                        "data": "Hydration ~1.8L/day; no dysuria or edema reported.",
                        "internal_comment": "Verify renal markers if available in laboratory uploads.",
                    },
                    "endocrine": {
                        "data": f"Mild afternoon fatigue noted; sleep ~6.5h/night.{extra_c2}",
                        "internal_comment": "Assess thyroid and vitamin D status in lab panel.",
                    },
                    "immune": {
                        "data": f"Documented drug allergy: {SENTINEL_FACTS['S01_ANAMNESIS_ALLERGY']}.",
                        "internal_comment": "Preserve allergy record across all clinical documents.",
                    },
                    "nervous": {
                        "data": f"Moderate desk-work stress; uses {SENTINEL_FACTS['S03_ANAMNESIS_LIFESTYLE']}.",
                        "internal_comment": "Track sleep fragmentation and evening recovery.",
                    },
                    "respiratory": {
                        "data": "Never smoker; no chronic cough or exertional dyspnea.",
                        "internal_comment": "Baseline respiratory profile unremarkable.",
                    },
                    "musculoskeletal": {
                        "data": f"Sedentary office work; periodic neck tension.{extra_c2}",
                        "internal_comment": "Track morning stiffness or joint complaints if reported.",
                    },
                },
                "training_sandbox": {
                    "raw_diagnostic_hypothesis": "Preventive cardiometabolic & thyroid screening profile.",
                    "data_gap_analysis": "Need objective resting HR, ECG, lipid and thyroid panels.",
                    "error_probability": "low",
                },
            }

        # ---- P-02: Lab OCR Stage 1 ----
        if pid == "P-02":
            profile = self.next_lab_upload_profile
            if profile == "c1_primary":
                return {
                    "page_number": 1,
                    "source_filename": "c1_primary_labs.png",
                    "page_sample_date": "2026-09-25",
                    "page_issue_date": "2026-09-26",
                    "raw_date_str": "25.09.2026",
                    "laboratory_name": "Helix Preventive Diagnostics",
                    "order_id": "HLX-2026-0925-01",
                    "markers": [
                        {
                            "original_name": "LDL Cholesterol",
                            "marker_key": "ldl_cholesterol",
                            "raw_value": "4.6",
                            "numeric_value": 4.6,
                            "unit": "mmol/L",
                            "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"},
                            "sample_date": "2026-09-25",
                            "category_id": "lipids",
                            "category": "Lipids",
                            "row_id": "r1",
                            "page_number": 1,
                        },
                        {
                            "original_name": "Fasting Glucose",
                            "marker_key": "glucose",
                            "raw_value": "5.2",
                            "numeric_value": 5.2,
                            "unit": "mmol/L",
                            "reference_range": {"low": 3.9, "high": 5.9, "text": "3.9 - 5.9 mmol/L"},
                            "sample_date": "2026-09-25",
                            "category_id": "biochemistry",
                            "category": "Biochemistry",
                            "row_id": "r2",
                            "page_number": 1,
                        },
                    ],
                    "has_unreadable_regions": False,
                }
            if profile == "c1_undated_vitd":
                return {
                    "page_number": 1,
                    "source_filename": "c1_undated_vitd.png",
                    "page_sample_date": None,
                    "page_issue_date": None,
                    "raw_date_str": None,
                    "laboratory_name": "Local Walk-In Lab",
                    "order_id": "WLK-UNDATED-01",
                    "markers": [
                        {
                            "original_name": "25-OH Vitamin D",
                            "marker_key": "vitamin_d",
                            "raw_value": "24.5",
                            "numeric_value": 24.5,
                            "unit": "ng/mL",
                            "reference_range": {"low": 30.0, "high": 100.0, "text": "30 - 100 ng/mL"},
                            "sample_date": None,
                            "category_id": "electrolytes_vitamins",
                            "category": "Electrolytes and Vitamins",
                            "row_id": "r1",
                            "page_number": 1,
                        }
                    ],
                    "has_unreadable_regions": False,
                }
            if profile == "c1_midcycle_revision":
                return {
                    "page_number": 1,
                    "source_filename": "c1_midcycle_revision.png",
                    "page_sample_date": "2026-10-04",
                    "page_issue_date": "2026-10-04",
                    "raw_date_str": "04.10.2026",
                    "laboratory_name": "Helix Preventive Diagnostics",
                    "order_id": "HLX-2026-1004-02",
                    "markers": [
                        {
                            "original_name": "TSH",
                            "marker_key": "tsh",
                            "raw_value": "5.4",
                            "numeric_value": 5.4,
                            "unit": "mIU/L",
                            "reference_range": {"low": 0.4, "high": 4.0, "text": "0.4 - 4.0 mIU/L"},
                            "sample_date": "2026-10-04",
                            "category_id": "hormones",
                            "category": "Hormones",
                            "row_id": "r1",
                            "page_number": 1,
                        },
                        {
                            "original_name": "LDL Cholesterol",
                            "marker_key": "ldl_cholesterol",
                            "raw_value": "4.8",
                            "numeric_value": 4.8,
                            "unit": "mmol/L",
                            "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"},
                            "sample_date": "2026-10-04",
                            "category_id": "lipids",
                            "category": "Lipids",
                            "row_id": "r2",
                            "page_number": 1,
                        },
                        {
                            "original_name": "Historical Ferritin",
                            "marker_key": "ferritin",
                            "raw_value": "62",
                            "numeric_value": 62.0,
                            "unit": "ng/mL",
                            "reference_range": {"low": 30.0, "high": 300.0, "text": "30 - 300 ng/mL"},
                            "sample_date": "2025-11-10",
                            "category_id": "inflammation_immune",
                            "category": "Inflammation and Immune",
                            "row_id": "r3",
                            "page_number": 1,
                        },
                    ],
                    "has_unreadable_regions": False,
                }
            if profile == "c1_post_referral_lab":
                return {
                    "page_number": 1,
                    "source_filename": "c1_post_referral_crp.png",
                    "page_sample_date": "2026-10-15",
                    "page_issue_date": "2026-10-15",
                    "raw_date_str": "15.10.2026",
                    "laboratory_name": "Helix Preventive Diagnostics",
                    "order_id": "HLX-2026-1015-03",
                    "markers": [
                        {
                            "original_name": "hs-CRP",
                            "marker_key": "crp",
                            "raw_value": "1.1",
                            "numeric_value": 1.1,
                            "unit": "mg/L",
                            "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mg/L"},
                            "sample_date": "2026-10-15",
                            "category_id": "inflammation_immune",
                            "category": "Inflammation and Immune",
                            "row_id": "r1",
                            "page_number": 1,
                        }
                    ],
                    "has_unreadable_regions": False,
                }
            if profile == "c2_neo_labs":
                return {
                    "page_number": 1,
                    "source_filename": "c2_neo_labs.png",
                    "page_sample_date": "2026-10-22",
                    "page_issue_date": "2026-10-22",
                    "raw_date_str": "22.10.2026",
                    "laboratory_name": "Helix Preventive Diagnostics",
                    "order_id": "HLX-2026-1022-C2",
                    "markers": [
                        {
                            "original_name": "LDL Cholesterol",
                            "marker_key": "ldl_cholesterol",
                            "raw_value": "2.9",
                            "numeric_value": 2.9,
                            "unit": "mmol/L",
                            "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"},
                            "sample_date": "2026-10-22",
                            "category_id": "lipids",
                            "category": "Lipids",
                            "row_id": "r1",
                            "page_number": 1,
                        },
                        {
                            "original_name": "TSH",
                            "marker_key": "tsh",
                            "raw_value": "2.6",
                            "numeric_value": 2.6,
                            "unit": "mIU/L",
                            "reference_range": {"low": 0.4, "high": 4.0, "text": "0.4 - 4.0 mIU/L"},
                            "sample_date": "2026-10-22",
                            "category_id": "hormones",
                            "category": "Hormones",
                            "row_id": "r2",
                            "page_number": 1,
                        },
                    ],
                    "has_unreadable_regions": False,
                }
            # c3_neo_labs
            return {
                "page_number": 1,
                "source_filename": "c3_neo_labs.png",
                "page_sample_date": "2026-10-29",
                "page_issue_date": "2026-10-29",
                "raw_date_str": "29.10.2026",
                "laboratory_name": "Helix Preventive Diagnostics",
                "order_id": "HLX-2026-1029-C3",
                "markers": [
                    {
                        "original_name": "LDL Cholesterol",
                        "marker_key": "ldl_cholesterol",
                        "raw_value": "2.7",
                        "numeric_value": 2.7,
                        "unit": "mmol/L",
                        "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"},
                        "sample_date": "2026-10-29",
                        "category_id": "lipids",
                        "category": "Lipids",
                        "row_id": "r1",
                        "page_number": 1,
                    },
                    {
                        "original_name": "TSH",
                        "marker_key": "tsh",
                        "raw_value": "2.3",
                        "numeric_value": 2.3,
                        "unit": "mIU/L",
                        "reference_range": {"low": 0.4, "high": 4.0, "text": "0.4 - 4.0 mIU/L"},
                        "sample_date": "2026-10-29",
                        "category_id": "hormones",
                        "category": "Hormones",
                        "row_id": "r2",
                        "page_number": 1,
                    },
                ],
                "has_unreadable_regions": False,
            }

        # ---- P-03: Lab OCR Stage 2 Reconciler ----
        if pid == "P-03":
            stage1 = self._build_response_payload("P-02", subvariant, sys_text, user_text, body)
            return {
                "total_pages_reconciled": 1,
                "document_metadata": {
                    "sample_date": stage1["page_sample_date"],
                    "issue_date": stage1["page_issue_date"],
                    "laboratory_name": stage1["laboratory_name"],
                    "order_id": stage1["order_id"],
                    "page_count": 1,
                },
                "reconciled_markers": stage1["markers"],
                "study_linkages": [
                    {
                        "study_id": stage1["order_id"],
                        "laboratory_name": stage1["laboratory_name"],
                        "sample_date": stage1["page_sample_date"],
                        "page_numbers": [1],
                        "confidence": "high",
                    }
                ],
                "reconciliation_notes": f"Reconciled profile={self.next_lab_upload_profile}.",
            }

        # ---- P-04: ECG Vision ----
        if pid == "P-04":
            return {
                "is_ecg_image": True,
                "recording_type": "single_lead_watch_ecg",
                "recording_quality": "good",
                "lead_name": "Lead I",
                "heart_rate_bpm": 64,
                "rhythm_type": "sinus rhythm",
                "rhythm_regularity": "regular",
                "pr_interval_ms": 208,
                "qrs_duration_ms": 92,
                "qt_interval_ms": 392,
                "qtc_interval_ms": 405,
                "st_segment_findings": "isoelectric",
                "t_wave_findings": "normal upright",
                "limitations": ["Single-lead recording does not replace 12-lead ECG."],
                "uncertainties": [],
                "ecg_summary": (
                    "Normal sinus rhythm at 64 bpm with mild first-degree AV delay "
                    f"({SENTINEL_FACTS['S06_ECG_C1_PR208']}), narrow QRS 92 ms, QTc 405 ms."
                ),
                "potential_urgent_warning": None,
            }

        # ---- P-05 / P-25 / P-38: 8 Organ Specialists ----
        if pid in ("P-05", "P-25", "P-38"):
            skey = self._detect_system_key(sys_text, user_text)
            stitle = SYSTEM_TITLES.get(skey, "Cardiovascular")
            if pid == "P-38":
                self.neo_historical_payloads.setdefault(self.cycle_label, {})[f"P-38_{skey}"] = user_text
                self.neo_p38_payloads.setdefault(self.cycle_label, []).append(user_text)
            summary_note = (
                f"{stitle} assessment ({pid}, {self.cycle_label}): "
                "Reviewed supplied anamnesis, vitals, and lab data."
            )
            if skey == "cvs":
                summary_note += f" Noted ECG {SENTINEL_FACTS['S06_ECG_C1_PR208']} and LDL history."
            elif skey == "endocrine":
                summary_note += " Reviewed thyroid/TSH and Vitamin D evidence."
            elif skey == "immune":
                summary_note += f" Preserved allergy: {SENTINEL_FACTS['S01_ANAMNESIS_ALLERGY']}."
            return {
                "system_view": {"isolated_labs": {"cycle": self.cycle_label, "system": skey}},
                "system_logic": {
                    "system_general_shelf": summary_note,
                },
                "training_sandbox": {
                    "system_training_shelf": (
                        f"{stitle} preventive monitoring trajectory ({pid}, {self.cycle_label}). "
                        "Continue longitudinal wearable and symptom observation."
                    ),
                },
            }

        # ---- P-06 / P-39: Primary / NEO Deputy ----
        if pid in ("P-06", "P-39"):
            if pid == "P-39":
                self.neo_historical_payloads.setdefault(self.cycle_label, {})["P-39"] = user_text
            reports = {
                k: f"{pid} deputy synthesis for {SYSTEM_TITLES[k]} in {self.cycle_label}: baseline markers reviewed."
                for k in SYSTEM_KEYS
            }
            return {
                "flash_general_shelf": (
                    f"{pid} Deputy clinical synthesis ({self.cycle_label}): "
                    f"Allergy={SENTINEL_FACTS['S01_ANAMNESIS_ALLERGY']}; "
                    f"Family={SENTINEL_FACTS['S02_ANAMNESIS_FAMILY']}; "
                    f"ECG={SENTINEL_FACTS['S06_ECG_C1_PR208']}."
                ),
                "flash_training_shelf": f"{pid} deputy reasoning notes for {self.cycle_label}.",
                "user_system_reports": reports,
            }

        # ---- P-26: Background Lab Revision Deputy (BackgroundLabRevisionDeputyOutput) ----
        if pid == "P-26":
            return {
                "deputy_synthesis": (
                    "Background Lab Revision Deputy analysis: New TSH 5.4 mIU/L (2026-10-04) and LDL 4.8 mmol/L "
                    "compared against Cycle 1 baseline LDL 4.6 mmol/L (2026-09-25). Historical Ferritin "
                    "62 ng/mL (2025-11-10) classified as archival context."
                ),
                "specialist_discrepancies": [],
                "clinical_correlations": [
                    "Concurrent mild TSH elevation (5.4 mIU/L) and LDL rise (4.6 -> 4.8 mmol/L) noted."
                ],
                "data_limitations": [
                    "25-OH Vitamin D lacked a printed specimen collection date and remains unconfirmed."
                ],
                "draft_hypotheses": [
                    "Evaluate subclinical thyroid-lipid interplay at Weekly Consilium."
                ],
            }

        # ---- P-27: Background Lab Revision Chief (BackgroundLabRevisionChiefOutput) ----
        if pid == "P-27":
            return {
                "analytical_summary": (
                    "Background Lab Revision Chief assessment: Newly documented TSH 5.4 mIU/L (2026-10-04) "
                    "and LDL 4.8 mmol/L warrant review during the upcoming Weekly Consilium alongside "
                    "Mode 2 tachycardia history."
                ),
                "observed_facts": [
                    "TSH 5.4 mIU/L (ref 0.4-4.0 mIU/L) collected 2026-10-04.",
                    "LDL Cholesterol 4.8 mmol/L collected 2026-10-04 (prior 4.6 mmol/L on 2026-09-25).",
                    "Historical Ferritin 62 ng/mL dated 2025-11-10 preserved as historical context.",
                ],
                "clinical_hypotheses": [
                    "Potential mild hypothyroid contribution to elevated LDL cholesterol."
                ],
                "uncertainties_and_data_deficits": [
                    "Free T4 not yet measured; Vitamin D collection date unavailable."
                ],
                "questions_for_weekly_consilium": [
                    "Assess whether TSH 5.4 mIU/L plus transient tachycardia warrants in-person specialist review."
                ],
                "cascade_quality_audit": (
                    "All 8 organ specialists and Deputy grounded findings strictly in laboratory diff evidence."
                ),
            }

        # ---- P-07 / P-40: Primary / NEO Chief ----
        if pid in ("P-07", "P-40"):
            if pid == "P-40":
                self.neo_historical_payloads.setdefault(self.cycle_label, {})["P-40"] = user_text
            max_pess = 115 if self.cycle_label == "C1" else (112 if self.cycle_label == "C2" else 110)
            return {
                "vitals_thresholds": {
                    "min_pessimum_bpm": 46,
                    "max_pessimum_bpm": max_pess,
                    "max_spike_delta_bpm": 25,
                    "clinical_rationale": f"Personalized resting HR bounds for {self.cycle_label} ({pid}).",
                },
                "pro_general_shelf": (
                    f"{pid} Chief Physician strategy ({self.cycle_label}): "
                    "Track morning recovery, evening chamomile tea habit, resting heart rate, "
                    "energy levels, and lipid/thyroid follow-up."
                ),
                "pro_training_shelf": f"{pid} chief quality & clinical audit notes ({self.cycle_label}).",
                "user_overall_report": {
                    "title": f"AEGIS Personal Health Summary ({self.cycle_label})",
                    "summary": (
                        f"Comprehensive {self.cycle_label} health review completed ({pid}). "
                        "Your baseline physiological parameters and laboratory history have been integrated "
                        "into a personalized observation strategy."
                    ),
                    "highlights": [
                        f"Cycle {self.cycle_label} strategy calibrated with resting HR ceiling {max_pess} bpm.",
                        "Preventive monitoring active with Athena daily accompaniment.",
                    ],
                },
                "flash_quality_review": {
                    "approved_for_publication": True,
                    "rejection_reason": None,
                    "corrected_user_system_reports": {},
                },
                "system_statuses": {
                    "nervous": "optimal",
                    "respiratory": "optimal",
                    "gi_tract": "optimal",
                    "immune_blood": "optimal",
                    "endocrine": "attention" if self.cycle_label == "C1" else "optimal",
                    "cardiovascular": "attention" if self.cycle_label == "C1" else "optimal",
                    "renal": "optimal",
                    "musculoskeletal": "optimal",
                },
            }

        # ---- P-09: Athena Weekly Plan ----
        if pid == "P-09":
            plan_id = f"plan_{self.cycle_label.lower()}_{uuid.uuid4().hex[:6]}"
            return {
                "plan_id": plan_id,
                "cycle_id": "placeholder_overridden_by_service",
                "week_number": 1,
                "created_at_utc": self.clock.iso(),
                "summary_for_curator": (
                    f"Personalized weekly observation plan for {self.cycle_label}. "
                    f"Respect known allergy ({SENTINEL_FACTS['S01_ANAMNESIS_ALLERGY']}) and "
                    f"evening routine ({SENTINEL_FACTS['S03_ANAMNESIS_LIFESTYLE']})."
                ),
                "goals": [
                    {
                        "goal_id": "goal_1",
                        "title": "Morning Recovery and Stiffness Pattern",
                        "clinical_rationale": "Clarify morning energy, recovery quality, and joint comfort.",
                        "priority": 1,
                        "known_facts": [SENTINEL_FACTS["S03_ANAMNESIS_LIFESTYLE"]],
                        "target_clarification": "Duration and frequency of morning stiffness and sleep refreshment.",
                        "sufficiency_criteria": "User specifies whether morning stiffness occurs, duration, and morning energy.",
                        "status": "active",
                        "questions_asked_count": 0,
                    },
                    {
                        "goal_id": "goal_2",
                        "title": "Daytime Pulse Comfort and Activity Tolerance",
                        "clinical_rationale": "Evaluate subjective comfort during daily walking and resting heart rate.",
                        "priority": 2,
                        "known_facts": [SENTINEL_FACTS["S02_ANAMNESIS_FAMILY"]],
                        "target_clarification": "Any palpitations, fatigue, or exertion symptoms during daily routine.",
                        "sufficiency_criteria": "User describes daily exertion tolerance and absence or presence of palpitations.",
                        "status": "active",
                        "questions_asked_count": 0,
                    },
                ],
                "status": "active",
            }

        # ---- P-10: Initial Greeting ----
        if pid == "P-10":
            return (
                "Hello! I am Athena, your personal AI health companion in AEGIS. "
                "Your initial health profile is ready, and I will be here to check in gently "
                "and support your everyday well-being.\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "Initial T0 greeting delivered."}\n'
                "[/CLINICAL_REPORT]"
            )

        # ---- P-41: NEO Reassessment Greeting ----
        if pid == "P-41":
            return (
                f"Welcome back! Your updated {self.cycle_label} health reassessment is complete, "
                "and I am glad to continue accompanying you into this new observation cycle. "
                "Whenever you are ready, we will pick up smoothly from where your health stands today.\n\n"
                "[CLINICAL_REPORT]\n"
                f'{{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "NEO {self.cycle_label} greeting delivered."}}\n'
                "[/CLINICAL_REPORT]"
            )

        # ---- P-11: First Planned Question ----
        if pid == "P-11":
            return (
                "As we start this cycle together, how have your mornings been feeling lately — "
                "do you wake up rested, or do you notice any stiffness or sluggishness after getting up?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "Asked first planned question for goal_1."}\n'
                "[/CLINICAL_REPORT]"
            )

        # ---- P-12: Daily Pulse Active Goal Question ----
        if pid == "P-12":
            return (
                "Good morning! Checking in for today — how have your energy and comfort felt "
                "during daily movement or walks, and have you noticed any unusual heart pounding?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "Asked daily pulse planned question."}\n'
                "[/CLINICAL_REPORT]"
            )

        # ---- P-13: Supportive Check-In (All Goals Completed) ----
        if pid == "P-13":
            return (
                "Good morning! We have already covered everything planned for this week, so no "
                "structured questions today — just wishing you a calm day and plenty of time for "
                "your evening chamomile tea routine.\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, "summary_for_master": "Supportive check-in with no active goals."}\n'
                "[/CLINICAL_REPORT]"
            )

        # ---- P-14: Routine Answer & Goal Progression ----
        if pid == "P-14":
            m_goal = re.search(r"Goal ID:\s*([A-Za-z0-9_\-]+)", user_text)
            goal_id = m_goal.group(1) if m_goal else "goal_1"
            key = f"{self.cycle_label}:{goal_id}"
            turn_num = self.p14_turn_counter.get(key, 0) + 1
            self.p14_turn_counter[key] = turn_num

            if self.visit_confirmation_active and "cardiologist" in user_text.lower():
                return (
                    "Thank you for letting me know that you completed your in-person visit with the "
                    "cardiologist and endocrinologist. I have noted this update for your ongoing plan.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, '
                    '"referral_visit_event": "COMPLETED_VISIT", '
                    '"summary_for_master": "Patient confirmed completed doctor consultation."}\n'
                    "[/CLINICAL_REPORT]\n"
                    "[GOAL_PROGRESSION]\n"
                    f'{{"goal_id": "{goal_id}", "is_sufficient": true, "decision": "completed", '
                    '"reasoning": "Patient provided sufficient update and confirmed visit.", '
                    '"unresolved_points": [], "next_action": "conclude_day", "clarifying_question": null}\n'
                    "[/GOAL_PROGRESSION]"
                )

            # In Cycle 1 goal_1 turn 1: deliberately return incomplete -> ask clarifying follow-up on SAME goal!
            if self.cycle_label == "C1" and goal_id == "goal_1" and turn_num == 1:
                clarify_q = "How long does the morning stiffness last and which joints feel stiff?"
                return (
                    f"Thanks for sharing that mornings feel a bit sluggish. {clarify_q}\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status": "NORMAL", "symptoms_mentioned": ["morning sluggishness"], "red_flags": false, '
                    '"summary_for_master": "Partial answer on morning symptoms; clarifying duration."}\n'
                    "[/CLINICAL_REPORT]\n"
                    "[GOAL_PROGRESSION]\n"
                    f'{{"goal_id": "{goal_id}", "is_sufficient": false, "decision": "clarify", '
                    '"reasoning": "Duration and specific joint involvement not yet provided.", '
                    '"unresolved_points": ["duration of stiffness", "affected joints"], '
                    '"next_action": "ask_clarification", '
                    f'"clarifying_question": "{clarify_q}"}}\n'
                    "[/GOAL_PROGRESSION]"
                )

            obs_fact = (
                SENTINEL_FACTS["S07_CHAT_C1_ANKLE"]
                if SENTINEL_FACTS["S07_CHAT_C1_ANKLE"].lower() in user_text.lower()
                else (
                    SENTINEL_FACTS["S11_NEO2_NORDIC"]
                    if SENTINEL_FACTS["S11_NEO2_NORDIC"].lower() in user_text.lower()
                    else "Sufficient patient update recorded."
                )
            )
            return (
                "Thank you for the clear details — that gives me everything needed for today's check-in. "
                "I will keep this in mind as we track your week.\n\n"
                "[CLINICAL_REPORT]\n"
                f'{{"status": "NORMAL", "symptoms_mentioned": ["{obs_fact}"], "red_flags": false, '
                f'"summary_for_master": "Goal {goal_id} completed with sufficient evidence: {obs_fact}"}}\n'
                "[/CLINICAL_REPORT]\n"
                "[GOAL_PROGRESSION]\n"
                f'{{"goal_id": "{goal_id}", "is_sufficient": true, "decision": "completed", '
                f'"reasoning": "Sufficient clinical detail obtained for {goal_id}.", '
                '"unresolved_points": [], "next_action": "conclude_day", "clarifying_question": null}\n'
                "[/GOAL_PROGRESSION]"
            )

        # ---- P-15 / P-16: Standard Chat & Out-of-Turn Inquiry ----
        if pid in ("P-15", "P-16"):
            is_visit_confirm = (
                self.visit_confirmation_active
                and ("cardiologist" in user_text.lower() or "visited the doctor" in user_text.lower() or "saw the doctor" in user_text.lower())
            )
            if is_visit_confirm:
                return (
                    "Thank you for confirming your completed in-person consultation with the cardiologist "
                    "and endocrinologist! I have recorded your visit as completed and will stop sending "
                    "follow-up reminders.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, '
                    '"referral_visit_event": "COMPLETED_VISIT", '
                    '"summary_for_master": "Patient confirmed completed referral doctor visit."}\n'
                    "[/CLINICAL_REPORT]"
                )
            return (
                "Thanks for asking! Staying consistent with hydration, gentle evening wind-down, "
                "and regular daily movement supports steady recovery without adding pressure.\n\n"
                "[CLINICAL_REPORT]\n"
                f'{{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, '
                f'"summary_for_master": "{pid} conversational turn handled cleanly."}}\n'
                "[/CLINICAL_REPORT]"
            )

        # ---- P-17 / P-18 / P-19 / P-20: Emergency / Mode 2 Athena ----
        if pid in ("P-17", "P-18", "P-19", "P-20"):
            is_norm = (
                "нормализ" in user_text.lower()
                or "normaliz" in user_text.lower()
                or "стабилиз" in user_text.lower()
            )
            if is_norm:
                return (
                    "Your heart rate has returned to your calm resting range. I am closing this active "
                    "alert session now, though please rest and seek medical care if symptoms return.\n\n"
                    "[CLINICAL_REPORT]\n"
                    '{"status": "NORMAL", "symptoms_mentioned": [], "red_flags": false, '
                    '"summary_for_master": "Mode 2 pulse normalized back to resting range without red flags."}\n'
                    "[/CLINICAL_REPORT]"
                )
            return (
                "I noticed a sharp heart rate increase to 146 bpm compared to your resting baseline. "
                "Are you exercising right now, or resting? Please let me know if you feel chest pain, "
                "dizziness, or shortness of breath.\n\n"
                "[CLINICAL_REPORT]\n"
                f'{{"status": "ALERT", "symptoms_mentioned": ["heart racing"], "red_flags": false, '
                f'"summary_for_master": "{pid} Mode 2 tachycardia monitoring active (peak 146 bpm)."}}\n'
                "[/CLINICAL_REPORT]"
            )

        # ---- P-21: Wellness Internal ----
        if pid == "P-21":
            return {
                "coverage_and_data_quality": "Partial-day telemetry coverage verified from watch sensor.",
                "cardiovascular_findings": "Resting heart rate within individualized expected range.",
                "heart_rate_event_analysis": ["No unreviewed sustained arrhythmia episodes."],
                "oxygenation_findings": "SpO2 stable at 97-98%.",
                "sleep_and_recovery": "Confirmed morning wake-up with restorative sleep window.",
                "physical_activity": "Light to moderate daily ambulatory activity recorded.",
                "other_available_metrics": "Blood pressure stable when recorded.",
                "longitudinal_patterns": f"Consistent with {self.cycle_label} baseline.",
                "mode2_episode_evaluations": [],
                "important_observations": ["Morning wake-up telemetry confirmed."],
                "limitations_and_uncertainties": ["Partial observation window until full 24h completion."],
                "possible_follow_up_context": ["Continue routine daily observation."],
                "summary_for_athena": (
                    f"Wellness internal analysis ({self.cycle_label}): resting HR stable near 64-68 bpm, "
                    "SpO2 97-98%, confirmed morning wake-up."
                ),
            }

        # ---- P-22: Wellness User Narrative ----
        if pid == "P-22":
            return {
                "title": f"Daily Wellness Snapshot ({self.cycle_label})",
                "summary": "Steady heart rate and calm overnight recovery observed across your available watch data.",
                "highlights": ["Resting heart rate remained steady.", "Oxygen saturation stayed within expected range."],
                "metrics": {"resting_hr_bpm": 65, "spo2_pct": 98},
                "activity_overview": "Steady light movement across the recorded window.",
                "sleep_overview": "Overnight sleep completed with morning wake-up recorded.",
                "heart_rate_overview": "Heart rate remained near your typical resting baseline.",
                "oxygenation_overview": "SpO2 readings stayed stable around 97-98%.",
                "daily_takeaway": "Maintain consistent hydration and your calm evening wind-down.",
                "coverage_notice": "Based strictly on verified measurements received for this day.",
            }

        # ---- P-23: Dual Wellness (Completed Day) ----
        if pid == "P-23":
            return {
                "internal_analysis": self._build_response_payload("P-21", subvariant, sys_text, user_text, body),
                "user_report": self._build_response_payload("P-22", subvariant, sys_text, user_text, body),
            }

        # ---- P-24: Athena Daily Journal Clinical Assessment ----
        if pid == "P-24":
            has_mode2 = "146" in user_text or "mode2" in user_text.lower()
            obs = [f"Daily telemetry and chat reviewed for {self.cycle_label}."]
            if SENTINEL_FACTS["S07_CHAT_C1_ANKLE"].lower() in user_text.lower():
                obs.append(f"Patient reported {SENTINEL_FACTS['S07_CHAT_C1_ANKLE']}.")
            if has_mode2:
                obs.append("Transient Mode 2 tachycardia episode (146 bpm) resolved cleanly.")
            return {
                "status": "ALERT" if has_mode2 else "NORMAL",
                "interpretation": (
                    f"End-of-day clinical synthesis ({self.cycle_label}): "
                    + ("Transient heart rate spike evaluated and stabilized; continue monitoring." if has_mode2 else "Physiological and conversational observations remain stable.")
                ),
                "observations": obs,
                "relevant_changes": ["Transient Mode 2 HR elevation to 146 bpm resolved."] if has_mode2 else [],
                "contradictions": [],
                "uncertainties": [],
                "red_flags": False,
            }

        # ---- P-30: Weekly Consilium Deputy ----
        if pid == "P-30":
            return {
                "weekly_deputy_analysis": (
                    f"Weekly Deputy comprehensive review ({self.cycle_label}): "
                    "Integrated 7-day Athena diary, wellness telemetry, Mode 2 history, and lab ledger. "
                    + (
                        f"Key Cycle 1 findings: {SENTINEL_FACTS['S10_REFERRAL_REASON']}, "
                        f"plus {SENTINEL_FACTS['S07_CHAT_C1_ANKLE']}."
                        if self.cycle_label == "C1"
                        else f"Stable preventive trajectory in {self.cycle_label}."
                    )
                ),
                "user_system_reports": {
                    k: {
                        "has_changes": k in ("cvs", "endocrine") and self.cycle_label == "C1",
                        "summary": f"Weekly deputy review for {SYSTEM_TITLES[k]} in {self.cycle_label}.",
                    }
                    for k in SYSTEM_KEYS
                },
            }

        # ---- P-31: Weekly Consilium Chief ----
        if pid == "P-31":
            if self.referral_recommended_in_weekly:
                ref_dec = {
                    "recommended": True,
                    "urgency": "priority",
                    "target_specialties": ["cardiologist", "endocrinologist"],
                    "clinical_reason_for_referral": (
                        f"Observed {SENTINEL_FACTS['S10_REFERRAL_REASON']} mIU/L alongside "
                        "a documented 146 bpm Mode 2 tachycardia episode and LDL 4.8 mmol/L."
                    ),
                    "observed_syndromes_or_trends": [
                        "Mode 2 tachycardia spike to 146 bpm on Day 3 with sustained normalization.",
                        "Mid-cycle Lab Revision identified TSH 5.4 mIU/L (2026-10-04) and LDL 4.8 mmol/L.",
                        f"Patient reported {SENTINEL_FACTS['S07_CHAT_C1_ANKLE']}.",
                    ],
                    "recommended_workup_for_doctor_discussion": [
                        "Repeat TSH and free T4 panel",
                        "12-lead ECG and lipid risk review",
                    ],
                }
            else:
                ref_dec = {
                    "recommended": False,
                    "urgency": "routine",
                    "target_specialties": [],
                    "clinical_reason_for_referral": "",
                    "observed_syndromes_or_trends": [],
                    "recommended_workup_for_doctor_discussion": [],
                }
            return {
                "updated_weekly_strategy": (
                    f"Updated Week 2 strategy ({self.cycle_label}): Continue gentle daily recovery "
                    "tracking and proportional observation."
                ),
                "strategy_status": "updated" if self.referral_recommended_in_weekly else "continued",
                "weekly_overall_report": {
                    "title": f"Weekly Health Review ({self.cycle_label})",
                    "summary": (
                        f"Your 7-day observation cycle ({self.cycle_label}) is complete. "
                        + (
                            "Because of elevated TSH (5.4 mIU/L) and a transient high-pulse episode, "
                            "we recommend scheduling an in-person consultation with a cardiologist and endocrinologist."
                            if self.referral_recommended_in_weekly
                            else "Your readings and weekly check-ins showed a stable preventive trajectory."
                        )
                    ),
                    "highlights": [
                        f"Completed 7-day monitoring window for {self.cycle_label}.",
                        "Athena weekly plan refreshed for the upcoming week.",
                    ],
                },
                "flash_quality_review": {
                    "approved_for_publication": True,
                    "rejection_reason": None,
                    "corrected_user_system_reports": {},
                },
                "referral_decision": ref_dec,
            }

        # ---- P-32: Athena Weekly Wrap-Up ----
        if pid == "P-32":
            if self.referral_recommended_in_weekly:
                msg = (
                    "We have wrapped up this week of observation! Based on your weekly review — "
                    "including the elevated TSH and recent heart-rate spike — the team recommends "
                    "booking an in-person visit with a cardiologist and endocrinologist. "
                    "A structured observation summary document is being prepared in your Safe so you can "
                    "share it with your doctor, and you can also start a NEO reassessment cycle afterward."
                )
            else:
                msg = (
                    f"Great job completing this week of observation in {self.cycle_label}! "
                    "Your readings and check-ins look steady, and your updated weekly summary is ready."
                )
            return {"message": msg}

        # ---- P-33: Athena Weekly Archivist ----
        if pid == "P-33":
            now_date = self.clock.now().strftime("%Y-%m-%d")
            fact_stmt = (
                f"Patient reported {SENTINEL_FACTS['S07_CHAT_C1_ANKLE']}."
                if self.cycle_label == "C1"
                else f"Patient maintained {SENTINEL_FACTS['S11_NEO2_NORDIC']} in {self.cycle_label}."
            )
            return {
                "patient_reported_significant_facts": [
                    {
                        "fact_id": f"wf_{self.cycle_label.lower()}_01",
                        "statement": fact_stmt,
                        "attribution": "patient_statement",
                        "status": "active",
                        "first_seen_date_utc": now_date,
                        "last_updated_date_utc": now_date,
                        "source_message_ids": [],
                    }
                ],
                "preferences_and_communication_patterns": [
                    {
                        "fact_id": f"wf_{self.cycle_label.lower()}_pref",
                        "statement": f"Prefers calm check-ins and keeps {SENTINEL_FACTS['S03_ANAMNESIS_LIFESTYLE']}.",
                        "attribution": "patient_statement",
                        "status": "active",
                        "first_seen_date_utc": now_date,
                        "last_updated_date_utc": now_date,
                        "source_message_ids": [],
                    }
                ],
                "reported_symptoms_and_concerns": [],
                "significant_changes": [],
                "commitments_and_agreements": [],
                "unresolved_discussions": [],
                "relevant_emergency_conversations": [],
                "contradictions_and_uncertainty": [],
            }

        # ---- P-34: Referral History Extractor ----
        if pid == "P-34":
            return {
                "observation_period_start": "2026-10-01",
                "observation_period_end": "2026-10-08",
                "observation_period_summary": "7-day Cycle 1 observation period from 2026-10-01 to 2026-10-08.",
                "anamnesis_and_baseline_facts": [
                    {
                        "date_or_period": "2019 (reported 2026-10-01)",
                        "category": "anamnesis",
                        "finding": f"Documented allergy: {SENTINEL_FACTS['S01_ANAMNESIS_ALLERGY']}.",
                        "value_and_unit": None,
                        "source_attribution": "anamnesis",
                        "is_patient_self_reported": True,
                    },
                    {
                        "date_or_period": "reported 2026-10-01",
                        "category": "anamnesis",
                        "finding": f"Family history: {SENTINEL_FACTS['S02_ANAMNESIS_FAMILY']}.",
                        "value_and_unit": None,
                        "source_attribution": "anamnesis",
                        "is_patient_self_reported": True,
                    },
                ],
                "objective_measurements_and_labs": [
                    {
                        "date_or_period": "2026-09-25 to 2026-10-04",
                        "category": "laboratory",
                        "finding": "LDL Cholesterol increased from baseline 4.6 mmol/L to 4.8 mmol/L.",
                        "value_and_unit": "4.6 -> 4.8 mmol/L",
                        "source_attribution": "laboratory_ledger",
                        "is_patient_self_reported": False,
                    },
                    {
                        "date_or_period": "2026-10-04",
                        "category": "laboratory",
                        "finding": "TSH elevated above 0.4-4.0 reference interval.",
                        "value_and_unit": "5.4 mIU/L",
                        "source_attribution": "laboratory_ledger",
                        "is_patient_self_reported": False,
                    },
                    {
                        "date_or_period": "date unknown",
                        "category": "laboratory",
                        "finding": "25-OH Vitamin D below 30 ng/mL (collection date unknown).",
                        "value_and_unit": "24.5 ng/mL",
                        "source_attribution": "laboratory_ledger",
                        "is_patient_self_reported": False,
                    },
                ],
                "ecg_and_examination_findings": [
                    {
                        "date_or_period": "2026-10-01",
                        "category": "ecg_or_exam",
                        "finding": f"Single-lead watch ECG: sinus rhythm 64 bpm, {SENTINEL_FACTS['S06_ECG_C1_PR208']}.",
                        "value_and_unit": "64 bpm, PR 208 ms",
                        "source_attribution": "ecg_vision",
                        "is_patient_self_reported": False,
                    }
                ],
                "patient_reported_complaints": [
                    {
                        "date_or_period": "2026-10-01",
                        "category": "patient_reported_symptom",
                        "finding": f"Reported {SENTINEL_FACTS['S07_CHAT_C1_ANKLE']}.",
                        "value_and_unit": "20 minutes",
                        "source_attribution": "athena_chat",
                        "is_patient_self_reported": True,
                    }
                ],
                "wellness_and_mode2_events": [
                    {
                        "date_or_period": "2026-10-03",
                        "category": "mode2_episode",
                        "finding": "Mode 2 tachycardia episode peaked at 146 bpm and normalized to 66-68 bpm.",
                        "value_and_unit": "146 bpm peak",
                        "source_attribution": "mode2_vitals",
                        "is_patient_self_reported": False,
                    }
                ],
                "observed_changes_and_recurring_patterns": [
                    f"Observed {SENTINEL_FACTS['S10_REFERRAL_REASON']} mIU/L."
                ],
                "prior_chief_physician_conclusions": [
                    "Weekly Chief recommended priority cardiologist and endocrinologist evaluation."
                ],
                "approved_referral_reason_summary": (
                    f"Observed {SENTINEL_FACTS['S10_REFERRAL_REASON']} mIU/L with transient 146 bpm spike."
                ),
                "data_gaps_and_uncertainties": [
                    "25-OH Vitamin D (24.5 ng/mL) lacks a documented collection date."
                ],
            }

        # ---- P-35: Referral Doctor Document Author ----
        if pid == "P-35":
            return {
                "document_title": REFERRAL_DOCUMENT_CANONICAL_TITLE,
                "informational_disclaimer": (
                    "Informational summary prepared by AEGIS for discussion with a qualified healthcare "
                    "professional. It does not constitute a medical diagnosis or treatment plan."
                ),
                "consultation_urgency": "priority",
                "executive_summary_for_patient": (
                    "During your 2026-10-01 to 2026-10-08 observation window, AEGIS recorded elevated "
                    "TSH (5.4 mIU/L on 2026-10-04), elevated LDL (4.6 -> 4.8 mmol/L), and a transient "
                    "146 bpm resting heart-rate episode on 2026-10-03. An in-person consultation is advised."
                ),
                "patient_and_observation_period": (
                    "Observation period: 2026-10-01 to 2026-10-08 (Cycle 1). "
                    f"Background: {SENTINEL_FACTS['S01_ANAMNESIS_ALLERGY']}; "
                    f"{SENTINEL_FACTS['S02_ANAMNESIS_FAMILY']}."
                ),
                "reason_for_in_person_consultation": (
                    f"Observed {SENTINEL_FACTS['S10_REFERRAL_REASON']} mIU/L alongside a transient "
                    "146 bpm heart-rate episode and rising LDL cholesterol."
                ),
                "questions_and_examinations_for_clinician": [
                    "Evaluate thyroid panel (repeat TSH and free T4) in light of TSH 5.4 mIU/L (2026-10-04).",
                    "Review resting tachycardia episode (146 bpm on 2026-10-03) and watch ECG PR 208 ms.",
                    "Assess cardiovascular risk given LDL 4.8 mmol/L and maternal coronary artery disease at age 58.",
                ],
                "recommended_specialties": ["cardiologist", "endocrinologist"],
                "objective_measurements_and_examination_results": [
                    "2026-09-25: LDL Cholesterol 4.6 mmol/L; Fasting Glucose 5.2 mmol/L.",
                    "2026-10-01: Watch ECG sinus rhythm 64 bpm, PR 208 ms, QTc 405 ms.",
                    "2026-10-03: Mode 2 peak pulse 146 bpm with subsequent normalization to 66-68 bpm.",
                    "2026-10-04: TSH 5.4 mIU/L; LDL Cholesterol 4.8 mmol/L.",
                    "Date unknown: 25-OH Vitamin D 24.5 ng/mL.",
                ],
                "timeline_of_reported_symptoms_and_changes": [
                    f"2026-10-01: Reported {SENTINEL_FACTS['S07_CHAT_C1_ANKLE']}.",
                    "2026-10-03: Transient tachycardia episode peaked at 146 bpm, resolved without chest pain.",
                    "2026-10-04: Mid-cycle laboratory upload added TSH 5.4 mIU/L and LDL 4.8 mmol/L.",
                ],
                "important_patterns_and_unresolved_concerns": [
                    "Combined elevation of TSH (5.4 mIU/L) and LDL (4.8 mmol/L) warrants clinician verification.",
                    "Vitamin D 24.5 ng/mL collection date is unknown.",
                ],
                "ai_observations_requiring_verification": [
                    "Confirm single-lead watch ECG PR 208 ms via standard 12-lead ECG if clinically indicated."
                ],
            }

        # ---- P-36: Referral Follow-Up Reminder ----
        if pid == "P-36":
            return {
                "message": (
                    "Hello! Just a gentle follow-up regarding the recommended consultation with a "
                    "cardiologist and endocrinologist. Your observation summary remains ready in your Safe — "
                    "let me know whenever you have completed the visit so I can update your plan."
                )
            }

        # ---- P-37: Cycle Archivist (Lifetime Memory) ----
        if pid == "P-37":
            enduring = [
                {
                    "lifetime_fact_id": "lt_c1_ankle",
                    "statement": f"Cycle 1 reported {SENTINEL_FACTS['S07_CHAT_C1_ANKLE']}.",
                    "persistence_class": "historical_context_only",
                    "attribution": "patient_statement",
                    "source_cycle_id": "cycle_1",
                    "source_cycle_period_utc": "2026-10-01 to 2026-10-22",
                    "fact_mention_period_utc": "2026-10-01",
                    "still_active_expectation": "needs_reconfirmation_in_new_cycle",
                    "source_fact_ids": ["wf_c1_01"],
                    "source_message_ids": [],
                }
            ]
            if SENTINEL_FACTS["S11_NEO2_NORDIC"].lower() in user_text.lower() or self.cycle_label == "C3":
                enduring.append(
                    {
                        "lifetime_fact_id": "lt_c2_nordic",
                        "statement": f"Cycle 2 habit: {SENTINEL_FACTS['S11_NEO2_NORDIC']}.",
                        "persistence_class": "habit_trajectory",
                        "attribution": "patient_statement",
                        "source_cycle_id": "cycle_2",
                        "source_cycle_period_utc": "2026-10-22 to 2026-10-29",
                        "fact_mention_period_utc": "2026-10-22",
                        "still_active_expectation": "enduring_trait_or_preference",
                        "source_fact_ids": ["wf_c2_01"],
                        "source_message_ids": [],
                    }
                )
            return {
                "enduring_personal_and_lifestyle_facts": enduring,
                "communication_preferences_and_style": [
                    {
                        "lifetime_fact_id": "lt_pref_tea",
                        "statement": f"Prefers calm check-ins; keeps {SENTINEL_FACTS['S03_ANAMNESIS_LIFESTYLE']}.",
                        "persistence_class": "communication_preference",
                        "attribution": "patient_statement",
                        "source_cycle_id": "cycle_1",
                        "source_cycle_period_utc": "2026-10-01 to 2026-10-22",
                        "fact_mention_period_utc": "2026-10-01",
                        "still_active_expectation": "enduring_trait_or_preference",
                        "source_fact_ids": ["wf_c1_pref"],
                        "source_message_ids": [],
                    }
                ],
                "long_term_habits_and_trajectories": [],
                "historical_health_and_emergency_context": [
                    {
                        "lifetime_fact_id": "lt_c1_mode2",
                        "statement": "Cycle 1 Mode 2 tachycardia spike (146 bpm) stabilized without red flags.",
                        "persistence_class": "historical_context_only",
                        "attribution": "emergency_historical_context",
                        "source_cycle_id": "cycle_1",
                        "source_cycle_period_utc": "2026-10-01 to 2026-10-22",
                        "fact_mention_period_utc": "2026-10-03",
                        "still_active_expectation": "historical_reference_only_do_not_treat_as_active_strategy",
                        "source_fact_ids": [],
                        "source_message_ids": [],
                    }
                ],
                "open_personal_questions_for_future_cycles": [],
                "excluded_transient_cycle_items": [
                    {
                        "topic": "Completed Cycle 1 weekly goal routine prompts",
                        "exclusion_reason": "Transient cycle-specific task.",
                        "source_fact_ids": [],
                        "source_message_ids": [],
                    }
                ],
            }

        raise RuntimeError(
            f"AFLC01MockGeminiTransport encountered unclassified prompt! "
            f"pid={pid}, subvariant={subvariant}, sys={sys_text[:180]!r}, user={user_text[:180]!r}"
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "generativelanguage.googleapis.com" not in url:
            raise RuntimeError(f"Unexpected external network request blocked by AFLC-01: {url}")

        body = json.loads(request.content.decode("utf-8"))
        sys_text, user_text, last_turn_text, has_image = self._extract_texts(body)
        url_model = self._extract_model_from_url(url)
        gen_cfg = body.get("generationConfig") or {}
        thinking_cfg = gen_cfg.get("thinkingConfig") or {}
        thinking_level = thinking_cfg.get("thinkingLevel")

        pid, subvariant = self._classify_prompt(
            sys_text,
            user_text,
            has_image,
            url_model,
            is_json_mode=(gen_cfg.get("responseMimeType") == "application/json"),
            last_turn_text=last_turn_text,
        )
        sentinels = self._detect_sentinels(f"{sys_text}\n{user_text}")

        call_idx = len(self.calls) + 1
        rec = MockCallRecord(
            call_index=call_idx,
            virtual_time_utc=self.clock.iso(),
            phase=self.phase,
            cycle_label=self.cycle_label,
            url_model=url_model,
            thinking_level=thinking_level,
            max_output_tokens=gen_cfg.get("maxOutputTokens"),
            temperature=gen_cfg.get("temperature"),
            response_mime_type=gen_cfg.get("responseMimeType"),
            has_system_instruction=bool(sys_text.strip()),
            has_inline_image=has_image,
            system_chars=len(sys_text),
            contents_chars=len(user_text),
            detected_pid=pid,
            detected_subvariant=subvariant,
            sentinels_present=sentinels,
            request_snippet=(sys_text[:120] + " || " + user_text[:180]).replace("\n", " "),
        )
        self.calls.append(rec)

        # Keep lightweight raw payload snapshots for critical verification points
        if pid in ("P-34", "P-35", "P-37", "P-38", "P-39", "P-40", "P-25", "P-26", "P-27", "P-30", "P-31"):
            self.raw_payloads_by_call_index[call_idx] = {
                "pid": pid,
                "cycle_label": self.cycle_label,
                "sys_chars": len(sys_text),
                "user_chars": len(user_text),
                "sentinels": sentinels,
            }

        payload = self._build_response_payload(pid, subvariant, sys_text, user_text, body)
        text_out = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

        gemini_resp = {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": text_out}]},
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": max(100, (len(sys_text) + len(user_text)) // 4),
                "candidatesTokenCount": max(50, len(text_out) // 4),
                "thoughtsTokenCount": 64,
                "totalTokenCount": max(200, (len(sys_text) + len(user_text) + len(text_out)) // 4 + 64),
            },
        }
        return httpx.Response(status_code=200, json=gemini_resp, request=request)


# ==============================================================================
# ANAMNESIS PAYLOAD BUILDER (ALL 16 CARDS)
# ==============================================================================

def _build_16_card_anamnesis(*, cycle_variant: str) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "age_confirmation": "Confirmed",
        "gender": "male",
        "age": 42,
        "height": 180,
        "weight": 82 if cycle_variant == "C1" else (79 if cycle_variant == "C2" else 78),
        "nicotine_status": "Never smoked",
        "alcohol_status": "Rarely (1-2 times/month)",
        "alcohol_type": "Dry wine",
        "spec_factors": "No recreational substances or toxic exposures",
        "sleep_quality": "Fair (occasional morning fatigue)" if cycle_variant == "C1" else "Good",
        "sleep_duration": "6.5 hours" if cycle_variant == "C1" else "7.5 hours",
        "diet_types": "Balanced Mediterranean-leaning diet",
        "diet_habits": "3 meals/day, moderate snacks",
        "drinks_total_volume": "1.8 L/day",
        "drinks_types": ["water", "herbal_tea", "coffee"],
        "drinks_coffee_types": ["americano"],
        "drinks_coffee_frequency": "1 cup/day",
        "user_text_drinks": f"Always keeps an {SENTINEL_FACTS['S03_ANAMNESIS_LIFESTYLE']}.",
        "gi_signals": "Occasional mild postprandial bloating, no alarm signs",
        "work_type": "Sedentary software engineering",
        "work_stress": "Moderate",
        "sport_level": (
            "Light walking 2 days/week"
            if cycle_variant == "C1"
            else f"Moderate: {SENTINEL_FACTS['S11_NEO2_NORDIC']}"
        ),
        "user_text_sport": (
            "Light desk stretches and short walks."
            if cycle_variant == "C1"
            else f"Maintains {SENTINEL_FACTS['S11_NEO2_NORDIC']}."
        ),
        "chronic_diseases": f"Drug allergy: {SENTINEL_FACTS['S01_ANAMNESIS_ALLERGY']}. No chronic heart disease diagnosed.",
        "recent_illness": "None in the past 6 months",
        "critical_infections": "No HIV, viral hepatitis, or tuberculosis",
        "heredity_risks": f"Family history: {SENTINEL_FACTS['S02_ANAMNESIS_FAMILY']}.",
        "medications": (
            "Vitamin D3 2000 IU daily"
            if cycle_variant == "C1"
            else "Vitamin D3 2000 IU daily; clinician-guided lifestyle lipid plan"
        ),
    }
    return base


# ==============================================================================
# HELPER: DAILY TELEMETRY GENERATOR
# ==============================================================================

def _send_day_telemetry(
    client: TestClient,
    headers: Dict[str, str],
    cycle_id: str,
    now_utc: datetime,
    *,
    include_wake_up: bool = True,
    sparse_no_data: bool = False,
    pulse_base: int = 65,
) -> Optional[httpx.Response]:
    if sparse_no_data:
        return None
    measurements: List[Dict[str, Any]] = []
    # Overnight + confirmed wake-up at local ~07:30 (04:30 UTC for Europe/Moscow UTC+3)
    if include_wake_up:
        wake_dt = now_utc.replace(hour=4, minute=30, second=0, microsecond=0)
        if wake_dt < now_utc - timedelta(minutes=1):
            measurements.append(
                {
                    "cycle_id": cycle_id,
                    "measured_at": wake_dt.isoformat().replace("+00:00", "Z"),
                    "source": "watch_sensor",
                    "pulse": pulse_base - 4,
                    "spo2": 98,
                    "phase": "wake_up",
                    "ingestion_mode": "scheduled_batch",
                    "raw_metadata": {
                        "event": "wake_up",
                        "wake_up_time": wake_dt.isoformat().replace("+00:00", "Z"),
                        "sleep_duration_minutes": 445,
                        "steps": 120,
                    },
                }
            )
    # Daytime readings strictly <= now_utc - 2 min (never future timestamps)
    for idx, hr_utc in enumerate((5, 7, 9, 12, 15, 18)):
        dt = now_utc.replace(hour=hr_utc, minute=10, second=0, microsecond=0)
        if dt > now_utc - timedelta(minutes=2):
            continue
        measurements.append(
            {
                "cycle_id": cycle_id,
                "measured_at": dt.isoformat().replace("+00:00", "Z"),
                "source": "watch_sensor",
                "pulse": pulse_base + (idx % 3) * 2,
                "spo2": 98 if idx % 2 == 0 else 97,
                "systolic": 119 + (idx % 2),
                "diastolic": 77,
                "ingestion_mode": "scheduled_batch",
                "raw_metadata": {"steps": 1400 * (idx + 1), "bucket_idx": idx},
            }
        )
    if not measurements:
        dt = now_utc - timedelta(minutes=5)
        measurements.append(
            {
                "cycle_id": cycle_id,
                "measured_at": dt.isoformat().replace("+00:00", "Z"),
                "source": "watch_sensor",
                "pulse": pulse_base,
                "spo2": 98,
                "systolic": 119,
                "diastolic": 77,
                "ingestion_mode": "scheduled_batch",
                "raw_metadata": {"steps": 2400},
            }
        )
    resp = client.post(
        "/api/v1/vitals/batch",
        json={"cycle_id": cycle_id, "measurements": measurements},
        headers=headers,
    )
    assert resp.status_code in (200, 201), f"Vitals batch failed: {resp.status_code} {resp.text}"
    return resp


# ==============================================================================
# MASTER ACCEPTANCE TEST: AFLC-01 (PHASES A THROUGH G)
# ==============================================================================

def test_aflc01_autonomous_full_lifecycle_phases_a_through_g(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Runs the complete autonomous AEGIS lifecycle (Phases A–G) for a single synthetic
    patient across Cycle 1 -> Referral -> NEO Cycle 2 -> Weekly Checkpoint #1 ->
    NEO Cycle 3 -> Weekly Checkpoint #2, using ONLY real routers, services, SQLite,
    real ClinicalAutomationWorker, and real GeminiGateway with MockTransport.
    """
    # ------------------------------------------------------------------
    # 0. ISOLATED ENVIRONMENT SETUP (ZERO PRODUCTION DB / AUDIT / NETWORK)
    # ------------------------------------------------------------------
    monkeypatch.setenv("AEGIS_PAIRING_SECRET", "aflc01-pairing-secret-key-32bytes!!")
    monkeypatch.setenv("AEGIS_JWT_SECRET", "aflc01-jwt-secret-key-32bytes-long!!")
    monkeypatch.setenv("AEGIS_API_SECRET", "aflc01-admin-api-secret-32bytes-ok!!")
    monkeypatch.setenv("GEMINI_API_KEY", "aflc01-mock-only-never-hits-network")

    # Restore all production automation feature flags disabled by tests/conftest.py
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    monkeypatch.setattr(settings, "enable_daily_journal", True)
    monkeypatch.setattr(settings, "enable_wellness_daily", True)
    monkeypatch.setattr(settings, "enable_wellness_user_finalization", True)
    monkeypatch.setattr(settings, "enable_lab_revision", True)
    monkeypatch.setattr(settings, "enable_weekly_plan", True)
    monkeypatch.setattr(settings, "enable_server_daily_questions", True)
    monkeypatch.setattr(settings, "enable_automatic_weekly", True)

    db_file = tmp_path / "aflc01_vault.sqlite"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    init_db(engine, backup_dir=tmp_path / "backups")
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    # Start virtual clock at 2026-10-01T08:00:00Z (11:00 Europe/Moscow)
    clock = VirtualClock(datetime(2026, 10, 1, 8, 0, 0, tzinfo=timezone.utc))
    mock_transport = AFLC01MockGeminiTransport(clock=clock)
    isolated_audit = AuditTrailService(
        storage_dir=tmp_path / "audit_trail",
        enabled=True,
    )

    def make_gateway() -> GeminiGateway:
        return GeminiGateway(
            api_key="aflc01-mock-only-never-hits-network",
            transport=mock_transport,
            audit_service=isolated_audit,
        )

    def override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    # Override ONLY DB, Gateway (MockTransport), and virtual clock across real routers
    prev_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[cascade_get_gemini_gateway] = make_gateway
    app.dependency_overrides[client_cascade_get_gemini_gateway] = make_gateway
    app.dependency_overrides[client_chat_get_gemini_gateway] = make_gateway
    app.dependency_overrides[vitals_get_gemini_gateway] = make_gateway
    app.dependency_overrides[cascade_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[client_cascade_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[client_chat_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[cycles_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[vitals_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[draft_get_now_provider] = lambda: clock.now
    app.dependency_overrides[wellness_get_now_provider] = lambda: clock.now

    # Real ClinicalAutomationWorker with ALL 7 production automation flags enabled
    worker = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=make_gateway,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
        enable_daily_journal=True,
        enable_wellness_daily=True,
        enable_wellness_user_finalization=True,
        enable_automatic_weekly=True,
        enable_lab_revision=True,
    )

    timeline_events: List[Dict[str, Any]] = []
    executed_jobs_log: List[Dict[str, Any]] = []
    detected_product_defects: List[Dict[str, Any]] = []

    def log_event(phase: str, action: str, details: Dict[str, Any]) -> None:
        timeline_events.append(
            {
                "seq": len(timeline_events) + 1,
                "virtual_time_utc": clock.iso(),
                "phase": phase,
                "action": action,
                "details": details,
            }
        )

    def pump_worker(phase_label: str, max_passes: int = 30) -> List[AutomationJobRecord]:
        """Executes REAL ClinicalAutomationWorker.run_once(discover=True) until idle."""
        mock_transport.phase = phase_label
        all_processed: List[AutomationJobRecord] = []
        for _ in range(max_passes):
            batch = asyncio.run(worker.run_once(discover=True))
            if not batch:
                break
            all_processed.extend(batch)
            for job in batch:
                executed_jobs_log.append(
                    {
                        "seq": len(executed_jobs_log) + 1,
                        "phase": phase_label,
                        "virtual_time_utc": clock.iso(),
                        "job_id": job.job_id,
                        "job_type": job.job_type.value if hasattr(job.job_type, "value") else str(job.job_type),
                        "cycle_id": job.cycle_id,
                        "status": job.status.value if hasattr(job.status, "value") else str(job.status),
                        "next_attempt_at_utc": job.next_attempt_at_utc,
                        "updated_at_utc": job.updated_at_utc,
                        "last_error": job.last_error,
                        "result_metadata": job.result_metadata,
                    }
                )
        return all_processed

    # Disable lifespan background loop (we pump the exact same ClinicalAutomationWorker deterministically)
    app.state.engine = engine
    app.state.enable_automation_worker = False
    app.state.automation_worker = None

    evidence_dir = DEFAULT_EVIDENCE_DIR
    evidence_dir.mkdir(parents=True, exist_ok=True)

    try:
        with TestClient(app) as client:
            # ==================================================================
            # PHASE A — CYCLE 1 ONBOARDING, INTAKE, PRIMARY CONSILIUM & INIT
            # ==================================================================
            mock_transport.phase = "PHASE_A"
            mock_transport.cycle_label = "C1"

            # A.1 Admin provisions Patient + 6-digit PairingCode; client pairs via REAL /api/v1/auth/pair
            patient_id = "pat_aflc01_001"
            with SessionFactory() as db:
                db.add(Patient(patient_id=patient_id, status="active"))
                db.commit()
                pairing_repo = PairingRepository(db)
                raw_code, _pcode_entity = pairing_repo.create_code(
                    patient_id=patient_id,
                    ttl_minutes=30,
                )

            pair_resp = client.post(
                "/api/v1/auth/pair",
                json={
                    "pairing_code": raw_code,
                    "device_name": "Samsung Galaxy S24 + Galaxy Watch 7 (AFLC-01)",
                    "platform": "android",
                },
            )
            assert pair_resp.status_code == 200, f"Pairing failed: {pair_resp.status_code} {pair_resp.text}"
            pair_data = pair_resp.json()
            access_token = pair_data["access_token"]
            assert pair_data["patient_id"] == patient_id
            headers = {"Authorization": f"Bearer {access_token}"}
            log_event("PHASE_A", "auth_pair", {"patient_id": patient_id, "device_id": pair_data["device_id"]})

            # A.2 Submit 16-card anamnesis via REAL POST /api/v1/client/cascade/intake/anamnesis (P-01)
            anam_resp = client.post(
                "/api/v1/client/cascade/intake/anamnesis",
                json={"answers": _build_16_card_anamnesis(cycle_variant="C1")},
                headers=headers,
            )
            assert anam_resp.status_code in (200, 201), f"C1 Anamnesis failed: {anam_resp.status_code} {anam_resp.text}"
            cycle_1_id = anam_resp.json()["cycle_id"]
            log_event("PHASE_A", "c1_anamnesis_intake", {"cycle_id": cycle_1_id})

            # Set timezone Europe/Moscow via real Wellness timezone endpoint
            tz_resp = client.put(
                "/api/v1/client/wellness/timezone",
                json={"timezone": "Europe/Moscow"},
                headers=headers,
            )
            assert tz_resp.status_code == 200, f"Timezone update failed: {tz_resp.status_code} {tz_resp.text}"

            # A.3 Primary telemetry: batch + duplicate dedup + delayed historical + clinical-baseline (4 vitals)
            base_meas_dt = clock.now() - timedelta(minutes=15)
            dup_ts = (base_meas_dt - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
            delayed_ts = (base_meas_dt - timedelta(hours=10)).isoformat().replace("+00:00", "Z")
            batch_resp = client.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_1_id,
                    "measurements": [
                        {
                            "cycle_id": cycle_1_id,
                            "measured_at": dup_ts,
                            "source": "watch_sensor",
                            "pulse": 64,
                            "systolic": 120,
                            "diastolic": 78,
                            "spo2": 98,
                            "raw_metadata": {"steps": 450},
                        },
                        {
                            # Exact duplicate timestamp/values -> dedup test
                            "cycle_id": cycle_1_id,
                            "measured_at": dup_ts,
                            "source": "watch_sensor",
                            "pulse": 64,
                            "systolic": 120,
                            "diastolic": 78,
                            "spo2": 98,
                            "raw_metadata": {"steps": 450},
                        },
                        {
                            # Delayed backfill reading
                            "cycle_id": cycle_1_id,
                            "measured_at": delayed_ts,
                            "source": "watch_sensor",
                            "pulse": 62,
                            "spo2": 98,
                            "ingestion_mode": "sync_backfill",
                            "raw_metadata": {"steps": 3200},
                        },
                    ],
                },
                headers=headers,
            )
            assert batch_resp.status_code in (200, 201), f"C1 Vitals batch failed: {batch_resp.status_code} {batch_resp.text}"
            batch_data = batch_resp.json()
            assert batch_data.get("deduplicated_count", 0) >= 1, f"Expected deduplicated_count >=1, got {batch_data}"

            cb_resp = client.post(
                "/api/v1/vitals/clinical-baseline",
                json={
                    "cycle_id": cycle_1_id,
                    "mode": "watch_24h_history",
                    "samples": [
                        {
                            "measured_at": (base_meas_dt - timedelta(hours=h)).isoformat().replace("+00:00", "Z"),
                            "bpm": 63 + (h % 3),
                        }
                        for h in range(1, 13)
                    ],
                    "samsung_average_hr_bpm": 64,
                    "samsung_average_source": "health_connect",
                    "measured_at": base_meas_dt.isoformat().replace("+00:00", "Z"),
                },
                headers=headers,
            )
            assert cb_resp.status_code in (200, 201), f"Clinical baseline failed: {cb_resp.status_code} {cb_resp.text}"
            log_event("PHASE_A", "c1_vitals_and_baseline", {"duplicates_skipped": batch_data.get("duplicates_skipped")})

            # A.4 Lab Upload #1 (dated LDL 4.6 + Glucose 5.2) & #2 (undated Vitamin D 24.5) + ECG Upload
            mock_transport.next_lab_upload_profile = "c1_primary"
            png_c1_lab1 = _make_synthetic_png("C1 Primary Lab", ["Date: 2026-09-25", "LDL: 4.6 mmol/L", "Glucose: 5.2 mmol/L"])
            lab1_resp = client.post(
                "/api/v1/client/labs/upload",
                files=[("files", ("c1_primary_labs.png", png_c1_lab1, "image/png"))],
                headers=headers,
            )
            assert lab1_resp.status_code in (200, 201), f"C1 Lab 1 failed: {lab1_resp.status_code} {lab1_resp.text}"

            mock_transport.next_lab_upload_profile = "c1_undated_vitd"
            png_c1_lab2 = _make_synthetic_png("C1 Undated Lab", ["Date: unknown", "25-OH Vitamin D: 24.5 ng/mL"])
            lab2_resp = client.post(
                "/api/v1/client/labs/upload",
                files=[("files", ("c1_undated_vitd.png", png_c1_lab2, "image/png"))],
                headers=headers,
            )
            assert lab2_resp.status_code in (200, 201), f"C1 Lab 2 (undated) failed: {lab2_resp.status_code} {lab2_resp.text}"

            mock_transport.next_ecg_profile = "c1_primary"
            png_c1_ecg = _make_synthetic_png("C1 Watch ECG", ["Sinus Rhythm 64 bpm", "PR 208 ms, QRS 92 ms"])
            ecg1_resp = client.post(
                "/api/v1/client/ecg/upload",
                files={"file": ("c1_ecg.png", png_c1_ecg, "image/png")},
                headers=headers,
            )
            assert ecg1_resp.status_code in (200, 201), f"C1 ECG failed: {ecg1_resp.status_code} {ecg1_resp.text}"

            st_before = client.get("/api/v1/client/cascade/status", headers=headers)
            assert st_before.status_code == 200
            st_before_data = st_before.json()
            assert st_before_data["is_consilium_ready"] is True, f"Cycle 1 not consilium ready: {st_before_data}"

            # A.5 Primary Consilium (P-05x8 -> P-06 -> P-07)
            run_c1_resp = client.post(
                "/api/v1/client/cascade/run-primary",
                headers={**headers, "Idempotency-Key": "aflc01-c1-primary"},
            )
            assert run_c1_resp.status_code == 200, f"C1 Primary Consilium failed: {run_c1_resp.status_code} {run_c1_resp.text}"
            assert run_c1_resp.json()["mode"] == "initial"
            log_event("PHASE_A", "c1_primary_consilium_completed", {"cycle_id": cycle_1_id})

            # Verify client cannot spoof server-owned first_planned_question (403)
            spoof_resp = client.post(
                "/api/v1/client/chat/athena",
                json={"event_type": "first_planned_question"},
                headers=headers,
            )
            assert spoof_resp.status_code == 403, f"Expected 403 for client first_planned_question, got {spoof_resp.status_code}"

            # Verify activation gate blocks daily_pulse BEFORE post_primary_init completes (409)
            gate_resp = client.post(
                "/api/v1/client/chat/athena",
                json={"event_type": "daily_pulse"},
                headers=headers,
            )
            assert gate_resp.status_code == 409, f"Expected 409 before post_primary_init, got {gate_resp.status_code}"

            # A.6 Pump real worker -> automatic post_primary_init (P-09 Week 1 plan + P-10 T0 greeting + T0 anchor)
            t0_c1 = clock.now()
            jobs_init_c1 = pump_worker("PHASE_A_POST_PRIMARY_INIT")
            job_types_init_c1 = [j.job_type.value for j in jobs_init_c1]
            assert "post_primary_init" in job_types_init_c1, f"Expected post_primary_init job, got {job_types_init_c1}"

            # Verify repeat initial_greeting idempotency -> ZERO extra Gemini calls!
            calls_before_dup_greet = len(mock_transport.calls)
            dup_greet = client.post(
                "/api/v1/client/chat/athena",
                json={"event_type": "initial_greeting"},
                headers=headers,
            )
            assert dup_greet.status_code == 200
            assert len(mock_transport.calls) == calls_before_dup_greet, (
                "Repeat initial_greeting triggered unexpected AI call!"
            )

            # A.7 Advance +35 seconds -> pump real worker -> automatic T0+30s first_planned_question (P-11)
            clock.advance(seconds=35)
            jobs_p11_c1 = pump_worker("PHASE_A_FIRST_QUESTION")
            assert any(j.job_type == AutomationJobType.FIRST_PLANNED_QUESTION for j in jobs_p11_c1), (
                f"Expected FIRST_PLANNED_QUESTION at T0+35s, got {[j.job_type for j in jobs_p11_c1]}"
            )
            log_event("PHASE_A", "c1_t0_and_first_question_complete", {"t0_utc": t0_c1.isoformat()})

            # ==================================================================
            # PHASE B — CYCLE 1 WEEK 1 OBSERVATION, MODE 2, LAB REVISION, 168H WEEKLY
            # ==================================================================
            mock_transport.phase = "PHASE_B"
            mock_transport.cycle_label = "C1"

            # B.1 Day 1 Chat: Incomplete answer -> P-14 clarifies on SAME goal (does not advance to goal_2!)
            clock.advance(minutes=10)
            c1_ans1_incomplete = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "user_message",
                    "message": "Mornings feel a bit sluggish lately, not completely rested.",
                },
                headers=headers,
            )
            assert c1_ans1_incomplete.status_code == 200, c1_ans1_incomplete.text
            st_mid = client.get("/api/v1/client/cascade/status", headers=headers).json()
            assert st_mid["has_unanswered_routine_question"] is True, (
                "Clarifying follow-up on goal_1 should keep routine question active!"
            )

            # Complete answer with S07_CHAT_C1_ANKLE -> P-14 completes goal_1 and concludes day
            clock.advance(minutes=5)
            c1_ans1_complete = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "user_message",
                    "message": f"I notice {SENTINEL_FACTS['S07_CHAT_C1_ANKLE']} most weekdays, then it loosens up.",
                },
                headers=headers,
            )
            assert c1_ans1_complete.status_code == 200, c1_ans1_complete.text

            # Independent out-of-turn / free chat message (P-15 / P-16)
            clock.advance(minutes=30)
            c1_oot = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "out_of_turn_message",
                    "message": "Quick question: is evening herbal tea fine before sleep?",
                },
                headers=headers,
            )
            assert c1_oot.status_code == 200, c1_oot.text

            # Free standard message (P-15)
            clock.advance(minutes=20)
            c1_std = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "user_message",
                    "message": "Thanks, I will keep my evening routine calm tonight.",
                },
                headers=headers,
            )
            assert c1_std.status_code == 200, c1_std.text

            # Send Day 1 afternoon/evening telemetry
            _send_day_telemetry(client, headers, cycle_1_id, clock.now(), include_wake_up=False, pulse_base=65)

            # B.2 Advance to Day 2 morning (2026-10-02 09:30Z = 12:30 MSK) -> wake-up telemetry + pump worker
            # Should trigger Day 1 Daily Journal (P-24), Wellness Daily (P-21/P-22/P-23), and Day 2 Daily Pulse (P-12)!
            clock.set(datetime(2026, 10, 2, 9, 30, 0, tzinfo=timezone.utc))
            _send_day_telemetry(client, headers, cycle_1_id, clock.now(), include_wake_up=True, pulse_base=66)
            jobs_d2 = pump_worker("PHASE_B_DAY2_AUTOMATION")
            log_event("PHASE_B", "c1_day2_automation", {"jobs": [j.job_type.value for j in jobs_d2]})

            # Answer Day 2 goal_2 completely so all weekly goals complete!
            clock.advance(minutes=15)
            c1_ans2 = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "user_message",
                    "message": "Daily walks feel comfortable with no palpitations or chest discomfort.",
                },
                headers=headers,
            )
            assert c1_ans2.status_code == 200, c1_ans2.text

            # B.3 Day 3 (2026-10-03 09:30Z): All goals completed -> P-13 supportive check-in + Mode 2 Biometric Emergency!
            clock.set(datetime(2026, 10, 3, 9, 30, 0, tzinfo=timezone.utc))
            _send_day_telemetry(client, headers, cycle_1_id, clock.now(), include_wake_up=True, pulse_base=67)
            jobs_d3 = pump_worker("PHASE_B_DAY3_AUTOMATION")
            log_event("PHASE_B", "c1_day3_automation", {"jobs": [j.job_type.value for j in jobs_d3]})

            # Trigger REAL Mode 2 Biometric Emergency Episode via POST /api/v1/vitals/measurement (pulse=146 > 140 hard bound!)
            clock.set(datetime(2026, 10, 3, 14, 0, 0, tzinfo=timezone.utc))
            weekly_hist_before_m2 = client.get("/api/v1/client/chat/athena/history", headers=headers).json()
            weekly_msg_count_before_m2 = len(weekly_hist_before_m2["messages"])

            m2_spike = client.post(
                "/api/v1/vitals/measurement",
                json={
                    "cycle_id": cycle_1_id,
                    "measured_at": clock.iso(),
                    "source": "watch_sensor",
                    "pulse": 146,
                    "spo2": 97,
                    "ingestion_mode": "live",
                },
                headers=headers,
            )
            assert m2_spike.status_code in (200, 201), f"Mode 2 spike failed: {m2_spike.status_code} {m2_spike.text}"

            # Real Mode 2 workout-gate: user confirms NOT exercising -> escalates to ACTIVE Emergency Chat (P-17)
            m2_active_resp = client.get(f"/api/v1/vitals/mode2/active?cycle_id={cycle_1_id}", headers=headers)
            assert m2_active_resp.status_code == 200, m2_active_resp.text
            if m2_active_resp.json() and m2_active_resp.json().get("status") == "pending_confirmation":
                clock.advance(seconds=15)
                wr_resp = client.post(
                    "/api/v1/vitals/mode2/workout-response",
                    json={
                        "cycle_id": cycle_1_id,
                        "is_workout": False,
                        "user_message": "No, I am sitting quietly at my desk, not exercising.",
                    },
                    headers=headers,
                )
                assert wr_resp.status_code == 200, f"Mode 2 workout-response failed: {wr_resp.status_code} {wr_resp.text}"

            threads_during_m2 = client.get("/api/v1/client/chat/athena/threads", headers=headers).json()
            emg_threads = [t for t in threads_during_m2["threads"] if t["chat_type"] == "emergency"]
            assert len(emg_threads) >= 1, f"Expected separate emergency chat thread, got {threads_during_m2}"
            emg_chat_id = emg_threads[-1]["chat_id"]
            emg_episode_id = emg_threads[-1]["episode_id"]

            # Advance +3 min, send follow-up Mode 2 vitals point (P-18 operational update)
            clock.advance(minutes=3)
            m2_upd = client.post(
                "/api/v1/vitals/measurement",
                json={
                    "cycle_id": cycle_1_id,
                    "measured_at": clock.iso(),
                    "source": "watch_sensor",
                    "pulse": 142,
                    "spo2": 97,
                    "ingestion_mode": "live",
                },
                headers=headers,
            )
            assert m2_upd.status_code in (200, 201), m2_upd.text

            # User responds inside Emergency Chat (P-20)
            clock.advance(minutes=1)
            m2_user_turn = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "user_message",
                    "chat_id": emg_chat_id,
                    "message": "I am sitting quietly at my desk, not exercising. No chest pain or dizziness, just felt heart racing.",
                },
                headers=headers,
            )
            assert m2_user_turn.status_code == 200, m2_user_turn.text

            # Send sustained normal readings over next 6 minutes -> automatic biometric closure (P-18 normalization)
            for norm_pulse in (72, 68, 66, 65):
                clock.advance(minutes=2)
                m2_norm = client.post(
                    "/api/v1/vitals/measurement",
                    json={
                        "cycle_id": cycle_1_id,
                        "measured_at": clock.iso(),
                        "source": "watch_sensor",
                        "pulse": norm_pulse,
                        "spo2": 98,
                        "ingestion_mode": "live",
                    },
                    headers=headers,
                )
                assert m2_norm.status_code in (200, 201), m2_norm.text

            # Verify emergency thread closed / archived (or close cleanly via patient endpoint if normalization requires more window)
            threads_after_m2 = client.get("/api/v1/client/chat/athena/threads", headers=headers).json()
            emg_after = [t for t in threads_after_m2["threads"] if t["chat_id"] == emg_chat_id][0]
            log_event(
                "PHASE_B",
                "c1_mode2_episode",
                {
                    "episode_id": emg_episode_id,
                    "emg_chat_id": emg_chat_id,
                    "status_after_norm": emg_after["status"],
                },
            )
            assert emg_after["status"] == "archived_read_only", (
                f"Expected Mode 2 episode to close cleanly after sustained normalization, got {emg_after}"
            )

            # Verify weekly chat history completely intact after emergency episode!
            weekly_hist_after_m2 = client.get("/api/v1/client/chat/athena/history", headers=headers).json()
            assert len(weekly_hist_after_m2["messages"]) >= weekly_msg_count_before_m2

            # B.4 Day 4 (2026-10-04 10:00Z): Mid-Cycle Lab Revision (new TSH 5.4, updated LDL 4.8, historical Ferritin, duplicate upload)
            clock.set(datetime(2026, 10, 4, 10, 0, 0, tzinfo=timezone.utc))
            _send_day_telemetry(client, headers, cycle_1_id, clock.now(), include_wake_up=True, pulse_base=66)
            pump_worker("PHASE_B_DAY4_MORNING")

            mock_transport.next_lab_upload_profile = "c1_midcycle_revision"
            png_c1_rev = _make_synthetic_png(
                "C1 Mid-Cycle Lab Revision",
                ["Date: 2026-10-04", "TSH: 5.4 mIU/L", "LDL: 4.8 mmol/L", "Historical Ferritin 2025-11-10: 62 ng/mL"],
            )
            rev_up1 = client.post(
                "/api/v1/client/labs/upload",
                files=[("files", ("c1_midcycle_revision.png", png_c1_rev, "image/png"))],
                headers=headers,
            )
            assert rev_up1.status_code in (200, 201), f"Mid-cycle lab upload failed: {rev_up1.status_code} {rev_up1.text}"

            # Duplicate upload of exact same PNG -> must not create bogus duplicate AI/ledger explosion
            rev_up_dup = client.post(
                "/api/v1/client/labs/upload",
                files=[("files", ("c1_midcycle_revision.png", png_c1_rev, "image/png"))],
                headers=headers,
            )
            assert rev_up_dup.status_code in (200, 201), rev_up_dup.text

            # Check scheduling-status during 15-min debounce (advance +10 min -> must NOT fire yet!)
            clock.advance(minutes=10)
            jobs_debounce_wait = pump_worker("PHASE_B_LAB_DEBOUNCE_GUARD")
            assert not any(j.job_type == AutomationJobType.LAB_REVISION for j in jobs_debounce_wait), (
                "Lab Revision fired BEFORE 15-minute debounce elapsed!"
            )

            # Advance +6 min (total +16 min > 15m debounce) -> pump real worker -> automatic LAB_REVISION (P-25x8 -> P-26 -> P-27)!
            clock.advance(minutes=6)
            jobs_lab_rev = pump_worker("PHASE_B_LAB_REVISION_EXEC")
            assert any(j.job_type == AutomationJobType.LAB_REVISION for j in jobs_lab_rev), (
                f"Expected automatic LAB_REVISION after 15m debounce, got {[j.job_type for j in jobs_lab_rev]}"
            )
            sched_after_rev = client.get("/api/v1/client/cascade/labs/scheduling-status", headers=headers).json()
            log_event("PHASE_B", "c1_lab_revision_completed", {"scheduling_status": sched_after_rev})

            # B.5 Days 5, 6, 7: Day 5 = NO_DATA day (0 telemetry); Day 6 & 7 = full telemetry
            # Day 5 (2026-10-05 09:30Z): No telemetry uploaded -> verify deterministic NO_DATA handling!
            clock.set(datetime(2026, 10, 5, 9, 30, 0, tzinfo=timezone.utc))
            pump_worker("PHASE_B_DAY5_NO_DATA")

            # Day 6 (2026-10-06 09:30Z): Full telemetry
            clock.set(datetime(2026, 10, 6, 9, 30, 0, tzinfo=timezone.utc))
            _send_day_telemetry(client, headers, cycle_1_id, clock.now(), include_wake_up=True, pulse_base=65)
            pump_worker("PHASE_B_DAY6")

            # Day 7 (2026-10-07 09:30Z): Full telemetry
            clock.set(datetime(2026, 10, 7, 9, 30, 0, tzinfo=timezone.utc))
            _send_day_telemetry(client, headers, cycle_1_id, clock.now(), include_wake_up=True, pulse_base=65)
            pump_worker("PHASE_B_DAY7")

            # B.6 Pre-168h Guard: T0 + 167h 55m -> Weekly Consilium MUST NOT fire early!
            clock.set(t0_c1 + timedelta(hours=167, minutes=55))
            jobs_pre_168 = pump_worker("PHASE_B_PRE_168H_GUARD")
            assert not any(
                j.job_type in (AutomationJobType.WEEKLY_CONSILIUM_A, AutomationJobType.WEEKLY_CONSILIUM_B, AutomationJobType.WEEKLY_CONSILIUM_C)
                for j in jobs_pre_168
            ), f"Weekly Consilium fired prematurely at T0+167h55m! {jobs_pre_168}"

            # B.7 T0 + 168h 05m -> Automatic Weekly Consilium A -> B -> C + Referral Document Generation!
            mock_transport.referral_recommended_in_weekly = True
            clock.set(t0_c1 + timedelta(hours=168, minutes=5))
            jobs_weekly_c1 = pump_worker("PHASE_B_WEEKLY_168H_AND_REFERRAL")
            weekly_c1_types = [j.job_type.value for j in jobs_weekly_c1]
            log_event("PHASE_B", "c1_weekly_168h_completed", {"jobs": weekly_c1_types})
            assert "weekly_consilium_step_a" in weekly_c1_types, f"Missing weekly_consilium_step_a: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c1]}"
            assert "weekly_consilium_step_b" in weekly_c1_types, f"Missing weekly_consilium_step_b: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c1]}"
            assert "weekly_consilium_step_c" in weekly_c1_types, f"Missing weekly_consilium_step_c: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c1]}"
            assert "referral_document_generation" in weekly_c1_types, (
                f"Missing automatic referral_document_generation: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c1]}"
            )

            # ==================================================================
            # PHASE C — REFERRAL DOCUMENT, SAFE EXPORTS, 168H REMINDER, VISIT CONFIRM
            # ==================================================================
            mock_transport.phase = "PHASE_C"
            mock_transport.cycle_label = "C1"

            st_ref = client.get("/api/v1/client/cascade/status", headers=headers).json()
            assert st_ref["has_active_referral"] is True
            ref_jobs = [(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c1 if j.job_type.value == "referral_document_generation"]
            assert st_ref["referral_status"]["status"] == "document_ready", f"Expected document_ready: ref_jobs={ref_jobs}, status={st_ref['referral_status']}"
            ref_report_id = st_ref["referral_status"]["document_report_id"]
            assert ref_report_id, "Missing referral document_report_id"

            # Safe APIs: list, detail, export PDF / DOCX / MD
            docs_list_resp = client.get("/api/v1/client/referral/documents", headers=headers)
            assert docs_list_resp.status_code == 200
            docs_list = docs_list_resp.json()["documents"]
            assert any(d["report_id"] == ref_report_id for d in docs_list)

            doc_detail_resp = client.get(f"/api/v1/client/referral/documents/{ref_report_id}", headers=headers)
            assert doc_detail_resp.status_code == 200

            pdf_resp = client.get(f"/api/v1/client/referral/documents/{ref_report_id}/export?format=pdf", headers=headers)
            docx_resp = client.get(f"/api/v1/client/referral/documents/{ref_report_id}/export?format=docx", headers=headers)
            md_resp = client.get(f"/api/v1/client/referral/documents/{ref_report_id}/export?format=md", headers=headers)
            assert pdf_resp.status_code == 200 and pdf_resp.content.startswith(b"%PDF")
            assert docx_resp.status_code == 200 and len(docx_resp.content) > 1000
            assert md_resp.status_code == 200 and len(md_resp.text) > 200

            # Save real exported Referral files to external evidence folder
            pdf_path = evidence_dir / "aflc01_referral_document.pdf"
            docx_path = evidence_dir / "aflc01_referral_document.docx"
            md_path = evidence_dir / "aflc01_referral_document.md"
            pdf_path.write_bytes(pdf_resp.content)
            docx_path.write_bytes(docx_resp.content)
            md_path.write_text(md_resp.text, encoding="utf-8")

            # REAL PDF text extraction via pypdf + DOCX via python-docx
            pdf_reader = PdfReader(io.BytesIO(pdf_resp.content))
            pdf_text = "\n".join((page.extract_text() or "") for page in pdf_reader.pages)
            docx_doc = docx.Document(io.BytesIO(docx_resp.content))
            docx_text = "\n".join(p.text for p in docx_doc.paragraphs)

            for fmt_label, extracted in (("PDF", pdf_text), ("DOCX", docx_text), ("MD", md_resp.text)):
                assert len(extracted.strip()) > 300, f"{fmt_label} extracted text unexpectedly short"
                assert "5.4" in extracted, f"{fmt_label} missing TSH 5.4 sentinel"
                assert "146" in extracted, f"{fmt_label} missing Mode 2 146 bpm sentinel"
                assert "2026-10-04" in extracted, f"{fmt_label} missing chronology date"
                assert "[CLINICAL_REPORT]" not in extracted, f"{fmt_label} leaked internal control tag!"
                assert "ROLE AND PRINCIPLES" not in extracted, f"{fmt_label} leaked internal AI prompt!"

            log_event(
                "PHASE_C",
                "c1_referral_exports_verified",
                {
                    "report_id": ref_report_id,
                    "pdf_pages": len(pdf_reader.pages),
                    "pdf_bytes": len(pdf_resp.content),
                    "pdf_chars": len(pdf_text),
                    "docx_bytes": len(docx_resp.content),
                    "md_chars": len(md_resp.text),
                },
            )

            # Advance full 168h -> verify 168h follow-up coverage (either standalone P-36 OR anti-duplicate Week 2 P-32 wrap-up!)
            mock_transport.referral_recommended_in_weekly = False
            clock.advance(hours=168, minutes=10)
            jobs_168h_followup = pump_worker("PHASE_C_REFERRAL_168H_FOLLOWUP")
            p36_fired = any(j.job_type == AutomationJobType.REFERRAL_FOLLOWUP_REMINDER for j in jobs_168h_followup)
            w2_wrapup_fired = any(j.job_type == AutomationJobType.WEEKLY_CONSILIUM_C for j in jobs_168h_followup)
            with SessionFactory() as db:
                ref_state_rows = ModelReportRepository(db).list_server_only(
                    cycle_id=cycle_1_id, report_type="referral_lifecycle_state"
                )
                ref_state_after_168h = dict(ref_state_rows[0].content or {}) if ref_state_rows else {}
            assert p36_fired or (w2_wrapup_fired and int(ref_state_after_168h.get("covered_up_to_interval") or 0) >= 1), (
                f"Expected 168h referral follow-up via P-36 or anti-duplicate Week 2 P-32 wrap-up; "
                f"jobs={[j.job_type.value for j in jobs_168h_followup]}, state={ref_state_after_168h}"
            )
            log_event(
                "PHASE_C",
                "c1_168h_referral_followup_verified",
                {
                    "p36_fired": p36_fired,
                    "w2_wrapup_covered_interval": ref_state_after_168h.get("covered_up_to_interval"),
                    "note": "Anti-duplicate Stage 8A.4 rule: Week 2 automatic P-32 wrap-up covers interval 1 when enable_automatic_weekly=True.",
                },
            )

            # Negative control: uploading a lab document alone MUST NOT auto-confirm doctor visit!
            mock_transport.next_lab_upload_profile = "c1_post_referral_lab"
            png_crp = _make_synthetic_png("Post-Referral Lab", ["Date: 2026-10-15", "hs-CRP: 1.1 mg/L"])
            crp_resp = client.post(
                "/api/v1/client/labs/upload",
                files=[("files", ("c1_post_referral_crp.png", png_crp, "image/png"))],
                headers=headers,
            )
            assert crp_resp.status_code in (200, 201)
            st_after_crp = client.get("/api/v1/client/cascade/status", headers=headers).json()
            assert st_after_crp["referral_status"]["status"] == "document_ready", (
                "Uploading labs alone MUST NOT auto-confirm referral doctor visit!"
            )

            # User confirms completed in-person doctor visit in chat -> visit_confirmed & reminders STOP!
            clock.advance(hours=2)
            mock_transport.visit_confirmation_active = True
            visit_msg = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "user_message",
                    "message": "I completed my in-person consultation with the cardiologist and endocrinologist yesterday.",
                },
                headers=headers,
            )
            assert visit_msg.status_code == 200, visit_msg.text
            mock_transport.visit_confirmation_active = False

            st_visit_confirmed = client.get("/api/v1/client/cascade/status", headers=headers).json()
            assert st_visit_confirmed["referral_status"]["status"] == "visit_confirmed", (
                f"Expected visit_confirmed after chat confirmation, got {st_visit_confirmed['referral_status']}"
            )

            # Advance another +170h -> verify ZERO additional P-36 reminders ever fire!
            p36_count_before = sum(1 for c in mock_transport.calls if c.detected_pid == "P-36")
            clock.advance(hours=170)
            jobs_post_visit = pump_worker("PHASE_C_POST_VISIT_NO_REMINDER")
            p36_count_after = sum(1 for c in mock_transport.calls if c.detected_pid == "P-36")
            assert p36_count_after == p36_count_before, "P-36 reminder fired AFTER visit_confirmed!"
            assert not any(j.job_type == AutomationJobType.REFERRAL_FOLLOWUP_REMINDER for j in jobs_post_visit)
            log_event("PHASE_C", "c1_visit_confirmed_reminders_stopped", {"p36_total": p36_count_after})

            # ==================================================================
            # PHASE D — NEO CYCLE 2 TRANSITION, RE-INTAKE, P-37, NEO CONSILIUM, ACTIVATE
            # ==================================================================
            mock_transport.phase = "PHASE_D"
            mock_transport.cycle_label = "C2"
            mock_transport.referral_recommended_in_weekly = False

            # D.1 Start NEO reassessment via REAL POST /api/v1/cycle/start-neo-reassessment
            neo2_start_resp = client.post("/api/v1/cycle/start-neo-reassessment", headers=headers)
            assert neo2_start_resp.status_code == 200, f"NEO 2 start failed: {neo2_start_resp.status_code} {neo2_start_resp.text}"
            neo2_data = neo2_start_resp.json()
            cycle_2_id = neo2_data["cycle_id"]
            assert neo2_data["previous_cycle_id"] == cycle_1_id
            assert neo2_data["status"] == "pending_reassessment"
            assert neo2_data["has_prefilled_answers"] is True
            assert neo2_data["prefill_source_cycle_id"] == cycle_1_id

            # Verify Cycle 1 is closed/archived in DB (not deleted!)
            with SessionFactory() as db:
                c1_row = MedicalCycleRepository(db).get(cycle_1_id)
                assert c1_row is not None and c1_row.status in ("closed", "archived", "completed")

            # Check prefill draft endpoint works cleanly
            draft_resp = client.get("/api/v1/client/anamnesis/draft", headers=headers)
            assert draft_resp.status_code == 200

            # D.2 Submit Cycle 2 updated 16-card anamnesis (contains S11_NEO2_NORDIC) -> P-01 M1
            clock.advance(minutes=10)
            anam2_resp = client.post(
                "/api/v1/client/cascade/intake/anamnesis",
                json={"answers": _build_16_card_anamnesis(cycle_variant="C2")},
                headers=headers,
            )
            assert anam2_resp.status_code in (200, 201), anam2_resp.text
            assert anam2_resp.json()["cycle_id"] == cycle_2_id

            # Pump worker -> verify non-blocking P-37 Lifetime Memory archival executes automatically!
            jobs_p37_c2 = pump_worker("PHASE_D_C2_LIFETIME_MEMORY")
            assert any(j.job_type == AutomationJobType.ATHENA_CYCLE_MEMORY_ARCHIVAL for j in jobs_p37_c2), (
                f"Expected automatic ATHENA_CYCLE_MEMORY_ARCHIVAL (P-37) for C2, got {[j.job_type for j in jobs_p37_c2]}"
            )

            # D.3 Cycle 2 telemetry + clinical-baseline + updated Lab (LDL 2.9, TSH 2.6) + ECG
            clock.advance(minutes=10)
            c2_meas_dt = clock.now()
            client.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_2_id,
                    "measurements": [
                        {
                            "cycle_id": cycle_2_id,
                            "measured_at": c2_meas_dt.isoformat().replace("+00:00", "Z"),
                            "source": "watch_sensor",
                            "pulse": 62,
                            "systolic": 118,
                            "diastolic": 76,
                            "spo2": 98,
                        }
                    ],
                },
                headers=headers,
            )
            client.post(
                "/api/v1/vitals/clinical-baseline",
                json={
                    "cycle_id": cycle_2_id,
                    "mode": "watch_24h_history",
                    "samples": [
                        {
                            "measured_at": (c2_meas_dt - timedelta(minutes=2 * h)).isoformat().replace("+00:00", "Z"),
                            "bpm": 61 + (h % 3),
                        }
                        for h in range(1, 6)
                    ],
                    "samsung_average_hr_bpm": 62,
                    "samsung_average_source": "health_connect",
                    "measured_at": c2_meas_dt.isoformat().replace("+00:00", "Z"),
                },
                headers=headers,
            )
            mock_transport.next_lab_upload_profile = "c2_neo_labs"
            png_c2_lab = _make_synthetic_png("C2 NEO Lab", ["Date: 2026-10-22", "LDL: 2.9 mmol/L", "TSH: 2.6 mIU/L"])
            assert client.post(
                "/api/v1/client/labs/upload",
                files=[("files", ("c2_neo_labs.png", png_c2_lab, "image/png"))],
                headers=headers,
            ).status_code in (200, 201)

            mock_transport.next_ecg_profile = "c2_neo"
            png_c2_ecg = _make_synthetic_png("C2 Watch ECG", ["Sinus Rhythm 62 bpm", "PR 208 ms"])
            assert client.post(
                "/api/v1/client/ecg/upload",
                files={"file": ("c2_ecg.png", png_c2_ecg, "image/png")},
                headers=headers,
            ).status_code in (200, 201)

            # D.4 Run NEO Consilium Cycle 2 (P-38x8 -> P-39 -> P-40)
            run_c2_resp = client.post(
                "/api/v1/client/cascade/run-primary",
                headers={**headers, "Idempotency-Key": "aflc01-c2-neo"},
            )
            assert run_c2_resp.status_code == 200, f"C2 NEO Consilium failed: {run_c2_resp.status_code} {run_c2_resp.text}"
            assert run_c2_resp.json()["mode"] == "neo_reassessment"

            # Verify prepared but NOT activated, and P-40 did NOT trigger a referral!
            st_c2_prep = client.get("/api/v1/client/cascade/status", headers=headers).json()
            assert st_c2_prep["reassessment_status"] == "prepared"
            assert st_c2_prep["has_active_referral"] is False

            # Verify P-39 & P-40 received complete historical context containing Cycle 1 sentinels
            # AND check exact parity between P-39 and P-40 historical JSON payloads!
            c2_p39_payload = mock_transport.neo_historical_payloads["C2"]["P-39"]
            c2_p40_payload = mock_transport.neo_historical_payloads["C2"]["P-40"]
            m_c2_p39_hist = re.search(
                r"<NEO_DEPUTY_HISTORICAL_CLINICAL_DATA>\s*(\{[\s\S]*\})\s*</NEO_DEPUTY_HISTORICAL_CLINICAL_DATA>",
                c2_p39_payload,
            )
            m_c2_p40_hist = re.search(
                r"<NEO_CHIEF_HISTORICAL_CLINICAL_DATA>\s*(\{[\s\S]*\})\s*</NEO_CHIEF_HISTORICAL_CLINICAL_DATA>",
                c2_p40_payload,
            )
            assert m_c2_p39_hist and m_c2_p40_hist, "Missing historical JSON block in C2 P-39 or P-40!"
            c2_p39_hist_json = json.loads(m_c2_p39_hist.group(1))
            c2_p40_hist_json = json.loads(m_c2_p40_hist.group(1))
            assert c2_p39_hist_json == c2_p40_hist_json, (
                "NEO-HISTORY-02 parity violation: C2 P-39 and P-40 historical JSON payloads differ!"
            )

            # Assert non-colliding Cycle 1 sentinels present in C2 P-39 & P-40
            for sentinel_key in ("S01_ANAMNESIS_ALLERGY", "S09_LAB_C1_REV_TSH"):
                assert SENTINEL_FACTS[sentinel_key].lower() in c2_p39_payload.lower(), (
                    f"C2 P-39 missing Cycle 1 sentinel {sentinel_key}"
                )
                assert SENTINEL_FACTS[sentinel_key].lower() in c2_p40_payload.lower(), (
                    f"C2 P-40 missing Cycle 1 sentinel {sentinel_key}"
                )

            # STRICT AFLC01-PD-01 ASSERTIONS (Cycle 2 NEO — P-38, P-39, P-40):
            # Cycle 1 baseline LDL 4.6 (2026-09-25) AND Cycle 1 Lab Revision TSH 5.4 (2026-10-04)
            # MUST survive intact into Cycle 2 historical JSON despite Cycle 2 uploading LDL 2.9 with identical local obs_id!
            c2_hist_lab_obs = (
                (c2_p39_hist_json.get("shared_historical_medical_context") or {}).get("laboratory_history") or []
            )
            c2_c1_ldl_entries = [
                o for o in c2_hist_lab_obs
                if o.get("cycle_id") == cycle_1_id
                and o.get("marker_key") == "ldl_cholesterol"
                and str(o.get("value")) == "4.6"
                and o.get("sample_date") == "2026-09-25"
                and o.get("unit") == "mmol/L"
                and o.get("source_type") == "laboratory_ledger"
            ]
            c2_c1_tsh_entries = [
                o for o in c2_hist_lab_obs
                if o.get("cycle_id") == cycle_1_id
                and o.get("marker_key") == "tsh"
                and str(o.get("value")) == "5.4"
                and o.get("sample_date") == "2026-10-04"
                and o.get("unit") == "mIU/L"
                and o.get("source_type") == "laboratory_ledger"
            ]
            assert len(c2_c1_ldl_entries) == 1, (
                f"AFLC01-PD-01 regression in C2 P-39/P-40: expected Cycle 1 LDL 4.6 (2026-09-25), got {c2_hist_lab_obs}"
            )
            assert len(c2_c1_tsh_entries) == 1, (
                f"AFLC01-PD-01 regression in C2 P-39/P-40: expected Cycle 1 Lab Revision TSH 5.4 (2026-10-04), got {c2_hist_lab_obs}"
            )
            # Confirm Cycle 2 current labs (LDL 2.9, TSH 2.6, 2026-10-22) + Cycle 1 history (LDL 4.6, TSH 5.4) delivered to ALL 8 P-38 specialists!
            p38_c2_list = mock_transport.neo_p38_payloads.get("C2") or []
            assert len(p38_c2_list) == 8, f"Expected 8 C2 P-38 specialist calls, got {len(p38_c2_list)}"
            for idx_sp, p38_c2_txt in enumerate(p38_c2_list, start=1):
                assert "4.6" in p38_c2_txt and "2026-09-25" in p38_c2_txt, f"C2 P-38 #{idx_sp} missing C1 LDL 4.6!"
                assert "5.4" in p38_c2_txt and "2026-10-04" in p38_c2_txt, f"C2 P-38 #{idx_sp} missing C1 TSH 5.4!"
                assert "2.9" in p38_c2_txt and "2026-10-22" in p38_c2_txt, f"C2 P-38 #{idx_sp} missing C2 current LDL 2.9!"
                assert "2.6" in p38_c2_txt, f"C2 P-38 #{idx_sp} missing C2 current TSH 2.6!"

            # D.5 Activate NEO Cycle 2 via REAL POST /api/v1/client/cascade/activate-neo
            act_c2_resp = client.post("/api/v1/client/cascade/activate-neo", headers=headers)
            assert act_c2_resp.status_code == 200, f"C2 Activate failed: {act_c2_resp.status_code} {act_c2_resp.text}"
            t0_c2 = clock.now()

            jobs_c2_init = pump_worker("PHASE_D_C2_POST_ACTIVATE_INIT")
            clock.advance(seconds=35)
            jobs_c2_p11 = pump_worker("PHASE_D_C2_FIRST_QUESTION")
            assert any(j.job_type == AutomationJobType.FIRST_PLANNED_QUESTION for j in jobs_c2_p11), (
                f"Expected C2 FIRST_PLANNED_QUESTION at T0+35s, got {[j.job_type for j in jobs_c2_p11]}"
            )
            log_event("PHASE_D", "c2_neo_activated_and_initialized", {"cycle_2_id": cycle_2_id, "t0_c2": t0_c2.isoformat()})

            # ==================================================================
            # PHASE E — NEO CYCLE 2 + FULL WEEK -> WEEKLY CHECKPOINT #1
            # ==================================================================
            mock_transport.phase = "PHASE_E"
            mock_transport.cycle_label = "C2"

            # Verify Cycle 1 Safe PDF is STILL accessible & downloadable across cycles!
            docs_c2 = client.get("/api/v1/client/referral/documents", headers=headers).json()["documents"]
            assert any(d["report_id"] == ref_report_id for d in docs_c2), "Cycle 1 Safe PDF lost in Cycle 2!"
            assert client.get(
                f"/api/v1/client/referral/documents/{ref_report_id}/export?format=pdf",
                headers=headers,
            ).status_code == 200

            # Verify no Cycle 1 referral bled into Cycle 2
            st_c2_active = client.get("/api/v1/client/cascade/status", headers=headers).json()
            assert st_c2_active["has_active_referral"] is False

            # Answer C2 Day 1 question including S11_NEO2_NORDIC so it enters C2 chat & C2 archival memory
            clock.advance(minutes=10)
            c2_chat_resp = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "user_message",
                    "message": f"Mornings feel much better now that I started {SENTINEL_FACTS['S11_NEO2_NORDIC']}.",
                },
                headers=headers,
            )
            assert c2_chat_resp.status_code == 200

            # Run 7 virtual days of Cycle 2 telemetry + worker ticks
            for d_offset in range(1, 7):
                day_dt = (t0_c2 + timedelta(days=d_offset)).replace(hour=9, minute=30, second=0, microsecond=0)
                clock.set(day_dt)
                _send_day_telemetry(client, headers, cycle_2_id, clock.now(), include_wake_up=True, pulse_base=62)
                pump_worker(f"PHASE_E_C2_DAY{d_offset + 1}")

            # Checkpoint #1: Advance to T0_c2 + 168h 05m -> Automatic Weekly Consilium Cycle 2!
            clock.set(t0_c2 + timedelta(hours=168, minutes=5))
            jobs_weekly_c2 = pump_worker("PHASE_E_C2_WEEKLY_CHECKPOINT_1")
            c2_weekly_types = [j.job_type.value for j in jobs_weekly_c2]
            log_event("PHASE_E", "checkpoint_1_neo2_weekly_completed", {"jobs": c2_weekly_types})
            assert "weekly_consilium_step_a" in c2_weekly_types, f"Checkpoint #1 missing weekly_consilium_step_a: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c2]}"
            assert "weekly_consilium_step_b" in c2_weekly_types, f"Checkpoint #1 missing weekly_consilium_step_b: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c2]}"
            assert "weekly_consilium_step_c" in c2_weekly_types, f"Checkpoint #1 missing weekly_consilium_step_c: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c2]}"

            # ==================================================================
            # PHASE F — NEO CYCLE 3 TRANSITION, MULTI-CYCLE MEMORY, NEO CONSILIUM, ACTIVATE
            # ==================================================================
            mock_transport.phase = "PHASE_F"
            mock_transport.cycle_label = "C3"
            mock_transport.referral_recommended_in_weekly = False

            clock.advance(hours=2)
            neo3_start_resp = client.post("/api/v1/cycle/start-neo-reassessment", headers=headers)
            assert neo3_start_resp.status_code == 200, f"NEO 3 start failed: {neo3_start_resp.status_code} {neo3_start_resp.text}"
            neo3_data = neo3_start_resp.json()
            cycle_3_id = neo3_data["cycle_id"]
            assert neo3_data["previous_cycle_id"] == cycle_2_id
            assert neo3_data["status"] == "pending_reassessment"
            assert neo3_data["has_prefilled_answers"] is True
            assert neo3_data["prefill_source_cycle_id"] == cycle_2_id

            # Verify BOTH Cycle 1 and Cycle 2 remain preserved in DB!
            with SessionFactory() as db:
                all_cycles = MedicalCycleRepository(db).list_by_patient(patient_id)
                c_ids = {c.cycle_id for c in all_cycles}
                assert {cycle_1_id, cycle_2_id, cycle_3_id}.issubset(c_ids)

            # Submit Cycle 3 anamnesis -> P-01 M1 + pump worker for automatic P-37 Lifetime Memory accumulation
            clock.advance(minutes=10)
            anam3_resp = client.post(
                "/api/v1/client/cascade/intake/anamnesis",
                json={"answers": _build_16_card_anamnesis(cycle_variant="C3")},
                headers=headers,
            )
            assert anam3_resp.status_code in (200, 201), anam3_resp.text
            assert anam3_resp.json()["cycle_id"] == cycle_3_id

            jobs_p37_c3 = pump_worker("PHASE_F_C3_LIFETIME_MEMORY")
            assert any(j.job_type == AutomationJobType.ATHENA_CYCLE_MEMORY_ARCHIVAL for j in jobs_p37_c3), (
                f"Expected automatic P-37 Lifetime Memory update for C3, got {[j.job_type for j in jobs_p37_c3]}"
            )

            # Cycle 3 telemetry + clinical-baseline + Lab (LDL 2.7, TSH 2.3) + ECG
            clock.advance(minutes=10)
            c3_meas_dt = clock.now()
            client.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cycle_3_id,
                    "measurements": [
                        {
                            "cycle_id": cycle_3_id,
                            "measured_at": c3_meas_dt.isoformat().replace("+00:00", "Z"),
                            "source": "watch_sensor",
                            "pulse": 60,
                            "systolic": 116,
                            "diastolic": 75,
                            "spo2": 99,
                        }
                    ],
                },
                headers=headers,
            )
            client.post(
                "/api/v1/vitals/clinical-baseline",
                json={
                    "cycle_id": cycle_3_id,
                    "mode": "watch_24h_history",
                    "samples": [
                        {
                            "measured_at": (c3_meas_dt - timedelta(minutes=2 * h)).isoformat().replace("+00:00", "Z"),
                            "bpm": 59 + (h % 3),
                        }
                        for h in range(1, 6)
                    ],
                    "samsung_average_hr_bpm": 60,
                    "samsung_average_source": "health_connect",
                    "measured_at": c3_meas_dt.isoformat().replace("+00:00", "Z"),
                },
                headers=headers,
            )
            mock_transport.next_lab_upload_profile = "c3_neo_labs"
            png_c3_lab = _make_synthetic_png("C3 NEO Lab", ["Date: 2026-10-29", "LDL: 2.7 mmol/L", "TSH: 2.3 mIU/L"])
            assert client.post(
                "/api/v1/client/labs/upload",
                files=[("files", ("c3_neo_labs.png", png_c3_lab, "image/png"))],
                headers=headers,
            ).status_code in (200, 201)

            mock_transport.next_ecg_profile = "c3_neo"
            png_c3_ecg = _make_synthetic_png("C3 Watch ECG", ["Sinus Rhythm 60 bpm", "PR 208 ms"])
            assert client.post(
                "/api/v1/client/ecg/upload",
                files={"file": ("c3_ecg.png", png_c3_ecg, "image/png")},
                headers=headers,
            ).status_code in (200, 201)

            # Run NEO Consilium Cycle 3 (P-38x8 -> P-39 -> P-40)
            run_c3_resp = client.post(
                "/api/v1/client/cascade/run-primary",
                headers={**headers, "Idempotency-Key": "aflc01-c3-neo"},
            )
            assert run_c3_resp.status_code == 200, f"C3 NEO Consilium failed: {run_c3_resp.status_code} {run_c3_resp.text}"
            assert run_c3_resp.json()["mode"] == "neo_reassessment"

            # CRITICAL MULTI-CYCLE MEMORY CHECK: BOTH Cycle 1 AND Cycle 2 sentinels MUST appear in Cycle 3 P-39 & P-40!
            c3_p39_payload = mock_transport.neo_historical_payloads["C3"]["P-39"]
            c3_p40_payload = mock_transport.neo_historical_payloads["C3"]["P-40"]
            m_c3_p39_hist = re.search(
                r"<NEO_DEPUTY_HISTORICAL_CLINICAL_DATA>\s*(\{[\s\S]*\})\s*</NEO_DEPUTY_HISTORICAL_CLINICAL_DATA>",
                c3_p39_payload,
            )
            m_c3_p40_hist = re.search(
                r"<NEO_CHIEF_HISTORICAL_CLINICAL_DATA>\s*(\{[\s\S]*\})\s*</NEO_CHIEF_HISTORICAL_CLINICAL_DATA>",
                c3_p40_payload,
            )
            assert m_c3_p39_hist and m_c3_p40_hist, "Missing historical JSON block in C3 P-39 or P-40!"
            c3_p39_hist_json = json.loads(m_c3_p39_hist.group(1))
            c3_p40_hist_json = json.loads(m_c3_p40_hist.group(1))
            assert c3_p39_hist_json == c3_p40_hist_json, (
                "NEO-HISTORY-02 parity violation: C3 P-39 and P-40 historical JSON payloads differ!"
            )
            assert c3_p39_hist_json.get("prior_cycles_count") == 2, (
                f"Expected 2 prior cycles in C3 historical context, got {c3_p39_hist_json.get('prior_cycles_count')}"
            )
            assert set(c3_p39_hist_json.get("prior_cycle_ids") or []) == {cycle_1_id, cycle_2_id}

            for sentinel_key in (
                "S01_ANAMNESIS_ALLERGY",  # Cycle 1
                "S09_LAB_C1_REV_TSH",     # Cycle 1
                "S11_NEO2_NORDIC",        # Cycle 2
            ):
                assert SENTINEL_FACTS[sentinel_key].lower() in c3_p39_payload.lower(), (
                    f"Cycle 3 P-39 lost multi-cycle sentinel {sentinel_key}!"
                )
                assert SENTINEL_FACTS[sentinel_key].lower() in c3_p40_payload.lower(), (
                    f"Cycle 3 P-40 lost multi-cycle sentinel {sentinel_key}!"
                )

            # STRICT AFLC01-PD-01 ASSERTIONS (Cycle 3 NEO — P-38, P-39, P-40):
            # Full 3-cycle laboratory trajectory MUST be preserved intact:
            # - Cycle 1 baseline LDL 4.6 mmol/L (2026-09-25, laboratory_ledger)
            # - Cycle 1 Lab Revision TSH 5.4 mIU/L (2026-10-04, laboratory_ledger)
            # - Cycle 2 NEO LDL 2.9 mmol/L (2026-10-22, laboratory_ledger)
            # - Cycle 2 NEO TSH 2.6 mIU/L (2026-10-22, laboratory_ledger)
            # - Cycle 3 current LDL 2.7 mmol/L & TSH 2.3 mIU/L (2026-10-29) in current-cycle payload!
            c3_hist_lab_obs = (
                (c3_p39_hist_json.get("shared_historical_medical_context") or {}).get("laboratory_history") or []
            )
            c3_required_hist_specs = [
                (cycle_1_id, "ldl_cholesterol", "4.6", "mmol/L", "2026-09-25", "laboratory_ledger"),
                (cycle_1_id, "tsh", "5.4", "mIU/L", "2026-10-04", "laboratory_ledger"),
                (cycle_2_id, "ldl_cholesterol", "2.9", "mmol/L", "2026-10-22", "laboratory_ledger"),
                (cycle_2_id, "tsh", "2.6", "mIU/L", "2026-10-22", "laboratory_ledger"),
            ]
            for req_cid, req_mk, req_val, req_unit, req_date, req_src in c3_required_hist_specs:
                matches = [
                    o for o in c3_hist_lab_obs
                    if o.get("cycle_id") == req_cid
                    and o.get("marker_key") == req_mk
                    and str(o.get("value")) == req_val
                    and o.get("unit") == req_unit
                    and o.get("sample_date") == req_date
                    and o.get("source_type") == req_src
                ]
                assert len(matches) == 1, (
                    f"AFLC01-PD-01 regression in C3 P-39/P-40: missing required historical observation "
                    f"{(req_cid, req_mk, req_val, req_unit, req_date, req_src)}; delivered={c3_hist_lab_obs}"
                )
            # Confirm Cycle 3 current labs (LDL 2.7, TSH 2.3, 2026-10-29) appear in P-39, P-40, and ALL 8 P-38 specialists,
            # AND all 4 historical lab entries appear in ALL 8 P-38 specialists!
            for label, txt in [("P-39", c3_p39_payload), ("P-40", c3_p40_payload)]:
                assert "2.7" in txt and "2026-10-29" in txt, f"C3 {label} missing current LDL 2.7 (2026-10-29)!"
                assert "2.3" in txt, f"C3 {label} missing current TSH 2.3!"
            p38_c3_list = mock_transport.neo_p38_payloads.get("C3") or []
            assert len(p38_c3_list) == 8, f"Expected 8 C3 P-38 specialist calls, got {len(p38_c3_list)}"
            for idx_sp, p38_c3_txt in enumerate(p38_c3_list, start=1):
                assert "4.6" in p38_c3_txt and "2026-09-25" in p38_c3_txt, f"C3 P-38 #{idx_sp} missing C1 LDL 4.6!"
                assert "5.4" in p38_c3_txt and "2026-10-04" in p38_c3_txt, f"C3 P-38 #{idx_sp} missing C1 TSH 5.4!"
                assert "2.9" in p38_c3_txt and "2026-10-22" in p38_c3_txt, f"C3 P-38 #{idx_sp} missing C2 LDL 2.9!"
                assert "2.6" in p38_c3_txt, f"C3 P-38 #{idx_sp} missing C2 TSH 2.6!"
                assert "2.7" in p38_c3_txt and "2026-10-29" in p38_c3_txt, f"C3 P-38 #{idx_sp} missing C3 current LDL 2.7!"
                assert "2.3" in p38_c3_txt, f"C3 P-38 #{idx_sp} missing C3 current TSH 2.3!"

            # Activate NEO Cycle 3
            act_c3_resp = client.post("/api/v1/client/cascade/activate-neo", headers=headers)
            assert act_c3_resp.status_code == 200, f"C3 Activate failed: {act_c3_resp.status_code} {act_c3_resp.text}"
            t0_c3 = clock.now()

            pump_worker("PHASE_F_C3_POST_ACTIVATE_INIT")
            clock.advance(seconds=35)
            jobs_c3_p11 = pump_worker("PHASE_F_C3_FIRST_QUESTION")
            assert any(j.job_type == AutomationJobType.FIRST_PLANNED_QUESTION for j in jobs_c3_p11)
            log_event("PHASE_F", "c3_neo_activated_and_initialized", {"cycle_3_id": cycle_3_id, "t0_c3": t0_c3.isoformat()})

            # ==================================================================
            # PHASE G — NEO CYCLE 3 + FULL WEEK -> WEEKLY CHECKPOINT #2 -> STOP
            # ==================================================================
            mock_transport.phase = "PHASE_G"
            mock_transport.cycle_label = "C3"

            clock.advance(minutes=10)
            c3_chat_resp = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "event_type": "user_message",
                    "message": "Energy is steady and I feel comfortable keeping my Nordic walking routine.",
                },
                headers=headers,
            )
            assert c3_chat_resp.status_code == 200

            for d_offset in range(1, 7):
                day_dt = (t0_c3 + timedelta(days=d_offset)).replace(hour=9, minute=30, second=0, microsecond=0)
                clock.set(day_dt)
                _send_day_telemetry(client, headers, cycle_3_id, clock.now(), include_wake_up=True, pulse_base=60)
                pump_worker(f"PHASE_G_C3_DAY{d_offset + 1}")

            # Checkpoint #2: Advance to T0_c3 + 168h 05m -> Automatic Weekly Consilium Cycle 3 -> STOP!
            clock.set(t0_c3 + timedelta(hours=168, minutes=5))
            jobs_weekly_c3 = pump_worker("PHASE_G_C3_WEEKLY_CHECKPOINT_2")
            c3_weekly_types = [j.job_type.value for j in jobs_weekly_c3]
            log_event("PHASE_G", "checkpoint_2_neo3_weekly_completed", {"jobs": c3_weekly_types})
            assert "weekly_consilium_step_a" in c3_weekly_types, f"Checkpoint #2 missing weekly_consilium_step_a: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c3]}"
            assert "weekly_consilium_step_b" in c3_weekly_types, f"Checkpoint #2 missing weekly_consilium_step_b: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c3]}"
            assert "weekly_consilium_step_c" in c3_weekly_types, f"Checkpoint #2 missing weekly_consilium_step_c: {[(j.job_type.value, j.status.value, j.last_error) for j in jobs_weekly_c3]}"

            # Verify exactly 3 cycles exist (STOP — no Cycle 4!)
            with SessionFactory() as db:
                final_cycles = MedicalCycleRepository(db).list_by_patient(patient_id)
                assert len(final_cycles) == 3, f"Expected strictly 3 cycles, found {len(final_cycles)}"

            # ------------------------------------------------------------------
            # WRITE MACHINE-READABLE EVIDENCE ARTIFACTS (OUTSIDE GIT REPO)
            # ------------------------------------------------------------------
            pid_summary: Dict[str, Dict[str, Any]] = {}
            sentinel_lineage: Dict[str, List[Dict[str, Any]]] = {k: [] for k in SENTINEL_FACTS}
            for c in mock_transport.calls:
                entry = pid_summary.setdefault(
                    c.detected_pid,
                    {"count": 0, "models": set(), "thinking_levels": set(), "cycles": set(), "phases": set()},
                )
                entry["count"] += 1
                entry["models"].add(c.url_model)
                if c.thinking_level:
                    entry["thinking_levels"].add(c.thinking_level)
                entry["cycles"].add(c.cycle_label)
                entry["phases"].add(c.phase)
                for sk in c.sentinels_present:
                    sentinel_lineage[sk].append(
                        {
                            "call_index": c.call_index,
                            "pid": c.detected_pid,
                            "cycle": c.cycle_label,
                            "phase": c.phase,
                            "virtual_time_utc": c.virtual_time_utc,
                        }
                    )

            pid_summary_json = {
                k: {
                    "count": v["count"],
                    "models": sorted(v["models"]),
                    "thinking_levels": sorted(v["thinking_levels"]),
                    "cycles": sorted(v["cycles"]),
                    "phases": sorted(v["phases"]),
                }
                for k, v in sorted(pid_summary.items())
            }

            virtual_start_utc = datetime(2026, 10, 1, 8, 0, 0, tzinfo=timezone.utc)
            virtual_end_utc = clock.now()
            virtual_duration_seconds = int((virtual_end_utc - virtual_start_utc).total_seconds())
            jobs_by_type: Dict[str, int] = {}
            for j in executed_jobs_log:
                jtype = str(j["job_type"])
                jobs_by_type[jtype] = jobs_by_type.get(jtype, 0) + 1

            assert sum(v["count"] for v in pid_summary_json.values()) == len(mock_transport.calls), (
                "AI call reconciliation mismatch between pid_summary and total_mocked_http_calls!"
            )
            assert sum(jobs_by_type.values()) == len(executed_jobs_log), (
                "Automation job reconciliation mismatch between jobs_by_type and executed_jobs_log!"
            )
            assert detected_product_defects == [], f"Unexpected product defects detected: {detected_product_defects}"

            (evidence_dir / "aflc01_event_timeline.json").write_text(
                json.dumps(timeline_events, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            (evidence_dir / "aflc01_run_summary.json").write_text(
                json.dumps(
                    {
                        "virtual_start_utc": virtual_start_utc.isoformat().replace("+00:00", "Z"),
                        "virtual_end_utc": virtual_end_utc.isoformat().replace("+00:00", "Z"),
                        "virtual_duration_seconds": virtual_duration_seconds,
                        "virtual_duration_hours": round(virtual_duration_seconds / 3600.0, 2),
                        "virtual_duration_days": round(virtual_duration_seconds / 86400.0, 3),
                        "real_gemini_generation_calls": 0,
                        "total_mocked_http_calls": len(mock_transport.calls),
                        "pid_count_sum": sum(v["count"] for v in pid_summary_json.values()),
                        "total_automation_jobs": len(executed_jobs_log),
                        "jobs_by_type": dict(sorted(jobs_by_type.items())),
                        "cycles": {"cycle_1_id": cycle_1_id, "cycle_2_id": cycle_2_id, "cycle_3_id": cycle_3_id},
                        "c2_delivered_historical_labs": c2_hist_lab_obs,
                        "c3_delivered_historical_labs": c3_hist_lab_obs,
                        "product_defects_count": len(detected_product_defects),
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (evidence_dir / "aflc01_automation_jobs.json").write_text(
                json.dumps(executed_jobs_log, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            (evidence_dir / "aflc01_ai_calls.json").write_text(
                json.dumps(
                    {
                        "real_gemini_generation_calls": 0,
                        "total_mocked_http_calls": len(mock_transport.calls),
                        "pid_summary": pid_summary_json,
                        "calls": [c.__dict__ for c in mock_transport.calls],
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (evidence_dir / "aflc01_sentinel_lineage.json").write_text(
                json.dumps(
                    {
                        "sentinels": SENTINEL_FACTS,
                        "occurrences_by_sentinel": {
                            k: {"total_hits": len(v), "hits": v[:40]} for k, v in sentinel_lineage.items()
                        },
                    },
                    indent=2,
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            (evidence_dir / "aflc01_product_defects.json").write_text(
                json.dumps(detected_product_defects, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )

            # IRONCLAD INVARIANTS: ZERO unclassified AI calls & ZERO failed background automation jobs!
            unknown_calls = [c for c in mock_transport.calls if c.detected_pid == "UNKNOWN"]
            assert not unknown_calls, f"Unclassified AI calls detected: {unknown_calls[:3]}"
            failed_jobs = [j for j in executed_jobs_log if j["status"] != "completed"]
            assert not failed_jobs, f"Failed/non-completed background automation jobs: {failed_jobs[:5]}"
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)
        app.state.engine = None
        app.state.enable_automation_worker = False
        app.state.automation_worker = None
        engine.dispose()


def test_aflc01_auxiliary_p36_standalone_reminder_when_weekly_deferred(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Auxiliary verification of standalone P-36 (`REFERRAL_FOLLOWUP_REMINDER`) firing
    through real `ClinicalAutomationWorker` when automatic Weekly Consilium is not
    covering the 168-hour boundary (validating the Stage 8A.4 fallback reminder path
    and post-visit-confirmation stop).
    """
    monkeypatch.setenv("AEGIS_PAIRING_SECRET", "aflc01-pairing-secret-key-32bytes!!")
    monkeypatch.setenv("AEGIS_JWT_SECRET", "aflc01-jwt-secret-key-32bytes-long!!")
    monkeypatch.setenv("AEGIS_API_SECRET", "aflc01-admin-api-secret-32bytes-ok!!")
    monkeypatch.setenv("GEMINI_API_KEY", "aflc01-mock-only-never-hits-network")

    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    monkeypatch.setattr(settings, "enable_daily_journal", True)
    monkeypatch.setattr(settings, "enable_wellness_daily", True)
    monkeypatch.setattr(settings, "enable_wellness_user_finalization", True)
    monkeypatch.setattr(settings, "enable_lab_revision", True)
    monkeypatch.setattr(settings, "enable_weekly_plan", True)
    monkeypatch.setattr(settings, "enable_server_daily_questions", True)
    monkeypatch.setattr(settings, "enable_automatic_weekly", True)

    db_file = tmp_path / "aflc01_p36.sqlite"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    init_db(engine, backup_dir=tmp_path / "backups")
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    clock = VirtualClock(datetime(2026, 10, 1, 8, 0, 0, tzinfo=timezone.utc))
    mock_transport = AFLC01MockGeminiTransport(clock=clock)
    isolated_audit = AuditTrailService(storage_dir=tmp_path / "audit_p36", enabled=True)

    def make_gateway() -> GeminiGateway:
        return GeminiGateway(
            api_key="aflc01-mock-only-never-hits-network",
            transport=mock_transport,
            audit_service=isolated_audit,
        )

    def override_get_db():
        db = SessionFactory()
        try:
            yield db
        finally:
            db.close()

    prev_overrides = dict(app.dependency_overrides)
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[cascade_get_gemini_gateway] = make_gateway
    app.dependency_overrides[client_cascade_get_gemini_gateway] = make_gateway
    app.dependency_overrides[client_chat_get_gemini_gateway] = make_gateway
    app.dependency_overrides[vitals_get_gemini_gateway] = make_gateway
    app.dependency_overrides[cascade_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[client_cascade_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[client_chat_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[cycles_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[vitals_get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[draft_get_now_provider] = lambda: clock.now
    app.dependency_overrides[wellness_get_now_provider] = lambda: clock.now
    app.state.engine = engine
    app.state.enable_automation_worker = False

    worker_w1 = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=make_gateway,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=True,
        enable_daily_journal=False,
        enable_wellness_daily=False,
        enable_wellness_user_finalization=False,
        enable_automatic_weekly=True,
        enable_lab_revision=False,
    )
    worker_no_weekly = ClinicalAutomationWorker(
        session_factory=SessionFactory,
        gateway_factory=make_gateway,
        now_provider=clock.now,
        enable_weekly_plan=True,
        enable_server_daily_questions=False,
        enable_daily_journal=False,
        enable_wellness_daily=False,
        enable_wellness_user_finalization=False,
        enable_automatic_weekly=False,
        enable_lab_revision=False,
    )

    try:
        with TestClient(app) as client:
            pid = "pat_aflc01_p36"
            with SessionFactory() as db:
                db.add(Patient(patient_id=pid, status="active"))
                db.commit()
                raw_code, _ = PairingRepository(db).create_code(patient_id=pid, ttl_minutes=30)

            token = client.post(
                "/api/v1/auth/pair",
                json={"pairing_code": raw_code, "device_name": "P36 Watch", "platform": "android"},
            ).json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}

            cid = client.post(
                "/api/v1/client/cascade/intake/anamnesis",
                json={"answers": _build_16_card_anamnesis(cycle_variant="C1")},
                headers=headers,
            ).json()["cycle_id"]
            meas_dt = clock.now() - timedelta(minutes=10)
            client.post(
                "/api/v1/vitals/batch",
                json={
                    "cycle_id": cid,
                    "measurements": [{
                        "cycle_id": cid,
                        "measured_at": meas_dt.isoformat().replace("+00:00", "Z"),
                        "source": "watch_sensor",
                        "pulse": 64, "systolic": 120, "diastolic": 78, "spo2": 98,
                    }],
                },
                headers=headers,
            )
            png = _make_synthetic_png("P36 Lab", ["Date: 2026-09-25", "LDL: 4.6"])
            client.post("/api/v1/client/labs/upload", files=[("files", ("lab.png", png, "image/png"))], headers=headers)
            assert client.post("/api/v1/client/cascade/run-primary", headers=headers).status_code == 200

            t0 = clock.now()
            for _ in range(10):
                if not asyncio.run(worker_w1.run_once(discover=True)):
                    break

            # Advance 168h -> Week 1 Weekly Consilium creates active referral + document
            mock_transport.referral_recommended_in_weekly = True
            clock.set(t0 + timedelta(hours=168, minutes=5))
            for _ in range(15):
                if not asyncio.run(worker_w1.run_once(discover=True)):
                    break

            # Week 1 pre-enqueued Week 2 while enable_automatic_weekly=True; disable automatic weekly now
            # and drain Week 2 (so Week 3 is NOT auto-enqueued), then advance +168h -> standalone P-36 MUST fire!
            monkeypatch.setattr(settings, "enable_automatic_weekly", False)
            clock.advance(hours=168, minutes=10)
            for _ in range(10):
                if not asyncio.run(worker_no_weekly.run_once(discover=True)):
                    break

            clock.advance(hours=168, minutes=10)
            jobs_p36: List[AutomationJobRecord] = []
            for _ in range(10):
                batch = asyncio.run(worker_no_weekly.run_once(discover=True))
                if not batch:
                    break
                jobs_p36.extend(batch)

            assert any(
                j.job_type == AutomationJobType.REFERRAL_FOLLOWUP_REMINDER and j.status == AutomationJobStatus.COMPLETED
                for j in jobs_p36
            ), f"jobs_p36={[(j.job_type.value, j.status.value, j.last_error) for j in jobs_p36]}, st={client.get('/api/v1/client/cascade/status', headers=headers).json().get('referral_status')}"
            assert any(c.detected_pid == "P-36" for c in mock_transport.calls)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)
        app.state.engine = None
        engine.dispose()


def test_aflc01_reproducer_pd01_cross_cycle_lab_obs_id_collision() -> None:
    """
    Strict PASS regression check confirming AFLC01-PD-01 is resolved in the full
    autonomous 3-cycle AFLC-01 lifecycle (0 defects, all Cycle 1 + Cycle 2 historical
    laboratory observations preserved intact alongside Cycle 3 current observations).
    """
    defects_path = DEFAULT_EVIDENCE_DIR / "aflc01_product_defects.json"
    summary_path = DEFAULT_EVIDENCE_DIR / "aflc01_run_summary.json"
    assert defects_path.exists(), "Run test_aflc01_autonomous_full_lifecycle_phases_a_through_g first."
    assert summary_path.exists(), "Run test_aflc01_autonomous_full_lifecycle_phases_a_through_g first."
    defects = json.loads(defects_path.read_text(encoding="utf-8"))
    assert defects == [], f"Regression of AFLC01-PD-01 detected: {defects}"
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    c1_id = summary["cycles"]["cycle_1_id"]
    c2_id = summary["cycles"]["cycle_2_id"]
    c3_hist = summary["c3_delivered_historical_labs"]
    delivered_tuples = {
        (o.get("cycle_id"), o.get("marker_key"), str(o.get("value")), o.get("unit"), o.get("sample_date"), o.get("source_type"))
        for o in c3_hist
    }
    assert (c1_id, "ldl_cholesterol", "4.6", "mmol/L", "2026-09-25", "laboratory_ledger") in delivered_tuples
    assert (c1_id, "tsh", "5.4", "mIU/L", "2026-10-04", "laboratory_ledger") in delivered_tuples
    assert (c2_id, "ldl_cholesterol", "2.9", "mmol/L", "2026-10-22", "laboratory_ledger") in delivered_tuples
    assert (c2_id, "tsh", "2.6", "mIU/L", "2026-10-22", "laboratory_ledger") in delivered_tuples
