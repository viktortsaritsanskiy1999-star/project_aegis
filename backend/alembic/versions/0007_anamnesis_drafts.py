"""Add anamnesis_drafts table for secure card-by-card draft synchronization

Revision ID: 0007_anamnesis_drafts
Revises: 0006_google_identity_and_beta_whitelist
Create Date: 2026-11-17 08:30:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0007_anamnesis_drafts"
down_revision: Union[str, None] = "0006_google_identity_and_beta_whitelist"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "anamnesis_drafts",
        sa.Column("draft_id", sa.String(length=64), primary_key=True),
        sa.Column("patient_id", sa.String(length=64), nullable=False),
        sa.Column("draft_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("client_sequence", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_completed_card", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("draft_data", sa.JSON(), nullable=False),
        sa.Column("is_finalized", sa.Boolean(), nullable=False, server_default="0"),
        sa.Column("finalized_cycle_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["patient_id"], ["patients.patient_id"], ondelete="CASCADE"),
    )
    op.create_index("ix_anamnesis_drafts_draft_id", "anamnesis_drafts", ["draft_id"], unique=False)
    op.create_index("ix_anamnesis_drafts_patient_id", "anamnesis_drafts", ["patient_id"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_anamnesis_drafts_patient_id", table_name="anamnesis_drafts")
    op.drop_index("ix_anamnesis_drafts_draft_id", table_name="anamnesis_drafts")
    op.drop_table("anamnesis_drafts")
