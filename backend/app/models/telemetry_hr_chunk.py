from datetime import datetime, timezone
import uuid
from typing import TYPE_CHECKING
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base

if TYPE_CHECKING:
    from app.models.medical_cycle import MedicalCycle
    from app.models.patient import Patient
    from app.models.workout_session import WorkoutSession


class TelemetryHrChunk(Base):
    """
    HR-05 Phase 2 compact, 100% lossless storage for operational watch HR telemetry.

    Invariants:
    - Stores GZIP-compressed, versioned lossless columnar payload encrypted as a binary
      AES-256-GCM BLOB (`payload_blob`) with canonical AAD bound to
      `(table="telemetry_hr_chunks", record_id=chunk_uuid, patient_id, cycle_id)`.
    - NEVER stores plaintext medical summaries (no min/max/avg/median BPM columns).
    - Preserves 100% of original BPMs, microsecond/millisecond timestamps, IBIs,
      sensor status/quality flags, diagnostic RMSSD, provenance, external/idempotency IDs,
      phase, note, session association, and ingestion metadata.
    """

    __tablename__ = "telemetry_hr_chunks"
    __table_args__ = (
        Index(
            "ix_telemetry_hr_chunks_cycle_time",
            "cycle_id",
            "start_measured_at",
            "end_measured_at",
        ),
        Index(
            "ix_telemetry_hr_chunks_session_time",
            "session_id",
            "start_measured_at",
        ),
        Index(
            "ix_telemetry_hr_chunks_patient_cycle",
            "patient_id",
            "cycle_id",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chunk_uuid: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        unique=True,
        default=lambda: str(uuid.uuid4()),
    )
    patient_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("patients.patient_id", ondelete="RESTRICT"),
        nullable=True,
    )
    cycle_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("medical_cycles.cycle_id", ondelete="CASCADE"),
        nullable=False,
    )
    session_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("workout_sessions.session_id", ondelete="SET NULL"),
        nullable=True,
    )

    source: Mapped[str] = mapped_column(String(32), nullable=False, default="watch_sensor")
    codec_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False)

    start_measured_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    end_measured_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    ingested_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        default=lambda: datetime.now(timezone.utc).replace(tzinfo=None),
    )

    is_encrypted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    encryption_kid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_blob: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    # Relationships
    patient: Mapped["Patient | None"] = relationship("Patient")
    cycle: Mapped["MedicalCycle"] = relationship("MedicalCycle")
    session: Mapped["WorkoutSession | None"] = relationship("WorkoutSession")


class TelemetryHrChunkKey(Base):
    """
    Ultra-compact WITHOUT ROWID O(log N) per-measurement idempotency index for
    `telemetry_hr_chunks`.

    Stores a 12-byte truncated keyed HMAC-SHA256 blind digest (scoped to `cycle_id` +
    blind-index key ID) mapped to `chunk_id`, enabling exact per-measurement replay
    deduplication, partially overlapping batch reconciliation, shifted packet boundaries,
    and cross-timestamp `IdempotencyKeyConflictError` detection without storing
    plaintext keys or scanning historical chunks.
    """

    __tablename__ = "telemetry_hr_chunk_keys"
    __table_args__ = {"sqlite_with_rowid": False}

    idem_digest: Mapped[bytes] = mapped_column(
        LargeBinary(16),
        primary_key=True,
        nullable=False,
    )
    chunk_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("telemetry_hr_chunks.id", ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    )
