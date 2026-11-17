"""Encrypt HealthMeasurement payload and add BetaAccessWhitelist blind index

Revision ID: 0008_encrypted_measurements_and_blind_index
Revises: 0007_anamnesis_drafts
Create Date: 2026-11-17 17:45:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0008_encrypted_measurements_and_blind_index"
down_revision: Union[str, None] = "0007_anamnesis_drafts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. health_measurements: record_uuid (stable AAD anchor) + encrypted_payload (AEAD envelope)
    op.add_column(
        "health_measurements",
        sa.Column("record_uuid", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "health_measurements",
        sa.Column("encrypted_payload", sa.JSON(), nullable=True),
    )
    op.create_index(
        "ix_health_measurements_record_uuid",
        "health_measurements",
        ["record_uuid"],
        unique=True,
    )

    # 2. beta_access_whitelist: blind index + Text identifier_value for encrypted emails
    op.add_column(
        "beta_access_whitelist",
        sa.Column("identifier_blind_index", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "ix_beta_access_whitelist_identifier_blind_index",
        "beta_access_whitelist",
        ["identifier_blind_index"],
        unique=False,
    )
    with op.batch_alter_table("beta_access_whitelist", schema=None) as batch_op:
        batch_op.alter_column(
            "identifier_value",
            existing_type=sa.String(length=255),
            type_=sa.Text(),
            existing_nullable=False,
        )

    # 3. patient_google_identities: widen email column to Text and drop ciphertext index
    op.drop_index(
        "ix_patient_google_identities_email",
        table_name="patient_google_identities",
    )
    with op.batch_alter_table("patient_google_identities", schema=None) as batch_op:
        batch_op.alter_column(
            "email",
            existing_type=sa.String(length=255),
            type_=sa.Text(),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("patient_google_identities", schema=None) as batch_op:
        batch_op.alter_column(
            "email",
            existing_type=sa.Text(),
            type_=sa.String(length=255),
            existing_nullable=True,
        )
    op.create_index(
        "ix_patient_google_identities_email",
        "patient_google_identities",
        ["email"],
        unique=False,
    )

    with op.batch_alter_table("beta_access_whitelist", schema=None) as batch_op:
        batch_op.alter_column(
            "identifier_value",
            existing_type=sa.Text(),
            type_=sa.String(length=255),
            existing_nullable=False,
        )
    op.drop_index(
        "ix_beta_access_whitelist_identifier_blind_index",
        table_name="beta_access_whitelist",
    )
    op.drop_column("beta_access_whitelist", "identifier_blind_index")

    op.drop_index(
        "ix_health_measurements_record_uuid",
        table_name="health_measurements",
    )
    op.drop_column("health_measurements", "encrypted_payload")
    op.drop_column("health_measurements", "record_uuid")
