from datetime import datetime, timezone
from typing import Dict, List, Tuple
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.models.device import Device
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.models.user_notification import DevicePushToken, UserNotificationEvent
from app.repositories.device_repository import DeviceRepository
from app.security.auth import DeviceSession, require_device_session
from app.services.user_notification_service import (
    FcmDeliveryResult,
    NOTIF_TYPE_ATHENA_MESSAGE,
    NOTIF_TYPE_WEEKLY_MEDICAL_UPDATE,
    NOTIF_TYPE_WELLNESS_DAILY,
    UserNotificationService,
    compute_deterministic_notification_id,
    compute_notification_patient_hash,
    set_notification_push_sender_override,
)


class _RecordingFcmSender:
    def __init__(self, *, fail_invalid: bool = False, fail_network: bool = False):
        self.calls: List[Tuple[str, Dict[str, str]]] = []
        self.fail_invalid = fail_invalid
        self.fail_network = fail_network

    def send_data_message(self, *, fcm_token: str, data: Dict[str, str]) -> FcmDeliveryResult:
        self.calls.append((fcm_token, dict(data)))
        if self.fail_invalid:
            return FcmDeliveryResult(
                ok=False,
                status_code=404,
                invalid_token=True,
                error_code="UNREGISTERED",
            )
        if self.fail_network:
            return FcmDeliveryResult(
                ok=False,
                status_code=0,
                invalid_token=False,
                error_code="ConnectTimeout",
            )
        return FcmDeliveryResult(ok=True, status_code=200, message_name="projects/test/messages/1")


def _make_session_factory():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _seed_patient_cycle_device(db, *, patient_id: str, cycle_id: str, device_id: str):
    now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    db.add(Patient(patient_id=patient_id))
    db.add(
        MedicalCycle(
            cycle_id=cycle_id,
            patient_id=patient_id,
            started_at=now,
            status="active",
        )
    )
    db.add(
        Device(
            device_id=device_id,
            patient_id=patient_id,
            device_name="Galaxy S24+",
            platform="android",
            is_active=True,
            paired_at=now,
        )
    )
    db.commit()


def test_three_notification_types_zero_phi_and_accumulation():
    SessionLocal = _make_session_factory()
    sender = _RecordingFcmSender()
    now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)

    with SessionLocal() as db:
        _seed_patient_cycle_device(db, patient_id="pat_1", cycle_id="cyc_1", device_id="dev_1")
        svc = UserNotificationService(db=db, sender=sender, now_provider=lambda: now)
        svc.register_device_token(
            device_id="dev_1",
            patient_id="pat_1",
            fcm_token="fcm_token_galaxy_s24_valid_0001",
        )

        # Two sequential Athena messages + 1 Wellness Daily + 1 Weekly Medical Update
        ev_a1 = svc.emit_athena_proactive_message(
            patient_id="pat_1",
            cycle_id="cyc_1",
            chat_id="chat_cyc_1_w1",
            message_id="msg_athena_001",
        )
        ev_a2 = svc.emit_athena_proactive_message(
            patient_id="pat_1",
            cycle_id="cyc_1",
            chat_id="chat_cyc_1_w1",
            message_id="msg_athena_002",
        )
        ev_w = svc.emit_wellness_daily_ready(
            patient_id="pat_1",
            cycle_id="cyc_1",
            report_id="rep_uwell_cyc_1_w1_d2_aaaa",
            calendar_week=1,
            calendar_day=2,
        )
        ev_wk = svc.emit_weekly_medical_update(
            patient_id="pat_1",
            cycle_id="cyc_1",
            sprint_id="spr_cyc_1_w1",
            sprint_number=1,
        )

        ids = {ev_a1.notification_id, ev_a2.notification_id, ev_w.notification_id, ev_wk.notification_id}
        assert len(ids) == 4
        assert len(sender.calls) == 4

        allowed_keys = {
            "schema_version",
            "notification_id",
            "notification_type",
            "patient_hash",
            "cycle_id",
            "entity_id",
            "chat_id",
            "message_id",
            "report_id",
            "calendar_week",
            "calendar_day",
            "sprint_id",
            "sprint_number",
            "created_at_utc",
        }
        expected_hash = compute_notification_patient_hash("pat_1")
        for token, data in sender.calls:
            assert token == "fcm_token_galaxy_s24_valid_0001"
            assert set(data.keys()) == allowed_keys
            assert data["patient_hash"] == expected_hash
            # Strictly ZERO raw patient_id or medical text keys
            assert "pat_1" not in data["patient_hash"]
            assert "body" not in data and "summary" not in data and "reply" not in data

        # Redelivering exact same event MUST be idempotent (0 extra FCM sends, same ID)
        ev_a1_dup = svc.emit_athena_proactive_message(
            patient_id="pat_1",
            cycle_id="cyc_1",
            chat_id="chat_cyc_1_w1",
            message_id="msg_athena_001",
        )
        assert ev_a1_dup.notification_id == ev_a1.notification_id
        assert len(sender.calls) == 4

        # Pending list contains all 4 accumulated events until acknowledged
        cid, pending = svc.list_pending_for_patient(patient_id="pat_1")
        assert cid == "cyc_1"
        assert len(pending) == 4
        assert {p.notification_type for p in pending} == {
            NOTIF_TYPE_ATHENA_MESSAGE,
            NOTIF_TYPE_WELLNESS_DAILY,
            NOTIF_TYPE_WEEKLY_MEDICAL_UPDATE,
        }


def test_patient_isolation_token_rebind_and_device_revocation():
    SessionLocal = _make_session_factory()
    sender = _RecordingFcmSender()

    with SessionLocal() as db:
        _seed_patient_cycle_device(db, patient_id="pat_A", cycle_id="cyc_A", device_id="dev_A")
        _seed_patient_cycle_device(db, patient_id="pat_B", cycle_id="cyc_B", device_id="dev_B")
        svc = UserNotificationService(db=db, sender=sender)

        # Shared physical phone FCM token first bound to Patient A
        shared_fcm = "shared_physical_phone_fcm_token_001"
        svc.register_device_token(device_id="dev_A", patient_id="pat_A", fcm_token=shared_fcm)

        # Patient B logs in on same physical phone -> Patient A's binding MUST be deactivated
        svc.register_device_token(device_id="dev_B", patient_id="pat_B", fcm_token=shared_fcm)

        # Emit for Patient A -> MUST NOT push to Patient B's phone!
        ev_a = svc.emit_athena_proactive_message(
            patient_id="pat_A",
            cycle_id="cyc_A",
            chat_id="chat_cyc_A_w1",
            message_id="msg_A_1",
        )
        assert ev_a.push_status == "no_tokens"
        assert len(sender.calls) == 0

        # Emit for Patient B -> pushes cleanly
        ev_b = svc.emit_athena_proactive_message(
            patient_id="pat_B",
            cycle_id="cyc_B",
            chat_id="chat_cyc_B_w1",
            message_id="msg_B_1",
        )
        assert ev_b.push_status == "sent"
        assert len(sender.calls) == 1
        assert sender.calls[0][1]["patient_hash"] == compute_notification_patient_hash("pat_B")

        # Patient B cannot acknowledge Patient A's notification
        acked = svc.acknowledge_notifications(
            patient_id="pat_B",
            notification_ids=[ev_a.notification_id],
        )
        assert acked == 0

        # Revoking Device B via DeviceRepository immediately deactivates its FCM token
        DeviceRepository(db).revoke_device("dev_B", commit=True)
        ev_b2 = svc.emit_athena_proactive_message(
            patient_id="pat_B",
            cycle_id="cyc_B",
            chat_id="chat_cyc_B_w1",
            message_id="msg_B_2",
        )
        assert ev_b2.push_status == "no_tokens"
        assert len(sender.calls) == 1


def test_invalid_fcm_token_auto_deactivated_and_offline_recovery():
    SessionLocal = _make_session_factory()
    failing_sender = _RecordingFcmSender(fail_invalid=True)

    with SessionLocal() as db:
        _seed_patient_cycle_device(db, patient_id="pat_2", cycle_id="cyc_2", device_id="dev_2")
        svc = UserNotificationService(db=db, sender=failing_sender)
        svc.register_device_token(
            device_id="dev_2",
            patient_id="pat_2",
            fcm_token="stale_unregistered_fcm_token_001",
        )
        ev = svc.emit_wellness_daily_ready(
            patient_id="pat_2",
            cycle_id="cyc_2",
            report_id="rep_uwell_2",
            calendar_week=1,
            calendar_day=3,
        )
        assert ev.push_status == "failed"

        tok_row = db.execute(
            select(DevicePushToken).where(DevicePushToken.device_id == "dev_2")
        ).scalar_one()
        assert tok_row.is_active is False

        # Event remains recoverable via pending endpoint even when FCM failed offline
        _, pending = svc.list_pending_for_patient(patient_id="pat_2")
        assert [p.notification_id for p in pending] == [ev.notification_id]

        # Ack marks it delivered and clears it from pending
        assert svc.acknowledge_notifications(patient_id="pat_2", notification_ids=[ev.notification_id]) == 1
        _, pending_after = svc.list_pending_for_patient(patient_id="pat_2")
        assert pending_after == []


def test_client_notifications_router_endpoints_end_to_end():
    SessionLocal = _make_session_factory()
    sender = _RecordingFcmSender()
    set_notification_push_sender_override(sender)

    with SessionLocal() as seed_db:
        _seed_patient_cycle_device(seed_db, patient_id="pat_api", cycle_id="cyc_api", device_id="dev_api")

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    def _override_session():
        now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
        return DeviceSession(
            device_id="dev_api",
            patient_id="pat_api",
            jti="jti_api_1",
            family_id="fam_api_1",
            scope="reports:read vitals:write",
            scopes=frozenset({"reports:read", "vitals:write"}),
            issued_at=int(now.timestamp()),
            expires_at=int(now.timestamp()) + 3600,
        )

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[require_device_session] = _override_session
    try:
        client = TestClient(app)

        # 1. Register FCM token
        r_reg = client.post(
            "/api/v1/client/notifications/device-token",
            json={"fcm_token": "valid_android_fcm_token_abcdef123456", "platform": "android"},
        )
        assert r_reg.status_code == 200
        assert r_reg.json()["registered"] is True

        # 2. Emit event server-side
        with SessionLocal() as db:
            ev = UserNotificationService(db=db).emit_weekly_medical_update(
                patient_id="pat_api",
                cycle_id="cyc_api",
                sprint_id="spr_api_1",
                sprint_number=1,
            )
            assert ev is not None
            assert ev.push_status == "sent"

        # 3. Fetch pending
        r_pend = client.get("/api/v1/client/notifications/pending")
        assert r_pend.status_code == 200
        body = r_pend.json()
        assert body["cycle_id"] == "cyc_api"
        assert len(body["notifications"]) == 1
        nid = body["notifications"][0]["notification_id"]
        assert nid == compute_deterministic_notification_id(
            patient_id="pat_api",
            cycle_id="cyc_api",
            notification_type=NOTIF_TYPE_WEEKLY_MEDICAL_UPDATE,
            entity_id="spr_api_1",
        )

        # 4. Ack
        r_ack = client.post("/api/v1/client/notifications/ack", json={"notification_ids": [nid]})
        assert r_ack.status_code == 200
        assert r_ack.json()["acknowledged_count"] == 1

        # 5. Pending now empty
        assert client.get("/api/v1/client/notifications/pending").json()["notifications"] == []

        # 6. Unregister token on logout
        r_del = client.delete("/api/v1/client/notifications/device-token")
        assert r_del.status_code == 200
        assert r_del.json()["unregistered"] is True
    finally:
        app.dependency_overrides.clear()
        set_notification_push_sender_override(None)


def test_alembic_0011_migration_creates_notification_tables(tmp_path):
    from sqlalchemy import inspect as sa_inspect
    from app.database import init_db

    db_file = tmp_path / "notif01_migration_test.db"
    mig_engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    init_db(mig_engine)
    tables = set(sa_inspect(mig_engine).get_table_names())
    assert "device_push_tokens" in tables
    assert "user_notification_events" in tables
    mig_engine.dispose()
