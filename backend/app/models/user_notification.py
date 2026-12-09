from datetime import datetime, timezone
from typing import Optional
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base


class DevicePushToken(Base):
    """
    Active FCM registration token bound to a paired mobile device and patient.

    Security & Patient Isolation Invariants:
    - Each active `fcm_token` belongs to at most one `(device_id, patient_id)`.
    - Registering a token for patient B automatically deactivates any prior binding of
      that same physical `fcm_token` to patient A or another device.
    - Dispatch additionally joins `devices` (`is_active == True` and `patient_id == event.patient_id`).
    """

    __tablename__ = "device_push_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("devices.device_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    patient_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("patients.patient_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    fcm_token: Mapped[str] = mapped_column(
        String(512),
        nullable=False,
        index=True,
    )
    platform: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="android",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        index=True,
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    __table_args__ = (
        UniqueConstraint("device_id", "platform", name="uq_device_push_tokens_device_platform"),
        Index("ix_device_push_tokens_patient_active", "patient_id", "is_active"),
    )


class UserNotificationEvent(Base):
    """
    Durable, idempotent outbox record for NOTIF-01 user notifications.

    Supports strictly three notification types:
    - `athena_message`
    - `wellness_daily`
    - `weekly_medical_update`

    Privacy Invariant:
    - Stores ONLY opaque identifiers (`notification_id`, `patient_id`, `cycle_id`,
      `entity_id`, `chat_id`, `message_id`, `report_id`, `calendar_week`, `calendar_day`,
      `sprint_id`, `sprint_number`). NEVER stores or transmits medical text or PHI.
    """

    __tablename__ = "user_notification_events"

    notification_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    patient_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("patients.patient_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    cycle_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("medical_cycles.cycle_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    notification_type: Mapped[str] = mapped_column(String(32), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(128), nullable=False)

    chat_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    message_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    report_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    calendar_week: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    calendar_day: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sprint_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    sprint_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    push_status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    push_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_push_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_push_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    acknowledged_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        index=True,
    )

    __table_args__ = (
        UniqueConstraint(
            "patient_id",
            "cycle_id",
            "notification_type",
            "entity_id",
            name="uq_user_notif_patient_cycle_type_entity",
        ),
        Index(
            "ix_user_notif_patient_cycle_ack_created",
            "patient_id",
            "cycle_id",
            "acknowledged_at",
            "created_at",
        ),
    )
