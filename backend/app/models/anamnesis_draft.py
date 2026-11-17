from datetime import datetime, timezone
import uuid
from typing import TYPE_CHECKING
from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String
from sqlalchemy.orm import Mapped, mapped_column, relationship
from app.models.base import Base

if TYPE_CHECKING:
    from app.models.patient import Patient


class AnamnesisDraft(Base):
    """
    Patient-isolated, versioned storage for intermediate Anamnesis questionnaire drafts
    before M1 finalization (`POST /api/v1/client/cascade/intake/anamnesis`).
    Strictly separate from MedicalCycle and ModelReport so intermediate edits never
    create cycles or invoke Gemini AI pipelines.
    """

    __tablename__ = "anamnesis_drafts"

    draft_id: Mapped[str] = mapped_column(
        String(64),
        primary_key=True,
        index=True,
        default=lambda: str(uuid.uuid4()),
    )
    patient_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("patients.patient_id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    draft_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    client_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_completed_card: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    draft_data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    is_finalized: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    finalized_cycle_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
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

    patient: Mapped["Patient"] = relationship("Patient", back_populates="anamnesis_draft")
