"""
AEGIS — C5.4-C3-A: Server Logic for Automatic Creation, Closure & Archival of Weekly Athena Chats.

Mandatory verification scenarios covered:
1. Full Week 1 -> Week 2 and Week 2 -> Week 3 automated rollover lifecycle:
   - Timely sequential closure of all 7 Daily Journals (Day 1..Day 7 after each 24h window).
   - Delivery of all 7 ready Daily Journals to Weekly Consilium (Neon -> Argon).
   - Weekly Planning Athena generates Week N+1 plan (WEEKLY_CONSILIUM_B).
   - Daily Athena records the English wrap-up message specifically in the old chat (chat_{cycle_id}_w{N}).
   - Archival (ARCHIVED_READ_ONLY) occurs strictly AFTER the wrap-up message is recorded.
   - Archived chats reject writes with HTTP 409 (athena_chat_archived_read_only) while remaining readable with full history.
   - Next week chat (chat_{cycle_id}_w{N+1}) is created as ACTIVE exactly once and becomes active_weekly_chat_id.
2. Interruption recovery, idempotency, and concurrent workers:
   - Interruption after wrap-up message creation but before thread archival ("awaiting_thread_archival").
   - Interruption after thread archival but before next thread creation ("awaiting_next_thread_creation").
   - Re-execution and concurrent completion attempts do not create duplicate wrap-ups, duplicate threads, or corrupt archive state.
3. Delayed rollover & in-progress Weekly Consilium waiting state:
   - Weekly Consilium still executing (lock_weekly active) -> weekly_rollover_pending=True ("weekly_consilium_in_progress").
   - Week N+1 arrived by T0, but Step A/B/C not yet finished -> weekly_rollover_pending=True.
   - Regular patient turns during pending rollover receive HTTP 409 (athena_weekly_rollover_pending) with Retry-After,
     never write to the wrong week, and succeed cleanly in chat_{cycle_id}_w{N+1} once rollover finishes.
4. Emergency Chat independence across week boundaries:
   - Active Emergency Chat (chat_{cycle_id}_emg_{episode_id}) is NOT closed when Week N rolls over to Week N+1.
   - Emergency turns are NEVER blocked by weekly_rollover_pending.
   - Cross-week emergency episode preserves a single episode_id, single emergency_chat_id, touched_weeks=[1, 2],
     and cross-week reference in the hierarchical dossier.
5. Client contracts & Data Protection (AES-256-GCM encryption + encrypted Audit Trail on disk).
"""

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from typing import Any, Dict, List

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event, text as sql_text
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_chat import (
    get_gemini_gateway as chat_get_gateway,
    get_server_now_provider as chat_get_now_provider,
)
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaChatThreadStatus,
    AthenaChatThreadType,
    AthenaGoalItem,
    AthenaGoalStatus,
    AthenaHierarchyCategory,
    AthenaWeeklyPlanRecord,
)
from app.schemas.consilium import (
    SYSTEM_KEYS,
    AegisAgentRole,
    AnamnesisModelOutput,
)
from app.schemas.mode2 import Mode2EpisodeRecord, Mode2EpisodeStatus
from app.schemas.privacy import PrivacyLevel
from app.security.auth import (
    DeviceSession,
    require_device_session,
    verify_client_token,
)
from app.security.encryption import ENVELOPE_MARKER_KEY, is_encrypted_envelope
from app.security.orm_encryption import (
    register_orm_encryption,
    reset_encryption_service_cache,
)
from app.security.tokens import (
    SCOPE_CHAT_READ,
    SCOPE_CHAT_WRITE,
    SCOPE_CYCLE_READ,
    SCOPE_VITALS_READ,
    SCOPE_VITALS_WRITE,
)
from app.services.athena_chat_service import (
    AthenaChatRolloverPendingError,
    AthenaChatService,
)
from app.services.athena_daily_journal_service import AthenaDailyJournalService
from app.services.athena_weekly_plan_service import (
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    AthenaWeeklyPlanService,
)
from app.services.audit_trail_service import AuditTrailService
from app.services.clinical_automation_service import ClinicalAutomationService
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    ATHENA_MODE2_EPISODE_REPORT_TYPE,
)
from app.services.weekly_consilium_service import (
    AthenaChatArchivedError,
    ConsiliumContextMissingError,
    WeeklyConsiliumService,
)


def _create_test_session_factory(db_path: Path):
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _seed_patient_and_cycle(
    db: Session,
    patient_id: str,
    cycle_id: str,
    status: str = "active",
) -> MedicalCycle:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id))
        db.flush()
    cycle = db.get(MedicalCycle, cycle_id)
    if cycle is None:
        cycle = MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status=status,
        )
        db.add(cycle)
    db.commit()
    db.refresh(cycle)
    return cycle


def _seed_primary_consilium_baseline(db: Session, cycle_id: str, t0: datetime) -> None:
    w1_sprint_id = f"sprint_{cycle_id}_w1"
    if db.get(WeeklySprint, w1_sprint_id) is None:
        db.add(
            WeeklySprint(
                sprint_id=w1_sprint_id,
                cycle_id=cycle_id,
                sprint_number=1,
                status="active",
            )
        )
        db.commit()
    rep_repo = ModelReportRepository(db)
    organ_data = {
        k: {"data": f"Baseline facts for {k}", "internal_comment": f"Preliminary comment {k}"}
        for k in SYSTEM_KEYS
    }
    m1_out = AnamnesisModelOutput.model_validate(
        {
            "user_view": {"summary": "Patient 36y, occasional fatigue and mild evening pulse elevation."},
            "system_logic": organ_data,
            "training_sandbox": {
                "raw_diagnostic_hypothesis": "Preliminary autonomic fatigue hypothesis",
                "error_probability": "LOW",
                "data_gap_analysis": "Need 7-day sleep and evening pulse dynamics",
            },
        }
    )
    m1_payload = m1_out.model_dump()
    m1_payload["agent_role"] = AegisAgentRole.ANAMNESIS_M1.value
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="preparatory_anamnesis_m1",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content=m1_payload,
    )
    for k in SYSTEM_KEYS:
        role = AegisAgentRole.for_system_key(k)
        rep_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.5-flash-lite",
            report_type=role.value,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": role.value,
                "system_key": k,
                "system_view": {"isolated_labs": {}},
                "system_logic": {"system_general_shelf": f"Organ {k} baseline conclusion"},
                "training_sandbox": {"system_training_shelf": f"Organ {k} baseline training log"},
            },
        )
        rep_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-neon",
            report_type=f"system_user_report_{k}",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": f"{k.upper()} Overview",
                "summary": f"Baseline user report for {k}",
                "report_date": "2026-11-01",
                "system_key": k,
                "has_changes": True,
                "entries": [{"date": "2026-11-01", "summary": f"Baseline user report for {k}", "has_changes": True}],
            },
        )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-neon",
        report_type="deputy_chief_physician_internal",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "agent_role": AegisAgentRole.DEPUTY_CHIEF_PHYSICIAN.value,
            "flash_general_shelf": "Deputy baseline synthesis",
            "flash_training_shelf": "Deputy baseline training shelf",
            "draft_user_system_reports": {k: f"Baseline user report for {k}" for k in SYSTEM_KEYS},
        },
    )
    chief_rep = rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="chief_physician_internal",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
            "pro_general_shelf": "Observe sleep schedule, hydration, and resting pulse for 7 days.",
            "pro_training_shelf": "Chief baseline training analysis",
            "vitals_thresholds": {
                "min_pessimum_bpm": 45,
                "max_pessimum_bpm": 115,
                "max_spike_delta_bpm": 25,
                "clinical_rationale": "Standard resting pulse bounds",
            },
            "flash_quality_review": {
                "approved_for_publication": True,
                "rejection_reason": None,
                "corrected_user_system_reports": {},
            },
        },
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Aegis Wellness Roadmap",
            "summary": "Primary consilium baseline roadmap.",
            "report_date": "2026-11-01",
            "highlights": ["Track sleep", "Monitor resting HR"],
            "metrics": {
                "min_pessimum_bpm": 45,
                "max_pessimum_bpm": 115,
                "max_spike_delta_bpm": 25,
            },
        },
    )
    # Seed initial Week 1 plan
    w1_plan = AthenaWeeklyPlanRecord(
        plan_id=f"plan_{cycle_id}_w1",
        cycle_id=cycle_id,
        week_number=1,
        source_strategy_report_id=chief_rep.report_id,
        source_strategy_version=chief_rep.version,
        created_at_utc=t0.isoformat(),
        summary_for_curator="Week 1 baseline sleep and pulse observation.",
        goals=[
            AthenaGoalItem(
                goal_id="goal_1",
                priority=1,
                title="Evening sleep regularity",
                clinical_rationale="Assess sleep hygiene",
                target_clarification="Ask about bedtime and sleep quality",
                sufficiency_criteria="Clear report of sleep hours",
                status=AthenaGoalStatus.ACTIVE,
            )
        ],
    )
    rep_repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=f"sprint_{cycle_id}_w1",
        model="gemini-4-neon",
        report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content=w1_plan.model_dump(),
    )


def _gemini_envelope(text: str) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {"parts": [{"text": text}]},
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 120,
            "candidatesTokenCount": 60,
            "thoughtsTokenCount": 20,
            "totalTokenCount": 200,
        },
    }


def _athena_reply(
    visible_text: str,
    *,
    status: str = "NORMAL",
    red_flags: bool = False,
    summary_for_master: str = "Patient reported stable sleep and morning energy.",
) -> str:
    report_block = json.dumps(
        {
            "status": status,
            "symptoms_mentioned": ["mild_fatigue"] if status != "NORMAL" else [],
            "subjective_wellbeing_score": 8,
            "adherence_to_plan": "HIGH",
            "red_flags": red_flags,
            "summary_for_master": summary_for_master,
        },
        ensure_ascii=False,
    )
    return f"{visible_text}\n\n[CLINICAL_REPORT]\n{report_block}\n[/CLINICAL_REPORT]"


def _make_device_session(patient_id: str) -> DeviceSession:
    eff_scopes = frozenset(
        [
            SCOPE_CHAT_READ,
            SCOPE_CHAT_WRITE,
            SCOPE_CYCLE_READ,
            SCOPE_VITALS_READ,
            SCOPE_VITALS_WRITE,
        ]
    )
    now = datetime.now(timezone.utc)
    return DeviceSession(
        patient_id=patient_id,
        device_id=f"dev_{patient_id}",
        family_id=f"fam_{patient_id}",
        jti=f"jti_{patient_id}",
        scope=" ".join(sorted(eff_scopes)),
        scopes=eff_scopes,
        issued_at=now,
        expires_at=now + timedelta(hours=2),
    )


def _build_multi_task_gateway(captured_weekly_prompts: List[str] | None = None) -> GeminiGateway:
    async def _handler(request: httpx.Request) -> httpx.Response:
        body_str = request.content.decode("utf-8", errors="ignore")
        url_str = str(request.url)

        # 1. Weekly Consilium Deputy (Neon)
        if "gemini-4-neon" in url_str:
            if captured_weekly_prompts is not None:
                captured_weekly_prompts.append(body_str)
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "weekly_deputy_analysis": "7-day diary synthesis across Days 1-7.",
                            "user_system_reports": {
                                k: {"summary": f"Weekly Neon update for {k}", "has_changes": True}
                                for k in SYSTEM_KEYS
                            },
                        }
                    )
                ),
            )

        # 2. Weekly Consilium Chief (Argon)
        if "gemini-4-argon" in url_str:
            if captured_weekly_prompts is not None:
                captured_weekly_prompts.append(body_str)
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "updated_weekly_strategy": "Updated weekly strategy after reviewing all 7 daily journals.",
                            "strategy_status": "updated",
                            "weekly_overall_report": {
                                "title": "Weekly Clinical Summary",
                                "summary": "Chief Physician reviewed all 7 daily journals. Resting pulse and sleep stability improved.",
                                "highlights": ["7 daily journals reviewed", "Stable resting HR"],
                            },
                            "flash_quality_review": {
                                "approved_for_publication": True,
                                "rejection_reason": None,
                                "corrected_user_system_reports": {},
                            },
                            "referral_decision": None,
                        }
                    )
                ),
            )

        # 3. Hydrogen: Weekly Plan vs Daily Journal Assessment vs Weekly Wrap-up vs Conversational Turn
        if "summary_for_curator" in body_str and "target_clarification" in body_str:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "plan_id": "plan_next_week",
                            "cycle_id": "cyc_generated",
                            "week_number": 2,
                            "created_at_utc": "2026-11-08T08:00:00+00:00",
                            "summary_for_curator": "Next week clinical observation plan.",
                            "goals": [
                                {
                                    "goal_id": "goal_1",
                                    "priority": 1,
                                    "title": "Morning recovery and hydration",
                                    "clinical_rationale": "Evaluate autonomic recovery",
                                    "known_facts": [],
                                    "target_clarification": "Ask about morning energy and water intake",
                                    "sufficiency_criteria": "Clear report of morning state",
                                    "status": "active",
                                    "questions_asked_count": 0,
                                }
                            ],
                            "status": "active",
                        }
                    )
                ),
            )

        if "observations" in body_str and "contradictions" in body_str:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "status": "NORMAL",
                            "interpretation": "Daily clinical assessment completed after 24h window.",
                            "observations": ["Stable vitals"],
                            "relevant_changes": [],
                            "contradictions": [],
                            "uncertainties": [],
                            "red_flags": False,
                        }
                    )
                ),
            )

        if "Weekly Summary" in body_str or "concluded" in body_str or '"properties": {"message"' in body_str or '"required": ["message"]' in body_str:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "message": (
                                "Hello! This week of our health observation has concluded. "
                                "The Chief Physician and medical council noted steady sleep and heart rate dynamics. "
                                "Your full weekly report is now available in your Medical Vault (Safe). "
                                "See you in the new weekly chat!"
                            )
                        }
                    )
                ),
            )

        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply("Thank you for sharing your update today. I have noted your observations.")
            ),
        )

    return GeminiGateway(api_key="test_key_c3a", transport=httpx.MockTransport(_handler))


# ==============================================================================
# 1. FULL WEEK 1 -> WEEK 2 -> WEEK 3 AUTOMATED ROLLOVER & DAILY JOURNALS
# ==============================================================================


def test_01_full_week1_to_week2_and_week3_rollover_sequence_and_daily_journals(tmp_path: Path):
    """
    Verifies the canonical sequence across Week 1 -> Week 2 and Week 2 -> Week 3:
    - Day 1..Day 7 Daily Journals close sequentially after each 24h window.
    - Weekly Consilium receives all 7 closed Daily Journals.
    - Attempting archival before wrap-up raises ConsiliumContextMissingError.
    - Final wrap-up message is persisted specifically in old chat (chat_{cycle_id}_w1, then w2).
    - Archival (ARCHIVED_READ_ONLY) occurs strictly AFTER the wrap-up message is recorded.
    - Archived chats reject writes with HTTP 409 while remaining readable via history.
    - New week chat (chat_{cycle_id}_w2, then w3) is created exactly once as ACTIVE.
    """
    db_path = tmp_path / "c3a_test_01.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_c3a_01"
    cycle_id = "cyc_c3a_01"
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = {"now": t0}
    captured_weekly_prompts: List[str] = []
    gw = _build_multi_task_gateway(captured_weekly_prompts)

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id, t0=t0)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            journal_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            auto_svc = ClinicalAutomationService(
                db=db,
                gateway=gw,
                now_provider=lambda: clock["now"],
                enable_daily_journal=True,
                enable_weekly_plan=True,
                enable_automatic_weekly=True,
            )

            # T0: Anchor recorded + HR-03A Stage 1+2 activation + patient dialogue in Week 1
            weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")
            from tests.hr03a_test_helpers import seed_athena_two_stage_activation
            seed_athena_two_stage_activation(db, cycle_id, at_time=t0, commit=True)
            w1_turn = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        event_type="user_message",
                        message="Week 1 Day 1 check-in: slept 7.5 hours, feeling good.",
                        idempotency_key="turn_w1_d1",
                    ),
                )
            )
            assert w1_turn.chat_id == f"chat_{cycle_id}_w1"
            assert w1_turn.sprint_number == 1

            # Verify archival cannot happen before wrap-up message exists
            with pytest.raises(ConsiliumContextMissingError, match="before the weekly wrap-up message is persisted"):
                weekly_svc.complete_weekly_chat_rollover(cycle_id, completed_week_number=1)

            # Advance day by day through Week 1 (Day 1..Day 6 closed sequentially after each 24h window)
            for day_num in range(1, 7):
                clock["now"] = t0 + timedelta(hours=24 * day_num, minutes=5)
                auto_svc.discover_and_enqueue_jobs()
                asyncio.run(auto_svc.process_due_jobs(limit=10))
                closed_days = [
                    d for d, j in journal_svc.get_seven_day_daily_journals(cycle_id, 1) if j is not None
                ]
                assert closed_days == list(range(1, day_num + 1))

            # At T0 + 168h (end of Day 7 / Week 1 boundary):
            # Day 7 journal closes + WEEKLY_CONSILIUM_A -> B -> C run in canonical order
            clock["now"] = t0 + timedelta(hours=168, minutes=5)
            auto_svc.discover_and_enqueue_jobs()
            for _ in range(5):
                asyncio.run(auto_svc.process_due_jobs(limit=10))
                auto_svc.discover_and_enqueue_jobs()

            # 1. All 7 Daily Journals of Week 1 are closed and were passed to Neon & Argon
            w1_journals = [
                d for d, j in journal_svc.get_seven_day_daily_journals(cycle_id, 1) if j is not None
            ]
            assert w1_journals == [1, 2, 3, 4, 5, 6, 7]
            assert len(captured_weekly_prompts) >= 2
            for day_num in range(1, 8):
                assert f"--- DAY {day_num} ---" in captured_weekly_prompts[0]
                assert f"--- DAY {day_num} ---" in captured_weekly_prompts[1]

            # 2. Wrap-up message is recorded specifically in old chat (chat_{cycle_id}_w1)
            w1_history = weekly_svc.get_athena_chat_history(cycle_id, chat_id=f"chat_{cycle_id}_w1")
            w1_wrapups = [m for m in w1_history if m.get("event_type") == "weekly_wrapup"]
            assert len(w1_wrapups) == 1
            assert w1_wrapups[0]["chat_id"] == f"chat_{cycle_id}_w1"
            assert w1_wrapups[0]["week_number"] == 1
            assert "Medical Vault" in w1_wrapups[0]["text"]

            # 3. chat_{cycle_id}_w1 is ARCHIVED_READ_ONLY and chat_{cycle_id}_w2 is created once as ACTIVE
            threads_after_w1 = weekly_svc.get_chat_threads(cycle_id)
            w1_threads = [t for t in threads_after_w1 if t.chat_id == f"chat_{cycle_id}_w1"]
            w2_threads = [t for t in threads_after_w1 if t.chat_id == f"chat_{cycle_id}_w2"]
            assert len(w1_threads) == 1
            assert len(w2_threads) == 1
            assert w1_threads[0].status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
            assert w1_threads[0].archived_at_utc is not None
            assert w2_threads[0].status == AthenaChatThreadStatus.ACTIVE

            rollover_state_w2 = weekly_svc.get_weekly_rollover_state(cycle_id, as_of=clock["now"])
            assert rollover_state_w2["weekly_rollover_pending"] is False
            assert rollover_state_w2["active_weekly_chat_id"] == f"chat_{cycle_id}_w2"
            assert rollover_state_w2["active_weekly_week_number"] == 2

            # 4. Writing to archived chat_{cycle_id}_w1 is rejected with AthenaChatArchivedError
            with pytest.raises(AthenaChatArchivedError):
                asyncio.run(
                    chat_svc.handle_turn(
                        patient_id=patient_id,
                        request=AthenaChatRequest(
                            event_type="user_message",
                            message="Attempt to write into archived Week 1 chat.",
                            chat_id=f"chat_{cycle_id}_w1",
                            idempotency_key="illegal_write_w1",
                        ),
                    )
                )

            # 5. New Week 2 message routes cleanly to chat_{cycle_id}_w2
            w2_turn = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        event_type="user_message",
                        message="Hello Athena in Week 2!",
                        idempotency_key="turn_w2_d1",
                    ),
                )
            )
            assert w2_turn.chat_id == f"chat_{cycle_id}_w2"
            assert w2_turn.sprint_number == 2

            # 6. Now advance through Week 2 (Day 1..Day 7) -> Week 3 rollover
            for day_num in range(1, 7):
                clock["now"] = t0 + timedelta(hours=168 + 24 * day_num, minutes=5)
                auto_svc.discover_and_enqueue_jobs()
                asyncio.run(auto_svc.process_due_jobs(limit=10))
                closed_w2 = [
                    d for d, j in journal_svc.get_seven_day_daily_journals(cycle_id, 2) if j is not None
                ]
                assert closed_w2 == list(range(1, day_num + 1))

            clock["now"] = t0 + timedelta(hours=336, minutes=5)
            auto_svc.discover_and_enqueue_jobs()
            for _ in range(5):
                asyncio.run(auto_svc.process_due_jobs(limit=10))
                auto_svc.discover_and_enqueue_jobs()

            # Verify Week 2 -> Week 3 rollover completed
            w2_journals = [
                d for d, j in journal_svc.get_seven_day_daily_journals(cycle_id, 2) if j is not None
            ]
            assert w2_journals == [1, 2, 3, 4, 5, 6, 7]

            w2_history = weekly_svc.get_athena_chat_history(cycle_id, chat_id=f"chat_{cycle_id}_w2")
            w2_wrapups = [m for m in w2_history if m.get("event_type") == "weekly_wrapup"]
            assert len(w2_wrapups) == 1
            assert w2_wrapups[0]["chat_id"] == f"chat_{cycle_id}_w2"

            threads_after_w2 = weekly_svc.get_chat_threads(cycle_id)
            by_id = {t.chat_id: t for t in threads_after_w2}
            assert by_id[f"chat_{cycle_id}_w1"].status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
            assert by_id[f"chat_{cycle_id}_w2"].status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
            assert by_id[f"chat_{cycle_id}_w3"].status == AthenaChatThreadStatus.ACTIVE

            rollover_state_w3 = weekly_svc.get_weekly_rollover_state(cycle_id, as_of=clock["now"])
            assert rollover_state_w3["weekly_rollover_pending"] is False
            assert rollover_state_w3["active_weekly_chat_id"] == f"chat_{cycle_id}_w3"
            assert rollover_state_w3["active_weekly_week_number"] == 3

            # Old messages in Week 1 and Week 2 remain intact and readable
            h1 = chat_svc.get_sanitized_history(patient_id=patient_id, chat_id=f"chat_{cycle_id}_w1")
            h2 = chat_svc.get_sanitized_history(patient_id=patient_id, chat_id=f"chat_{cycle_id}_w2")
            assert h1.thread_status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY.value
            assert len(h1.messages) >= 3
            assert any("Week 1 Day 1 check-in" in m.text for m in h1.messages)
            assert any("Medical Vault" in m.text for m in h1.messages)
            assert h2.thread_status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY.value
            assert len(h2.messages) >= 3
            assert any("Hello Athena in Week 2!" in m.text for m in h2.messages)
            assert any("Medical Vault" in m.text for m in h2.messages)
    finally:
        engine.dispose()


# ==============================================================================
# 2. INTERRUPTION RECOVERY, IDEMPOTENCY & CONCURRENT ROLLOVER COMPLETION
# ==============================================================================


def test_02_rollover_interruption_recovery_idempotency_and_concurrency(tmp_path: Path):
    """
    Verifies recovery from mid-rollover crashes/interruptions and concurrent calls:
    - Interruption A: Wrap-up message persisted in chat_{cycle_id}_w1, but w1 is still ACTIVE
      and w2 is not created ("awaiting_thread_archival").
    - Interruption B: Wrap-up message persisted and w1 archived (ARCHIVED_READ_ONLY),
      but w2 creation was interrupted ("awaiting_next_thread_creation").
    - Recovery completes the transition without duplicate wrap-ups or duplicate w2 threads.
    - Concurrent send_weekly_wrapup_message / complete_weekly_chat_rollover calls are idempotent.
    """
    db_path = tmp_path / "c3a_test_02.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_c3a_02"
    cycle_id = "cyc_c3a_02"
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = {"now": t0 + timedelta(hours=168, minutes=10)}
    gw = _build_multi_task_gateway()

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id, t0=t0)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            journal_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=lambda: clock["now"])

            weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")
            for day_num in range(1, 8):
                asyncio.run(
                    journal_svc.close_daily_journal(
                        cycle_id=cycle_id,
                        calendar_week=1,
                        calendar_day=day_num,
                        as_of=t0 + timedelta(hours=24 * day_num + 1),
                    )
                )
            asyncio.run(
                weekly_svc.run_weekly_consilium(
                    cycle_id=cycle_id,
                    sprint_id=f"sprint_{cycle_id}_w1",
                    report_date="2026-11-08",
                )
            )
            asyncio.run(plan_svc.create_or_get_weekly_plan(cycle_id=cycle_id, week_number=2))

            # Simulate Interruption A: wrap-up saved to chat_{cycle_id}_w1, but archival & w2 creation did not run
            weekly_svc.save_athena_chat_message(
                cycle_id=cycle_id,
                sender="curator",
                text="Week 1 wrap-up summary before simulated interruption.",
                sprint_id=f"sprint_{cycle_id}_w1",
                timestamp=clock["now"].isoformat(),
                message_id="msg_wrapup_w1_interrupted",
                chat_id=f"chat_{cycle_id}_w1",
                chat_type="weekly",
                week_number=1,
                calendar_day=7,
                event_type="weekly_wrapup",
                commit=True,
            )

            state_interrupted_a = weekly_svc.get_weekly_rollover_state(cycle_id, as_of=clock["now"])
            assert state_interrupted_a["weekly_rollover_pending"] is True
            assert state_interrupted_a["weekly_rollover_status"] == "awaiting_thread_archival"

            # Reconcile/recover Interruption A
            recovered_a = weekly_svc.reconcile_weekly_chat_rollover(cycle_id, commit=True)
            assert recovered_a == [1]
            threads_a = {t.chat_id: t for t in weekly_svc.get_chat_threads(cycle_id)}
            assert threads_a[f"chat_{cycle_id}_w1"].status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
            assert threads_a[f"chat_{cycle_id}_w2"].status == AthenaChatThreadStatus.ACTIVE

            # Simulate Interruption B: w1 is ARCHIVED_READ_ONLY, but w2 thread row was lost/not created
            db.execute(
                sql_text("DELETE FROM model_reports WHERE cycle_id = :cid AND report_type = 'athena_chat_threads'"),
                {"cid": cycle_id},
            )
            db.commit()
            # Recreate only w1 as ARCHIVED_READ_ONLY
            weekly_svc.ensure_weekly_chat_thread(cycle_id, 1, commit=True)
            weekly_svc.archive_chat_thread(cycle_id, f"chat_{cycle_id}_w1", commit=True)

            state_interrupted_b = weekly_svc.get_weekly_rollover_state(cycle_id, as_of=clock["now"])
            assert state_interrupted_b["weekly_rollover_pending"] is True
            assert state_interrupted_b["weekly_rollover_status"] == "awaiting_next_thread_creation"

            # Trigger patient turn in Week 2 -> automatically reconciles Interruption B and routes to w2!
            turn_w2 = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        event_type="user_message",
                        message="Patient turn right after interruption B recovery.",
                        idempotency_key="turn_after_interruption_b",
                    ),
                )
            )
            assert turn_w2.chat_id == f"chat_{cycle_id}_w2"
            assert turn_w2.sprint_number == 2

            # Concurrent / repeated calls to send_weekly_wrapup_message and complete_weekly_chat_rollover
            async def _concurrent_wrapups():
                r1, r2 = await asyncio.gather(
                    chat_svc.send_weekly_wrapup_message(
                        cycle_id=cycle_id,
                        sprint_number=1,
                        idempotency_key=f"athena_weekly_wrapup_{cycle_id}_w1",
                    ),
                    chat_svc.send_weekly_wrapup_message(
                        cycle_id=cycle_id,
                        sprint_number=1,
                        idempotency_key=f"athena_weekly_wrapup_{cycle_id}_w1",
                    ),
                )
                return r1, r2

            r1, r2 = asyncio.run(_concurrent_wrapups())
            assert r1.message_id == r2.message_id

            threads = weekly_svc.get_chat_threads(cycle_id)
            assert len([t for t in threads if t.chat_id == f"chat_{cycle_id}_w1"]) == 1
            assert len([t for t in threads if t.chat_id == f"chat_{cycle_id}_w2"]) == 1
    finally:
        engine.dispose()


# ==============================================================================
# 3. DELAYED ROLLOVER & IN-PROGRESS CONSILIUM WAITING STATE (HTTP 409)
# ==============================================================================


def test_03_delayed_rollover_and_in_progress_consilium_waiting_state(tmp_path: Path):
    """
    Verifies safe server waiting state (HTTP 409 athena_weekly_rollover_pending) when:
    - Weekly Consilium is currently in progress (lock_weekly lease active).
    - Week 2 has arrived by T0 (>168h), but WEEKLY_CONSILIUM_A / B / C has not completed yet.
    - Patient messages during this boundary window are NOT written to the wrong week (w1)
      and NOT lost; once rollover completes, the patient message succeeds in w2.
    """
    db_path = tmp_path / "c3a_test_03.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_c3a_03"
    cycle_id = "cyc_c3a_03"
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = {"now": t0 + timedelta(hours=169)}
    gw = _build_multi_task_gateway()

    def _override_get_db():
        with SessionFactory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[chat_get_gateway] = lambda: gw
    app.dependency_overrides[chat_get_now_provider] = lambda: (lambda: clock["now"])
    app.dependency_overrides[require_device_session] = lambda: _make_device_session(patient_id)
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id, t0=t0)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            journal_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            auto_svc = ClinicalAutomationService(
                db=db,
                gateway=gw,
                now_provider=lambda: clock["now"],
                enable_daily_journal=True,
                enable_weekly_plan=True,
                enable_automatic_weekly=True,
            )

            weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")
            weekly_svc.ensure_weekly_chat_thread(cycle_id, 1, created_at_utc=t0.isoformat(), commit=True)

            # Enqueue WEEKLY_CONSILIUM_A for Week 1 (due at T0 + 168h, not yet executed)
            auto_svc.enqueue_weekly_consilium_a(
                cycle_id=cycle_id,
                patient_id=patient_id,
                sprint_number=1,
                available_at_utc=t0 + timedelta(hours=168),
            )

            # Case 3a: Active lock_weekly lease -> status is "weekly_consilium_in_progress"
            lease_owner_id = weekly_svc._acquire_cross_process_lease(
                cycle_id,
                f"sprint_{cycle_id}_w1",
            )
            assert lease_owner_id is not None

        client = TestClient(app)
        threads_resp = client.get("/api/v1/client/chat/athena/threads")
        assert threads_resp.status_code == 200
        t_data = threads_resp.json()
        assert t_data["weekly_rollover_pending"] is True
        assert t_data["weekly_rollover_status"] == "weekly_consilium_in_progress"
        assert t_data["rollover_from_week"] == 1
        assert t_data["rollover_to_week"] == 2

        # Patient sends regular message while Weekly Consilium is running -> HTTP 409 athena_weekly_rollover_pending
        turn_conflict = client.post(
            "/api/v1/client/chat/athena",
            json={
                "event_type": "user_message",
                "message": "Patient message at the exact moment of weekly transition.",
                "idempotency_key": "turn_during_rollover",
            },
        )
        assert turn_conflict.status_code == 409
        c_detail = turn_conflict.json()["detail"]
        assert c_detail["code"] == "athena_weekly_rollover_pending"
        assert c_detail["weekly_rollover_pending"] is True
        assert c_detail["weekly_rollover_status"] == "weekly_consilium_in_progress"
        assert turn_conflict.headers.get("Retry-After") is not None

        # Release lock_weekly lease -> status transitions to "awaiting_weekly_consilium_a"
        with SessionFactory() as db:
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            weekly_svc._release_cross_process_lease_safe(cycle_id, lease_owner_id)

        threads_resp_2 = client.get("/api/v1/client/chat/athena/threads")
        assert threads_resp_2.status_code == 200
        assert threads_resp_2.json()["weekly_rollover_pending"] is True
        assert threads_resp_2.json()["weekly_rollover_status"] in (
            "weekly_consilium_in_progress",
            "awaiting_weekly_consilium_a",
        )

        # Now complete the weekly automation jobs (A -> B -> C)
        with SessionFactory() as db:
            auto_svc = ClinicalAutomationService(
                db=db,
                gateway=gw,
                now_provider=lambda: clock["now"],
                enable_daily_journal=True,
                enable_weekly_plan=True,
                enable_automatic_weekly=True,
            )
            for _ in range(5):
                asyncio.run(auto_svc.process_due_jobs(limit=10))
                auto_svc.discover_and_enqueue_jobs()

        # Verify rollover is no longer pending and active_weekly_chat_id is chat_{cycle_id}_w2
        threads_resp_3 = client.get("/api/v1/client/chat/athena/threads")
        assert threads_resp_3.status_code == 200
        t_data_3 = threads_resp_3.json()
        assert t_data_3["weekly_rollover_pending"] is False
        assert t_data_3["active_weekly_chat_id"] == f"chat_{cycle_id}_w2"
        assert t_data_3["active_weekly_week_number"] == 2

        # Retry the exact same patient message -> now succeeds and is routed to chat_{cycle_id}_w2!
        turn_ok = client.post(
            "/api/v1/client/chat/athena",
            json={
                "event_type": "user_message",
                "message": "Patient message at the exact moment of weekly transition.",
                "idempotency_key": "turn_during_rollover",
            },
        )
        assert turn_ok.status_code == 200
        ok_data = turn_ok.json()
        assert ok_data["chat_id"] == f"chat_{cycle_id}_w2"
        assert ok_data["chat_type"] == "weekly"
        assert ok_data["sprint_number"] == 2
    finally:
        app.dependency_overrides.clear()
        reset_encryption_service_cache()
        engine.dispose()


# ==============================================================================
# 4. EMERGENCY CHAT INDEPENDENCE ACROSS WEEK BOUNDARY
# ==============================================================================


def test_04_emergency_chat_independence_across_week_boundary(tmp_path: Path):
    """
    Verifies that an active Emergency Chat (chat_{cycle_id}_emg_{episode_id}):
    - Is NEVER blocked by weekly_rollover_pending when Week 1 transitions to Week 2.
    - Does NOT close when Week 1 ends and chat_{cycle_id}_w1 is archived.
    - Preserves one episode_id, one emergency_chat_id, and touched_weeks=[1, 2].
    - Appears in both Week 1 and Week 2 Emergency subsections of the Hierarchical Athena Dossier.
    """
    db_path = tmp_path / "c3a_test_04.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_c3a_04"
    cycle_id = "cyc_c3a_04"
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = {"now": t0 + timedelta(days=6, hours=12)}  # Week 1 Day 7
    gw = _build_multi_task_gateway()

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id, t0=t0)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            auto_svc = ClinicalAutomationService(
                db=db,
                gateway=gw,
                now_provider=lambda: clock["now"],
                enable_daily_journal=True,
                enable_weekly_plan=True,
                enable_automatic_weekly=True,
            )
            rep_repo = ModelReportRepository(db)

            weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")
            weekly_svc.ensure_weekly_chat_thread(cycle_id, 1, created_at_utc=t0.isoformat(), commit=True)

            # Start an active Mode 2 Emergency Episode in Week 1 Day 7
            episode_id = f"m2_{cycle_id}_crossweek"
            emg_chat_id = weekly_svc.build_emergency_chat_id(cycle_id, episode_id)
            ep_record = Mode2EpisodeRecord(
                episode_id=episode_id,
                cycle_id=cycle_id,
                patient_id=patient_id,
                sprint_id=f"sprint_{cycle_id}_w1",
                emergency_chat_id=emg_chat_id,
                calendar_week=1,
                calendar_day=7,
                touched_weeks=[1],
                status=Mode2EpisodeStatus.ACTIVE,
                started_at_utc=clock["now"].isoformat(),
                baseline_pulse=68,
                trigger_pulse=136,
                trigger_reason="Pessimum threshold breach",
                min_pulse=128,
                max_pulse=136,
                latest_pulse=132,
            )
            rep_repo.create_next_version(
                cycle_id=cycle_id,
                sprint_id=f"sprint_{cycle_id}_w1",
                model="gemini-4-hydrogen",
                report_type=ATHENA_MODE2_EPISODE_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=ep_record.model_dump(),
            )
            weekly_svc.ensure_emergency_chat_thread(
                cycle_id,
                episode_id=episode_id,
                week_number=1,
                created_at_utc=clock["now"].isoformat(),
                commit=True,
            )

            # Move clock past T0 + 168h while weekly rollover is pending (awaiting_weekly_consilium_a)
            clock["now"] = t0 + timedelta(hours=168, minutes=15)
            auto_svc.enqueue_weekly_consilium_a(
                cycle_id=cycle_id,
                patient_id=patient_id,
                sprint_number=1,
                available_at_utc=t0 + timedelta(hours=168),
            )
            rollover_state = weekly_svc.get_weekly_rollover_state(cycle_id, as_of=clock["now"])
            assert rollover_state["weekly_rollover_pending"] is True

            # Emergency interaction during pending weekly rollover MUST NOT be blocked!
            emg_turn_during_rollover = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        event_type="user_message",
                        message="My heart rate is still elevated at 128 bpm, resting quietly now.",
                        idempotency_key="emg_turn_during_rollover",
                    ),
                )
            )
            assert emg_turn_during_rollover.chat_id == emg_chat_id
            assert emg_turn_during_rollover.chat_type == "emergency"

            # Now complete the Week 1 -> Week 2 rollover (Steps A -> B -> C)
            for _ in range(5):
                asyncio.run(auto_svc.process_due_jobs(limit=10))
                auto_svc.discover_and_enqueue_jobs()

            # Verify Week 1 chat is ARCHIVED_READ_ONLY, Week 2 chat is ACTIVE,
            # AND the Emergency Chat is STILL ACTIVE with the same episode_id & emergency_chat_id!
            threads = {t.chat_id: t for t in weekly_svc.get_chat_threads(cycle_id)}
            assert threads[f"chat_{cycle_id}_w1"].status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
            assert threads[f"chat_{cycle_id}_w2"].status == AthenaChatThreadStatus.ACTIVE
            assert threads[emg_chat_id].status == AthenaChatThreadStatus.ACTIVE
            assert threads[emg_chat_id].episode_id == episode_id

            # Verify Mode 2 Episode record now tracks touched_weeks == [1, 2]
            ep_reps = rep_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=ATHENA_MODE2_EPISODE_REPORT_TYPE,
            )
            assert len(ep_reps) > 0
            latest_ep_rep = ep_reps[0]
            assert latest_ep_rep.content["episode_id"] == episode_id
            assert latest_ep_rep.content["emergency_chat_id"] == emg_chat_id
            assert latest_ep_rep.content["touched_weeks"] == [1, 2]

            # Verify Hierarchical Athena Dossier links this emergency episode in both Week 1 and Week 2
            tree = weekly_svc.build_athena_hierarchy_tree(cycle_id)
            w1_node = next(w for w in tree.weeks if w.week_number == 1)
            w2_node = next(w for w in tree.weeks if w.week_number == 2)
            w1_emg = [
                r for r in w1_node.categories[AthenaHierarchyCategory.EMERGENCY.value].records
                if r.record_kind in ("mode2_episode", "mode2_episode_cross_week_ref")
            ]
            w2_emg = [
                r for r in w2_node.categories[AthenaHierarchyCategory.EMERGENCY.value].records
                if r.record_kind in ("mode2_episode", "mode2_episode_cross_week_ref")
            ]
            assert len(w1_emg) == 1
            assert len(w2_emg) == 1
            assert w1_emg[0].episode_id == episode_id
            assert w1_emg[0].is_cross_week_reference is False
            assert w2_emg[0].episode_id == episode_id
            assert w2_emg[0].is_cross_week_reference is True
    finally:
        engine.dispose()


# ==============================================================================
# 5. CLIENT CONTRACTS & AES-256-GCM DATA PROTECTION / AUDIT TRAIL ENCRYPTION
# ==============================================================================


def test_05_client_contracts_and_encryption_audit_trail_integrity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """
    Verifies:
    - Client contract endpoints (/api/v1/client/chat/athena/threads, /api/v1/client/chat/athena/history)
      return full thread list, statuses, active_weekly_chat_id, active_weekly_week_number,
      and selected chat history.
    - Effective settings AEGIS_REQUIRE_DATA_ENCRYPTION=True, AEGIS_ALLOW_PLAINTEXT_LEGACY_READ=False,
      and enable_clinical_audit=True encrypt both SQLite records and AuditTrailService JSON files on disk.
    """
    audit_dir = tmp_path / "encrypted_audit_c3a"
    k1 = base64.b64encode(os.urandom(32)).decode("ascii")
    h1 = base64.b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setattr(settings, "data_encryption_keys", json.dumps({"k1": k1}))
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    monkeypatch.setattr(settings, "blind_index_keys", json.dumps({"h1": h1}))
    monkeypatch.setattr(settings, "active_blind_index_kid", "h1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    monkeypatch.setattr(settings, "enable_clinical_audit", True)
    monkeypatch.setattr(settings, "audit_storage_dir", str(audit_dir))
    reset_encryption_service_cache()
    register_orm_encryption()

    db_path = tmp_path / "c3a_test_05.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_c3a_05"
    cycle_id = "cyc_c3a_05"
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = {"now": t0}
    gw = _build_multi_task_gateway()
    gw.audit_service = AuditTrailService(storage_dir=str(audit_dir), enabled=True)

    def _override_get_db():
        with SessionFactory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[chat_get_gateway] = lambda: gw
    app.dependency_overrides[chat_get_now_provider] = lambda: (lambda: clock["now"])
    app.dependency_overrides[require_device_session] = lambda: _make_device_session(patient_id)
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id, t0=t0)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            journal_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            auto_svc = ClinicalAutomationService(
                db=db,
                gateway=gw,
                now_provider=lambda: clock["now"],
                enable_daily_journal=True,
                enable_weekly_plan=True,
                enable_automatic_weekly=True,
            )

            weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")

        client = TestClient(app)
        # Week 1 turn via client HTTP endpoint
        r_turn_w1 = client.post(
            "/api/v1/client/chat/athena",
            json={
                "event_type": "user_message",
                "message": "CONFIDENTIAL_C3A_W1_PATIENT_NOTE: resting pulse 64 bpm.",
                "idempotency_key": "c3a_enc_w1",
            },
        )
        assert r_turn_w1.status_code == 200
        assert r_turn_w1.json()["chat_id"] == f"chat_{cycle_id}_w1"

        # Close 7 daily journals and execute Week 1 -> Week 2 rollover
        with SessionFactory() as db:
            journal_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            auto_svc = ClinicalAutomationService(
                db=db,
                gateway=gw,
                now_provider=lambda: clock["now"],
                enable_daily_journal=True,
                enable_weekly_plan=True,
                enable_automatic_weekly=True,
            )
            for day_num in range(1, 8):
                clock["now"] = t0 + timedelta(hours=24 * day_num, minutes=5)
                asyncio.run(
                    journal_svc.close_daily_journal(
                        cycle_id=cycle_id,
                        calendar_week=1,
                        calendar_day=day_num,
                        as_of=clock["now"],
                    )
                )
            clock["now"] = t0 + timedelta(hours=168, minutes=10)
            auto_svc.discover_and_enqueue_jobs()
            for _ in range(5):
                asyncio.run(auto_svc.process_due_jobs(limit=10))
                auto_svc.discover_and_enqueue_jobs()

        # Week 2 turn via client HTTP endpoint
        r_turn_w2 = client.post(
            "/api/v1/client/chat/athena",
            json={
                "event_type": "user_message",
                "message": "CONFIDENTIAL_C3A_W2_PATIENT_NOTE: sleeping well in Week 2.",
                "idempotency_key": "c3a_enc_w2",
            },
        )
        assert r_turn_w2.status_code == 200
        assert r_turn_w2.json()["chat_id"] == f"chat_{cycle_id}_w2"

        # 1. Verify GET /api/v1/client/chat/athena/threads
        r_threads = client.get("/api/v1/client/chat/athena/threads")
        assert r_threads.status_code == 200
        threads_payload = r_threads.json()
        assert threads_payload["active_weekly_chat_id"] == f"chat_{cycle_id}_w2"
        assert threads_payload["active_weekly_week_number"] == 2
        assert threads_payload["weekly_rollover_pending"] is False
        thread_map = {t["chat_id"]: t for t in threads_payload["threads"]}
        assert thread_map[f"chat_{cycle_id}_w1"]["status"] == AthenaChatThreadStatus.ARCHIVED_READ_ONLY.value
        assert thread_map[f"chat_{cycle_id}_w2"]["status"] == AthenaChatThreadStatus.ACTIVE.value

        # 2. Verify GET /api/v1/client/chat/athena/history (default & explicit chat_id)
        r_hist_default = client.get("/api/v1/client/chat/athena/history")
        assert r_hist_default.status_code == 200
        hist_default = r_hist_default.json()
        assert hist_default["chat_id"] == f"chat_{cycle_id}_w2"
        assert hist_default["thread_status"] == AthenaChatThreadStatus.ACTIVE.value
        assert hist_default["active_weekly_chat_id"] == f"chat_{cycle_id}_w2"

        r_hist_w1 = client.get(f"/api/v1/client/chat/athena/history?chat_id=chat_{cycle_id}_w1")
        assert r_hist_w1.status_code == 200
        hist_w1 = r_hist_w1.json()
        assert hist_w1["chat_id"] == f"chat_{cycle_id}_w1"
        assert hist_w1["thread_status"] == AthenaChatThreadStatus.ARCHIVED_READ_ONLY.value
        assert any("CONFIDENTIAL_C3A_W1_PATIENT_NOTE" in m["text"] for m in hist_w1["messages"])
        assert not any("CONFIDENTIAL_C3A_W2_PATIENT_NOTE" in m["text"] for m in hist_w1["messages"])

        r_hist_w2 = client.get(f"/api/v1/client/chat/athena/history?chat_id=chat_{cycle_id}_w2")
        assert r_hist_w2.status_code == 200
        hist_w2 = r_hist_w2.json()
        assert hist_w2["chat_id"] == f"chat_{cycle_id}_w2"
        assert hist_w2["thread_status"] == AthenaChatThreadStatus.ACTIVE.value
        assert any("CONFIDENTIAL_C3A_W2_PATIENT_NOTE" in m["text"] for m in hist_w2["messages"])

        # 3. Verify physical SQLite storage and on-disk AuditTrailService files are AES-256-GCM encrypted
        with SessionFactory() as db:
            raw_rows = db.execute(
                sql_text(
                    "SELECT content FROM model_reports WHERE cycle_id = :cid "
                    "AND model != 'aegis-automation-scheduler' "
                    "AND report_type NOT LIKE '%_lock%'"
                ),
                {"cid": cycle_id},
            ).fetchall()
            assert len(raw_rows) > 0
            for (raw_val,) in raw_rows:
                raw_str = raw_val if isinstance(raw_val, str) else json.dumps(raw_val)
                parsed_raw = json.loads(raw_str) if isinstance(raw_val, str) else raw_val
                assert ENVELOPE_MARKER_KEY in raw_str
                assert is_encrypted_envelope(parsed_raw)
                assert "CONFIDENTIAL_C3A_W1_PATIENT_NOTE" not in raw_str
                assert "CONFIDENTIAL_C3A_W2_PATIENT_NOTE" not in raw_str

        audit_files = list(audit_dir.rglob("*.json"))
        assert len(audit_files) >= 2
        for af in audit_files:
            raw_text = af.read_text(encoding="utf-8").strip()
            parsed_af = json.loads(raw_text)
            assert ENVELOPE_MARKER_KEY in raw_text
            assert is_encrypted_envelope(parsed_af)
            assert "CONFIDENTIAL_C3A_W1_PATIENT_NOTE" not in raw_text
            assert "CONFIDENTIAL_C3A_W2_PATIENT_NOTE" not in raw_text
    finally:
        app.dependency_overrides.clear()
        reset_encryption_service_cache()
        engine.dispose()
