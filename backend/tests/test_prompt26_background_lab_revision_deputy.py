"""
Targeted verification suite for P-26 (Background Lab Revision Deputy Chief Physician — Minimal Prompt Optimization).
Real Gemini generation calls = 0.
"""

import inspect
import json
from typing import Any, Dict, List

import httpx
import pytest

from app.schemas.lab_scheduling import BackgroundLabRevisionDeputyOutput
from app.services.consilium_prompts import build_background_lab_revision_deputy_prompt
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
)

APPROVED_P26_ADDITION = (
    "AEGIS is not a hospital but a personal health monitoring and preventive support system.\n\n"
    "The person being evaluated is not necessarily ill. Do not search for pathology for the sake "
    "of finding pathology. Normal physiological functioning is a valid analytical outcome.\n\n"
    "Do not treat previous AI-generated conclusions or the findings of the eight specialists as "
    "established medical facts. Do not artificially generate contradictions, clinical hypotheses, "
    "or intersystem correlations without sufficient supporting evidence."
)


def test_p26_active_prompt_verbatim_addition_and_preserved_contract():
    comparative_context = "=== COMPARATIVE LAB DOSSIER ===\nFerritin: 55 -> 68 ng/mL (new_dated_study)"
    rendered = build_background_lab_revision_deputy_prompt(comparative_context)

    # 1. Exact verbatim approved addition present in active (last) definition
    assert APPROVED_P26_ADDITION in rendered

    # Confirm Python bound the active (last) definition rather than the shadowed duplicate
    _, start_line = inspect.getsourcelines(build_background_lab_revision_deputy_prompt)
    assert start_line > 1500

    # 2. All original analytical instructions, invariants, and context preserved verbatim
    expected_original = [
        'You are the senior analytical module "Synthesis and Control" (Deputy Chief Physician) of the Aegis expert medical system.',
        "You are conducting a BACKGROUND COMPARATIVE LAB-REVISION ANALYSIS in the active medical cycle following laboratory ledger updates.",
        "This analysis is internal and purely analytical (SERVER_ONLY) to prepare evidence for the upcoming Weekly Consilium.",
        "COMPARATIVE CLINICAL DOSSIER:",
        comparative_context,
        "YOUR ANALYTICAL RESPONSIBILITIES:",
        "1. Conduct an intersystem comparative synthesis: evaluate what has changed and what remains consistent relative to prior conclusions and baseline anamnesis.",
        "2. Cross-audit all 8 Flash-Lite specialists: identify any conflicting interpretations, discrepancies, or overstatements between organ systems.",
        "3. Trace pathophysiological links across organ systems (e.g. metabolic-cardiovascular-renal axes).",
        "4. Delineate clear data limitations, unmeasured parameters, and residual uncertainties.",
        "5. Formulate draft clinical hypotheses for Chief Physician (Gemini Pro) evaluation.",
        "CRITICAL INVARIANTS:",
        "- Do NOT generate user-facing messages or patient-directed advice.",
        "- Do NOT issue instructions to Athena to change her current plan or active strategy.",
        "- Adhere strictly to verifiable evidence; never invent missing facts.",
    ]
    for fragment in expected_original:
        assert fragment in rendered, f"Missing preserved P-26 fragment: {fragment}"

    # 3. All 5 BackgroundLabRevisionDeputyOutput fields intact
    assert set(BackgroundLabRevisionDeputyOutput.model_fields.keys()) == {
        "deputy_synthesis",
        "specialist_discrepancies",
        "clinical_correlations",
        "data_limitations",
        "draft_hypotheses",
    }


@pytest.mark.anyio
async def test_p26_runtime_routing_neon_high_over_mock_http():
    captured: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "body": body})
        payload = {
            "deputy_synthesis": "Stable physiological profile after new dated ferritin study.",
            "specialist_discrepancies": [],
            "clinical_correlations": [],
            "data_limitations": ["No repeat iron panel submitted."],
            "draft_hypotheses": [],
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
    gw._api_key = "dummy-p26-key"

    task, model_id, thinking = gw.resolve_clinical_routing(
        GeminiModelRole.FLASH,
        schema_name=BackgroundLabRevisionDeputyOutput.__name__,
        stage="background_lab_revision_deputy",
    )
    assert task == GeminiClinicalTask.LAB_REVISION_DEPUTY
    assert model_id == "gemini-4-neon"
    assert thinking == "high"

    prompt = build_background_lab_revision_deputy_prompt("Sample comparative context")
    out = await gw.generate_structured(
        prompt=prompt,
        response_schema=BackgroundLabRevisionDeputyOutput,
        model=GeminiModelRole.FLASH,
    )
    assert isinstance(out, BackgroundLabRevisionDeputyOutput)
    assert out.specialist_discrepancies == []
    assert out.draft_hypotheses == []

    assert len(captured) == 1
    assert "gemini-4-neon" in captured[0]["url"]
    gen_cfg = captured[0]["body"]["generationConfig"]
    assert gen_cfg["responseMimeType"] == "application/json"
    assert gen_cfg["maxOutputTokens"] == 16384
    assert "temperature" not in gen_cfg
    assert gen_cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
    user_text = "\n".join(p.get("text", "") for p in captured[0]["body"]["contents"][0]["parts"])
    assert APPROVED_P26_ADDITION in user_text
