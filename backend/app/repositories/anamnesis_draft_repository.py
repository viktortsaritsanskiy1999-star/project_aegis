from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional
import uuid
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.anamnesis_draft import AnamnesisDraft
from app.schemas.anamnesis_draft import compute_canonical_draft_hash


class AnamnesisDraftConflictError(Exception):
    """Raised on optimistic draft_version conflict or already-finalized M1 cycle."""

    def __init__(self, reason: str, existing: AnamnesisDraft) -> None:
        super().__init__(reason)
        self.reason = reason
        self.existing = existing


@dataclass(frozen=True)
class AnamnesisDraftUpsertResult:
    draft: AnamnesisDraft
    applied: bool
    stale_ignored: bool


class AnamnesisDraftRepository:
    """Patient-isolated persistence for progressive Anamnesis questionnaire drafts."""

    def __init__(self, db: Session) -> None:
        self.db = db

    def get_by_patient_id(self, patient_id: str) -> Optional[AnamnesisDraft]:
        return (
            self.db.query(AnamnesisDraft)
            .filter(AnamnesisDraft.patient_id == patient_id)
            .first()
        )

    def prepare_for_neo_reassessment(
        self,
        *,
        patient_id: str,
        new_cycle_id: str,
        initial_answers: Optional[Dict[str, Any]] = None,
        now_utc: Optional[datetime] = None,
        commit: bool = True,
    ) -> AnamnesisDraft:
        """
        Prepares an editable, unfinalized server-side AnamnesisDraft for a newly started
        Neo reassessment cycle (`new_cycle_id`), prefilled with sanitized allowlisted
        answers from the immediately preceding completed cycle when available.
        Historical previous-cycle answers remain safely preserved and immutable in
        `model_reports` (`raw_user_anamnesis` and `preparatory_anamnesis_m1`).
        """
        import copy

        now = now_utc or datetime.now(timezone.utc)
        prefill_data: Dict[str, Any] = (
            copy.deepcopy(initial_answers) if isinstance(initial_answers, dict) else {}
        )
        prefill_hash = compute_canonical_draft_hash(prefill_data, 0)
        neo_init_marker = f"neo_init:{new_cycle_id}"[:64]

        existing = self.get_by_patient_id(patient_id)
        if existing is None:
            draft = AnamnesisDraft(
                draft_id=str(uuid.uuid4()),
                patient_id=patient_id,
                draft_version=0,
                client_sequence=0,
                last_completed_card=0,
                payload_hash=prefill_hash,
                draft_data=prefill_data,
                is_finalized=False,
                finalized_cycle_id=neo_init_marker,
                created_at=now,
                updated_at=now,
            )
            self.db.add(draft)
            if commit:
                self.db.commit()
                self.db.refresh(draft)
            else:
                self.db.flush()
            return draft

        existing.draft_version = 0
        existing.client_sequence = 0
        existing.last_completed_card = 0
        existing.payload_hash = prefill_hash
        existing.draft_data = prefill_data
        existing.is_finalized = False
        existing.finalized_cycle_id = neo_init_marker
        existing.updated_at = now
        if commit:
            self.db.commit()
            self.db.refresh(existing)
        else:
            self.db.flush()
        return existing

    def upsert_draft(
        self,
        *,
        patient_id: str,
        answers_dict: Dict[str, Any],
        last_completed_card: int,
        client_sequence: int,
        payload_hash: Optional[str],
        expected_version: Optional[int],
        now_utc: Optional[datetime] = None,
        active_cycle_id: Optional[str] = None,
        active_cycle_status: Optional[str] = None,
    ) -> AnamnesisDraftUpsertResult:
        now = now_utc or datetime.now(timezone.utc)
        canonical_hash = payload_hash or compute_canonical_draft_hash(
            answers_dict, last_completed_card
        )

        existing = self.get_by_patient_id(patient_id)
        if existing is None:
            if expected_version is not None and expected_version != 0:
                # Server has no draft while caller expected an existing version
                # Create at version 1 only when caller started fresh or passed 0.
                pass
            draft = AnamnesisDraft(
                draft_id=str(uuid.uuid4()),
                patient_id=patient_id,
                draft_version=1,
                client_sequence=client_sequence,
                last_completed_card=last_completed_card,
                payload_hash=canonical_hash,
                draft_data=answers_dict,
                is_finalized=False,
                created_at=now,
                updated_at=now,
            )
            self.db.add(draft)
            try:
                self.db.commit()
                self.db.refresh(draft)
                return AnamnesisDraftUpsertResult(
                    draft=draft, applied=True, stale_ignored=False
                )
            except IntegrityError:
                self.db.rollback()
                existing = self.get_by_patient_id(patient_id)
                if existing is None:
                    raise

        # Self-heal if patient is in a new pending_reassessment Neo cycle while draft still carries
        # the finalized latch of a previous completed cycle.
        if (
            existing.is_finalized
            and active_cycle_status == "pending_reassessment"
            and active_cycle_id
            and existing.finalized_cycle_id != active_cycle_id
        ):
            existing = self.prepare_for_neo_reassessment(
                patient_id=patient_id,
                new_cycle_id=active_cycle_id,
                now_utc=now,
                commit=False,
            )

        # Freshly initialized Neo reassessment draft awaiting its first card save:
        # transitions cleanly from draft_version=0 ("neo_init:<cycle_id>") to draft_version=1
        # without false `already_finalized` or `version_conflict` errors.
        if (
            not existing.is_finalized
            and existing.draft_version == 0
            and (existing.finalized_cycle_id or "").startswith("neo_init:")
        ):
            existing.draft_version = 1
            existing.client_sequence = max(1, client_sequence)
            existing.last_completed_card = last_completed_card
            existing.payload_hash = canonical_hash
            existing.draft_data = answers_dict
            existing.is_finalized = False
            existing.finalized_cycle_id = None
            existing.updated_at = now
            self.db.commit()
            self.db.refresh(existing)
            return AnamnesisDraftUpsertResult(
                draft=existing, applied=True, stale_ignored=False
            )

        # 1. Finalization latch guard: stale background draft updates never overwrite finalized intake
        if existing.is_finalized and client_sequence <= existing.client_sequence:
            raise AnamnesisDraftConflictError("already_finalized", existing)

        # 2. Out-of-order / delayed retry protection within active sequence stream
        if client_sequence < existing.client_sequence and (
            expected_version is None or expected_version < existing.draft_version
        ):
            return AnamnesisDraftUpsertResult(
                draft=existing,
                applied=False,
                stale_ignored=True,
            )

        # 3. Identical retry idempotency: no duplicate record or version inflation
        if (
            canonical_hash == existing.payload_hash
            and last_completed_card == existing.last_completed_card
        ):
            if client_sequence > existing.client_sequence:
                existing.client_sequence = client_sequence
                existing.updated_at = now
                self.db.commit()
                self.db.refresh(existing)
            return AnamnesisDraftUpsertResult(
                draft=existing,
                applied=True,
                stale_ignored=False,
            )

        # 4. Explicit cross-device optimistic version conflict guard
        if expected_version is not None and expected_version != existing.draft_version:
            raise AnamnesisDraftConflictError("version_conflict", existing)

        existing.draft_version = existing.draft_version + 1
        existing.client_sequence = max(existing.client_sequence + 1, client_sequence)
        existing.last_completed_card = last_completed_card
        existing.payload_hash = canonical_hash
        existing.draft_data = answers_dict
        existing.is_finalized = False
        existing.finalized_cycle_id = None
        existing.updated_at = now

        self.db.commit()
        self.db.refresh(existing)
        return AnamnesisDraftUpsertResult(
            draft=existing, applied=True, stale_ignored=False
        )

    def mark_finalized_for_cycle(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        finalized_answers: Dict[str, Any],
        now_utc: Optional[datetime] = None,
    ) -> None:
        """
        Records that patient's anamnesis was finalized into M1 for `cycle_id`,
        preventing any delayed background draft request from mutating finalized state.
        """
        now = now_utc or datetime.now(timezone.utc)
        compact = {k: v for k, v in finalized_answers.items() if v is not None}
        canonical_hash = compute_canonical_draft_hash(compact, 16)
        existing = self.get_by_patient_id(patient_id)
        if existing is None:
            draft = AnamnesisDraft(
                draft_id=str(uuid.uuid4()),
                patient_id=patient_id,
                draft_version=1,
                client_sequence=1,
                last_completed_card=16,
                payload_hash=canonical_hash,
                draft_data=compact,
                is_finalized=True,
                finalized_cycle_id=cycle_id,
                created_at=now,
                updated_at=now,
            )
            self.db.add(draft)
            self.db.commit()
            return

        if (
            existing.is_finalized
            and existing.finalized_cycle_id == cycle_id
            and existing.payload_hash == canonical_hash
            and existing.last_completed_card == 16
        ):
            return

        existing.is_finalized = True
        existing.finalized_cycle_id = cycle_id
        existing.last_completed_card = 16
        existing.payload_hash = canonical_hash
        existing.draft_data = compact
        existing.draft_version = existing.draft_version + 1
        existing.client_sequence = max(existing.client_sequence, 1)
        existing.updated_at = now
        self.db.commit()
