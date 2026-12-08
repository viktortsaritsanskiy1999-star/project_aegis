"""
Phase 1 Regression Tests — Mode 2 Thread Consolidation, Prompt-Leak Prevention,
emergency_chat_id Contract, and Independence from Standard Chat / Manual SOS / Conversational Emergency.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Dict

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers import client_chat as client_chat_router
from app.routers import vitals as vitals_router
from app.schemas.privacy import PrivacyLevel
from app.security.auth import DeviceSession, verify_client_token
from app.services.gemini_gateway import GeminiGateway


class _Clock:
    def __init__(self, dt: datetime) -> None:
        self._now = dt

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: Any) -> None:
        self._now += timedelta(**kwargs)


def _reply(text: str, status_str: str = "ALERT", red_flags: bool = False) -> Dict[str, Any]:
    full = (
        f"{text}\n\n[CLINICAL_REPORT]\n"
        f'{{"status": "{status_str}", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
        f'"adherence_to_plan": "UNKNOWN", "red_flags": {str(red_flags).lower()}, '
        '"summary_for_master": "Mode 2 regression"}}\n[/CLINICAL_REPORT]'
    )
    if red_flags:
        full += "\n[EMERGENCY_TRIGGER]"
    return {"candidates": [{"content": {"parts": [{"text": full}], "role": "model"}, "finishReason": "STOP"}]}


def _make_session(patient_id: str) -> DeviceSession:
    now_dt = datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc)
    scopes = ["vitals:write", "vitals:read", "chat:read", "chat:write", "cycle:read"]
    return DeviceSession(
        patient_id=patient_id,
        device_id="dev_phase1_m2",
        jti="jti_phase1_m2",
        family_id="fam_phase1_m2",
        scope=" ".join(scopes),
        scopes=frozenset(scopes),
        issued_at=now_dt,
        expires_at=now_dt + timedelta(hours=2),
    )


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()
        Base.metadata.drop_all(bind=engine)


@pytest.mark.anyio
async def test_phase1_mode2_single_emergency_thread_and_zero_prompt_leak(
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)
    clock = _Clock(datetime(2026, 11, 20, 10, 0, tzinfo=timezone.utc))
    patient_id = "pat_phase1_m2_01"
    cycle_id = "cyc_phase1_m2_01"

    PatientRepository(db_session).create(patient_id=patient_id, status="active")
    MedicalCycleRepository(db_session).create(cycle_id=cycle_id, patient_id=patient_id, status="active")
    ModelReportRepository(db_session).create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={"title": "Overview", "summary": "Baseline HR 68", "metrics": {"min_pessimum_bpm": 46, "max_pessimum_bpm": 112, "max_spike_delta_bpm": 28}},
        commit=True,
    )
    from tests.hr03a_test_helpers import seed_athena_two_stage_activation
    seed_athena_two_stage_activation(
        db_session,
        cycle_id,
        at_time=clock.now() - timedelta(minutes=5),
        include_chief_if_missing=True,
        commit=True,
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_reply("Пожалуйста, присядьте и дышите спокойно."))

    gw = GeminiGateway(api_key="mock-phase1", transport=httpx.MockTransport(handler), max_retries=1, sleep_func=lambda _: asyncio.sleep(0))

    from app.security.auth import require_device_session
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[vitals_router.get_gemini_gateway] = lambda: gw
    app.dependency_overrides[vitals_router.get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[client_chat_router.get_gemini_gateway] = lambda: gw
    app.dependency_overrides[client_chat_router.get_server_now_provider] = lambda: clock.now
    app.dependency_overrides[verify_client_token] = lambda: _make_session(patient_id)
    app.dependency_overrides[require_device_session] = lambda: _make_session(patient_id)

    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as ac:
            hdr = {"Authorization": "Bearer mock"}

            # 1. Baseline + HR spike -> creates emergency episode & posts initial alert into emergency thread
            assert (await ac.post("/api/v1/vitals/measurement", headers=hdr, json={"cycle_id": cycle_id, "measured_at": clock.now().isoformat(), "pulse": 68, "spo2": 98, "source": "watch_sensor"})).status_code == 201
            clock.advance(minutes=3)
            assert (await ac.post("/api/v1/vitals/measurement", headers=hdr, json={"cycle_id": cycle_id, "measured_at": clock.now().isoformat(), "pulse": 152, "spo2": 94, "source": "watch_sensor"})).status_code == 201

            # 2. User answers "Нет, я не тренируюсь"
            clock.advance(seconds=30)
            r_no = await ac.post(
                "/api/v1/vitals/mode2/workout-response",
                headers={**hdr, "Idempotency-Key": "p1-m2-no-1"},
                json={"cycle_id": cycle_id, "is_workout": False, "user_message": "Нет, я не тренируюсь", "trigger_pulse": 152, "spo2": 94, "measured_at": clock.now().isoformat()},
            )
            assert r_no.status_code == 200
            ep_json = r_no.json()
            emg_chat_id = ep_json["emergency_chat_id"]
            assert emg_chat_id == f"chat_{cycle_id}_emg_{ep_json['episode_id']}"

            # 3. Verify Weekly Chat has ZERO Mode 2 messages (no thread-split! w1 isn't even created by Mode 2)
            r_w1 = await ac.get(f"/api/v1/client/chat/athena/history?chat_id=chat_{cycle_id}_w1", headers=hdr)
            assert r_w1.status_code == 404 or len(r_w1.json().get("messages", [])) == 0

            # 4. Verify Emergency Chat contains ALL Mode 2 messages with ZERO leaked LLM instructions
            emg_hist = (await ac.get(f"/api/v1/client/chat/athena/history?chat_id={emg_chat_id}", headers=hdr)).json()
            assert emg_hist["chat_type"] == "emergency"
            msgs = emg_hist["messages"]
            # msg 0: initial vitals_alert curator reply (NO synthetic [Vitals Alert] user bubble)
            # msg 1: clean patient text "Нет, я не тренируюсь" (NO [Mode 2 Update], NO LLM prompt!)
            # msg 2: workout-response curator reply
            assert len(msgs) == 3
            assert msgs[0]["sender"] == "curator"
            assert msgs[1]["sender"] == "user"
            assert msgs[1]["text"] == "Нет, я не тренируюсь"
            assert msgs[2]["sender"] == "curator"
            for m in msgs:
                assert "[Mode 2 Update]" not in m["text"]
                assert "[Vitals Alert]" not in m["text"]
                assert "ТРЕВОЖНЫЙ СИГНАЛ" not in m["text"]
                assert "Не ставьте диагнозов" not in m["text"]

            # 5. Sustained normalization closes episode and appends ONLY curator reply (no prompt leak)
            clock.advance(minutes=3)
            await ac.post("/api/v1/vitals/measurement", headers=hdr, json={"cycle_id": cycle_id, "measured_at": clock.now().isoformat(), "pulse": 74, "spo2": 98, "source": "watch_sensor"})
            clock.advance(minutes=2)
            await ac.post("/api/v1/vitals/measurement", headers=hdr, json={"cycle_id": cycle_id, "measured_at": clock.now().isoformat(), "pulse": 72, "spo2": 99, "source": "watch_sensor"})
            assert (await ac.get(f"/api/v1/vitals/mode2/active?cycle_id={cycle_id}", headers=hdr)).json() is None

            emg_hist_after = (await ac.get(f"/api/v1/client/chat/athena/history?chat_id={emg_chat_id}", headers=hdr)).json()
            user_msgs = [m for m in emg_hist_after["messages"] if m["sender"] == "user"]
            assert [m["text"] for m in user_msgs] == ["Нет, я не тренируюсь"]
            for m in emg_hist_after["messages"]:
                assert "Сводка телеметрии" not in m["text"]
                assert "Стойкая нормализация" not in m["text"]
                assert "ЗАПРЕЩЕНО" not in m["text"]

            # 6. Standard Weekly Chat & Manual SOS remain completely independent
            r_std = await ac.post(
                "/api/v1/client/chat/athena",
                headers={**hdr, "Idempotency-Key": "p1-std-1"},
                json={"event_type": "user_message", "chat_id": f"chat_{cycle_id}_w1", "message": "I feel good today."},
            )
            assert r_std.status_code == 200
            assert r_std.json()["chat_type"] == "weekly"

            r_sos = await ac.post(
                "/api/v1/client/chat/athena/emergency/sos",
                headers=hdr,
                json={"action": "start", "confirmed": True, "cycle_id": cycle_id, "initial_message": "Manual SOS check"},
            )
            assert r_sos.status_code == 200
            assert r_sos.json()["chat_type"] == "emergency"
    finally:
        app.dependency_overrides.clear()
