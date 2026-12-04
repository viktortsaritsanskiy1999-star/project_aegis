"""Add indexed deduplication hashes and soft-deletion flag to health_measurements (S3)

Revision ID: 0009_measurement_dedup_and_deletion
Revises: 0008_encrypted_measurements_and_blind_index
Create Date: 2026-12-04 10:45:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0009_measurement_dedup_and_deletion"
down_revision: Union[str, None] = "0008_encrypted_measurements_and_blind_index"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "health_measurements",
        sa.Column("idempotency_key_hash", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "health_measurements",
        sa.Column("external_record_hash", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "health_measurements",
        sa.Column("is_deleted", sa.Boolean(), nullable=True, server_default=sa.text("0")),
    )
    op.create_index(
        "ix_health_measurements_cycle_idem_hash",
        "health_measurements",
        ["cycle_id", "idempotency_key_hash"],
        unique=False,
    )
    op.create_index(
        "ix_health_measurements_cycle_ext_hash",
        "health_measurements",
        ["cycle_id", "external_record_hash"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_health_measurements_cycle_ext_hash",
        table_name="health_measurements",
    )
    op.drop_index(
        "ix_health_measurements_cycle_idem_hash",
        table_name="health_measurements",
    )
    op.drop_column("health_measurements", "is_deleted")
    op.drop_column("health_measurements", "external_record_hash")
    op.drop_column("health_measurements", "idempotency_key_hash")
