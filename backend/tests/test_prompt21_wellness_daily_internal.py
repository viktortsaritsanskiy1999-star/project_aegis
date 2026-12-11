"""
P-21 — Wellness Daily Internal Analysis — Minimal Prompt Optimization:
Compact Targeted Verification Suite.

Verifies:
1. All 4 approved verbatim text updates (Changes A, B, C, D) in `build_wellness_daily_analysis_prompt`.
2. Preservation of all sections A–I and VERIFIED MEASUREMENTS / CONTEXTUAL INTERPRETATIONS /
   UNCONFIRMED HYPOTHESES / MISSING INFORMATION separation.
3. Preservation of all 17 JSON output fields and unchanged `WellnessModelOutput` schema.
4. Preservation of input `payload_envelope` structure (`calendar_week`, `calendar_day`, `window`,
   `verified_evidence_package`).
5. Preservation of `WELLNESS_DAILY` runtime defaults (`gemini-4-hydrogen`, Thinking `low`) and
   isolation from P-22 (`build_wellness_user_daily_report_prompt`).

Real Gemini generation calls: strictly 0.
"""
from __future__ import annotations

import json

from app.schemas.wellness import WellnessModelOutput
from app.services.consilium_prompts import (
    build_wellness_daily_analysis_prompt,
    build_wellness_user_daily_report_prompt,
)
from app.services.gemini_gateway import (
    C5_3C_DEFAULT_TASK_MODELS,
    C5_3D_DEFAULT_TASK_THINKING_LEVELS,
    GeminiClinicalTask,
)


EXPECTED_17_OUTPUT_FIELDS = (
    "coverage_and_data_quality",
    "cardiovascular_findings",
    "heart_rate_event_analysis",
    "oxygenation_findings",
    "sleep_and_recovery",
    "physical_activity",
    "other_available_metrics",
    "longitudinal_patterns",
    "mode2_episode_evaluations",
    "important_observations",
    "limitations_and_uncertainties",
    "possible_follow_up_context",
    "observed_trends",
    "limitations_and_gaps",
    "questionable_measurements",
    "episode_evaluations",
    "summary_for_athena",
)


def test_p21_four_approved_text_updates_sections_and_17_fields_preserved() -> None:
    biometrics = {
        "heart_rate": {"count": 120, "min": 56, "median": 68, "mean": 70.2, "max": 112},
        "steps_total": 4200,
        "mode2_episodes": [],
    }
    window_meta = {
        "window_start_utc": "2026-12-11T00:00:00+00:00",
        "window_end_utc": "2026-12-11T09:00:00+00:00",
        "patient_timezone": "Europe/Moscow",
        "is_partial_day": True,
    }

    system_instruction, user_prompt = build_wellness_daily_analysis_prompt(
        biometrics_summary=biometrics,
        calendar_week=1,
        calendar_day=3,
        window_metadata=window_meta,
    )

    # Change A — Physiological coverage and reliability (end of Section A)
    change_a = (
        "If the observation window is incomplete, analyze only the data actually available within "
        "the supplied observation window. Do not draw conclusions about a completed day or classify "
        "measurements belonging to the remaining, not-yet-observed portion of the day as missing data."
    )
    assert change_a in system_instruction
    assert system_instruction.index("### A. Physiological coverage and reliability") < system_instruction.index(change_a) < system_instruction.index("### B. Heart-rate analysis")

    # Change B — Strict clinical & safety invariants (inside Section I)
    change_b = (
        "Use Backend-generated deterministic statistics as the primary source of numerical evidence. "
        "Do not replace supplied values with assumptions or unsupported calculations. A technically admissible "
        "wearable measurement does not automatically constitute a clinically confirmed medical finding."
    )
    assert change_b in system_instruction
    assert system_instruction.index("### I. Strict clinical & safety invariants") < system_instruction.index(change_b)

    # Change C — Summary for Athena (inside Section I, preserving 4-way epistemic separation)
    change_c = (
        "In summary_for_athena, prioritize medically relevant changes, trends relative to previous "
        "comparable observations, sleep and recovery findings, significant individual Mode 2 episodes, "
        "and relevant data limitations. Do not unnecessarily repeat the entire input evidence package. "
        "If no meaningful changes are identified within the available evidence, state this without "
        "artificially generating medical concerns."
    )
    assert change_c in system_instruction
    assert system_instruction.index("### I. Strict clinical & safety invariants") < system_instruction.index(change_c)
    for label in (
        "VERIFIED MEASUREMENTS",
        "CONTEXTUAL INTERPRETATIONS",
        "UNCONFIRMED HYPOTHESES",
        "MISSING INFORMATION",
    ):
        assert label in system_instruction
        assert label in user_prompt

    # Change D — JSON instruction text fix (all 17 fields preserved)
    assert "Analyze every available metric and output strictly valid JSON with all specified output fields:" in user_prompt
    assert "ALL 13 ATHENA handoff sections" not in user_prompt

    # All 9 sections A–I preserved
    for heading in (
        "### A. Physiological coverage and reliability",
        "### B. Heart-rate analysis",
        "### C. Oxygen saturation",
        "### D. Sleep and recovery",
        "### E. Physical activity",
        "### F. Other supported metrics",
        "### G. Longitudinal and cross-metric patterns",
        "### H. Mode 2 episodes (CRITICAL)",
        "### I. Strict clinical & safety invariants",
    ):
        assert heading in system_instruction

    # All 17 JSON output fields preserved in prompt AND WellnessModelOutput schema
    for field_name in EXPECTED_17_OUTPUT_FIELDS:
        assert f'"{field_name}"' in user_prompt
        assert field_name in WellnessModelOutput.model_fields
    assert len(EXPECTED_17_OUTPUT_FIELDS) == 17

    # Input payload_envelope preserved verbatim
    envelope_str = user_prompt.split("VERIFIED DETERMINISTIC EVIDENCE PACKAGE:\n", 1)[1].split(
        "\n\nAnalyze every available metric", 1
    )[0]
    parsed_env = json.loads(envelope_str)
    assert set(parsed_env.keys()) == {
        "calendar_week",
        "calendar_day",
        "window",
        "verified_evidence_package",
    }
    assert parsed_env["calendar_week"] == 1
    assert parsed_env["calendar_day"] == 3
    assert parsed_env["window"] == window_meta
    assert parsed_env["verified_evidence_package"] == biometrics


def test_p21_runtime_routing_and_p22_isolation_unchanged() -> None:
    assert C5_3C_DEFAULT_TASK_MODELS[GeminiClinicalTask.WELLNESS_DAILY] == "gemini-4-hydrogen"
    assert C5_3D_DEFAULT_TASK_THINKING_LEVELS[GeminiClinicalTask.WELLNESS_DAILY] == "low"

    # P-22 remains completely untouched
    p22_sys, p22_user = build_wellness_user_daily_report_prompt(
        sanitized_facts={"steps_total": 6500},
        calendar_week=1,
        calendar_day=3,
    )
    assert "AEGIS PERSONAL WELLNESS REPORTER" in p22_sys
    assert "CLIENT_FACING" in p22_sys
    assert "all specified output fields:" not in p22_user
