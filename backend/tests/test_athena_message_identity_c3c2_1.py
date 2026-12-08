from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from app.database import Base, get_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_cascade import (
    get_gemini_gateway as cascade_get_gateway,
    get_server_now_provider as cascade_get_now_provider,
)
from app.routers.client_chat import (
    get_gemini_gateway as chat_get_gateway,
    get_server_now_provider as chat_get_now_provider,
)
from app.schemas.chat import (
    AthenaChatMessageItem,
    AthenaChatRequest,
    AthenaVitalsAlertContext,
)
from app.schemas.consilium import AegisAgentRole, ProReferralDecision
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
    ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE,
    ATHENA_CHAT_TURN_REPORT_TYPE,
    AthenaChatService,
)
from app.services.clinical_automation_service import (
    AutomationJobType,
    ClinicalAutomationService,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.primary_consilium_service import (
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
)
from app.services.weekly_consilium_service import (
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CLINICAL_LOG_REPORT_TYPE,
    WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
    WeeklyConsiliumService,
)


def _gemini_envelope(text: str) -> Dict[str, Any]:
    return {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": text}],
                }
            }
        ]
    }


def _athena_reply_with_clinical_report(
    user_reply: str,
    *,
    summary: str = "Synthetic clinical observation",
    status: str = "NORMAL",
    red_flags: bool = False,
) -> str:
    report_payload = {
        "status": status,
        "symptoms_mentioned": [],
        "subjective_wellbeing_score": 8,
        "adherence_to_plan": "HIGH",
        "red_flags": red_flags,
        "summary_for_master": summary,
    }
    return (
        f"{user_reply}\n"
        f"[CLINICAL_REPORT]\n"
        f"{json.dumps(report_payload, ensure_ascii=False)}\n"
        f"[/CLINICAL_REPORT]"
    )


def _create_file_session_factory(db_path: Path) -> Tuple[Any, sessionmaker]:
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False, "timeout": 15.0},
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=15000")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, factory


def _seed_patient_and_cycle(
    session: Session,
    *,
    patient_id: str,
    cycle_id: str,
    cycle_status: str = "active",
    with_primary_completed: bool = True,
) -> None:
    if session.get(Patient, patient_id) is None:
        session.add(Patient(patient_id=patient_id, status="active"))

    cycle = (
        session.query(MedicalCycle)
        .filter(MedicalCycle.cycle_id == cycle_id)
        .first()
    )
    if cycle is None:
        cycle = MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            status=cycle_status,
        )
        session.add(cycle)
    else:
        cycle.status = cycle_status
    session.commit()

    if not with_primary_completed:
        return

    repo = ModelReportRepository(session)
    if not repo.list_server_only(cycle_id, PREPARATORY_ANAMNESIS_REPORT_TYPE):
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"structured_narrative": f"Synthetic anamnesis for {patient_id}"},
        )
    if not repo.list_server_only(cycle_id, "chief_physician_internal"):
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
                "pro_general_shelf": "Maintain sleep, hydration, and daily rhythm.",
                "pro_training_shelf": "Moderate aerobic load.",
            },
        )
    if not repo.list_server_only(cycle_id, "deputy_chief_physician_internal"):
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3-flash-preview",
            report_type="deputy_chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": AegisAgentRole.DEPUTY_CHIEF_PHYSICIAN.value,
                "flash_general_shelf": "Baseline vitals stable.",
            },
        )
    if not repo.list_client_facing(cycle_id, "user_overall_report"):
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.1-pro-preview",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={"title": "Primary Summary", "summary": "Completed primary consilium."},
        )


def _build_mock_gateway(reply_provider: Callable[[int], str]) -> Tuple[GeminiGateway, Dict[str, int]]:
    counter = {"calls": 0}

    async def _handler(request: httpx.Request) -> httpx.Response:
        counter["calls"] += 1
        text = reply_provider(counter["calls"])
        return httpx.Response(200, json=_gemini_envelope(text))

    gw = GeminiGateway(
        api_key="test_mock_key_c3c2_1",
        transport=httpx.MockTransport(_handler),
        max_retries=1,
    )
    return gw, counter


def _make_device_session(
    patient_id: str,
    device_id: str = "dev_c3c2_1",
    scopes: Optional[List[str]] = None,
) -> DeviceSession:
    eff_scopes = frozenset(
        scopes
        or [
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
        device_id=device_id,
        family_id=f"fam_{patient_id}",
        jti=f"jti_{patient_id}_{device_id}",
        scope=" ".join(sorted(eff_scopes)),
        scopes=eff_scopes,
        issued_at=now,
        expires_at=now + timedelta(hours=2),
    )


# ==============================================================================
# A & B. REPEATED GET HISTORY & SERVER RESTART STABILITY (NO DB MUTATION ON READ)
# ==============================================================================


def test_ab_repeated_get_history_and_server_restart_preserve_exact_message_ids(tmp_path: Path):
    """
    Scenarios A & B:
    - Calling GET /api/v1/client/chat/athena/history twice returns identical message_id values.
    - Reading history does NOT mutate the database or create new ModelReport versions.
    - Disposing the SQLAlchemy engine and starting a fresh engine/session (simulating server
      restart) returns the exact same message_id values and latest_curator_message_id.
    """
    db_path = tmp_path / "c3c2_1_ab_restart.db"
    engine1, SessionFactory1 = _create_file_session_factory(db_path)
    patient_id = "pat_ab"
    cycle_id = "cycle_ab"

    fixed_now = datetime(2026, 11, 20, 10, 0, 0, tzinfo=timezone.utc)
    gw, _ = _build_mock_gateway(
        lambda n: _athena_reply_with_clinical_report(f"Приветствие и ответ Афины #{n}")
    )

    try:
        with SessionFactory1() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            svc = AthenaChatService(db=db, gateway=gw, now_provider=lambda: fixed_now)
            turn_resp = asyncio.run(
                svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        message="Доброе утро, Афина!",
                        event_type="user_message",
                        idempotency_key="idem_ab_1",
                    ),
                )
            )
            rep_repo = ModelReportRepository(db)
            version_before_reads = rep_repo.get_latest_version_number(
                cycle_id=cycle_id,
                report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
            )

            hist1 = svc.get_sanitized_history(patient_id=patient_id)
            hist2 = svc.get_sanitized_history(patient_id=patient_id)

            version_after_reads = rep_repo.get_latest_version_number(
                cycle_id=cycle_id,
                report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
            )

            assert version_after_reads == version_before_reads
            assert len(hist1.messages) == 2
            assert [m.message_id for m in hist1.messages] == [m.message_id for m in hist2.messages]
            assert all(m.message_id is not None and len(m.message_id) > 4 for m in hist1.messages)
            assert hist1.messages[0].message_id != hist1.messages[1].message_id
            assert hist1.messages[1].message_id == turn_resp.message_id
            saved_ids = [m.message_id for m in hist1.messages]
    finally:
        engine1.dispose()

    # Simulate full backend restart on the same SQLite database file
    engine2, SessionFactory2 = _create_file_session_factory(db_path)
    try:
        with SessionFactory2() as db2:
            svc2 = AthenaChatService(db=db2, gateway=gw, now_provider=lambda: fixed_now)
            hist_after_restart = svc2.get_sanitized_history(patient_id=patient_id)
            assert [m.message_id for m in hist_after_restart.messages] == saved_ids
            assert svc2.get_latest_curator_message_id(cycle_id) == turn_resp.message_id
    finally:
        engine2.dispose()


# ==============================================================================
# C. TWO MESSAGES WITH IDENTICAL TIMESTAMP (& IDENTICAL TEXT) -> DISTINCT IDs
# ==============================================================================


def test_c_two_messages_with_identical_timestamp_have_distinct_stable_ids(tmp_path: Path):
    """
    Scenario C:
    Two Athena messages persisted at the exact same timestamp (and even with
    identical text) receive distinct, stable message_ids.
    """
    db_path = tmp_path / "c3c2_1_c_same_ts.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_c"
    cycle_id = "cycle_c"
    same_iso = "2026-11-20T10:00:00+00:00"

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            weekly = WeeklyConsiliumService(db=db)
            weekly.save_athena_chat_message(
                cycle_id=cycle_id,
                sender="curator",
                text="Identical curator notification text",
                timestamp=same_iso,
            )
            weekly.save_athena_chat_message(
                cycle_id=cycle_id,
                sender="curator",
                text="Identical curator notification text",
                timestamp=same_iso,
            )

            chat_svc = AthenaChatService(db=db)
            hist = chat_svc.get_sanitized_history(patient_id=patient_id)
            assert len(hist.messages) == 2
            id_1 = hist.messages[0].message_id
            id_2 = hist.messages[1].message_id
            assert id_1 is not None and id_2 is not None
            assert id_1 != id_2
            # Authoritative order: latest_curator_message_id is the second appended message
            assert chat_svc.get_latest_curator_message_id(cycle_id) == id_2
    finally:
        engine.dispose()


# ==============================================================================
# D, E, F, G, H, I, J. INITIAL_GREETING, ROUTINE QUESTION, WEEKLY_WRAPUP,
#                      REFERRAL_REMINDER, MODE 2 & CASCADE STATUS PROGRESSION
# ==============================================================================


def test_defghij_all_curator_origins_receive_stable_ids_and_update_cascade_status_in_order(
    tmp_path: Path,
):
    """
    Scenarios D, E, F, G, H, I, J:
    Verifies that every patient-visible Athena origin receives a stable message_id
    in GET /api/v1/client/chat/athena/history and updates `latest_curator_message_id`
    in GET /api/v1/client/cascade/status in authoritative server order:
    - D: initial_greeting (via POST_PRIMARY_INIT / handle_turn)
    - E: routine question (first_planned_question / daily_pulse) + routine_reminder
    - F: weekly_wrapup
    - G: referral_reminder (168h follow-up reminder in client history)
    - H: Mode 2 reply (vitals_alert / workout-response)
    - I & J: GET /api/v1/client/cascade/status reflects the latest curator message ID
             after each new message, using authoritative server order (not lexicographical).
    """
    db_path = tmp_path / "c3c2_1_defghij.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_defghij"
    cycle_id = "cycle_defghij"

    current_time = {"dt": datetime(2026, 11, 20, 8, 0, 0, tzinfo=timezone.utc)}

    async def _structured_or_chat_handler(request: httpx.Request) -> httpx.Response:
        body_str = request.content.decode("utf-8", errors="ignore")
        if "application/json" in body_str or "responseSchema" in body_str:
            # Structured JSON output for weekly_wrapup or referral_reminder
            if "168-hour" in body_str or "follow-up reminder" in body_str.lower():
                payload = json.dumps(
                    {
                        "message": "Friendly reminder from Athena: please let me know when you visit your cardiologist."
                    }
                )
            else:
                payload = json.dumps(
                    {
                        "message": "Завершилась неделя сопровождения! Откройте Сейф (силуэт человека), чтобы изучить отчёт."
                    }
                )
            return httpx.Response(200, json=_gemini_envelope(payload))
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _athena_reply_with_clinical_report(
                    f"Сообщение Афины в {current_time['dt'].isoformat()}"
                )
            ),
        )

    gw = GeminiGateway(
        api_key="test_key_defghij",
        transport=httpx.MockTransport(_structured_or_chat_handler),
        max_retries=1,
    )

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[verify_client_token] = lambda: _make_device_session(patient_id)
    app.dependency_overrides[require_device_session] = lambda: _make_device_session(patient_id)
    app.dependency_overrides[chat_get_gateway] = lambda: gw
    app.dependency_overrides[cascade_get_gateway] = lambda: gw
    app.dependency_overrides[chat_get_now_provider] = lambda: (lambda: current_time["dt"])
    app.dependency_overrides[cascade_get_now_provider] = lambda: (lambda: current_time["dt"])

    client = TestClient(app)

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)

        # Before any messages: latest_curator_message_id is None
        status_0 = client.get("/api/v1/client/cascade/status")
        assert status_0.status_code == 200
        assert status_0.json()["latest_curator_message_id"] is None

        # (D) initial_greeting via POST_PRIMARY_INIT automation job
        with SessionFactory() as db:
            auto_svc = ClinicalAutomationService(
                db=db, gateway=gw, now_provider=lambda: current_time["dt"]
            )
            auto_svc.enqueue_or_get_job(
                patient_id=patient_id,
                cycle_id=cycle_id,
                job_type=AutomationJobType.POST_PRIMARY_INIT,
            )
            asyncio.run(auto_svc.process_due_jobs(discover=False))

        hist_d = client.get("/api/v1/client/chat/athena/history").json()["messages"]
        curator_d = [m for m in hist_d if m["sender"] == "curator"]
        assert len(curator_d) == 1
        greeting_msg_id = curator_d[0]["message_id"]
        assert greeting_msg_id is not None and greeting_msg_id.startswith("msg_")

        status_d = client.get("/api/v1/client/cascade/status").json()
        assert status_d["latest_curator_message_id"] == greeting_msg_id

        # HR-03A: Confirm daily_pulse is blocked before Stage 2 (first_planned_question)
        blocked_e = client.post(
            "/api/v1/client/chat/athena",
            json={
                "event_type": "daily_pulse",
                "sprint_number": 1,
                "sprint_day": 1,
                "idempotency_key": "idem_e_blocked_before_s2",
            },
        )
        assert blocked_e.status_code == 409

        # (E) Routine question via authoritative HR-03A Stage 2 (FIRST_PLANNED_QUESTION at T0 + 1m)
        current_time["dt"] += timedelta(minutes=1)
        with SessionFactory() as db:
            auto_svc_e = ClinicalAutomationService(
                db=db, gateway=gw, now_provider=lambda: current_time["dt"]
            )
            asyncio.run(auto_svc_e.process_due_jobs(discover=True))

        hist_e = client.get("/api/v1/client/chat/athena/history").json()["messages"]
        curator_e = [m for m in hist_e if m["sender"] == "curator"]
        assert len(curator_e) >= 2
        routine_msg_id = curator_e[-1]["message_id"]
        assert routine_msg_id != greeting_msg_id

        status_e = client.get("/api/v1/client/cascade/status").json()
        assert status_e["has_unanswered_routine_question"] is True
        assert status_e["active_routine_question_id"] is not None
        assert status_e["latest_curator_message_id"] == routine_msg_id

        # Answer routine question so day can advance cleanly
        current_time["dt"] += timedelta(minutes=10)
        resp_ans = client.post(
            "/api/v1/client/chat/athena",
            json={
                "message": "Чувствую себя бодро, спал 8 часов.",
                "event_type": "user_message",
                "idempotency_key": "idem_e_ans_1",
            },
        )
        assert resp_ans.status_code == 200
        ans_reply_id = resp_ans.json()["message_id"]
        assert client.get("/api/v1/client/cascade/status").json()["latest_curator_message_id"] == ans_reply_id

        # (H) Mode 2 reply (vitals_alert)
        current_time["dt"] += timedelta(minutes=15)
        resp_h = client.post(
            "/api/v1/client/chat/athena",
            json={
                "event_type": "vitals_alert",
                "vitals_alert": {
                    "current_pulse": 148,
                    "baseline_pulse": 72,
                    "measured_at": current_time["dt"].isoformat(),
                },
                "idempotency_key": "idem_h_mode2_1",
            },
        )
        assert resp_h.status_code == 200
        mode2_msg_id = resp_h.json()["message_id"]
        assert mode2_msg_id != ans_reply_id

        status_h = client.get("/api/v1/client/cascade/status").json()
        assert status_h["latest_curator_message_id"] == mode2_msg_id

        # (F) weekly_wrapup
        current_time["dt"] += timedelta(days=7)
        with SessionFactory() as db:
            rep_repo = ModelReportRepository(db)
            rep_repo.create_next_version(
                cycle_id=cycle_id,
                model="gemini-3.1-pro-preview",
                report_type=WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
                privacy_level=PrivacyLevel.CLIENT_FACING,
                content={
                    "title": "Week 1 Summary",
                    "summary": "Week 1 completed successfully.",
                    "highlights": ["Good sleep rhythm"],
                    "metrics": {"sprint_number": 1},
                },
            )
            chat_svc = AthenaChatService(
                db=db, gateway=gw, now_provider=lambda: current_time["dt"]
            )
            wrapup_resp = asyncio.run(
                chat_svc.send_weekly_wrapup_message(
                    cycle_id=cycle_id,
                    sprint_number=1,
                )
            )
            wrapup_msg_id = wrapup_resp.message_id

        status_f = client.get("/api/v1/client/cascade/status").json()
        assert status_f["latest_curator_message_id"] == wrapup_msg_id

        # (G) referral_reminder (168h after active referral creation)
        with SessionFactory() as db:
            weekly_svc = WeeklyConsiliumService(
                db=db, gateway=gw, now_provider=lambda: current_time["dt"]
            )
            sprint_id = f"sprint_{cycle_id}_w1"
            if db.get(WeeklySprint, sprint_id) is None:
                db.add(
                    WeeklySprint(
                        sprint_id=sprint_id,
                        cycle_id=cycle_id,
                        sprint_number=1,
                        status="completed",
                    )
                )
                db.commit()
            ref_report = weekly_svc.save_referral_lifecycle_state(
                cycle_id=cycle_id,
                patient_id=patient_id,
                sprint_id=sprint_id,
                sprint_number=1,
                decision=ProReferralDecision(
                    recommended=True,
                    urgency="routine",
                    target_specialties=["Cardiologist"],
                    clinical_reason_for_referral="Evaluate resting heart rate episodes",
                    observed_syndromes_or_trends=["Resting HR episodes"],
                    recommended_workup_for_doctor_discussion=["Bring 7-day HR log"],
                ),
            )
            assert ref_report is not None
            ref_id = str((ref_report.content or {})["referral_id"])

        # Advance 169 hours so referral reminder interval 1 becomes due
        current_time["dt"] += timedelta(hours=169)
        with SessionFactory() as db:
            chat_svc = AthenaChatService(
                db=db, gateway=gw, now_provider=lambda: current_time["dt"]
            )
            rem_resp = asyncio.run(
                chat_svc.send_referral_followup_reminder(
                    cycle_id=cycle_id,
                    referral_id=ref_id,
                    target_interval=1,
                )
            )
            assert rem_resp is not None
            referral_rem_msg_id = rem_resp.message_id

        status_g = client.get("/api/v1/client/cascade/status").json()
        assert status_g["latest_curator_message_id"] == referral_rem_msg_id

        # Authoritative order vs lexicographical order verification:
        # Append a curator message with a lexicographically smaller ID ("msg_0000000000000001")
        # after "msg_zzzzzzzzzzzzzzzz" and verify latest_curator_message_id uses server append order.
        with SessionFactory() as db:
            weekly_svc = WeeklyConsiliumService(
                db=db, gateway=gw, now_provider=lambda: current_time["dt"]
            )
            weekly_svc.save_athena_chat_message(
                cycle_id=cycle_id,
                sender="curator",
                text="Penultimate curator message",
                message_id="msg_zzzzzzzzzzzzzzzz",
            )
            weekly_svc.save_athena_chat_message(
                cycle_id=cycle_id,
                sender="curator",
                text="Authoritative last curator message",
                message_id="msg_0000000000000001",
            )

        status_order = client.get("/api/v1/client/cascade/status").json()
        assert status_order["latest_curator_message_id"] == "msg_0000000000000001"

        # Verify all collected curator IDs appear in GET /api/v1/client/chat/athena/history
        final_hist = client.get("/api/v1/client/chat/athena/history").json()["messages"]
        final_ids = [m["message_id"] for m in final_hist]
        for expected_id in [
            greeting_msg_id,
            routine_msg_id,
            ans_reply_id,
            mode2_msg_id,
            wrapup_msg_id,
            referral_rem_msg_id,
            "msg_zzzzzzzzzzzzzzzz",
            "msg_0000000000000001",
        ]:
            assert expected_id in final_ids
        assert len(final_ids) == len(set(final_ids)), "Every message_id in history must be unique!"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ==============================================================================
# K. USER MESSAGE & SERVER_ONLY REPORTS NEVER BECOME latest_curator_message_id
# ==============================================================================


def test_k_user_message_and_hidden_reports_never_exposed_as_latest_curator_message(
    tmp_path: Path,
):
    """
    Scenario K:
    - A user message appended after a curator message is NEVER returned as
      `latest_curator_message_id`.
    - `server_only` clinical reports (`athena_clinical_log`, `athena_chat_in_flight_lock`)
      never appear in `GET /chat/athena/history` or `latest_curator_message_id`.
    """
    db_path = tmp_path / "c3c2_1_k_user_filter.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_k"
    cycle_id = "cycle_k"

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            weekly = WeeklyConsiliumService(db=db)
            weekly.save_athena_chat_message(
                cycle_id=cycle_id,
                sender="curator",
                text="Curator question to patient",
                message_id="msg_curator_k1",
            )
            weekly.save_athena_chat_message(
                cycle_id=cycle_id,
                sender="user",
                text="Patient reply stored last in history",
                message_id="msg_u_patient_k2",
            )

            # Also write hidden SERVER_ONLY clinical log and in-flight lock
            rep_repo = ModelReportRepository(db)
            rep_repo.create_next_version(
                cycle_id=cycle_id,
                model="gemini-3-flash-preview",
                report_type=ATHENA_CLINICAL_LOG_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={"summary_for_master": "Hidden internal observation"},
            )
            rep_repo.create_next_version(
                cycle_id=cycle_id,
                model="lock",
                report_type=ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={"owner_id": "lock_owner_1", "in_flight": True},
            )

            chat_svc = AthenaChatService(db=db)
            assert chat_svc.get_latest_curator_message_id(cycle_id) == "msg_curator_k1"

            hist = chat_svc.get_sanitized_history(patient_id=patient_id)
            assert [m.message_id for m in hist.messages] == [
                "msg_curator_k1",
                "msg_u_patient_k2",
            ]
            for m in hist.messages:
                assert "Hidden internal observation" not in m.text
                assert "lock_owner_1" not in m.text
    finally:
        engine.dispose()


# ==============================================================================
# L & M. PATIENT ISOLATION, INITIAL/NEO CYCLE ISOLATION, AUTH & ZERO PHI IN IDs
# ==============================================================================


def test_lm_patient_and_neo_cycle_isolation_and_zero_phi_in_ids(tmp_path: Path):
    """
    Scenarios L & M:
    - Patient A never receives message_ids or latest_curator_message_id of Patient B.
    - Foreign cycle access is rejected with 404.
    - Unauthorized access (no session) is rejected with 401/403.
    - Transitioning from Initial Cycle 1 to Neo Cycle 2 isolates `latest_curator_message_id`
      and chat history so Cycle 1 message IDs do not leak into Neo Cycle 2.
    - No PHI or message text is ever embedded in `message_id`.
    """
    db_path = tmp_path / "c3c2_1_lm_isolation.db"
    engine, SessionFactory = _create_file_session_factory(db_path)

    active_session = {"session": _make_device_session("pat_A")}

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id="pat_A", cycle_id="cycle_A_init")
            _seed_patient_and_cycle(db, patient_id="pat_B", cycle_id="cycle_B_init")

            weekly = WeeklyConsiliumService(db=db)
            weekly.save_athena_chat_message(
                cycle_id="cycle_A_init",
                sender="curator",
                text="Secret clinical message for Patient A with sensitive marker 145/95",
            )
            weekly.save_athena_chat_message(
                cycle_id="cycle_B_init",
                sender="curator",
                text="Confidential message for Patient B",
            )

        # 1. Unauthorized call (without require_device_session override) -> 401
        unauth_client = TestClient(app)
        assert unauth_client.get("/api/v1/client/chat/athena/history").status_code == 401
        assert unauth_client.get("/api/v1/client/cascade/status").status_code == 401

        # 2. Authenticated as Patient A vs Patient B
        app.dependency_overrides[verify_client_token] = lambda: active_session["session"]
        app.dependency_overrides[require_device_session] = lambda: active_session["session"]
        client = TestClient(app)

        hist_a = client.get("/api/v1/client/chat/athena/history").json()
        status_a = client.get("/api/v1/client/cascade/status").json()
        msg_id_a = hist_a["messages"][0]["message_id"]
        assert status_a["latest_curator_message_id"] == msg_id_a
        assert "145" not in msg_id_a and "Secret" not in msg_id_a and "pat_A" not in msg_id_a

        active_session["session"] = _make_device_session("pat_B")
        hist_b = client.get("/api/v1/client/chat/athena/history").json()
        status_b = client.get("/api/v1/client/cascade/status").json()
        msg_id_b = hist_b["messages"][0]["message_id"]
        assert status_b["latest_curator_message_id"] == msg_id_b
        assert msg_id_a != msg_id_b

        # Cross-patient cycle query via service is rejected with 404
        with SessionFactory() as db:
            svc = AthenaChatService(db=db)
            with pytest.raises(Exception) as exc_info:
                svc.get_sanitized_history(patient_id="pat_A", cycle_id="cycle_B_init")
            assert getattr(exc_info.value, "status_code", None) == 404

        # 3. Initial Cycle -> Neo Cycle isolation for Patient A
        with SessionFactory() as db:
            old_cycle = db.query(MedicalCycle).filter_by(cycle_id="cycle_A_init").first()
            old_cycle.status = "completed"
            db.commit()
            _seed_patient_and_cycle(db, patient_id="pat_A", cycle_id="cycle_A_neo")

        active_session["session"] = _make_device_session("pat_A")
        status_a_neo_empty = client.get("/api/v1/client/cascade/status").json()
        assert status_a_neo_empty["active_cycle_id"] == "cycle_A_neo"
        assert status_a_neo_empty["latest_curator_message_id"] is None

        with SessionFactory() as db:
            weekly = WeeklyConsiliumService(db=db)
            weekly.save_athena_chat_message(
                cycle_id="cycle_A_neo",
                sender="curator",
                text="Welcome back to Neo Cycle 2!",
            )
            svc = AthenaChatService(db=db)
            # Querying archived Cycle 1 history still returns Cycle 1's message only,
            # never leaking Neo Cycle 2's message!
            archived_hist = svc.get_sanitized_history(
                patient_id="pat_A", cycle_id="cycle_A_init"
            )
            assert [m.message_id for m in archived_hist.messages] == [msg_id_a]

        status_a_neo = client.get("/api/v1/client/cascade/status").json()
        neo_msg_id = status_a_neo["latest_curator_message_id"]
        assert neo_msg_id is not None and neo_msg_id != msg_id_a
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ==============================================================================
# N & O. LEGACY CHAT HISTORY DETERMINISTIC IDs & BACKWARD COMPATIBILITY
# ==============================================================================


def test_no_legacy_chat_history_deterministic_ids_and_backward_compatibility(tmp_path: Path):
    """
    Scenarios N & O:
    - Legacy `athena_chat_history` records stored without `"message_id"` receive
      deterministic, stable `msg_leg_<16hex>` identifiers derived from immutable
      `(cycle_id, anchor_report_id, message_index, sender)`.
    - Two legacy messages with the exact same timestamp receive distinct deterministic IDs.
    - Reading legacy history does NOT write to the database.
    - Appending a new message after legacy messages preserves the exact deterministic IDs
      of the legacy messages.
    - Older clients / callers constructing `AthenaChatMessageItem(sender=..., text=..., timestamp=...)`
      without `message_id` continue to work without errors.
    """
    db_path = tmp_path / "c3c2_1_no_legacy.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_legacy"
    cycle_id = "cycle_legacy"

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            rep_repo = ModelReportRepository(db)
            # Directly insert a legacy v1 chat history report WITHOUT message_id fields
            rep_repo.create_next_version(
                cycle_id=cycle_id,
                model="gemini-3-flash-preview",
                report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "agent_role": AegisAgentRole.ATHENA_CURATOR.value,
                    "messages": [
                        {
                            "sender": "user",
                            "text": "[Initialization]: First introduction",
                            "timestamp": "2026-11-01T09:00:00+00:00",
                        },
                        {
                            "sender": "curator",
                            "text": "Legacy welcome from Athena",
                            "timestamp": "2026-11-01T09:00:00+00:00",
                        },
                        {
                            "sender": "curator",
                            "text": "Legacy follow-up with identical timestamp",
                            "timestamp": "2026-11-01T09:00:00+00:00",
                        },
                    ],
                },
            )

            svc = AthenaChatService(db=db)
            hist_1 = svc.get_sanitized_history(patient_id=patient_id)
            hist_2 = svc.get_sanitized_history(patient_id=patient_id)

            # DB version must remain 1 (read-only derivation)
            assert (
                rep_repo.get_latest_version_number(
                    cycle_id=cycle_id,
                    report_type=ATHENA_CHAT_HISTORY_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                )
                == 1
            )

            ids_1 = [m.message_id for m in hist_1.messages]
            ids_2 = [m.message_id for m in hist_2.messages]
            assert ids_1 == ids_2
            assert len(ids_1) == 3
            assert len(set(ids_1)) == 3
            assert all(mid is not None and mid.startswith("msg_leg_") for mid in ids_1)
            assert svc.get_latest_curator_message_id(cycle_id) == ids_1[2]

            # Append a new message -> legacy IDs at indices 0, 1, 2 remain unchanged!
            weekly = WeeklyConsiliumService(db=db)
            weekly.save_athena_chat_message(
                cycle_id=cycle_id,
                sender="curator",
                text="New message after legacy turns",
            )
            hist_after_append = svc.get_sanitized_history(patient_id=patient_id)
            assert [m.message_id for m in hist_after_append.messages[:3]] == ids_1
            new_id = hist_after_append.messages[3].message_id
            assert new_id is not None and new_id.startswith("msg_")
            assert svc.get_latest_curator_message_id(cycle_id) == new_id

        # Scenario O: Backward-compatible schema instantiation without message_id
        legacy_item = AthenaChatMessageItem(
            sender="curator",
            text="Legacy client item without message_id",
            timestamp="2026-11-20T10:00:00Z",
        )
        assert legacy_item.message_id is None
        assert legacy_item.sender == "curator"
    finally:
        engine.dispose()


# ==============================================================================
# P. IDEMPOTENT REPLAYS DO NOT CREATE NEW message_id VALUES
# ==============================================================================


def test_p_idempotent_athena_replays_preserve_exact_message_id(tmp_path: Path):
    """
    Scenario P:
    Repeating an idempotent Athena call (initial_greeting or user_message with the
    same idempotency_key) returns the exact original `message_id` and does NOT
    append duplicate messages or change `latest_curator_message_id`.
    """
    db_path = tmp_path / "c3c2_1_p_idempotent.db"
    engine, SessionFactory = _create_file_session_factory(db_path)
    patient_id = "pat_p"
    cycle_id = "cycle_p"
    fixed_now = datetime(2026, 11, 20, 11, 0, 0, tzinfo=timezone.utc)

    gw, counter = _build_mock_gateway(
        lambda n: _athena_reply_with_clinical_report(f"Ответ Афины #{n}")
    )

    try:
        with SessionFactory() as db:
            _seed_patient_and_cycle(db, patient_id=patient_id, cycle_id=cycle_id)
            svc = AthenaChatService(db=db, gateway=gw, now_provider=lambda: fixed_now)

            # 1. Initial greeting + replay
            g1 = asyncio.run(
                svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        event_type="initial_greeting",
                        idempotency_key=f"athena_init_greeting_{cycle_id}",
                    ),
                )
            )
            g2 = asyncio.run(
                svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        event_type="initial_greeting",
                        idempotency_key=f"athena_init_greeting_{cycle_id}",
                    ),
                )
            )
            assert g1.message_id == g2.message_id
            assert counter["calls"] == 1
            assert svc.get_latest_curator_message_id(cycle_id) == g1.message_id

            # 2. User message + idempotent replay
            u1 = asyncio.run(
                svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        message="Проверка идемпотентности ID",
                        event_type="user_message",
                        idempotency_key="idem_user_p1",
                    ),
                )
            )
            u2 = asyncio.run(
                svc.handle_turn(
                    patient_id=patient_id,
                    request=AthenaChatRequest(
                        message="Проверка идемпотентности ID",
                        event_type="user_message",
                        idempotency_key="idem_user_p1",
                    ),
                )
            )
            assert u1.message_id == u2.message_id
            assert counter["calls"] == 2
            assert svc.get_latest_curator_message_id(cycle_id) == u1.message_id

            hist = svc.get_sanitized_history(patient_id=patient_id)
            assert len(hist.messages) == 4  # 2 turns (greeting + user_message), zero duplicates
            assert hist.messages[1].message_id == g1.message_id
            assert hist.messages[3].message_id == u1.message_id
    finally:
        engine.dispose()
