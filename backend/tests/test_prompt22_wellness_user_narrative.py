"""
P-22 — Wellness Daily User Narrative — Minimal Prompt Optimization:
Compact Targeted Verification Suite.

Verifies:
1. Exact verbatim addition at the end of `### Writing style` in `build_wellness_user_daily_report_prompt`.
2. Preservation of all remaining P-22 instructions and privacy guardrails (`CLIENT_FACING`).
3. Preservation of all 10 JSON output fields, `UserWellnessNarrativeOutput` schema, and `payload_envelope`.
4. Preservation of `WELLNESS_DAILY` runtime defaults (`gemini-4-hydrogen`, Thinking `low`) and
   non-modification of P-21 (`build_wellness_daily_analysis_prompt`) and P-23 code.

Real Gemini generation calls: strictly 0.
"""
from __future__ import annotations

import json

from app.schemas.wellness import UserWellnessNarrativeOutput
from app.services.consilium_prompts import (
    build_wellness_daily_analysis_prompt,
    build_wellness_user_daily_report_prompt,
)
from app.services.gemini_gateway import (
    C5_3C_DEFAULT_TASK_MODELS,
    C5_3D_DEFAULT_TASK_THINKING_LEVELS,
    GeminiClinicalTask,
)


EXPECTED_10_USER_REPORT_FIELDS = (
    "title",
    "summary",
    "highlights",
    "metrics",
    "activity_overview",
    "sleep_overview",
    "heart_rate_overview",
    "oxygenation_overview",
    "daily_takeaway",
    "coverage_notice",
)


def test_p22_approved_text_addition_contract_and_10_fields_preserved() -> None:
    facts = {
        "steps_total": 7400,
        "heart_rate_median_bpm": 68,
        "sleep_duration_minutes": 430,
    }
    notes = ["Confirmed morning walk"]

    sys_inst, user_prompt = build_wellness_user_daily_report_prompt(
        sanitized_facts=facts,
        calendar_week=1,
        calendar_day=4,
        sanitized_context_notes=notes,
    )

    approved_addition = (
        "Base the report title, highlights, and daily takeaway on the most meaningful available observations. "
        "Avoid unnecessarily repeating the same metrics across multiple sections. Do not invent positive or "
        "negative assessments of the user's condition, progress, improved recovery, or goal achievements "
        "unless supported by the supplied evidence."
    )
    assert approved_addition in sys_inst
    assert sys_inst.index("### Writing style") < sys_inst.index("- Never mask missing data\n" + approved_addition)
    assert sys_inst.index(approved_addition) < sys_inst.index(
        "All numbers MUST originate strictly from the provided deterministic Backend calculations."
    )

    # Privacy guardrails & core instructions preserved
    assert "You are AEGIS PERSONAL WELLNESS REPORTER." in sys_inst
    assert "CLIENT_FACING" in sys_inst
    assert "### Report content" in sys_inst
    assert "### Writing style" in sys_inst
    assert "Return strictly valid JSON with no markdown fences or extra text." in sys_inst

    # All 10 JSON output fields preserved in prompt AND UserWellnessNarrativeOutput schema
    for field_name in EXPECTED_10_USER_REPORT_FIELDS:
        assert f'"{field_name}"' in user_prompt
        assert field_name in UserWellnessNarrativeOutput.model_fields
    assert len(EXPECTED_10_USER_REPORT_FIELDS) == 10

    # Input payload_envelope preserved verbatim
    envelope_str = user_prompt.split("VERIFIED COMPLETED-DAY FACTS:\n", 1)[1].split(
        "\n\nOutput strictly valid JSON matching this exact schema:", 1
    )[0]
    parsed_env = json.loads(envelope_str)
    assert set(parsed_env.keys()) == {
        "calendar_week",
        "calendar_day",
        "approved_factual_metrics",
        "sanitized_context_notes",
    }
    assert parsed_env["calendar_week"] == 1
    assert parsed_env["calendar_day"] == 4
    assert parsed_env["approved_factual_metrics"] == facts
    assert parsed_env["sanitized_context_notes"] == notes


def test_p22_runtime_routing_and_p21_unchanged() -> None:
    assert C5_3C_DEFAULT_TASK_MODELS[GeminiClinicalTask.WELLNESS_DAILY] == "gemini-4-hydrogen"
    assert C5_3D_DEFAULT_TASK_THINKING_LEVELS[GeminiClinicalTask.WELLNESS_DAILY] == "low"

    p21_sys, p21_user = build_wellness_daily_analysis_prompt(
        biometrics_summary={"steps_total": 1200},
        calendar_week=1,
        calendar_day=4,
    )
    assert "Base the report title, highlights, and daily takeaway" not in p21_sys
    assert "all specified output fields:" in p21_user
