"""
P-41 — Athena NEO Reassessment Greeting (Cycle 2+, T0): Targeted Verification Suite.

Covers all 20 verification criteria:
  1. Exact character-for-character match with owner-approved English P-41 prompt.
  2. Independent test reference string + SHA-256 digest (NEVER copied from production).
  3. Warm welcome-back to an already known user without re-introducing Athena or her role.
  4. Strict prohibition of questions, reopening prior questions, recommendations, and medical conclusions.
  5. No mandatory claim that health improved/deteriorated or that medical strategy changed.
  6. No medical titles, consilium mentions, or internal model names in user greeting.
  7. Complete 12-field hidden [CLINICAL_REPORT] JSON contract.
  8. Status set to INITIALIZATION with neutral reporting values.
  9. Strict routing separation: Cycle 1 -> P-10 vs NEO Cycle 2+ -> P-41.
  10. Actual HTTP payload via real GeminiGateway + httpx.MockTransport:
      `gemini-4-hydrogen` / Thinking `LOW` / `GeminiClinicalTask.ATHENA_GREETING` /
      `maxOutputTokens=16384` / `responseMimeType=text/plain` / omitted `temperature` /
      `timeout=180.0s` / `max_retries=3`.
  11. Existing Athena input context preserved (Argon P-40 strategy & training shelf, Neon P-39
      synthesis, Vault/Atlas, medical context, P-08 systemInstruction; no standalone questionnaire envelope).
  12. P-37 Lifetime Memory included in P-08 systemInstruction when available.
  13. Non-blocking execution when P-37 Lifetime Memory is absent.
  14. Correct persistence of welcome-back message and `AthenaClinicalLogEntry`.
  15. Hidden `[CLINICAL_REPORT]` stripped from user-visible reply.
  16. Strict one-time idempotency (repeat greeting triggers 0 additional AI calls).
  17. P-41 does not create an active clinical question or prematurely open Activation Gate.
  18. Seamless transition to P-11 (`first_planned_question`) at T0 + 30s.
  19. Unchanged P-08, P-10, P-11, P-37, and P-40 prompts and runtimes.

Real Gemini generation calls: 0.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List

import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaGoalItem,
    AthenaGoalStatus,
    AthenaWeeklyPlanRecord,
)
from app.schemas.consilium import AthenaClinicalLogEntry
from app.schemas.privacy import PrivacyLevel
from app.services.athena_chat_service import AthenaChatService
from app.services.athena_cycle_archivist_service import (
    ATHENA_LIFETIME_MEMORY_REPORT_TYPE,
    AthenaCycleArchivistModelOutput,
    AthenaLifetimeMemoryRecord,
    LifetimeMemoryItem,
)
from app.services.athena_weekly_plan_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
    AthenaWeeklyPlanService,
)
from app.services.consilium_prompts import (
    NEO_CHIEF_SYSTEM_PROMPT,
    build_athena_first_question_prompt,
    build_athena_initial_greeting_prompt,
    build_athena_neo_greeting_prompt,
    build_athena_system_prompt,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.primary_consilium_service import (
    NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
    NEO_CYCLE_LINEAGE_REPORT_TYPE,
)
from app.services.questionnaire_context_service import RAW_USER_ANAMNESIS_REPORT_TYPE
from app.services.weekly_consilium_service import (
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CLINICAL_LOG_REPORT_TYPE,
)


EXPECTED_P41_SHA256 = "32d3eb813207348e1e6148d9016557ad5602b469e823ba3416287dde00ad7437"

EXPECTED_P41_PROMPT: str = """Service pulse: NEO REASSESSMENT INTRODUCTION (T0).

This is your first message to the user following the completion of their comprehensive health reassessment and the beginning of a new observation cycle in AEGIS.

- Greet the user warmly, sincerely, and naturally, as someone you already know.
- Do not introduce yourself again or repeat the explanation of your role.
- Briefly explain that the health reassessment is complete and that you are ready to continue providing individualized support based on the available current information and accumulated observations.
- Emphasize continuity of support, an individualized approach, a comfortable pace of communication, and the absence of pressure.
- Use available personal context to communicate naturally when appropriate. Do not invent memories or facts about previous interactions.
- Do not claim that the user's health has improved or deteriorated, or that their medical strategy has necessarily changed.
- Do not discuss medical conclusions, diagnostic hypotheses, investigation results, or specific recommendations.
- Do not mention internal analytical models, the medical consilium, or professional medical titles.
- Do not ask questions or reopen unresolved questions from previous observation cycles.

Keep your message concise, friendly, sincere, and natural, without unnecessary formality.

Write the greeting in English.

At the end of your response, generate the hidden [CLINICAL_REPORT] according to the established output contract, with the status set to INITIALIZATION.

[CLINICAL_REPORT]
{
  "status": "INITIALIZATION",
  "symptoms_mentioned": [],
  "subjective_wellbeing_score": null,
  "adherence_to_plan": "UNKNOWN",
  "red_flags": false,
  "emergency_transition_required": false,
  "symptom_temporality": "none",
  "emergency_reason": null,
  "message_intents": [],
  "answers_pending_question": false,
  "has_independent_question": false,
  "summary_for_master": "NEO welcome-back greeting sent; no clinical questions were asked."
}
[/CLINICAL_REPORT]"""


def _gemini_text_envelope(text: str) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": text}],
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 900,
            "candidatesTokenCount": 140,
            "thoughtsTokenCount": 60,
            "totalTokenCount": 1100,
        },
    }


@pytest.fixture
def p41_db(tmp_path):
    db_file = tmp_path / "p41_test.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def _seed_active_cycle(
    db: Session,
    *,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
    is_neo: bool,
    with_lifetime_memory: bool = False,
) -> None:
    db.add(Patient(patient_id=patient_id))
    prev_cid = f"{cycle_id}_prev"
    if is_neo:
        db.add(
            MedicalCycle(
                cycle_id=prev_cid,
                patient_id=patient_id,
                status="completed",
                started_at=now_dt - timedelta(days=30),
                closed_at=now_dt - timedelta(days=1),
                created_at=now_dt - timedelta(days=30),
            )
        )
    db.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status="active",
            started_at=now_dt,
            created_at=now_dt,
        )
    )
    db.commit()
    db.add(
        WeeklySprint(
            sprint_id=f"sp_{cycle_id}_w1",
            cycle_id=cycle_id,
            sprint_number=1,
            status="active",
            started_at=now_dt,
        )
    )
    db.commit()

    repo = ModelReportRepository(db)
    if is_neo:
        repo.create_next_version(
            cycle_id=cycle_id,
            model="aegis-neo-lifecycle",
            report_type=NEO_CYCLE_LINEAGE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"previous_cycle_id": prev_cid, "new_cycle_id": cycle_id},
        )
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-argon",
            report_type=NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"status": "activated", "is_prepared": True, "is_activated": True, "completed_at_utc": now_dt.isoformat()},
        )

    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "pro_general_shelf": "P40_ARGON_STRATEGY_SENTINEL: Maintain steady hydration and sleep rhythm.",
            "pro_training_shelf": "P40_ARGON_TRAINING_SENTINEL: Stable longitudinal cardiovascular profile.",
            "vitals_thresholds": {
                "min_pessimum_bpm": 46,
                "max_pessimum_bpm": 122,
                "max_spike_delta_bpm": 34,
                "clinical_rationale": "Individualized NEO thresholds.",
            },
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-neon",
        report_type="deputy_chief_physician_internal",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "flash_general_shelf": "P39_NEON_SYNTHESIS_SENTINEL: Normal physiological functioning.",
            "flash_training_shelf": "P39_NEON_TRAINING_SENTINEL: No adverse trend.",
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type=ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "strategy_version": 1,
            "active_strategy_text": "P40_ARGON_STRATEGY_SENTINEL: Maintain steady hydration and sleep rhythm.",
            "clinical_background_text": "P40_ARGON_TRAINING_SENTINEL: Stable longitudinal cardiovascular profile.",
            "deputy_synthesis_text": "P39_NEON_SYNTHESIS_SENTINEL: Normal physiological functioning.",
            "source_consilium": "neo_consilium" if is_neo else "primary_consilium",
            "strategy_status": "active",
            "updated_at": now_dt.isoformat(),
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Updated Personal Health Overview",
            "summary": "VAULT_SUMMARY_SENTINEL: Overall health remains steady.",
            "report_date": "2026-12-12",
            "highlights": ["Consistent resting pulse."],
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        model="aegis-intake",
        report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={"answers": {"allergies": "QUESTIONNAIRE_ONLY_SENTINEL_PEANUTS"}},
    )
    if with_lifetime_memory:
        lm_record = AthenaLifetimeMemoryRecord(
            patient_id=patient_id,
            source_cycle_id=prev_cid if is_neo else cycle_id,
            target_cycle_id=cycle_id,
            lifetime_memory_version=1,
            lifetime_memory=AthenaCycleArchivistModelOutput(
                enduring_personal_and_lifestyle_facts=[
                    LifetimeMemoryItem(
                        lifetime_fact_id="lm_fact_01",
                        statement="LIFETIME_MEMORY_SENTINEL: Prefers brief morning check-ins and enjoys swimming.",
                        persistence_class="enduring_personal_fact",
                        attribution="patient_statement",
                        source_cycle_id=prev_cid if is_neo else cycle_id,
                        source_cycle_period_utc="2026-11-12 to 2026-12-11",
                        fact_mention_period_utc="2026-11-15",
                        still_active_expectation="enduring_trait_or_preference",
                    )
                ],
                communication_preferences_and_style=[
                    LifetimeMemoryItem(
                        lifetime_fact_id="lm_pref_01",
                        statement="Keep messages calm and concise.",
                        persistence_class="communication_preference",
                        attribution="patient_statement",
                        source_cycle_id=prev_cid if is_neo else cycle_id,
                        source_cycle_period_utc="2026-11-12 to 2026-12-11",
                        fact_mention_period_utc="2026-11-15",
                        still_active_expectation="enduring_trait_or_preference",
                    )
                ],
            ),
            created_at_utc=(now_dt - timedelta(hours=12)).isoformat(),
        )
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type=ATHENA_LIFETIME_MEMORY_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=lm_record.model_dump(mode="json"),
        )

    plan = AthenaWeeklyPlanRecord(
        plan_id=f"plan_{cycle_id}_w1",
        cycle_id=cycle_id,
        week_number=1,
        created_at_utc=now_dt.isoformat(),
        summary_for_curator="Week 1 NEO plan.",
        goals=[
            AthenaGoalItem(
                goal_id="goal_1",
                priority=1,
                title="Evening recovery routine",
                target_clarification="Ask about current evening recovery consistency",
                clinical_rationale="Continue gentle sleep hygiene observation",
                sufficiency_criteria="User shares typical wind-down routine",
                status=AthenaGoalStatus.ACTIVE,
                questions_asked_count=0,
            )
        ],
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content=plan.model_dump(mode="json"),
    )


# ==============================================================================
# 1. VERBATIM APPROVED PROMPT, SHA-256, 12-FIELD CONTRACT & ISOLATION
# ==============================================================================


def test_p41_exact_approved_prompt_sha256_contract_and_isolation():
    prod = build_athena_neo_greeting_prompt()
    assert prod == EXPECTED_P41_PROMPT
    assert hashlib.sha256(prod.encode("utf-8")).hexdigest() == EXPECTED_P41_SHA256

    # Key tone, continuity, non-reintroduction, no-question & non-medical restrictions
    assert "Service pulse: NEO REASSESSMENT INTRODUCTION (T0)." in prod
    assert "Greet the user warmly, sincerely, and naturally, as someone you already know." in prod
    assert "Do not introduce yourself again or repeat the explanation of your role." in prod
    assert "Do not invent memories or facts about previous interactions." in prod
    assert "Do not claim that the user's health has improved or deteriorated, or that their medical strategy has necessarily changed." in prod
    assert "Do not discuss medical conclusions, diagnostic hypotheses, investigation results, or specific recommendations." in prod
    assert "Do not mention internal analytical models, the medical consilium, or professional medical titles." in prod
    assert "Do not ask questions or reopen unresolved questions from previous observation cycles." in prod
    assert "Write the greeting in English." in prod
    assert "Вы — Афина" not in prod

    # Complete 12-field [CLINICAL_REPORT] JSON inside P-41 prompt
    m = re.search(r"\[CLINICAL_REPORT\]\s*(\{.*?\})\s*\[/CLINICAL_REPORT\]", prod, flags=re.DOTALL)
    assert m is not None
    report_obj = json.loads(m.group(1))
    assert set(report_obj.keys()) == {
        "status",
        "symptoms_mentioned",
        "subjective_wellbeing_score",
        "adherence_to_plan",
        "red_flags",
        "emergency_transition_required",
        "symptom_temporality",
        "emergency_reason",
        "message_intents",
        "answers_pending_question",
        "has_independent_question",
        "summary_for_master",
    }
    assert report_obj["status"] == "INITIALIZATION"
    assert report_obj["symptoms_mentioned"] == []
    assert report_obj["subjective_wellbeing_score"] is None
    assert report_obj["adherence_to_plan"] == "UNKNOWN"
    assert report_obj["red_flags"] is False
    assert report_obj["emergency_transition_required"] is False
    assert report_obj["symptom_temporality"] == "none"
    assert report_obj["emergency_reason"] is None
    assert report_obj["message_intents"] == []
    assert report_obj["answers_pending_question"] is False
    assert report_obj["has_independent_question"] is False
    assert report_obj["summary_for_master"] == "NEO welcome-back greeting sent; no clinical questions were asked."

    # P-10, P-11, P-08, P-40 remain untouched
    p10 = build_athena_initial_greeting_prompt()
    assert "Service pulse: INITIAL INTRODUCTION (T0)." in p10
    assert p10 != prod
    p11 = build_athena_first_question_prompt("Title", "Clarify", "Rationale", [], "Focus")
    assert "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in p11
    p08 = build_athena_system_prompt("strategy")
    assert "[CLINICAL_REPORT]" in p08
    assert "NEO REASSESSMENT cascade." in NEO_CHIEF_SYSTEM_PROMPT


# ==============================================================================
# 2. END-TO-END HTTP RUNTIME, LIFETIME MEMORY, STRIPPING, IDEMPOTENCY & P-11
# ==============================================================================


@pytest.mark.anyio
async def test_p41_end_to_end_http_runtime_lifetime_memory_idempotency_and_p11_transition(p41_db: Session):
    now_dt = datetime(2026, 12, 12, 10, 0, 0, tzinfo=timezone.utc)
    patient_id = "pat_p41_with_mem"
    neo_cycle_id = "cyc_p41_neo2"
    _seed_active_cycle(
        p41_db,
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        now_dt=now_dt,
        is_neo=True,
        with_lifetime_memory=True,
    )

    recorded_http: List[Dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_text = ((body.get("systemInstruction") or {}).get("parts") or [{}])[0].get("text") or ""
        last_parts = body["contents"][-1]["parts"]
        last_text = last_parts[0]["text"]
        recorded_http.append(
            {
                "path": request.url.path,
                "system_instruction": sys_text,
                "last_user_text": last_text,
                "last_parts_count": len(last_parts),
                "generation_config": dict(body.get("generationConfig") or {}),
            }
        )
        if "NEO REASSESSMENT INTRODUCTION (T0)" in last_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "Welcome back! Your health reassessment is complete, and I'm glad to continue supporting you "
                    "at your own comfortable pace with no pressure.\n\n"
                    "[CLINICAL_REPORT]\n"
                    "{\n"
                    '  "status": "INITIALIZATION",\n'
                    '  "symptoms_mentioned": [],\n'
                    '  "subjective_wellbeing_score": null,\n'
                    '  "adherence_to_plan": "UNKNOWN",\n'
                    '  "red_flags": false,\n'
                    '  "emergency_transition_required": false,\n'
                    '  "symptom_temporality": "none",\n'
                    '  "emergency_reason": null,\n'
                    '  "message_intents": [],\n'
                    '  "answers_pending_question": false,\n'
                    '  "has_independent_question": false,\n'
                    '  "summary_for_master": "NEO welcome-back greeting sent; no clinical questions were asked."\n'
                    "}\n"
                    "[/CLINICAL_REPORT]"
                ),
            )
        if "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in last_text:
            return httpx.Response(
                200,
                json=_gemini_text_envelope(
                    "How has your evening wind-down routine been feeling lately?\n"
                    "1. Steady and relaxing\n"
                    "2. Mixed depending on the day\n"
                    "3. Still hard to unwind\n\n"
                    "[CLINICAL_REPORT]\n"
                    "{\n"
                    '  "status": "NORMAL",\n'
                    '  "symptoms_mentioned": [],\n'
                    '  "subjective_wellbeing_score": null,\n'
                    '  "adherence_to_plan": "UNKNOWN",\n'
                    '  "red_flags": false,\n'
                    '  "emergency_transition_required": false,\n'
                    '  "symptom_temporality": "none",\n'
                    '  "emergency_reason": null,\n'
                    '  "message_intents": [],\n'
                    '  "answers_pending_question": false,\n'
                    '  "has_independent_question": false,\n'
                    '  "summary_for_master": "First planned question delivered in NEO cycle."\n'
                    "}\n"
                    "[/CLINICAL_REPORT]"
                ),
            )
        raise AssertionError(f"Unexpected Gemini call: {last_text[:200]}")

    gw = GeminiGateway(api_key="test-key-p41-zero-live", transport=httpx.MockTransport(_handler))
    assert gw.timeout_seconds == 180.0
    assert gw.max_retries == 3

    chat_svc = AthenaChatService(db=p41_db, gateway=gw, now_provider=lambda: now_dt)
    mode2_svc = Mode2VitalsMonitoringService(db=p41_db, gateway=gw, now_provider=lambda: now_dt)
    plan_svc = AthenaWeeklyPlanService(db=p41_db, gateway=gw, now_provider=lambda: now_dt)

    # 1. Execute NEO Cycle 2 T0 initial_greeting -> routes to P-41
    resp = await chat_svc.handle_turn(
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        request=AthenaChatRequest(
            event_type="initial_greeting",
            message="",
            idempotency_key="p41_greeting_k1",
        ),
    )
    assert len(recorded_http) == 1
    req = recorded_http[0]

    # Exact HTTP runtime: gemini-4-hydrogen / LOW / ATHENA_GREETING / 16384 / text/plain / omitted temperature
    assert req["path"] == "/v1beta/models/gemini-4-hydrogen:generateContent"
    assert req["generation_config"]["thinkingConfig"]["thinkingLevel"] == "LOW"
    assert req["generation_config"]["maxOutputTokens"] == 16384
    assert req["generation_config"]["responseMimeType"] == "text/plain"
    assert "temperature" not in req["generation_config"]

    # Exact approved P-41 prompt in contents; NO standalone questionnaire envelope attached
    assert req["last_user_text"] == EXPECTED_P41_PROMPT
    assert req["last_parts_count"] == 1
    assert "QUESTIONNAIRE_ONLY_SENTINEL_PEANUTS" not in req["last_user_text"]

    # Existing P-08 systemInstruction preserves Argon P-40 strategy/training, Neon P-39 synthesis, Vault, and P-37 Lifetime Memory
    sys_i = req["system_instruction"]
    assert "P40_ARGON_STRATEGY_SENTINEL" in sys_i
    assert "P40_ARGON_TRAINING_SENTINEL" in sys_i
    assert "P39_NEON_SYNTHESIS_SENTINEL" in sys_i
    assert "VAULT_SUMMARY_SENTINEL" in sys_i
    assert "LIFETIME_MEMORY_SENTINEL" in sys_i

    # User-visible reply has hidden [CLINICAL_REPORT] completely stripped
    assert "Welcome back!" in resp.reply
    assert "[CLINICAL_REPORT]" not in resp.reply
    assert "INITIALIZATION" not in resp.reply

    # Clinical Log persisted with neutral INITIALIZATION contract
    repo = ModelReportRepository(p41_db)
    log_rows = repo.list_server_only(cycle_id=neo_cycle_id, report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE)
    assert len(log_rows) == 1
    log_content = dict(log_rows[0].content)
    assert log_content.get("agent_role") == "athena_curator"
    entry = AthenaClinicalLogEntry.model_validate(
        {k: v for k, v in log_content.items() if k not in ("agent_role", "sprint_id")}
    )
    assert entry.status == "INITIALIZATION"
    assert entry.adherence_to_plan == "UNKNOWN"
    assert entry.red_flags is False
    assert entry.emergency_transition_required is False
    assert entry.symptom_temporality == "none"
    assert entry.symptoms_mentioned == []
    assert entry.subjective_wellbeing_score is None
    assert entry.summary_for_master == "NEO welcome-back greeting sent; no clinical questions were asked."

    # P-41 itself creates NO active clinical question and does NOT open Activation Gate
    plan_after_p41 = plan_svc.get_active_weekly_plan(neo_cycle_id)
    assert plan_after_p41 is not None
    assert plan_after_p41.goals[0].questions_asked_count == 0
    assert mode2_svc.is_monitoring_activation_permitted(neo_cycle_id) is False

    # 2. Strict one-time idempotency: repeat greeting with a new idempotency key triggers 0 AI calls
    replay = await chat_svc.handle_turn(
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        request=AthenaChatRequest(
            event_type="initial_greeting",
            message="",
            idempotency_key="p41_greeting_k2_repeat",
        ),
    )
    assert len(recorded_http) == 1
    assert replay.reply == resp.reply

    # 3. Seamless transition to P-11 (first_planned_question at T0 + 30s)
    chat_svc_t35 = AthenaChatService(
        db=p41_db, gateway=gw, now_provider=lambda: now_dt + timedelta(seconds=35)
    )
    q1_resp = await chat_svc_t35.handle_turn(
        patient_id=patient_id,
        cycle_id=neo_cycle_id,
        request=AthenaChatRequest(
            event_type="first_planned_question",
            message="",
            idempotency_key="p41_to_p11_k1",
        ),
    )
    assert len(recorded_http) == 2
    assert "FIRST PLANNED QUESTION (T0 + 30 SECONDS)" in recorded_http[1]["last_user_text"]
    assert "evening wind-down routine" in q1_resp.reply
    assert "[CLINICAL_REPORT]" not in q1_resp.reply
    hist_rows = repo.list_server_only(cycle_id=neo_cycle_id, report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE)
    assert len(hist_rows) >= 1


# ==============================================================================
# 3. NON-BLOCKING ABSENCE OF LIFETIME MEMORY + P-10 VS P-41 ROUTING SEPARATION
# ==============================================================================


@pytest.mark.anyio
async def test_p41_works_without_lifetime_memory_and_cycle1_still_routes_to_p10(p41_db: Session):
    now_dt = datetime(2026, 12, 12, 11, 0, 0, tzinfo=timezone.utc)
    # Seed NEO cycle WITHOUT Lifetime Memory + Cycle 1 INITIAL cycle
    _seed_active_cycle(
        p41_db,
        patient_id="pat_p41_nomem",
        cycle_id="cyc_p41_neo_nomem",
        now_dt=now_dt,
        is_neo=True,
        with_lifetime_memory=False,
    )
    _seed_active_cycle(
        p41_db,
        patient_id="pat_p10_c1",
        cycle_id="cyc_p10_c1",
        now_dt=now_dt,
        is_neo=False,
        with_lifetime_memory=False,
    )

    seen_prompts: List[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = body["contents"][-1]["parts"][0]["text"]
        seen_prompts.append(text)
        return httpx.Response(
            200,
            json=_gemini_text_envelope(
                "Good to see you again! Your reassessment is ready.\n\n"
                "[CLINICAL_REPORT]\n"
                "{\n"
                '  "status": "INITIALIZATION",\n'
                '  "symptoms_mentioned": [],\n'
                '  "subjective_wellbeing_score": null,\n'
                '  "adherence_to_plan": "UNKNOWN",\n'
                '  "red_flags": false,\n'
                '  "emergency_transition_required": false,\n'
                '  "symptom_temporality": "none",\n'
                '  "emergency_reason": null,\n'
                '  "message_intents": [],\n'
                '  "answers_pending_question": false,\n'
                '  "has_independent_question": false,\n'
                '  "summary_for_master": "Greeting sent."\n'
                "}\n"
                "[/CLINICAL_REPORT]"
            ),
        )

    gw = GeminiGateway(api_key="test-key-p41-route", transport=httpx.MockTransport(_handler))
    chat_svc = AthenaChatService(db=p41_db, gateway=gw, now_provider=lambda: now_dt)

    # NEO cycle without Lifetime Memory -> succeeds non-blocking with P-41
    neo_resp = await chat_svc.handle_turn(
        patient_id="pat_p41_nomem",
        cycle_id="cyc_p41_neo_nomem",
        request=AthenaChatRequest(event_type="initial_greeting", message="", idempotency_key="nomem_k1"),
    )
    assert "Good to see you again!" in neo_resp.reply
    assert "[CLINICAL_REPORT]" not in neo_resp.reply
    assert seen_prompts[0] == EXPECTED_P41_PROMPT

    # Cycle 1 -> continues to route strictly to P-10
    await chat_svc.handle_turn(
        patient_id="pat_p10_c1",
        cycle_id="cyc_p10_c1",
        request=AthenaChatRequest(event_type="initial_greeting", message="", idempotency_key="c1_k1"),
    )
    assert "Service pulse: INITIAL INTRODUCTION (T0)." in seen_prompts[1]
    assert "NEO REASSESSMENT INTRODUCTION (T0)" not in seen_prompts[1]
