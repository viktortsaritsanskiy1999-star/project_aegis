"""Add lossless telemetry_hr_chunks storage, composite range indexes, and drop verified redundant indexes (HR-05 Phase 2)

Revision ID: 0010_telemetry_hr_chunks_and_indexes
Revises: 0009_measurement_dedup_and_deletion
Create Date: 2026-12-07 18:10:00.000000
"""

from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


revision: str = "0010_telemetry_hr_chunks_and_indexes"
down_revision: Union[str, None] = "0009_measurement_dedup_and_deletion"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


# 13 redundant non-unique single-column indexes that duplicate SQLite's PRIMARY KEY autoindex,
# plus 1 ciphertext index on encrypted `beta_access_whitelist.identifier_value` (superseded by
# `ix_beta_access_whitelist_identifier_blind_index`).
# Zero UNIQUE constraints and zero FK indexes are affected.
_REDUNDANT_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    ("ix_patients_patient_id", "patients", ["patient_id"]),
    ("ix_medical_cycles_cycle_id", "medical_cycles", ["cycle_id"]),
    ("ix_weekly_sprints_sprint_id", "weekly_sprints", ["sprint_id"]),
    ("ix_workout_sessions_session_id", "workout_sessions", ["session_id"]),
    ("ix_model_reports_report_id", "model_reports", ["report_id"]),
    ("ix_anamnesis_drafts_draft_id", "anamnesis_drafts", ["draft_id"]),
    ("ix_clinical_ai_audit_reviews_review_id", "clinical_ai_audit_reviews", ["review_id"]),
    ("ix_devices_device_id", "devices", ["device_id"]),
    ("ix_pairing_codes_code_id", "pairing_codes", ["code_id"]),
    ("ix_device_refresh_tokens_token_id", "device_refresh_tokens", ["token_id"]),
    ("ix_patient_google_identities_id", "patient_google_identities", ["id"]),
    ("ix_beta_access_whitelist_id", "beta_access_whitelist", ["id"]),
    ("ix_auth_rate_limits_bucket_key", "auth_rate_limits", ["bucket_key"]),
    ("ix_beta_access_whitelist_identifier_value", "beta_access_whitelist", ["identifier_value"]),
)


def _existing_indexes(bind, table_name: str) -> set[str]:
    inspector = sa.inspect(bind)
    if table_name not in inspector.get_table_names():
        return set()
    return {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. Create `telemetry_hr_chunks` table (compact GZIP + AES-256-GCM BLOB operational HR chunks)
    if "telemetry_hr_chunks" not in existing_tables:
        op.create_table(
            "telemetry_hr_chunks",
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("chunk_uuid", sa.String(length=64), nullable=False),
            sa.Column("patient_id", sa.String(length=64), nullable=True),
            sa.Column("cycle_id", sa.String(length=64), nullable=False),
            sa.Column("session_id", sa.String(length=64), nullable=True),
            sa.Column("source", sa.String(length=32), nullable=False),
            sa.Column("codec_version", sa.Integer(), nullable=False),
            sa.Column("sample_count", sa.Integer(), nullable=False),
            sa.Column("start_measured_at", sa.DateTime(), nullable=False),
            sa.Column("end_measured_at", sa.DateTime(), nullable=False),
            sa.Column("ingested_at", sa.DateTime(), nullable=False),
            sa.Column("is_encrypted", sa.Boolean(), nullable=False),
            sa.Column("encryption_kid", sa.String(length=64), nullable=True),
            sa.Column("payload_blob", sa.LargeBinary(), nullable=False),
            sa.ForeignKeyConstraint(["patient_id"], ["patients.patient_id"], ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["cycle_id"], ["medical_cycles.cycle_id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["session_id"], ["workout_sessions.session_id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("chunk_uuid", name="uq_telemetry_hr_chunks_chunk_uuid"),
        )
        op.create_index(
            "ix_telemetry_hr_chunks_cycle_time",
            "telemetry_hr_chunks",
            ["cycle_id", "start_measured_at", "end_measured_at"],
            unique=False,
        )
        op.create_index(
            "ix_telemetry_hr_chunks_session_time",
            "telemetry_hr_chunks",
            ["session_id", "start_measured_at"],
            unique=False,
        )
        op.create_index(
            "ix_telemetry_hr_chunks_patient_cycle",
            "telemetry_hr_chunks",
            ["patient_id", "cycle_id"],
            unique=False,
        )

    # 2. Create `telemetry_hr_chunk_keys` WITHOUT ROWID O(log N) per-measurement idempotency index
    if "telemetry_hr_chunk_keys" not in existing_tables:
        op.create_table(
            "telemetry_hr_chunk_keys",
            sa.Column("idem_digest", sa.LargeBinary(length=16), nullable=False),
            sa.Column("chunk_id", sa.Integer(), nullable=False),
            sa.ForeignKeyConstraint(["chunk_id"], ["telemetry_hr_chunks.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("idem_digest", "chunk_id"),
            sqlite_with_rowid=False,
        )

    # 3. Add composite range-query index on `health_measurements`
    hm_indexes = _existing_indexes(bind, "health_measurements")
    if "ix_health_measurements_cycle_del_time" not in hm_indexes:
        op.create_index(
            "ix_health_measurements_cycle_del_time",
            "health_measurements",
            ["cycle_id", "is_deleted", "measured_at"],
            unique=False,
        )

    # 4. Drop verified redundant non-unique PK indexes & ciphertext index (preserving all UNIQUE & FK invariants)
    for idx_name, tbl_name, _cols in _REDUNDANT_INDEXES:
        if idx_name in _existing_indexes(bind, tbl_name):
            op.drop_index(idx_name, table_name=tbl_name)


def downgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 0. Fail-closed medical telemetry protection guard:
    #    Refuse downgrade if ANY rows exist in telemetry_hr_chunks or telemetry_hr_chunk_keys.
    #    Never automatically delete or migrate medical telemetry during schema downgrade.
    chunk_count = 0
    key_count = 0
    if "telemetry_hr_chunks" in existing_tables:
        chunk_count = int(
            bind.execute(sa.text("SELECT COUNT(*) FROM telemetry_hr_chunks")).scalar() or 0
        )
    if "telemetry_hr_chunk_keys" in existing_tables:
        key_count = int(
            bind.execute(sa.text("SELECT COUNT(*) FROM telemetry_hr_chunk_keys")).scalar() or 0
        )
    if chunk_count > 0 or key_count > 0:
        raise RuntimeError(
            "Refusing to downgrade Alembic revision 0010_telemetry_hr_chunks_and_indexes: "
            f"telemetry_hr_chunks contains {chunk_count} chunk(s) and "
            f"telemetry_hr_chunk_keys contains {key_count} key(s). "
            "Automatic deletion or conversion of medical telemetry during schema downgrade "
            "is forbidden (fail-closed). Complete an explicit Owner-approved backup and "
            "verified data transition before downgrading."
        )

    # 1. Restore dropped non-unique indexes
    for idx_name, tbl_name, cols in reversed(_REDUNDANT_INDEXES):
        if tbl_name in existing_tables and idx_name not in _existing_indexes(bind, tbl_name):
            op.create_index(idx_name, tbl_name, cols, unique=False)

    # 2. Drop composite range-query index on `health_measurements`
    if "ix_health_measurements_cycle_del_time" in _existing_indexes(bind, "health_measurements"):
        op.drop_index("ix_health_measurements_cycle_del_time", table_name="health_measurements")

    # 3. Drop `telemetry_hr_chunk_keys` and `telemetry_hr_chunks`
    if "telemetry_hr_chunk_keys" in existing_tables:
        op.drop_table("telemetry_hr_chunk_keys")

    if "telemetry_hr_chunks" in existing_tables:
        for idx_name in (
            "ix_telemetry_hr_chunks_patient_cycle",
            "ix_telemetry_hr_chunks_session_time",
            "ix_telemetry_hr_chunks_cycle_time",
        ):
            if idx_name in _existing_indexes(bind, "telemetry_hr_chunks"):
                op.drop_index(idx_name, table_name="telemetry_hr_chunks")
        op.drop_table("telemetry_hr_chunks")
