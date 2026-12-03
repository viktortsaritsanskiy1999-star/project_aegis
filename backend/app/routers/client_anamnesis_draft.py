from datetime import datetime, timezone
import logging
from typing import Callable, Optional, Tuple
from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.anamnesis_draft import AnamnesisDraft
from app.models.medical_cycle import MedicalCycle
from app.repositories.anamnesis_draft_repository import (
    AnamnesisDraftConflictError,
    AnamnesisDraftRepository,
)
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.anamnesis_draft import (
    _NON_MEDICAL_PREFILL_KEYS,
    AnamnesisDraftConflictDetail,
    AnamnesisDraftPutRequest,
    AnamnesisDraftResponse,
)
from app.security.auth import (
    DeviceSession,
    require_device_session,
    require_scopes,
)
from app.security.tokens import (
    SCOPE_CASCADE_INTAKE,
    SCOPE_CYCLE_READ,
)
from app.services.neo_cycle_service import (
    NEO_CYCLE_LINEAGE_REPORT_TYPE,
    NeoCycleService,
)
from app.services.primary_consilium_service import PREPARATORY_ANAMNESIS_REPORT_TYPE

logger = logging.getLogger("aegis.anamnesis_draft")

router = APIRouter(prefix="/api/v1/client", tags=["Client Anamnesis Drafts"])


def get_draft_now_provider() -> Callable[[], datetime]:
    return lambda: datetime.now(timezone.utc)


def _set_no_store_headers(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _to_iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat()


def _resolve_returning_cycle_context(
    db: Session,
    patient_id: str,
    active_cycle: Optional[MedicalCycle],
    draft: Optional[AnamnesisDraft],
) -> Tuple[Optional[str], bool, Optional[str], bool, bool]:
    """
    Computes authoritative server-side returning-cycle metadata for `AnamnesisDraftResponse`:
    `(cycle_id, is_returning_cycle, prefilled_from_cycle_id, returning_banner_dismissed, has_prefilled_answers)`.
    """
    if active_cycle is None:
        answers_map = dict(draft.draft_data or {}) if draft is not None else {}
        has_med = any(k not in _NON_MEDICAL_PREFILL_KEYS for k in answers_map)
        return None, False, None, True, has_med

    report_repo = ModelReportRepository(db)
    lineage_reports = report_repo.list_server_only(
        cycle_id=active_cycle.cycle_id,
        report_type=NEO_CYCLE_LINEAGE_REPORT_TYPE,
    )
    prev_cycle_id: Optional[str] = None
    if lineage_reports and isinstance(lineage_reports[-1].content, dict):
        raw_prev = str(lineage_reports[-1].content.get("previous_cycle_id") or "").strip()
        if raw_prev:
            prev_cycle = MedicalCycleRepository(db).get(raw_prev)
            if prev_cycle is not None and prev_cycle.patient_id == patient_id:
                prev_cycle_id = raw_prev

    is_returning = (
        active_cycle.status == "pending_reassessment" or bool(lineage_reports)
    )
    answers_map = dict(draft.draft_data or {}) if draft is not None else {}
    has_prefilled = any(k not in _NON_MEDICAL_PREFILL_KEYS for k in answers_map)

    if not is_returning or draft is None:
        return active_cycle.cycle_id, is_returning, prev_cycle_id, True, has_prefilled

    neo_init_marker = f"neo_init:{active_cycle.cycle_id}"[:64]
    is_banner_pending = (
        not draft.is_finalized
        and draft.draft_version == 0
        and (draft.finalized_cycle_id or "") == neo_init_marker
    )
    return (
        active_cycle.cycle_id,
        True,
        prev_cycle_id if has_prefilled else None,
        not is_banner_pending,
        has_prefilled,
    )


@router.get(
    "/anamnesis/draft",
    response_model=AnamnesisDraftResponse,
    summary="Fetch patient's server-side anamnesis draft (Patient-Isolated, No AI)",
)
def get_client_anamnesis_draft(
    response: Response,
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CYCLE_READ)),
) -> AnamnesisDraftResponse:
    _set_no_store_headers(response)
    repo = AnamnesisDraftRepository(db)
    draft = repo.get_by_patient_id(session.patient_id)
    cycle_repo = MedicalCycleRepository(db)
    active_cycle = cycle_repo.get_active_for_patient(session.patient_id)

    needs_neo_draft_init = (
        active_cycle is not None
        and active_cycle.status == "pending_reassessment"
        and (
            draft is None
            or (draft.is_finalized and draft.finalized_cycle_id != active_cycle.cycle_id)
        )
    )
    if needs_neo_draft_init and active_cycle is not None:
        report_repo = ModelReportRepository(db)
        m1_reports = report_repo.list_server_only(
            cycle_id=active_cycle.cycle_id,
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        )
        if not m1_reports:
            lineage_reports = report_repo.list_server_only(
                cycle_id=active_cycle.cycle_id,
                report_type=NEO_CYCLE_LINEAGE_REPORT_TYPE,
            )
            prev_cycle_id = (
                str(lineage_reports[-1].content.get("previous_cycle_id") or "").strip()
                if lineage_reports and isinstance(lineage_reports[-1].content, dict)
                else ""
            )
            prefill_answers, _, _ = NeoCycleService(db=db).extract_previous_cycle_prefill_answers(
                patient_id=session.patient_id,
                previous_cycle_id=prev_cycle_id,
            )
            draft = repo.prepare_for_neo_reassessment(
                patient_id=session.patient_id,
                new_cycle_id=active_cycle.cycle_id,
                initial_answers=prefill_answers,
                commit=True,
            )

    if draft is None:
        return AnamnesisDraftResponse(exists=False)

    (
        cycle_id_out,
        is_returning,
        prefilled_from_id,
        banner_dismissed,
        has_prefilled,
    ) = _resolve_returning_cycle_context(db, session.patient_id, active_cycle, draft)

    logger.info(
        "Fetched anamnesis draft patient_id=%s draft_version=%s last_completed_card=%s returning=%s banner_dismissed=%s",
        session.patient_id,
        draft.draft_version,
        draft.last_completed_card,
        is_returning,
        banner_dismissed,
    )
    return AnamnesisDraftResponse(
        exists=True,
        draft_version=draft.draft_version,
        client_sequence=draft.client_sequence,
        last_completed_card=draft.last_completed_card,
        payload_hash=draft.payload_hash,
        applied=True,
        stale_ignored=False,
        is_finalized=draft.is_finalized,
        answers=draft.draft_data or {},
        updated_at_utc=_to_iso_utc(draft.updated_at),
        cycle_id=cycle_id_out,
        is_returning_cycle=is_returning,
        prefilled_from_cycle_id=prefilled_from_id,
        returning_banner_dismissed=banner_dismissed,
        has_prefilled_answers=has_prefilled,
    )


@router.put(
    "/anamnesis/draft",
    response_model=AnamnesisDraftResponse,
    summary="Save/update patient's server-side anamnesis draft (No AI, No Cycle creation)",
)
def put_client_anamnesis_draft(
    payload: AnamnesisDraftPutRequest,
    response: Response,
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CASCADE_INTAKE)),
    now_provider: Callable[[], datetime] = Depends(get_draft_now_provider),
) -> AnamnesisDraftResponse:
    _set_no_store_headers(response)

    # Guard: if active cycle already finalized M1 anamnesis, block delayed draft overwrites
    cycle_repo = MedicalCycleRepository(db)
    active_cycle = cycle_repo.get_active_for_patient(session.patient_id)
    if active_cycle is not None:
        report_repo = ModelReportRepository(db)
        m1_reports = report_repo.list_server_only(
            cycle_id=active_cycle.cycle_id,
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        )
        if m1_reports:
            draft_repo = AnamnesisDraftRepository(db)
            existing = draft_repo.get_by_patient_id(session.patient_id)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=AnamnesisDraftConflictDetail(
                    error="Anamnesis baseline has already been finalized on the active medical cycle.",
                    reason="already_finalized",
                    server_draft_version=existing.draft_version if existing else 0,
                    server_client_sequence=existing.client_sequence if existing else 0,
                    server_last_completed_card=existing.last_completed_card if existing else 16,
                    server_payload_hash=existing.payload_hash if existing else "",
                    is_finalized=True,
                    server_answers=(existing.draft_data or {}) if existing else {},
                    updated_at_utc=_to_iso_utc(existing.updated_at) if existing else None,
                ).model_dump(),
            )

    repo = AnamnesisDraftRepository(db)
    compact_answers = payload.answers.to_compact_dict()

    try:
        result = repo.upsert_draft(
            patient_id=session.patient_id,
            answers_dict=compact_answers,
            last_completed_card=payload.last_completed_card,
            client_sequence=payload.client_sequence,
            payload_hash=payload.payload_hash,
            expected_version=payload.expected_version,
            now_utc=now_provider(),
            active_cycle_id=active_cycle.cycle_id if active_cycle else None,
            active_cycle_status=active_cycle.status if active_cycle else None,
        )
    except AnamnesisDraftConflictError as exc:
        existing = exc.existing
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=AnamnesisDraftConflictDetail(
                error=(
                    "Anamnesis baseline is already finalized."
                    if exc.reason == "already_finalized"
                    else "Server draft version conflicts with local expected_version."
                ),
                reason=exc.reason,
                server_draft_version=existing.draft_version,
                server_client_sequence=existing.client_sequence,
                server_last_completed_card=existing.last_completed_card,
                server_payload_hash=existing.payload_hash,
                is_finalized=existing.is_finalized,
                server_answers=existing.draft_data or {},
                updated_at_utc=_to_iso_utc(existing.updated_at),
            ).model_dump(),
        ) from exc

    logger.info(
        "Processed anamnesis draft patient_id=%s draft_version=%s client_sequence=%s last_completed_card=%s applied=%s stale_ignored=%s",
        session.patient_id,
        result.draft.draft_version,
        result.draft.client_sequence,
        result.draft.last_completed_card,
        result.applied,
        result.stale_ignored,
    )

    (
        cycle_id_out,
        is_returning,
        prefilled_from_id,
        banner_dismissed,
        has_prefilled,
    ) = _resolve_returning_cycle_context(db, session.patient_id, active_cycle, result.draft)

    return AnamnesisDraftResponse(
        exists=True,
        draft_version=result.draft.draft_version,
        client_sequence=result.draft.client_sequence,
        last_completed_card=result.draft.last_completed_card,
        payload_hash=result.draft.payload_hash,
        applied=result.applied,
        stale_ignored=result.stale_ignored,
        is_finalized=result.draft.is_finalized,
        answers=result.draft.draft_data or {},
        updated_at_utc=_to_iso_utc(result.draft.updated_at),
        cycle_id=cycle_id_out,
        is_returning_cycle=is_returning,
        prefilled_from_cycle_id=prefilled_from_id,
        returning_banner_dismissed=banner_dismissed,
        has_prefilled_answers=has_prefilled,
    )
