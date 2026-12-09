import pytest
from datetime import datetime, timezone
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.medical_cycle import MedicalCycle
from app.schemas.privacy import PrivacyLevel
from app.models.patient import Patient
from app.repositories.report_repository import ModelReportRepository
from app.services.athena_chat_service import AthenaChatService
from app.services.wellness_daily_service import (
    PATIENT_TIMEZONE_REPORT_TYPE,
    WellnessDailyService,
)


def _make_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)()


class _StubGateway:
    def __init__(self, raw_text: str):
        self._raw_text = raw_text

    async def generate_raw_text(self, **kwargs):
        return self._raw_text


class TestDefect3MalformedAthenaJsonRejection:
    @pytest.mark.parametrize(
        "raw",
        [
            "{not_valid_json_truncated",
            '{"reply": "truncated',
            '{"status": "NORMAL", "summary": "raw json object"}',
            "```json\n{\"status\": \"NORMAL\"}\n```",
            "```json\n{\"truncated\": ",
        ],
    )
    def test_detects_malformed_or_raw_json_replies(self, raw):
        assert AthenaChatService._is_malformed_or_raw_json_reply(raw) is True

    @pytest.mark.parametrize(
        "raw",
        [
            "Thank you for the clear update — I have logged your status.",
            "Понял, продолжайте наблюдение.\n\n[CLINICAL_REPORT]\n{\"status\": \"NORMAL\"}\n[/CLINICAL_REPORT]",
            "[Option 1] Всё хорошо\n[Option 2] Есть усталость",
            "Ваш пульс в норме (обычно 65–75 уд/мин). Если будут вопросы — пишите.",
            "Note: value {72 bpm} is within expected range.",
        ],
    )
    def test_preserves_valid_plain_text_replies(self, raw):
        assert AthenaChatService._is_malformed_or_raw_json_reply(raw) is False

    @pytest.mark.asyncio
    async def test_execute_generation_raises_502_on_malformed_json_non_emergency(self):
        db = _make_session()
        svc = AthenaChatService(db=db, gateway=_StubGateway("{not_valid_json_truncated"))
        with pytest.raises(HTTPException) as exc_info:
            await svc._execute_generation_with_fallback(
                contents=[{"role": "user", "parts": [{"text": "hello"}]}],
                system_instruction="test",
                pre_emergency=False,
            )
        assert exc_info.value.status_code == 502

    @pytest.mark.asyncio
    async def test_execute_generation_uses_emergency_fallback_on_malformed_json_in_emergency(self):
        db = _make_session()
        svc = AthenaChatService(db=db, gateway=_StubGateway("{not_valid_json_truncated"))
        text, used_fallback = await svc._execute_generation_with_fallback(
            contents=[{"role": "user", "parts": [{"text": "боль в груди"}]}],
            system_instruction="test",
            pre_emergency=True,
        )
        assert used_fallback is True
        assert "[EMERGENCY_TRIGGER]" in text
        assert "{not_valid_json_truncated" not in text


class TestDefect5TimezoneCarryoverOnNeoActivation:
    def test_neo_activation_inherits_prior_cycle_timezone(self):
        from app.services.neo_activation_service import NeoConsiliumActivationService

        db = _make_session()
        now_dt = datetime(2027, 1, 6, 12, 0, 0, tzinfo=timezone.utc)
        db.add(Patient(patient_id="pat_tz_1", status="active"))
        cyc1 = MedicalCycle(cycle_id="cyc_1", patient_id="pat_tz_1", status="active")
        db.add(cyc1)
        db.commit()

        # Save authoritative timezone while Cycle 1 is active, then close Cycle 1 and start Cycle 2 NEO
        wellness = WellnessDailyService(db=db, now_provider=lambda: now_dt)
        wellness.save_patient_timezone(
            cycle_id="cyc_1",
            timezone_name="Asia/Ho_Chi_Minh",
            patient_id="pat_tz_1",
            commit=True,
        )
        cyc1.status = "completed"
        db.add(MedicalCycle(cycle_id="cyc_2", patient_id="pat_tz_1", status="pending_reassessment"))
        db.commit()

        # Verify Cycle 2 has no timezone yet
        repo = ModelReportRepository(db)
        assert repo.list_server_only(cycle_id="cyc_2", report_type=PATIENT_TIMEZONE_REPORT_TYPE) == []

        # Run the exact inheritance logic via helper or mocked preconditions
        # Seed minimal preconditions for activate_prepared_neo
        from app.services.primary_consilium_service import SYSTEM_KEYS

        repo.create_next_version(
            cycle_id="cyc_2",
            model="aegis-neo",
            report_type="neo_cycle_lineage",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"previous_cycle_id": "cyc_1", "prior_cycle_ids": ["cyc_1"]},
            commit=True,
        )
        repo.create_next_version(
            cycle_id="cyc_2",
            model="aegis-neo",
            report_type="neo_consilium_execution_log",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"is_prepared": True, "status": "prepared", "is_activated": False},
            commit=True,
        )
        for sk in SYSTEM_KEYS:
            repo.create_next_version(
                cycle_id="cyc_2",
                model="gemini-3.5-flash-lite",
                report_type=f"system_specialist_{sk}",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={"system_key": sk, "summary": "ok"},
                commit=True,
            )
            repo.create_next_version(
                cycle_id="cyc_2",
                model="gemini-4-neon",
                report_type=f"system_user_report_{sk}",
                privacy_level=PrivacyLevel.CLIENT_FACING,
                content={"title": sk, "summary": "ok"},
                commit=True,
            )
        repo.create_next_version(
            cycle_id="cyc_2",
            model="gemini-4-neon",
            report_type="deputy_chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"flash_general_shelf": "deputy shelf"},
            commit=True,
        )
        repo.create_next_version(
            cycle_id="cyc_2",
            model="gemini-4-argon",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "flash_quality_review": {"approved_for_publication": True},
                "pro_general_shelf": "chief strategy",
                "pro_training_shelf": "audit",
                "vitals_thresholds": {
                    "min_pessimum_bpm": 46,
                    "max_pessimum_bpm": 112,
                    "max_spike_delta_bpm": 28,
                },
            },
            commit=True,
        )
        repo.create_next_version(
            cycle_id="cyc_2",
            model="gemini-4-argon",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": "NEO Overview",
                "summary": "ok",
                "metrics": {
                    "min_pessimum_bpm": 46,
                    "max_pessimum_bpm": 112,
                    "max_spike_delta_bpm": 28,
                },
            },
            commit=True,
        )

        act = NeoConsiliumActivationService(db=db, now_provider=lambda: now_dt)
        resp = act.activate_prepared_neo(cycle_id="cyc_2", patient_id="pat_tz_1")
        assert resp.status == "active"
        assert db.query(MedicalCycle).filter_by(cycle_id="cyc_2").first().status == "active"
        assert wellness.get_patient_timezone("cyc_2") == "Asia/Ho_Chi_Minh"
