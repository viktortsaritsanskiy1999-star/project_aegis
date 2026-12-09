"""Add device_push_tokens and user_notification_events tables for NOTIF-01

Revision ID: 0011_user_notifications_and_push_tokens
Revises: 0010_telemetry_hr_chunks_and_indexes
Create Date: 2026-12-09 18:50:00.000000
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "0011_user_notifications_and_push_tokens"
down_revision: Union[str, None] = "0010_telemetry_hr_chunks_and_indexes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    if "device_push_tokens" not in existing_tables:
        op.create_table(
            "device_push_tokens",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("device_id", sa.String(length=64), nullable=False),
            sa.Column("patient_id", sa.String(length=64), nullable=False),
            sa.Column("fcm_token", sa.String(length=512), nullable=False),
            sa.Column("platform", sa.String(length=32), nullable=False, server_default="android"),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("1")),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["device_id"], ["devices.device_id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["patient_id"], ["patients.patient_id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("device_id", "platform", name="uq_device_push_tokens_device_platform"),
        )
        op.create_index("ix_device_push_tokens_device_id", "device_push_tokens", ["device_id"], unique=False)
        op.create_index("ix_device_push_tokens_patient_id", "device_push_tokens", ["patient_id"], unique=False)
        op.create_index("ix_device_push_tokens_fcm_token", "device_push_tokens", ["fcm_token"], unique=False)
        op.create_index("ix_device_push_tokens_is_active", "device_push_tokens", ["is_active"], unique=False)
        op.create_index(
            "ix_device_push_tokens_patient_active",
            "device_push_tokens",
            ["patient_id", "is_active"],
            unique=False,
        )

    if "user_notification_events" not in existing_tables:
        op.create_table(
            "user_notification_events",
            sa.Column("notification_id", sa.String(length=64), nullable=False),
            sa.Column("patient_id", sa.String(length=64), nullable=False),
            sa.Column("cycle_id", sa.String(length=64), nullable=False),
            sa.Column("notification_type", sa.String(length=32), nullable=False),
            sa.Column("entity_id", sa.String(length=128), nullable=False),
            sa.Column("chat_id", sa.String(length=128), nullable=True),
            sa.Column("message_id", sa.String(length=128), nullable=True),
            sa.Column("report_id", sa.String(length=128), nullable=True),
            sa.Column("calendar_week", sa.Integer(), nullable=True),
            sa.Column("calendar_day", sa.Integer(), nullable=True),
            sa.Column("sprint_id", sa.String(length=128), nullable=True),
            sa.Column("sprint_number", sa.Integer(), nullable=True),
            sa.Column("push_status", sa.String(length=32), nullable=False, server_default="pending"),
            sa.Column("push_attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_push_attempt_at", sa.DateTime(), nullable=True),
            sa.Column("last_push_error", sa.Text(), nullable=True),
            sa.Column("acknowledged_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["patient_id"], ["patients.patient_id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["cycle_id"], ["medical_cycles.cycle_id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("notification_id"),
            sa.UniqueConstraint(
                "patient_id",
                "cycle_id",
                "notification_type",
                "entity_id",
                name="uq_user_notif_patient_cycle_type_entity",
            ),
        )
        op.create_index("ix_user_notification_events_patient_id", "user_notification_events", ["patient_id"], unique=False)
        op.create_index("ix_user_notification_events_cycle_id", "user_notification_events", ["cycle_id"], unique=False)
        op.create_index("ix_user_notification_events_created_at", "user_notification_events", ["created_at"], unique=False)
        op.create_index(
            "ix_user_notif_patient_cycle_ack_created",
            "user_notification_events",
            ["patient_id", "cycle_id", "acknowledged_at", "created_at"],
            unique=False,
        )


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())
    if "user_notification_events" in existing_tables:
        op.drop_table("user_notification_events")
    if "device_push_tokens" in existing_tables:
        op.drop_table("device_push_tokens")
