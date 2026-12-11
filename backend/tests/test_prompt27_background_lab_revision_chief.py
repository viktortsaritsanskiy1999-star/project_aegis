"""
Targeted verification suite for P-27 (Background Lab Revision Chief Physician — Minimal Prompt Optimization).
Real Gemini generation calls = 0.
"""

import inspect
import json
from typing import Any, Dict, List

import httpx
import pytest

from app.schemas.lab_scheduling import BackgroundLabRevisionChiefOutput
from app.services.consilium_prompts import build_background_lab_revision_chief_prompt
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
)

APPROVED_P27_ADDITION = (
    "AEGIS is not a hospital but a personal health monitoring and preventive support system.\n\n"
    "The person being evaluated is not necessarily ill. Do not search for pathology for the sake "
    "of finding pathology. Normal physiological functioning is a valid analytical outcome.\n\n"
    "Form an independent clinical assessment based on the source evidence. Do not treat previous "
    "AI-generated conclusions as established medical facts.\n\n"
    "Do not generate unsupported clinical hypotheses or suggest additional investigations without "
    "clinical justification. If the new laboratory evidence does not warrant revision of previous "
    "conclusions, explicitly state this."
)


def test_p27_active_prompt_verbatim_addition_and_preserved_contract():
    full_context = "=== FULL COMPARATIVE LAB DOSSIER ===\nTSH: 1.9 mIU/L (unchanged within reference)"
    rendered = build_background_lab_revision_chief_prompt(full_context)

    # 1. Exact verbatim approved addition present in active (last) definition
    assert APPROVED_P27_ADDITION in rendered

    # Confirm Python bound the active (last) definition rather than shadowed L-04
    _, start_line = inspect.getsourcelines(build_background_lab_revision_chief_prompt)
    assert start_line > 1550

    # 2. All original instructions, authority boundaries, and context preserved verbatim
    expected_original = [
        "You are the Chief Physician (Gemini Pro) of the Aegis expert medical system.",
        "You are delivering the SUPREME ANALYTICAL LAB-REVISION REPORT for the active medical cycle.",
        "Your verdict is strictly internal and analytical (SERVER_ONLY). It will serve as authoritative evidence for the next Weekly Consilium (Stage 6C).",
        "NOTE ON AUTHORITY:",
        "Lab Revision is NOT a Weekly Consilium and does NOT have the authority to update the patient's active strategy, modify Athena's weekly plan, or alter vitals monitoring thresholds.",
        "Your role is exclusively comparative clinical reassessment and analytical synthesis.",
        "FULL COMPARATIVE CONTEXT (Anamnesis, Lab Diff, 8 Specialist Findings, Deputy Flash Synthesis, Historical Conclusions & Strategy Baseline):",
        full_context,
        "YOUR REVISION REQUIREMENTS:",
        "1. Analytical Summary: Synthesize the clinical significance of the new/corrected laboratory markers in context of the overall patient picture.",
        "2. Observed Facts & Marker Trends: Explicitly record verifiable observations and directional changes over time (distinguishing error corrections from dated longitudinal studies).",
        "3. Clinical Hypotheses: Propose pathophysiological working hypotheses. NEVER present unconfirmed hypotheses as definitive diagnoses.",
        "4. Uncertainties & Data Deficits: Highlight missing tests, borderline values, or diagnostic gaps that require further monitoring.",
        "5. Questions for Next Weekly Consilium: Define targeted clinical questions, focus topics, and surveillance priorities for the upcoming Weekly Consilium.",
        "6. Cascade Quality Audit: Provide a concise appraisal of the 8 specialists and Deputy Flash findings, noting any points of agreement or divergence.",
    ]
    for fragment in expected_original:
        assert fragment in rendered, f"Missing preserved P-27 fragment: {fragment}"

    # 3. All 6 BackgroundLabRevisionChiefOutput fields intact
    assert set(BackgroundLabRevisionChiefOutput.model_fields.keys()) == {
        "analytical_summary",
        "observed_facts",
        "clinical_hypotheses",
        "uncertainties_and_data_deficits",
        "questions_for_weekly_consilium",
        "cascade_quality_audit",
    }


@pytest.mark.anyio
async def test_p27_runtime_routing_argon_high_over_mock_http():
    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "body": body})
        payload = {
            "analytical_summary": "New TSH value remains within reference and does not warrant revision of prior conclusions.",
            "observed_facts": ["TSH 1.9 mIU/L within reference range."],
            "clinical_hypotheses": [],
            "uncertainties_and_data_deficits": [],
            "questions_for_weekly_consilium": [],
            "cascade_quality_audit": "All 8 specialists and Deputy synthesis aligned with source facts.",
        }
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
    gw._api_key = "dummy-p27-key"

    task, model_id, thinking = gw.resolve_clinical_routing(
        GeminiModelRole.PRO,
        schema_name=BackgroundLabRevisionChiefOutput.__name__,
        stage="background_lab_revision_chief",
    )
    assert task == GeminiClinicalTask.LAB_REVISION_CHIEF
    assert model_id == "gemini-4-argon"
    assert thinking == "high"

    prompt = build_background_lab_revision_chief_prompt("Sample full comparative context")
    out = await gw.generate_structured(
        prompt=prompt,
        response_schema=BackgroundLabRevisionChiefOutput,
        model=GeminiModelRole.PRO,
    )
    assert isinstance(out, BackgroundLabRevisionChiefOutput)
    assert out.clinical_hypotheses == []

    assert len(captured) == 1
    assert "gemini-4-argon" in captured[0]["url"]
    gen_cfg = captured[0]["body"]["generationConfig"]
    assert gen_cfg["responseMimeType"] == "application/json"
    assert gen_cfg["maxOutputTokens"] == 16384
    assert "temperature" not in gen_cfg
    assert gen_cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
    user_text = "\n".join(p.get("text", "") for p in captured[0]["body"]["contents"][0]["parts"])
    assert APPROVED_P27_ADDITION in user_text
