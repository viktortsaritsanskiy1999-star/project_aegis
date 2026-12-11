"""
Targeted verification suite for P-25 (Lab Revision Organ System Specialists — Minimal Prompt Optimization).
Real Gemini generation calls = 0.
"""

import json

from app.schemas.consilium import SystemAgentOutput
from app.services.consilium_prompts import (
    SYSTEM_KEYS,
    _SYSTEM_SPECIFIC_INSTRUCTIONS,
    build_lab_revision_system_agent_prompt,
    build_primary_system_agent_prompt_parts,
    build_system_agent_prompt,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
)

APPROVED_P25_ADDITION = (
    "AEGIS is not a hospital but a personal health monitoring and preventive support system.\n\n"
    "The person being evaluated is not necessarily ill. Do not search for pathology for the sake "
    "of finding pathology. Normal physiological functioning is a valid analytical outcome.\n\n"
    "Base your conclusions on available evidence. Do not treat previous AI-generated interpretations "
    "as established medical facts. Suggest additional investigations only when clinically justified."
)


def test_p25_all_eight_variations_include_approved_standard_and_preserve_comparative_rules():
    assert len(SYSTEM_KEYS) == 8

    input_package = {
        "shared_labs_table": {
            "ferritin": {"display_name": "Ferritin", "value": 64, "unit": "ng/mL"}
        }
    }
    lab_diff_summary = {
        "changed_markers": [{"marker": "ferritin", "change_type": "new_dated_study"}]
    }
    previous_organ_output = {
        "system_logic": {"system_general_shelf": "Prior baseline assessment."}
    }
    previous_consilium_summary = {
        "chief_summary": "Prior consilium observation summary."
    }

    for sys_key in SYSTEM_KEYS:
        prompt = build_lab_revision_system_agent_prompt(
            system_key=sys_key,
            input_package=input_package,
            lab_diff_summary=lab_diff_summary,
            previous_organ_output=previous_organ_output,
            previous_consilium_summary=previous_consilium_summary,
        )

        # 1. Exact approved English addition present verbatim in all 8 variations
        assert APPROVED_P25_ADDITION in prompt, f"Missing approved P-25 addition for {sys_key}"

        # 2. All 8 SHARED-02 specializations preserved unchanged
        assert _SYSTEM_SPECIFIC_INSTRUCTIONS[sys_key] in prompt

        # 3. Existing comparative prompt structure & dynamic payloads preserved
        assert "COMPARATIVE LAB-REVISION ADDENDUM (DYNAMIC RE-EVALUATION IN CURRENT CYCLE):" in prompt
        assert f"re-evaluation of the '{sys_key}' system".lower() in prompt.lower()
        assert "1. DETERMINISTIC LABORATORY DIFF" in prompt
        assert json.dumps(lab_diff_summary, ensure_ascii=False) in prompt
        assert f"2. YOUR OWN PREVIOUS CONCLUSION FOR '{sys_key.upper()}':" in prompt
        assert json.dumps(previous_organ_output, ensure_ascii=False) in prompt
        assert "3. RELEVANT PREVIOUS CONCLUSIONS & AUDIT OF OTHER MODELS" in prompt
        assert json.dumps(previous_consilium_summary, ensure_ascii=False) in prompt
        assert "'error_correction'" in prompt
        assert "'new_dated_study'" in prompt
        assert "'unit_changed'" in prompt
        assert '"system_general_shelf"' in prompt
        assert '"system_training_shelf"' in prompt

        # 4. SystemAgentOutput JSON structure preserved
        assert '"system_view"' in prompt
        assert '"isolated_labs"' in prompt
        assert '"system_logic"' in prompt
        assert '"training_sandbox"' in prompt


def test_p25_isolation_does_not_alter_shared02_base_or_p05():
    input_package = {"shared_labs_table": {}}
    base_cvs = build_system_agent_prompt("cvs", input_package)
    assert APPROVED_P25_ADDITION not in base_cvs

    p05_sys, _ = build_primary_system_agent_prompt_parts("cvs", input_package)
    assert "COMPARATIVE LAB-REVISION ADDENDUM" not in p05_sys


def test_p25_runtime_routing_unchanged_flash_lite_medium():
    gw = GeminiGateway()
    task, model_id, thinking = gw.resolve_clinical_routing(
        GeminiModelRole.FLASH_LITE,
        schema_name=SystemAgentOutput.__name__,
        stage="lab_revision_organ_specialist",
    )
    assert task == GeminiClinicalTask.ORGAN_SPECIALIST
    assert model_id == "gemini-3.5-flash-lite"
    assert thinking == "medium"
