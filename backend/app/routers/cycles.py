from datetime import datetime, timezone
from typing import Callable
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from app.database import get_db
from app.repositories.cycle_repository import CycleOwnershipConflictError, MedicalCycleRepository
from app.schemas.cycle import (
    MedicalCycleCreate,
    MedicalCycleResponse,
    StartNeoReassessmentResponse,
)
from app.security.auth import (
    AuthSession,
    DeviceSession,
    ServiceAdminSession,
    require_device_session,
    require_scopes,
    require_service_admin_session,
)
from app.services.neo_cycle_service import (
    NeoCycleService,
    NeoReassessmentNotAllowedError,
)

router = APIRouter(prefix="/api/v1/cycle", tags=["Medical Cycles"])
plural_router = APIRouter(prefix="/api/v1/cycles", tags=["Medical Cycles"])


def get_server_now_provider() -> Callable[[], datetime]:
    """Dependency providing authoritative UTC server time (overridable in tests)."""
    return lambda: datetime.now(timezone.utc)


@router.post(
    "/start",
    response_model=MedicalCycleResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start a new medical cycle (Service Admin Only)",
)
def start_cycle(
    payload: MedicalCycleCreate,
    db: Session = Depends(get_db),
    _admin: ServiceAdminSession = Depends(require_service_admin_session),
) -> MedicalCycleResponse:
    repo = MedicalCycleRepository(db)
    try:
        cycle = repo.create(
            cycle_id=payload.cycle_id,
            status=payload.status,
            patient_id=payload.patient_id,
        )
    except CycleOwnershipConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    return cycle


@router.get(
    "/current",
    response_model=MedicalCycleResponse,
    summary="Get current active medical cycle (Protected, Patient-Isolated)",
)
def get_current_cycle(
    db: Session = Depends(get_db),
    session: AuthSession = Depends(require_scopes("cycle:read")),
) -> MedicalCycleResponse:
    repo = MedicalCycleRepository(db)
    if isinstance(session, DeviceSession):
        active = repo.get_active_for_patient(session.patient_id)
    else:
        active = repo.get_active()

    if not active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active medical cycle found.",
        )
    return active


@router.post(
    "/{cycle_id}/close",
    response_model=MedicalCycleResponse,
    summary="Close a medical cycle (Service Admin Only)",
)
def close_cycle(
    cycle_id: str,
    db: Session = Depends(get_db),
    _admin: ServiceAdminSession = Depends(require_service_admin_session),
) -> MedicalCycleResponse:
    repo = MedicalCycleRepository(db)
    cycle = repo.close_cycle(cycle_id)
    if not cycle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Medical cycle '{cycle_id}' not found.",
        )
    return cycle


@router.post(
    "/{cycle_id}/archive",
    response_model=MedicalCycleResponse,
    summary="Soft-archive a medical cycle without deleting data (Service Admin Only)",
)
def archive_cycle(
    cycle_id: str,
    db: Session = Depends(get_db),
    _admin: ServiceAdminSession = Depends(require_service_admin_session),
) -> MedicalCycleResponse:
    repo = MedicalCycleRepository(db)
    cycle = repo.archive_cycle(cycle_id)
    if not cycle:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Medical cycle '{cycle_id}' not found.",
        )
    return cycle


@router.post(
    "/start-neo-reassessment",
    response_model=StartNeoReassessmentResponse,
    summary="Start Neo reassessment cycle for authenticated patient (Patient-Isolated)",
    description=(
        "Safely closes the patient's existing completed cycle, invalidates pending jobs, "
        "and transitions the patient into a new pending_reassessment cycle without deleting historical data. "
        "Strictly requires authenticated DeviceSession; patient_id is authoritative from session."
    ),
)
@plural_router.post(
    "/start-neo-reassessment",
    response_model=StartNeoReassessmentResponse,
    summary="Start Neo reassessment cycle for authenticated patient (Patient-Isolated, Plural Alias)",
    include_in_schema=False,
)
def start_neo_reassessment_endpoint(
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> StartNeoReassessmentResponse:
    service = NeoCycleService(db=db, now_provider=now_provider)
    try:
        return service.start_neo_reassessment(session.patient_id)
    except NeoReassessmentNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
