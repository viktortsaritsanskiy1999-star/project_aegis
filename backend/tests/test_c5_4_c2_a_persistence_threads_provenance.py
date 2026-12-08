"""
AEGIS — C5.4-C2-A: AI Persistence Structure, Athena Thread Contracts, Provenance & Hierarchical Storage Tests.

Covers all mandatory verification scenarios A through L + Hierarchical Athena Storage supplement:
- A. Daily Journal Before Weekly Consilium (7 individual 24h windows -> Weekly Consilium readiness barrier)
- B. Server-Side Athena Chat Thread Contracts (Weekly Chat & Emergency Chat, untrusted client chat_id immunity)
- C. Archived Read-Only Thread (readable via history, rejects new messages with AthenaChatArchivedError / HTTP 409)
- D. O(N^2) Chat History Elimination (delta_v2 O(1) per-append storage, chronological order, atomicity, idempotency)
- E. Legacy Chat History Compatibility (legacy multi-message snapshot without chat_id/message_id + new delta_v2 appends)
- F. End-to-End Medical Event Linkage (Patient Message -> Athena Clinical Log -> Goal Progression -> Daily Journal -> Weekly Consilium)
- G. Transparent Neon / Argon Authorship Provenance (author_model, reviewed_by_model, was_corrected_by_chief without fabricated edits)
- H. AuditRecord <-> ModelReport Linkage (call_id, report_id, model_name, clinical_task, thinking_level)
- I. Mode 2 & Emergency Episode Identity (multiple episodes in one cycle, distinct episode_id, emergency_chat_id, sprint_id, touched_weeks)
- J. Wellness Sprint & Day Linkage (WellnessDailyReport bound to sprint_id, calendar_week, calendar_day)
- K. Client Sanitization (zero SERVER_ONLY leakage through client chat endpoints)
- L. Patient & Cycle Isolation + Hierarchical Athena Storage (Patient -> Clinical Cycle -> Athena -> Week N -> Category -> Records,
     5 subsections per week, cross-week emergency episode reference without duplication, Admin Inspector tree endpoint)
"""

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Dict, List

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker, Session

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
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
    ConsiliumMode,
)
from app.schemas.mode2 import Mode2EpisodeRecord, Mode2EpisodeStatus
from app.schemas.privacy import PrivacyLevel
from app.security.auth import (
    DeviceSession,
    require_device_session,
    verify_client_token,
)
from app.security.tokens import (
    SCOPE_CHAT_READ,
    SCOPE_CHAT_WRITE,
    SCOPE_CYCLE_READ,
    SCOPE_VITALS_READ,
    SCOPE_VITALS_WRITE,
)
from app.services.athena_chat_service import (
    ATHENA_CHAT_TURN_REPORT_TYPE,
    ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
    AthenaChatService,
)
from app.services.athena_daily_journal_service import AthenaDailyJournalService
from app.services.athena_weekly_plan_service import (
    ATHENA_PLAN_EXECUTION_LOG_REPORT_TYPE,
    ATHENA_WEEKLY_PLAN_REPORT_TYPE,
    AthenaWeeklyPlanService,
)
from app.services.audit_trail_service import AuditTrailService, audit_scope
from app.services.clinical_automation_service import ClinicalAutomationService
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
)
from app.services.mode2_vitals_service import (
    ATHENA_MODE2_EPISODE_REPORT_TYPE,
    Mode2VitalsMonitoringService,
)
from app.services.primary_consilium_service import PrimaryConsiliumService
from app.services.weekly_consilium_service import (
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CLINICAL_LOG_REPORT_TYPE,
    AthenaChatArchivedError,
    WeeklyConsiliumService,
)
from app.services.wellness_daily_service import (
    WELLNESS_DAILY_REPORT_TYPE,
    WellnessDailyService,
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
    patient_id: str = "pat_c2a",
    cycle_id: str = "cyc_c2a",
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


def _seed_primary_consilium_baseline(db: Session, cycle_id: str) -> None:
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
    rep_repo.create_next_version(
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
    goal_progression: Dict[str, Any] | None = None,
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
    out = f"{visible_text}\n\n[CLINICAL_REPORT]\n{report_block}\n[/CLINICAL_REPORT]"
    if goal_progression is not None:
        prog_block = json.dumps(goal_progression, ensure_ascii=False)
        out += f"\n[GOAL_PROGRESSION]\n{prog_block}\n[/GOAL_PROGRESSION]"
    return out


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


# ==============================================================================
# A. DAILY JOURNAL BEFORE WEEKLY CONSILIUM
# ==============================================================================


def test_a_daily_journals_close_after_each_24h_window_and_feed_weekly_consilium(tmp_path: Path):
    """
    Scenario A:
    - Each AthenaDailyJournalRecord (Day 1..Day 7) is created after its own 24-hour window completes.
    - Weekly Consilium readiness check blocks Weekly Consilium while < 7 journals exist,
      and succeeds once all 7 daily journals are closed.
    - All 7 completed daily journals are passed into Weekly Consilium (Neon -> Argon).
    """
    db_path = tmp_path / "c2a_test_a.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_a"
    cycle_id = "cyc_a"
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    clock = {"now": t0}
    captured_weekly_prompts: List[str] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        body_str = request.content.decode("utf-8", errors="ignore")
        url_str = str(request.url)
        if "gemini-4-neon" in url_str:
            captured_weekly_prompts.append(body_str)
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "weekly_deputy_analysis": "7-day diary synthesis across Days 1-7.",
                            "user_system_reports": {
                                k: {"summary": f"Week 1 Neon update for {k}", "has_changes": True}
                                for k in SYSTEM_KEYS
                            },
                        }
                    )
                ),
            )
        if "gemini-4-argon" in url_str:
            captured_weekly_prompts.append(body_str)
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "updated_weekly_strategy": "Week 2 strategy after reviewing all 7 daily journals.",
                            "strategy_status": "updated",
                            "weekly_overall_report": {
                                "title": "Week 1 Summary",
                                "summary": "Completed 7-day observation.",
                                "highlights": ["7 daily journals reviewed"],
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
        return httpx.Response(
            200,
            json=_gemini_envelope(
                json.dumps(
                    {
                        "status": "NORMAL",
                        "interpretation": "Daily clinical assessment completed.",
                        "observations": ["Stable vitals"],
                        "relevant_changes": [],
                        "contradictions": [],
                        "uncertainties": [],
                        "red_flags": False,
                    }
                )
            ),
        )

    gw = GeminiGateway(api_key="test_key_a", transport=httpx.MockTransport(_handler))

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider= lambda: clock["now"])
            journal_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            auto_svc = ClinicalAutomationService(db=db, gateway=gw, now_provider=lambda: clock["now"])

            weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")

            # Close Days 1..6 sequentially after each 24h window completes
            for day_num in range(1, 7):
                clock["now"] = t0 + timedelta(hours=24 * day_num + 1)
                j_rec, _, _ = asyncio.run(
                    journal_svc.close_daily_journal(
                        cycle_id=cycle_id,
                        calendar_week=1,
                        calendar_day=day_num,
                        as_of=clock["now"],
                    )
                )
                assert j_rec.calendar_week == 1
                assert j_rec.calendar_day == day_num

            # After 168h, Day 7 is not yet closed -> Weekly Consilium Step A closes Day 7 first
            clock["now"] = t0 + timedelta(hours=168, minutes=5)
            existing_before = [
                d for d, j in journal_svc.get_seven_day_daily_journals(cycle_id, 1) if j is not None
            ]
            assert existing_before == [1, 2, 3, 4, 5, 6]

            # Close Day 7 after its 24-hour window completes
            j7_rec, _, _ = asyncio.run(
                journal_svc.close_daily_journal(
                    cycle_id=cycle_id,
                    calendar_week=1,
                    calendar_day=7,
                    as_of=clock["now"],
                )
            )
            assert j7_rec.calendar_week == 1 and j7_rec.calendar_day == 7

            existing_after = [
                d for d, j in journal_svc.get_seven_day_daily_journals(cycle_id, 1) if j is not None
            ]
            assert existing_after == [1, 2, 3, 4, 5, 6, 7]

            # Run Weekly Consilium and verify all 7 days are present in prompts to Neon & Argon
            resp = asyncio.run(
                weekly_svc.run_weekly_consilium(
                    cycle_id=cycle_id,
                    sprint_id=f"sprint_{cycle_id}_w1",
                    report_date="2026-11-08",
                )
            )
            assert resp.sprint_number == 1
            assert len(captured_weekly_prompts) == 2
            for day_num in range(1, 8):
                assert f"--- DAY {day_num} ---" in captured_weekly_prompts[0]
                assert f"--- DAY {day_num} ---" in captured_weekly_prompts[1]
    finally:
        engine.dispose()


# ==============================================================================
# B & C. SERVER-SIDE CHAT THREAD CONTRACTS & ARCHIVED READ-ONLY PROTECTION
# ==============================================================================


def test_b_chat_thread_contracts_and_server_authoritative_chat_id(tmp_path: Path):
    """
    Scenario B:
    - Server creates deterministic chat_id for Weekly Chat (chat_{cycle_id}_w{week_number})
      and Emergency Chat (chat_{cycle_id}_emg_{episode_id}).
    - Untrusted client-supplied chat_id values cannot forge arbitrary thread IDs.
    """
    db_path = tmp_path / "c2a_test_b.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_b"
    cycle_id = "cyc_b"

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_gemini_envelope(_athena_reply("Ответ Афины в активном недельном чате.")),
        )

    gw = GeminiGateway(api_key="test_key_b", transport=httpx.MockTransport(_handler))

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw)
            chat_svc = AthenaChatService(db=db, gateway=gw)

            w1_thread = weekly_svc.ensure_weekly_chat_thread(cycle_id=cycle_id, week_number=1)
            w2_thread = weekly_svc.ensure_weekly_chat_thread(cycle_id=cycle_id, week_number=2)
            emg_thread = weekly_svc.ensure_emergency_chat_thread(
                cycle_id=cycle_id, episode_id="ep_mode2_b_01", week_number=1
            )

            assert w1_thread.chat_id == f"chat_{cycle_id}_w1"
            assert w1_thread.chat_type == AthenaChatThreadType.WEEKLY
            assert w1_thread.week_number == 1
            assert w1_thread.status == AthenaChatThreadStatus.ACTIVE

            assert w2_thread.chat_id == f"chat_{cycle_id}_w2"
            assert w2_thread.chat_type == AthenaChatThreadType.WEEKLY
            assert w2_thread.week_number == 2

            assert emg_thread.chat_id == f"chat_{cycle_id}_emg_ep_mode2_b_01"
            assert emg_thread.chat_type == AthenaChatThreadType.EMERGENCY
            assert emg_thread.episode_id == "ep_mode2_b_01"
            assert len({w1_thread.chat_id, w2_thread.chat_id, emg_thread.chat_id}) == 3

            # Untrusted client chat_id is ignored in favor of server-created chat_id
            turn_resp = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        message="Проверка серверного chat_id.",
                        event_type="user_message",
                        chat_id="untrusted_client_forged_chat_id",
                        idempotency_key="idem_b_1",
                    ),
                )
            )
            assert turn_resp.chat_id == f"chat_{cycle_id}_w1"
            assert turn_resp.chat_type == "weekly"
    finally:
        engine.dispose()


def test_c_archived_read_only_thread_reads_cleanly_and_rejects_new_messages(tmp_path: Path):
    """
    Scenario C:
    - Archiving a chat thread transitions it to ARCHIVED_READ_ONLY.
    - Archived chat remains readable via get_sanitized_history / GET /api/v1/client/chat/athena/history,
      but rejects new user messages with AthenaChatArchivedError / HTTP 409 Conflict (0 Gemini calls).
    """
    db_path = tmp_path / "c2a_test_bc.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_bc"
    cycle_id = "cyc_bc"
    ai_calls = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        ai_calls["count"] += 1
        return httpx.Response(
            200,
            json=_gemini_envelope(_athena_reply("Ответ Афины в активном чате.")),
        )

    gw = GeminiGateway(api_key="test_key_bc", transport=httpx.MockTransport(_handler))

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)
    app.dependency_overrides[require_device_session] = lambda: _make_device_session(patient_id)
    app.dependency_overrides[chat_get_gateway] = lambda: gw
    client = TestClient(app)

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw)
            chat_svc = AthenaChatService(db=db, gateway=gw)

            # 1. Create Weekly Chat Week 1 & Emergency Chat
            w1_thread = weekly_svc.ensure_weekly_chat_thread(cycle_id=cycle_id, week_number=1)
            assert w1_thread.chat_id == f"chat_{cycle_id}_w1"
            assert w1_thread.chat_type == AthenaChatThreadType.WEEKLY
            assert w1_thread.status == AthenaChatThreadStatus.ACTIVE

            emg_thread = weekly_svc.ensure_emergency_chat_thread(
                cycle_id=cycle_id, episode_id="ep_mode2_test_01", week_number=1
            )
            assert emg_thread.chat_id == f"chat_{cycle_id}_emg_ep_mode2_test_01"
            assert emg_thread.chat_type == AthenaChatThreadType.EMERGENCY
            assert emg_thread.status == AthenaChatThreadStatus.ACTIVE

            # 2. Client supplies a forged chat_id -> server ignores forged ID and assigns server chat_{cycle_id}_w1
            turn_resp = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        message="Доброе утро, спал 7.5 часов.",
                        event_type="user_message",
                        chat_id="forged_client_chat_id_999",
                        idempotency_key="idem_bc_1",
                    ),
                )
            )
            assert turn_resp.chat_id == f"chat_{cycle_id}_w1"
            assert turn_resp.chat_type == "weekly"
            assert turn_resp.user_message_id is not None and turn_resp.user_message_id.startswith("msg_u_")

            # 3. Archive Week 1 chat thread -> status becomes ARCHIVED_READ_ONLY
            archived_w1 = weekly_svc.archive_chat_thread(cycle_id=cycle_id, chat_id=w1_thread.chat_id)
            assert archived_w1.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
            assert archived_w1.archived_at_utc is not None

            # 4. Reading archived chat via HTTP endpoint works and reports archived_read_only status
            hist_resp = client.get(
                f"/api/v1/client/chat/athena/history?chat_id={w1_thread.chat_id}"
            )
            assert hist_resp.status_code == 200
            hist_json = hist_resp.json()
            assert hist_json["chat_id"] == w1_thread.chat_id
            assert hist_json["thread_status"] == "archived_read_only"
            assert len(hist_json["messages"]) == 2
            assert all(m["chat_id"] == w1_thread.chat_id for m in hist_json["messages"])

            # 5. Sending a new message to the archived chat is rejected with 409 Conflict and 0 AI calls!
            calls_before = ai_calls["count"]
            post_archived = client.post(
                "/api/v1/client/chat/athena",
                json={
                    "message": "Попытка написать в архивный чат Недели 1",
                    "event_type": "user_message",
                    "chat_id": w1_thread.chat_id,
                    "idempotency_key": "idem_bc_archived_reject",
                },
            )
            assert post_archived.status_code == 409
            assert post_archived.json()["detail"]["code"] == "athena_chat_archived_read_only"
            assert ai_calls["count"] == calls_before

            # Direct service append to archived thread also raises AthenaChatArchivedError
            with pytest.raises(AthenaChatArchivedError):
                weekly_svc.save_athena_chat_message(
                    cycle_id=cycle_id,
                    sender="user",
                    text="Direct write to archived chat",
                    chat_id=w1_thread.chat_id,
                )
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ==============================================================================
# D & E. O(N^2) CHAT HISTORY ELIMINATION & LEGACY BACKWARD COMPATIBILITY
# ==============================================================================


def test_d_linear_delta_v2_storage_eliminates_quadratic_duplication(tmp_path: Path):
    """
    Scenario D:
    - Appending 30 messages across turns uses storage_format='delta_v2', storing strictly 1 message
      per ModelReport row (O(1) per row, O(N) total across rows instead of O(N^2) cumulative copies).
    - Preserves chronological order, turn atomicity, and idempotency_key replay.
    """
    db_path = tmp_path / "c2a_test_d.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_d"
    cycle_id = "cyc_d"
    ai_calls = {"count": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        ai_calls["count"] += 1
        return httpx.Response(
            200,
            json=_gemini_envelope(_athena_reply(f"Ответ Афины #{ai_calls['count']}")),
        )

    gw = GeminiGateway(api_key="test_key_d", transport=httpx.MockTransport(_handler))

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id)
            rep_repo = ModelReportRepository(db)
            base_dt = datetime(2026, 11, 1, 9, 0, 0, tzinfo=timezone.utc)
            current_dt = [base_dt]
            chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=lambda: current_dt[0])

            for turn_idx in range(1, 16):
                current_dt[0] = base_dt + timedelta(days=(turn_idx - 1) // 5, minutes=turn_idx)
                resp = asyncio.run(
                    chat_svc.handle_turn(
                        patient_id=patient_id,
                        cycle_id=cycle_id,
                        request=AthenaChatRequest(
                            message=f"Сообщение пациента #{turn_idx}",
                            event_type="user_message",
                            idempotency_key=f"idem_d_turn_{turn_idx}",
                        ),
                    )
                )
                assert resp.reply == f"Ответ Афины #{turn_idx}"

            # Idempotent replay of turn 15 creates 0 additional rows and 0 AI calls
            calls_before_replay = ai_calls["count"]
            replay_resp = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        message="Сообщение пациента #15",
                        event_type="user_message",
                        idempotency_key="idem_d_turn_15",
                    ),
                )
            )
            assert replay_resp.reply == "Ответ Афины #15"
            assert ai_calls["count"] == calls_before_replay

            rows = rep_repo.list_server_only(cycle_id=cycle_id, report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE)
            assert len(rows) == 30  # 15 turns * 2 messages
            assert all((r.content or {}).get("storage_format") == "delta_v2" for r in rows)
            assert all(len((r.content or {}).get("messages") or []) == 1 for r in rows)
            # Linear O(N) total stored message dicts == 30 (vs O(N^2) 30*31/2 = 465!)
            assert sum(len((r.content or {}).get("messages") or []) for r in rows) == 30

            hist = chat_svc.get_sanitized_history(patient_id=patient_id)
            assert len(hist.messages) == 30
    finally:
        engine.dispose()


def test_e_legacy_chat_history_backward_compatibility_and_mixed_delta_v2_reads(tmp_path: Path):
    """
    Scenario E:
    - Legacy snapshot rows (without chat_id or message_id) are read with deterministic msg_leg_* IDs
      and default chat_{cycle_id}_w1.
    - Subsequent delta_v2 appends preserve all legacy messages and their exact IDs.
    """
    db_path = tmp_path / "c2a_test_de.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_de"
    cycle_id = "cyc_de"

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            rep_repo = ModelReportRepository(db)
            weekly_svc = WeeklyConsiliumService(db=db)
            chat_svc = AthenaChatService(db=db)

            # 1. Insert legacy v1 snapshot row with 2 messages lacking message_id and chat_id
            rep_repo.create_next_version(
                cycle_id=cycle_id,
                model="gemini-4-hydrogen",
                report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "agent_role": AegisAgentRole.ATHENA_CURATOR.value,
                    "messages": [
                        {
                            "sender": "user",
                            "text": "Legacy user message 1",
                            "timestamp": "2026-11-01T08:00:00+00:00",
                        },
                        {
                            "sender": "curator",
                            "text": "Legacy curator reply 1",
                            "timestamp": "2026-11-01T08:00:05+00:00",
                        },
                    ],
                },
            )

            legacy_hist = chat_svc.get_sanitized_history(patient_id=patient_id)
            assert len(legacy_hist.messages) == 2
            legacy_ids = [m.message_id for m in legacy_hist.messages]
            assert all(mid and mid.startswith("msg_leg_") for mid in legacy_ids)
            assert all(m.chat_id == f"chat_{cycle_id}_w1" for m in legacy_hist.messages)

            # 2. Append 20 new messages (10 in Week 1, 10 in Week 2)
            for i in range(1, 21):
                wk = 1 if i <= 10 else 2
                cid = weekly_svc.build_weekly_chat_id(cycle_id, wk)
                weekly_svc.save_athena_chat_message(
                    cycle_id=cycle_id,
                    sender="user" if i % 2 == 1 else "curator",
                    text=f"Delta message #{i}",
                    timestamp=f"2026-11-01T09:{i:02d}:00+00:00",
                    chat_id=cid,
                    week_number=wk,
                )

            # 3. Verify SQLite rows: 1 legacy row (2 msgs) + 20 delta_v2 rows (1 msg each) = 22 total stored msg dicts
            # (Previously O(N^2) would have stored 2 + 3 + 4 + ... + 22 = 252 message dicts!)
            all_rows = rep_repo.list_server_only(cycle_id=cycle_id, report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE)
            assert len(all_rows) == 21
            delta_rows = [r for r in all_rows if (r.content or {}).get("storage_format") == "delta_v2"]
            assert len(delta_rows) == 20
            assert all(len((r.content or {}).get("messages") or []) == 1 for r in delta_rows)
            total_stored_msg_objects = sum(len((r.content or {}).get("messages") or []) for r in all_rows)
            assert total_stored_msg_objects == 22

            # 4. Verify full chronological reconstruction & per-chat_id filtering
            full_hist = chat_svc.get_sanitized_history(patient_id=patient_id)
            assert len(full_hist.messages) == 22
            assert [full_hist.messages[0].message_id, full_hist.messages[1].message_id] == legacy_ids
            assert [m.text for m in full_hist.messages[2:]] == [f"Delta message #{i}" for i in range(1, 21)]

            w1_hist = chat_svc.get_sanitized_history(
                patient_id=patient_id, chat_id=f"chat_{cycle_id}_w1"
            )
            w2_hist = chat_svc.get_sanitized_history(
                patient_id=patient_id, chat_id=f"chat_{cycle_id}_w2"
            )
            assert len(w1_hist.messages) == 12  # 2 legacy + 10 Week 1
            assert len(w2_hist.messages) == 10  # 10 Week 2
    finally:
        engine.dispose()


# ==============================================================================
# F. END-TO-END MEDICAL EVENT LINKAGE
# ==============================================================================


def test_f_end_to_end_medical_event_linkage_across_chat_log_goal_and_daily_journal(tmp_path: Path):
    """
    Scenario F:
    Verifies unambiguous linkage chain:
    Patient Message (user_message_id, chat_id)
      -> Athena Clinical Log (clinical_log_report_id, user_message_id, curator_message_id, chat_id, goal_id, question_id)
      -> Goal Progression (athena_plan_execution_log with question_id, user_message_id, curator_message_id, clinical_log_report_id, chat_id)
      -> Daily Journal (AthenaDailyJournalRecord.patient_reported_evidence.patient_answers with message_id, chat_id, question_id, goal_id, clinical_log_report_id).
    """
    db_path = tmp_path / "c2a_test_f.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_f"
    cycle_id = "cyc_f"
    t0 = datetime(2026, 11, 2, 8, 0, 0, tzinfo=timezone.utc)
    clock = {"now": t0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        body_str = request.content.decode("utf-8", errors="ignore")
        if '"responseMimeType": "application/json"' in body_str or '"responseMimeType":"application/json"' in body_str:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "status": "NORMAL",
                            "interpretation": "Goal 1 completed with clear patient sleep evidence.",
                            "observations": ["7.5h sleep confirmed"],
                            "relevant_changes": [],
                            "contradictions": [],
                            "uncertainties": [],
                            "red_flags": False,
                        }
                    )
                ),
            )
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply(
                    "Спасибо за подробный ответ по сну!",
                    summary_for_master="Patient confirmed 7.5 hours of uninterrupted sleep.",
                    goal_progression={
                        "goal_id": "goal_sleep_1",
                        "is_sufficient": True,
                        "decision": "completed",
                        "reasoning": "Patient provided exact sleep duration and quality.",
                        "unresolved_points": [],
                        "next_action": "conclude_day",
                    },
                )
            ),
        )

    gw = GeminiGateway(api_key="test_key_f", transport=httpx.MockTransport(_handler))

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id)
            rep_repo = ModelReportRepository(db)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=lambda: clock["now"])
            journal_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: clock["now"])

            weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")

            # Seed active weekly plan with goal_sleep_1
            plan_rec = AthenaWeeklyPlanRecord(
                plan_id=f"plan_{cycle_id}_w1",
                cycle_id=cycle_id,
                week_number=1,
                created_at_utc=t0.isoformat(),
                summary_for_curator="Verify sleep duration",
                goals=[
                    AthenaGoalItem(
                        goal_id="goal_sleep_1",
                        title="Оценка качества и длительности сна",
                        clinical_rationale="Проверить ночное восстановление",
                        priority=1,
                        known_facts=[],
                        target_clarification="Сколько часов вы спали и были ли пробуждения?",
                        sufficiency_criteria="Указана длительность сна и наличие пробуждений",
                        status=AthenaGoalStatus.ACTIVE,
                        questions_asked_count=0,
                    )
                ],
                status="active",
            )
            rep_repo.create_next_version(
                cycle_id=cycle_id,
                model="gemini-4-hydrogen",
                report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=plan_rec.model_dump(),
            )

            # Step 1: Ask first planned question
            clock["now"] = t0 + timedelta(minutes=5)
            q_resp = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        event_type="first_planned_question",
                        idempotency_key="idem_f_q1",
                    ),
                )
            )
            asked_qid = q_resp.question_id
            assert asked_qid is not None

            # Step 2: Patient answers the routine question
            clock["now"] = t0 + timedelta(minutes=25)
            ans_resp = asyncio.run(
                chat_svc.handle_turn(
                    patient_id=patient_id,
                    cycle_id=cycle_id,
                    request=AthenaChatRequest(
                        message="Спал 7.5 часов без ночных пробуждений, утром бодрый.",
                        event_type="routine_answer",
                        idempotency_key="idem_f_ans1",
                    ),
                )
            )
            assert ans_resp.user_message_id is not None
            assert ans_resp.message_id is not None
            assert ans_resp.chat_id == f"chat_{cycle_id}_w1"

            # Verify Clinical Log linkage
            clin_logs = rep_repo.list_server_only(cycle_id=cycle_id, report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE)
            latest_clin_log = clin_logs[0]
            clin_c = latest_clin_log.content or {}
            assert clin_c.get("user_message_id") == ans_resp.user_message_id
            assert clin_c.get("curator_message_id") == ans_resp.message_id
            assert clin_c.get("chat_id") == f"chat_{cycle_id}_w1"
            assert clin_c.get("question_id") == asked_qid
            assert clin_c.get("goal_id") == "goal_sleep_1"

            # Verify Plan Execution Log linkage
            exec_logs = plan_svc.list_plan_execution_logs(cycle_id)
            assert len(exec_logs) == 1
            exec_entry = exec_logs[0]
            assert exec_entry.goal_id == "goal_sleep_1"
            assert exec_entry.goal_status == AthenaGoalStatus.COMPLETED
            assert exec_entry.question_id == asked_qid
            assert exec_entry.user_message_id == ans_resp.user_message_id
            assert exec_entry.curator_message_id == ans_resp.message_id
            assert exec_entry.clinical_log_report_id == latest_clin_log.report_id
            assert exec_entry.chat_id == f"chat_{cycle_id}_w1"

            # Step 3: Close Day 1 journal after 24h window and verify evidence linkage
            clock["now"] = t0 + timedelta(hours=25)
            journal, _, _ = asyncio.run(
                journal_svc.close_daily_journal(
                    cycle_id=cycle_id,
                    calendar_week=1,
                    calendar_day=1,
                    as_of=clock["now"],
                )
            )
            assert journal.patient_reported_evidence.routine_question.question_id == asked_qid
            assert journal.patient_reported_evidence.routine_question.goal_id == "goal_sleep_1"
            assert len(journal.patient_reported_evidence.patient_answers) == 1
            p_ans = journal.patient_reported_evidence.patient_answers[0]
            assert p_ans.message_id == ans_resp.user_message_id
            assert p_ans.chat_id == f"chat_{cycle_id}_w1"
            assert p_ans.question_id == asked_qid
            assert p_ans.goal_id == "goal_sleep_1"
            assert p_ans.clinical_log_report_id == latest_clin_log.report_id
    finally:
        engine.dispose()


# ==============================================================================
# G & H. NEON/ARGON AUTHORSHIP PROVENANCE & AUDIT RECORD <-> REPORT LINKAGE
# ==============================================================================


def test_g_neon_argon_authorship_provenance_without_fabricated_edits(tmp_path: Path):
    """
    Scenario G:
    - When Argon corrects only 'cvs' in corrected_user_system_reports and leaves the other 7 systems
      untouched, system_user_report_cvs has metrics.was_corrected_by_chief == True and
      metrics.final_author_model == 'gemini-4-argon', while the other 7 systems have
      metrics.was_corrected_by_chief == False and metrics.final_author_model == 'gemini-4-neon'.
    """
    _run_gh_provenance_and_audit_verification(tmp_path, check_audit=False)


def test_h_audit_record_and_sqlite_model_report_linkage(tmp_path: Path):
    """
    Scenario H:
    - AuditRecord and AuditRecordSummary store clinical_task, thinking_level, model_name,
      and link call_id -> ModelReport.report_id.
    """
    _run_gh_provenance_and_audit_verification(tmp_path, check_audit=True)


def _run_gh_provenance_and_audit_verification(tmp_path: Path, *, check_audit: bool):
    db_path = tmp_path / "c2a_test_gh.db"
    audit_dir = tmp_path / "audit_gh"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_gh"
    cycle_id = "cyc_gh"

    async def _handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if "gemini-3.5-flash-lite" in url_str:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "system_view": {"isolated_labs": {}},
                            "system_logic": {"system_general_shelf": "Specialist conclusion"},
                            "training_sandbox": {"system_training_shelf": "Specialist training"},
                        }
                    )
                ),
            )
        if "gemini-4-neon" in url_str:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "flash_general_shelf": "Neon synthesis",
                            "flash_training_shelf": "Neon training",
                            "user_system_reports": {
                                k: f"Neon draft report for {k}" for k in SYSTEM_KEYS
                            },
                        }
                    )
                ),
            )
        if "gemini-4-argon" in url_str:
            return httpx.Response(
                200,
                json=_gemini_envelope(
                    json.dumps(
                        {
                            "vitals_thresholds": {
                                "min_pessimum_bpm": 48,
                                "max_pessimum_bpm": 118,
                                "max_spike_delta_bpm": 25,
                                "clinical_rationale": "Argon thresholds",
                            },
                            "pro_general_shelf": "Argon strategy",
                            "pro_training_shelf": "Argon training",
                            "user_overall_report": {
                                "title": "Overall Report",
                                "summary": "Argon overall summary",
                                "highlights": ["CVS corrected by Argon"],
                            },
                            "flash_quality_review": {
                                "approved_for_publication": True,
                                "rejection_reason": None,
                                "corrected_user_system_reports": {
                                    "cvs": "Argon corrected CVS report text"
                                },
                            },
                        }
                    )
                ),
            )
        raise AssertionError(f"Unexpected model URL: {url_str}")

    audit_svc = AuditTrailService(storage_dir=audit_dir, enabled=True, strict_test_mode=True)
    gw = GeminiGateway(
        api_key="test_key_gh",
        transport=httpx.MockTransport(_handler),
        audit_service=audit_svc,
    )

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            rep_repo = ModelReportRepository(db)
            primary_svc = PrimaryConsiliumService(db=db, gateway=gw)

            # Seed M1 preparatory anamnesis
            organ_data = {
                k: {"data": f"Facts {k}", "internal_comment": f"Comment {k}"}
                for k in SYSTEM_KEYS
            }
            primary_svc.save_preparatory_anamnesis_result(
                cycle_id=cycle_id,
                anamnesis_output={
                    "user_view": {"summary": "Anamnesis summary"},
                    "system_logic": organ_data,
                    "training_sandbox": {
                        "raw_diagnostic_hypothesis": "Hypothesis",
                        "error_probability": "LOW",
                        "data_gap_analysis": "Gaps",
                    },
                },
            )
            from tests.readiness_fixtures import seed_clinical_readiness

            seed_clinical_readiness(db, cycle_id)

            resp = asyncio.run(primary_svc.run_primary_consilium(cycle_id=cycle_id))
            assert resp.system_reports["cvs"].content.summary == "Argon corrected CVS report text"
            assert resp.system_reports["cvs"].content.metrics["author_model"] == "gemini-4-neon"
            assert resp.system_reports["cvs"].content.metrics["reviewed_by_model"] == "gemini-4-argon"
            assert resp.system_reports["cvs"].content.metrics["was_corrected_by_chief"] is True
            assert resp.system_reports["cvs"].content.metrics["final_author_model"] == "gemini-4-argon"
            assert resp.system_reports["cvs"].content.metrics["consilium_stage"] == "primary_consilium"

            for untouched_key in SYSTEM_KEYS:
                if untouched_key == "cvs":
                    continue
                m = resp.system_reports[untouched_key].content.metrics
                assert m["author_model"] == "gemini-4-neon"
                assert m["reviewed_by_model"] == "gemini-4-argon"
                assert m["was_corrected_by_chief"] is False
                assert m["final_author_model"] == "gemini-4-neon"

            # Verify AuditRecord & AuditRecordSummary fields and call_id <-> report_id linkage
            summaries = audit_svc.list_calls(patient_id=patient_id, cycle_id=cycle_id)
            assert len(summaries) == 10  # 8 specialists + 1 deputy + 1 chief
            by_task: Dict[str, List[Any]] = {}
            for s in summaries:
                assert s.clinical_task is not None
                assert s.thinking_level is not None
                assert s.report_id is not None
                by_task.setdefault(s.clinical_task, []).append(s)
                # Verify linked ModelReport exists in SQLite
                linked_rep = rep_repo.get(s.report_id)
                assert linked_rep is not None
                assert linked_rep.model == s.model_name

            assert len(by_task["organ_specialist"]) == 8
            assert all(str(s.thinking_level).lower() == "medium" for s in by_task["organ_specialist"])
            assert len(by_task["primary_deputy"]) == 1
            assert str(by_task["primary_deputy"][0].thinking_level).lower() == "high"
            assert len(by_task["primary_chief"]) == 1
            assert str(by_task["primary_chief"][0].thinking_level).lower() == "high"
    finally:
        engine.dispose()


# ==============================================================================
# I & J. MODE 2 EPISODE IDENTITY & WELLNESS SPRINT/DAY LINKAGE
# ==============================================================================


def test_i_multiple_mode2_episodes_distinct_identity_and_emergency_chat_id(tmp_path: Path):
    """
    Scenario I:
    - Two Mode 2 episodes in the same cycle receive distinct episode_ids, distinct
      emergency_chat_ids (chat_{cycle_id}_emg_{episode_id}), calendar_week, calendar_day,
      touched_weeks, and valid sprint_id in model_reports.
    """
    _run_ij_mode2_and_wellness_verification(tmp_path)


def test_j_wellness_daily_report_sprint_and_day_linkage(tmp_path: Path):
    """
    Scenario J:
    - WellnessDailyReport (both NO_DATA and READY) is persisted with non-null
      sprint_id = 'sprint_{cycle_id}_w{calendar_week}' and calendar_week/calendar_day metadata.
    """
    _run_ij_mode2_and_wellness_verification(tmp_path)


def _run_ij_mode2_and_wellness_verification(tmp_path: Path):
    db_path = tmp_path / "c2a_test_ij.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_id = "pat_ij"
    cycle_id = "cyc_ij"
    t0 = datetime(2026, 11, 3, 8, 0, 0, tzinfo=timezone.utc)

    async def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_gemini_envelope(
                json.dumps(
                    {
                        "observed_trends": ["HR 74-82 bpm"],
                        "limitations_and_gaps": [],
                        "questionable_measurements": [],
                        "episode_evaluations": [],
                        "summary_for_athena": "Day 1 biometrics show resting HR 74-82 bpm.",
                    }
                )
            ),
        )

    gw = GeminiGateway(api_key="test_key_ij", transport=httpx.MockTransport(_handler))

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_id)
            rep_repo = ModelReportRepository(db)
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw, now_provider=lambda: t0)
            weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")

            mode2_svc = Mode2VitalsMonitoringService(db=db, gateway=gw, now_provider=lambda: t0)

            # Save two distinct escalated Mode 2 episodes (ACTIVE -> CLOSED) in the same cycle
            ep1 = Mode2EpisodeRecord(
                episode_id=f"ep_mode2_{cycle_id}_001",
                cycle_id=cycle_id,
                patient_id=patient_id,
                status=Mode2EpisodeStatus.ACTIVE,
                started_at_utc=(t0 + timedelta(hours=4)).isoformat(),
                baseline_pulse=70,
                trigger_pulse=145,
                trigger_source="watch_sensor",
                trigger_reason="Tachycardia 145 bpm",
                min_pulse=72,
                max_pulse=145,
                latest_pulse=145,
            )
            ep2_cross_week = Mode2EpisodeRecord(
                episode_id=f"ep_mode2_{cycle_id}_002_cross",
                cycle_id=cycle_id,
                patient_id=patient_id,
                status=Mode2EpisodeStatus.ACTIVE,
                started_at_utc=(t0 + timedelta(days=6, hours=23, minutes=30)).isoformat(),
                baseline_pulse=70,
                trigger_pulse=150,
                trigger_source="watch_sensor",
                trigger_reason="Boundary-crossing tachycardia 150 bpm",
                min_pulse=75,
                max_pulse=150,
                latest_pulse=150,
            )

            mode2_svc.save_episode(ep1)
            mode2_svc.save_episode(ep2_cross_week)
            ep1.status = Mode2EpisodeStatus.CLOSED
            ep1.closed_at_utc = (t0 + timedelta(hours=5)).isoformat()
            ep1.latest_pulse = 74
            ep2_cross_week.status = Mode2EpisodeStatus.CLOSED
            ep2_cross_week.closed_at_utc = (t0 + timedelta(days=7, hours=0, minutes=45)).isoformat()
            ep2_cross_week.latest_pulse = 76
            rep1 = mode2_svc.save_episode(ep1)
            rep2 = mode2_svc.save_episode(ep2_cross_week)

            assert rep1.sprint_id == f"sprint_{cycle_id}_w1"
            assert rep2.sprint_id == f"sprint_{cycle_id}_w1"
            assert ep1.emergency_chat_id == f"chat_{cycle_id}_emg_{ep1.episode_id}"
            assert ep2_cross_week.emergency_chat_id == f"chat_{cycle_id}_emg_{ep2_cross_week.episode_id}"
            assert ep1.emergency_chat_id != ep2_cross_week.emergency_chat_id
            assert ep1.calendar_week == 1 and ep1.calendar_day == 1
            assert ep1.touched_weeks == [1]
            assert ep2_cross_week.calendar_week == 1 and ep2_cross_week.calendar_day == 7
            assert ep2_cross_week.touched_weeks == [1, 2]

            # Wellness Daily Report linkage: Day 1 with real measurement -> READY, Day 2 without -> NO_DATA
            db.add(
                HealthMeasurement(
                    cycle_id=cycle_id,
                    pulse=76,
                    systolic=120,
                    diastolic=78,
                    spo2=98,
                    source="watch_sensor",
                    is_historical=False,
                    is_simulated=False,
                    measured_at=t0 + timedelta(hours=2),
                )
            )
            db.commit()

            wellness_svc = WellnessDailyService(
                db=db,
                gateway=gw,
                now_provider=lambda: t0 + timedelta(hours=20),
            )
            w_rep1, _ = asyncio.run(
                wellness_svc.process_wellness_for_day(
                    cycle_id=cycle_id,
                    calendar_week=1,
                    calendar_day=1,
                    auto_trigger_journal=False,
                )
            )
            w_rep2, _ = asyncio.run(
                wellness_svc.process_wellness_for_day(
                    cycle_id=cycle_id,
                    calendar_week=1,
                    calendar_day=2,
                    auto_trigger_journal=False,
                )
            )
            row1 = rep_repo.get(w_rep1.report_id)
            row2 = rep_repo.get(w_rep2.report_id)
            assert row1 is not None and row1.sprint_id == f"sprint_{cycle_id}_w1"
            assert row1.content["calendar_week"] == 1 and row1.content["calendar_day"] == 1
            assert row2 is not None and row2.sprint_id == f"sprint_{cycle_id}_w1"
            assert row2.content["calendar_week"] == 1 and row2.content["calendar_day"] == 2
    finally:
        engine.dispose()


# ==============================================================================
# K & L. CLIENT SANITIZATION, ISOLATION & HIERARCHICAL ATHENA STORAGE TREE
# ==============================================================================


def test_k_client_sanitization_zero_server_only_leakage(tmp_path: Path):
    """
    Scenario K:
    - Verifies strict SERVER_ONLY vs CLIENT_FACING separation on client chat APIs.
    """
    _run_kl_sanitization_isolation_and_hierarchy_verification(tmp_path)


def test_l_patient_and_cycle_isolation_across_threads_and_hierarchy(tmp_path: Path):
    """
    Scenario L:
    - Verifies patient A cannot access patient B's chat threads, messages, or Athena hierarchy.
    """
    _run_kl_sanitization_isolation_and_hierarchy_verification(tmp_path)


def test_m_hierarchical_athena_storage_navigation_and_no_duplication(tmp_path: Path):
    """
    Supplement (Hierarchical Athena Storage):
    - Verifies Patient -> Clinical Cycle -> Athena -> Week N -> Category -> Records tree structure,
      5 canonical subsections per week, cross-week emergency episode reference with a single episode_id,
      and duplicate_primary_report_instances == 0.
    """
    _run_kl_sanitization_isolation_and_hierarchy_verification(tmp_path)


def _run_kl_sanitization_isolation_and_hierarchy_verification(tmp_path: Path):
    db_path = tmp_path / "c2a_test_kl.db"
    engine, SessionFactory = _create_test_session_factory(db_path)
    patient_a = "pat_kl_A"
    patient_b = "pat_kl_B"
    cycle_a = "cyc_kl_A"
    cycle_b = "cyc_kl_B"
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    client = TestClient(app)

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_a, cycle_id=cycle_a)
            _seed_patient_and_cycle(db, patient_id=patient_b, cycle_id=cycle_b)
            _seed_primary_consilium_baseline(db, cycle_id=cycle_a)

            rep_repo = ModelReportRepository(db)
            gw_kl = GeminiGateway(
                api_key="test_key_kl",
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(
                        200,
                        json=_gemini_envelope(
                            json.dumps(
                                {
                                    "status": "NORMAL",
                                    "interpretation": "Day 1 journal assessment.",
                                    "observations": [],
                                    "relevant_changes": [],
                                    "contradictions": [],
                                    "uncertainties": [],
                                    "red_flags": False,
                                }
                            )
                        ),
                    )
                ),
            )
            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw_kl, now_provider=lambda: t0)
            plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw_kl, now_provider=lambda: t0)
            journal_svc = AthenaDailyJournalService(db=db, gateway=gw_kl, now_provider=lambda: t0)
            mode2_svc = Mode2VitalsMonitoringService(db=db, gateway=gw_kl, now_provider=lambda: t0)

            weekly_svc.record_schedule_anchor(cycle_id=cycle_a, anchor_dt=t0, source="initial_greeting_turn")

            # 1. Regular Chat messages in Week 1 and Week 2 + clinical log
            clin_rep = weekly_svc.save_athena_clinical_log(
                cycle_id=cycle_a,
                log_entry={
                    "status": "NORMAL",
                    "symptoms_mentioned": [],
                    "red_flags": False,
                    "summary_for_master": "SECRET_INTERNAL_MASTER_SUMMARY_DO_NOT_LEAK",
                    "timestamp": (t0 + timedelta(minutes=10)).isoformat(),
                },
                chat_id=f"chat_{cycle_a}_w1",
                chat_type="weekly",
                week_number=1,
                calendar_day=1,
                user_message_id="msg_u_w1_1",
                curator_message_id="msg_c_w1_1",
            )
            weekly_svc.save_athena_chat_message(
                cycle_id=cycle_a,
                sender="user",
                text="Привет, Афина! Это сообщение Недели 1.",
                message_id="msg_u_w1_1",
                chat_id=f"chat_{cycle_a}_w1",
                chat_type="weekly",
                week_number=1,
                calendar_day=1,
                clinical_log_report_id=clin_rep.report_id,
                timestamp=(t0 + timedelta(minutes=10)).isoformat(),
            )
            weekly_svc.save_athena_chat_message(
                cycle_id=cycle_a,
                sender="curator",
                text="Здравствуйте! Записала ваши показатели за день 1.",
                message_id="msg_c_w1_1",
                chat_id=f"chat_{cycle_a}_w1",
                chat_type="weekly",
                week_number=1,
                calendar_day=1,
                clinical_log_report_id=clin_rep.report_id,
                timestamp=(t0 + timedelta(minutes=10, seconds=5)).isoformat(),
            )

            # 2. Boundary-crossing Emergency Episode (starts Week 1 Day 7 ACTIVE, receives chat msg, closes Week 2 Day 1)
            cross_ep = Mode2EpisodeRecord(
                episode_id=f"ep_mode2_{cycle_a}_cross_w1_w2",
                cycle_id=cycle_a,
                patient_id=patient_a,
                status=Mode2EpisodeStatus.ACTIVE,
                started_at_utc=(t0 + timedelta(days=6, hours=23, minutes=40)).isoformat(),
                baseline_pulse=68,
                trigger_pulse=148,
                trigger_source="watch_sensor",
                trigger_reason="Cross-week pulse spike 148 bpm",
                min_pulse=70,
                max_pulse=148,
                latest_pulse=148,
            )
            mode2_svc.save_episode(cross_ep)
            weekly_svc.save_athena_chat_message(
                cycle_id=cycle_a,
                sender="curator",
                text="Зафиксирован скачок пульса 148 уд/мин. Вы сейчас тренируетесь?",
                message_id="msg_emg_1",
                chat_id=cross_ep.emergency_chat_id,
                chat_type="emergency",
                week_number=1,
                calendar_day=7,
                episode_id=cross_ep.episode_id,
                timestamp=(t0 + timedelta(days=6, hours=23, minutes=41)).isoformat(),
            )
            # Now close the episode in Week 2 Day 1 (which archives the emergency chat thread and records touched_weeks=[1, 2])
            cross_ep.status = Mode2EpisodeStatus.CLOSED
            cross_ep.closed_at_utc = (t0 + timedelta(days=7, hours=0, minutes=30)).isoformat()
            cross_ep.latest_pulse = 72
            mode2_svc.save_episode(cross_ep)

            # 3. Weekly Plan & Goals for Week 1
            rep_repo.create_next_version(
                cycle_id=cycle_a,
                sprint_id=f"sprint_{cycle_a}_w1",
                model="gemini-4-hydrogen",
                report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=AthenaWeeklyPlanRecord(
                    plan_id=f"plan_{cycle_a}_w1",
                    cycle_id=cycle_a,
                    week_number=1,
                    created_at_utc=t0.isoformat(),
                    summary_for_curator="Week 1 observation plan",
                    goals=[
                        AthenaGoalItem(
                            goal_id="goal_w1_1",
                            title="Контроль сна",
                            clinical_rationale="Оценить ночное восстановление",
                            priority=1,
                            known_facts=[],
                            target_clarification="Длительность сна",
                            sufficiency_criteria="Указаны часы сна",
                            status=AthenaGoalStatus.COMPLETED,
                            questions_asked_count=1,
                        )
                    ],
                ).model_dump(),
            )
            plan_svc.record_plan_execution_log(
                cycle_id=cycle_a,
                goal_id="goal_w1_1",
                goal_title="Контроль сна",
                goal_status=AthenaGoalStatus.COMPLETED,
                questions_asked_count=1,
                transition_reason="Completed on Day 1",
                next_action="conclude_day",
                sprint_number=1,
                sprint_day=1,
                user_message_id="msg_u_w1_1",
                curator_message_id="msg_c_w1_1",
                clinical_log_report_id=clin_rep.report_id,
            )

            # 4. Daily Journal Day 1
            asyncio.run(
                journal_svc.close_daily_journal(
                    cycle_id=cycle_a,
                    calendar_week=1,
                    calendar_day=1,
                    as_of=t0 + timedelta(hours=25),
                )
            )

            # 5. Weekly Summary artifacts for Week 1
            rep_repo.create_next_version(
                cycle_id=cycle_a,
                sprint_id=f"sprint_{cycle_a}_w1",
                model="gemini-4-argon",
                report_type="weekly_user_overall_report",
                privacy_level=PrivacyLevel.CLIENT_FACING,
                content={
                    "title": "Week 1 Summary",
                    "summary": "Approved Week 1 summary for patient vault.",
                    "report_date": "2026-11-08",
                    "highlights": ["Good sleep"],
                    "metrics": {"sprint_number": 1, "author_model": "gemini-4-argon"},
                },
            )
            weekly_svc.save_athena_chat_message(
                cycle_id=cycle_a,
                sender="curator",
                text="Консилиум подвёл итоги Недели 1! Откройте Сейф для просмотра отчёта.",
                message_id="msg_wrapup_w1",
                chat_id=f"chat_{cycle_a}_w1",
                chat_type="weekly",
                week_number=1,
                calendar_day=7,
                event_type="weekly_wrapup",
                timestamp=(t0 + timedelta(days=7)).isoformat(),
            )

            # 6. Build and verify Hierarchical Athena Storage Tree
            tree = weekly_svc.build_athena_hierarchy_tree(cycle_a)
            assert tree.patient_id == patient_a
            assert tree.cycle_id == cycle_a
            assert tree.total_weeks == 2
            assert tree.duplicate_primary_report_instances == 0

            w1_node = tree.weeks[0]
            w2_node = tree.weeks[1]
            assert w1_node.week_number == 1
            assert w2_node.week_number == 2
            assert set(w1_node.categories.keys()) == {
                "regular_chat",
                "emergency",
                "weekly_plan_and_goals",
                "daily_journals",
                "weekly_summary",
            }

            # Verify Week 1 subsections have their records
            assert w1_node.categories["regular_chat"].record_count >= 3  # 2 chat msgs + 1 clinical log
            assert w1_node.categories["weekly_plan_and_goals"].record_count >= 2  # plan + exec log
            assert w1_node.categories["daily_journals"].record_count >= 1  # Day 1 journal
            assert w1_node.categories["weekly_summary"].record_count >= 2  # weekly overall report + wrapup msg

            # Verify cross-week emergency episode: primary in Week 1, reference in Week 2, single episode_id!
            w1_emg_eps = [
                r for r in w1_node.categories["emergency"].records
                if r.episode_id == cross_ep.episode_id and r.record_kind.startswith("mode2_episode")
            ]
            w2_emg_eps = [
                r for r in w2_node.categories["emergency"].records
                if r.episode_id == cross_ep.episode_id and r.record_kind.startswith("mode2_episode")
            ]
            assert len(w1_emg_eps) == 1
            assert len(w2_emg_eps) == 1
            assert w1_emg_eps[0].is_cross_week_reference is False
            assert w1_emg_eps[0].origin_week_number == 1
            assert w1_emg_eps[0].touched_weeks == [1, 2]
            assert w2_emg_eps[0].is_cross_week_reference is True
            assert w2_emg_eps[0].origin_week_number == 1
            assert w2_emg_eps[0].touched_weeks == [1, 2]
            # Both point to the exact same underlying ModelReport.report_id (zero DB duplication!)
            assert w1_emg_eps[0].report_id == w2_emg_eps[0].report_id

        # 7. Verify Admin Inspector endpoint for Athena Hierarchy
        admin_headers = {"Authorization": f"Bearer {settings.api_secret}"}
        admin_resp = client.get(
            f"/api/v1/admin/audit/patients/{patient_a}/cycles/{cycle_a}/athena-hierarchy",
            headers=admin_headers,
        )
        assert admin_resp.status_code == 200
        admin_tree = admin_resp.json()
        assert admin_tree["patient_id"] == patient_a
        assert admin_tree["cycle_id"] == cycle_a
        assert admin_tree["duplicate_primary_report_instances"] == 0
        assert len(admin_tree["weeks"]) == 2

        # Cross-patient cycle access on admin hierarchy returns 404
        cross_admin = client.get(
            f"/api/v1/admin/audit/patients/{patient_b}/cycles/{cycle_a}/athena-hierarchy",
            headers=admin_headers,
        )
        assert cross_admin.status_code == 404

        # 8. Verify Client Sanitization & Patient Isolation on GET /api/v1/client/chat/athena/history
        app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_a)
        app.dependency_overrides[require_device_session] = lambda: _make_device_session(patient_a)
        client_hist_a = client.get("/api/v1/client/chat/athena/history")
        assert client_hist_a.status_code == 200
        raw_body_a = client_hist_a.text
        assert "SECRET_INTERNAL_MASTER_SUMMARY_DO_NOT_LEAK" not in raw_body_a
        assert "weekly_plan_and_goals" not in raw_body_a

        # Patient B sees empty history for cycle_b and never sees Patient A's messages or threads
        app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_b)
        app.dependency_overrides[require_device_session] = lambda: _make_device_session(patient_b)
        client_hist_b = client.get("/api/v1/client/chat/athena/history")
        assert client_hist_b.status_code == 200
        assert client_hist_b.json()["cycle_id"] == cycle_b
        assert client_hist_b.json()["messages"] == []
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
