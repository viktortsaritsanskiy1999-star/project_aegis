from datetime import datetime, timezone
from typing import TYPE_CHECKING
from sqlalchemy import String, Integer, Boolean, DateTime, ForeignKey, Index, JSON, TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base


class _OmitNoneString(TypeDecorator):
    """
    String type that omits unset NULL values from ORM INSERT statements
    to preserve backward compatibility with pre-0008/pre-0009 historical migration tests.
    """

    impl = String
    cache_ok = True
    should_evaluate_none = True

    def __init__(self, length: int = 64):
        super().__init__(length=length)


class _OmitNoneBoolean(TypeDecorator):
    """
    Boolean type that omits unset NULL values from ORM INSERT statements
    to preserve backward compatibility with pre-0009 historical migration tests.
    """

    impl = Boolean
    cache_ok = True
    should_evaluate_none = True

if TYPE_CHECKING:
    from app.models.medical_cycle import MedicalCycle
    from app.models.workout_session import WorkoutSession


class HealthMeasurement(Base):
    """
    Biometric measurement point with explicit source and timestamp separation.
    - measured_at: original physical sensor measurement timestamp
    - ingested_at: server receipt timestamp
    - source: watch_sensor, manual_input, test_chip, simulated, unknown
    """
    __tablename__ = "health_measurements"
    __table_args__ = (
        Index("ix_health_measurements_cycle_idem_hash", "cycle_id", "idempotency_key_hash"),
        Index("ix_health_measurements_cycle_ext_hash", "cycle_id", "external_record_hash"),
        Index(
            "ix_health_measurements_cycle_del_time",
            "cycle_id",
            "is_deleted",
            "measured_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    session_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("workout_sessions.session_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    cycle_id: Mapped[str | None] = mapped_column(
        String(64),
        ForeignKey("medical_cycles.cycle_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    pulse: Mapped[int | None] = mapped_column(Integer, nullable=True)
    systolic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    diastolic: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spo2: Mapped[int | None] = mapped_column(Integer, nullable=True)

    source: Mapped[str] = mapped_column(String(32), index=True)  # watch_sensor, manual_input, test_chip, simulated, unknown
    is_simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    is_historical: Mapped[bool] = mapped_column(Boolean, default=False)

    measured_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    ingested_at: Mapped[datetime] = mapped_column(DateTime, default=lambda: datetime.now(timezone.utc))

    phase: Mapped[str] = mapped_column(String(64), default="standby")  # workout, recovery_0_10, recovery_10_50, standard, historical, standby
    note: Mapped[str] = mapped_column(String(255), default="")
    raw_metadata: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # Stage 3.2B.2 authenticated encryption storage (populated on flush when encryption is enabled)
    record_uuid: Mapped[str | None] = mapped_column(
        _OmitNoneString(64),
        nullable=True,
        unique=True,
        index=True,
    )
    encrypted_payload: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    # S3 (Alembic 0009): O(1) indexed deduplication blind indexes & Health Connect deletion tombstone
    idempotency_key_hash: Mapped[str | None] = mapped_column(
        _OmitNoneString(128),
        nullable=True,
    )
    external_record_hash: Mapped[str | None] = mapped_column(
        _OmitNoneString(128),
        nullable=True,
    )
    is_deleted: Mapped[bool | None] = mapped_column(
        _OmitNoneBoolean(),
        nullable=True,
        default=None,
    )

    # Relationships
    session: Mapped["WorkoutSession | None"] = relationship("WorkoutSession", back_populates="measurements")
    cycle: Mapped["MedicalCycle | None"] = relationship("MedicalCycle", back_populates="measurements")

    @property
    def is_medically_admissible(self) -> bool:
        """
        True only if the measurement is genuine, non-deleted, live biometric data admissible for clinical evaluation.
        Synthetic test data (test_chip, simulated, is_simulated=True), historical retrospective imports
        (is_historical=True), and soft-deleted Health Connect tombstones (is_deleted=True) are strictly inadmissible.
        """
        if bool(self.is_deleted):
            return False
        if self.is_simulated or self.source in ("test_chip", "simulated"):
            return False
        if self.is_historical:
            return False
        return True
