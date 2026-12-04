"""
AEGIS Wellness Journal — Authenticated Read-Only Client API Router.

Provides design-independent, patient-isolated read-only endpoints for the future
Wellness Journal UI:
1. GET /api/v1/client/wellness/journal
   Returns the active medical cycle's Week -> Day hierarchy (latest week on top,
   latest day on top, virtual Week 1 -> Day 1 pending placeholder on a new cycle).
2. GET /api/v1/client/wellness/reports/{calendar_week}/{calendar_day}
   Returns the full CLIENT_FACING daily User Wellness Report (or day status) for
   a specific (week, day) in the authenticated patient's active cycle.
3. GET /api/v1/client/wellness/reports/by-id/{report_id}
   Retrieves a specific CLIENT_FACING daily User Wellness Report by report_id with
   strict Zero Oracle Leakage anti-IDOR and SERVER_ONLY rejection.
4. GET /api/v1/client/wellness/sync-status
   Returns minimal read-only telemetry & report readiness sync status.

Security Invariants:
- Strict mobile device session authentication via `require_device_session` + `SCOPE_REPORTS_READ`.
- Always resolves the authoritative active `cycle_id` for `session.patient_id` on the server;
  NEVER accepts `patient_id` or `cycle_id` from client query/body parameters.
- Strictly forbids returning SERVER_ONLY reports (`wellness_daily_report`, internal ATHENA context,
  Mode 2 episodes, clinical shelves) or another patient's data.
- Strictly read-only: 0 LLM calls, 0 database mutations.
"""

from datetime import datetime, timezone
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException, Path, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.privacy import PrivacyLevel
from app.schemas.reports import ClientUserWellnessReport
from app.schemas.wellness import (
    WellnessDailyReportDetailResponse,
    WellnessDayStatus,
    WellnessJournalResponse,
    WellnessSyncStatusResponse,
    WellnessTimezoneResponse,
    WellnessTimezoneUpdateRequest,
)
from app.security.auth import (
    GENERIC_REPORT_ACCESS_DENIED_DETAIL,
    DeviceSession,
    require_device_session,
    require_scopes,
)
from app.security.tokens import SCOPE_REPORTS_READ, SCOPE_VITALS_WRITE
from app.services.weekly_consilium_service import ConsiliumCycleInactiveError
from app.services.wellness_daily_service import (
    USER_WELLNESS_DAILY_REPORT_TYPE,
    WellnessDailyService,
)

router = APIRouter(prefix="/api/v1/client/wellness", tags=["Client Wellness Journal"])


def get_wellness_now_provider() -> Callable[[], datetime]:
    """Dependency provider for authoritative server UTC clock (overrideable in tests)."""
    return lambda: datetime.now(timezone.utc)


def _resolve_active_cycle(
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
) -> MedicalCycle:
    repo = MedicalCycleRepository(db)
    active_cycle = repo.get_active_for_patient(session.patient_id)
    if active_cycle is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active medical cycle found for authenticated patient.",
        )
    return active_cycle


@router.get(
    "/journal",
    response_model=WellnessJournalResponse,
    summary="Get active Wellness Journal (Week -> Day hierarchy, read-only)",
    description=(
        "Returns the authenticated patient's active medical cycle Wellness Journal organized by "
        "Week (newest first) and Day (newest first). Strictly excludes SERVER_ONLY reports and "
        "previous cycles' reports (NEO starts fresh at Week 1 -> Day 1 -> pending)."
    ),
)
def get_client_wellness_journal_endpoint(
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scopes=Depends(require_scopes(SCOPE_REPORTS_READ)),
    active_cycle: MedicalCycle = Depends(_resolve_active_cycle),
    now_provider: Callable[[], datetime] = Depends(get_wellness_now_provider),
) -> WellnessJournalResponse:
    svc = WellnessDailyService(db=db, now_provider=now_provider)
    return svc.build_wellness_journal(cycle_id=active_cycle.cycle_id)


@router.get(
    "/reports/by-id/{report_id}",
    response_model=WellnessDailyReportDetailResponse,
    summary="Get specific CLIENT_FACING daily User Wellness Report by report_id (read-only)",
    description=(
        "Returns a single CLIENT_FACING daily User Wellness Report owned by the authenticated patient's "
        "active cycle. Strictly rejects SERVER_ONLY reports, other report types, and other patients' "
        "reports with 403 Forbidden (Zero Oracle Leakage)."
    ),
)
def get_client_wellness_report_by_id_endpoint(
    report_id: str = Path(..., min_length=3, max_length=64),
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scopes=Depends(require_scopes(SCOPE_REPORTS_READ)),
    active_cycle: MedicalCycle = Depends(_resolve_active_cycle),
) -> WellnessDailyReportDetailResponse:
    clean_id = (report_id or "").strip()
    if not clean_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=GENERIC_REPORT_ACCESS_DENIED_DETAIL,
        )

    # Verify patient & active cycle ownership BEFORE reading report content (Zero Oracle Leakage)
    owner_cycle = db.execute(
        select(MedicalCycle)
        .join(ModelReport, ModelReport.cycle_id == MedicalCycle.cycle_id)
        .where(ModelReport.report_id == clean_id)
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    if (
        owner_cycle is None
        or owner_cycle.patient_id != session.patient_id
        or owner_cycle.cycle_id != active_cycle.cycle_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=GENERIC_REPORT_ACCESS_DENIED_DETAIL,
        )

    report_repo = ModelReportRepository(db)
    row = report_repo.get(clean_id)
    if (
        row is None
        or row.privacy_level != PrivacyLevel.CLIENT_FACING.value
        or row.report_type != USER_WELLNESS_DAILY_REPORT_TYPE
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=GENERIC_REPORT_ACCESS_DENIED_DETAIL,
        )

    content = row.content or {}
    raw_uwr = content.get("user_wellness_report")
    if not isinstance(raw_uwr, dict):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=GENERIC_REPORT_ACCESS_DENIED_DETAIL,
        )

    parsed = ClientUserWellnessReport.model_validate(raw_uwr)
    created_iso = (
        row.created_at.replace(tzinfo=timezone.utc).isoformat()
        if (row.created_at and row.created_at.tzinfo is None)
        else (row.created_at.astimezone(timezone.utc).isoformat() if row.created_at else None)
    )
    return WellnessDailyReportDetailResponse(
        cycle_id=active_cycle.cycle_id,
        calendar_week=parsed.calendar_week,
        calendar_day=parsed.calendar_day,
        report_date=parsed.report_date,
        period_start_utc=parsed.period_start_utc,
        period_end_utc=parsed.period_end_utc,
        user_timezone=parsed.user_timezone,
        status=(
            WellnessDayStatus.NO_DATA
            if parsed.status == "no_data"
            else WellnessDayStatus.READY
        ),
        is_placeholder=False,
        placeholder_text=None,
        report_id=row.report_id,
        report=parsed,
        created_at_utc=created_iso,
    )


@router.get(
    "/reports/{calendar_week}/{calendar_day}",
    response_model=WellnessDailyReportDetailResponse,
    summary="Get daily User Wellness Report by (week, day) for active cycle (read-only)",
    description=(
        "Returns the CLIENT_FACING daily User Wellness Report (or pending/processing/no_data/failed_retryable "
        "status) for the specified (calendar_week, calendar_day) within the authenticated patient's active cycle."
    ),
)
def get_client_wellness_report_by_day_endpoint(
    calendar_week: int = Path(..., ge=1, le=520),
    calendar_day: int = Path(..., ge=1, le=7),
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scopes=Depends(require_scopes(SCOPE_REPORTS_READ)),
    active_cycle: MedicalCycle = Depends(_resolve_active_cycle),
    now_provider: Callable[[], datetime] = Depends(get_wellness_now_provider),
) -> WellnessDailyReportDetailResponse:
    svc = WellnessDailyService(db=db, now_provider=now_provider)
    detail = svc.get_user_wellness_day_detail(
        cycle_id=active_cycle.cycle_id,
        calendar_week=calendar_week,
        calendar_day=calendar_day,
    )
    if detail is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Wellness journal entry for Week {calendar_week}, Day {calendar_day} is not available yet.",
        )
    return detail


@router.get(
    "/sync-status",
    response_model=WellnessSyncStatusResponse,
    summary="Get minimal Wellness sync & report readiness status (read-only)",
    description=(
        "Returns latest received genuine measurement timestamp/source, latest ready user wellness report, "
        "and safe readiness counts (pending/processing/ready/no_data/failed_retryable) for the active cycle."
    ),
)
def get_client_wellness_sync_status_endpoint(
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scopes=Depends(require_scopes(SCOPE_REPORTS_READ)),
    active_cycle: MedicalCycle = Depends(_resolve_active_cycle),
    now_provider: Callable[[], datetime] = Depends(get_wellness_now_provider),
) -> WellnessSyncStatusResponse:
    svc = WellnessDailyService(db=db, now_provider=now_provider)
    return svc.build_wellness_sync_status(cycle_id=active_cycle.cycle_id)


@router.put(
    "/timezone",
    response_model=WellnessTimezoneResponse,
    summary="Synchronize patient's IANA timezone for Wellness Daily local-day attribution (S3)",
    description=(
        "Validates and persists the authenticated patient's IANA timezone (e.g., 'Europe/Moscow') "
        "on the server-resolved active medical cycle using existing WellnessDailyService.save_patient_timezone()."
    ),
)
def put_client_wellness_timezone_endpoint(
    payload: WellnessTimezoneUpdateRequest,
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
    _scopes=Depends(require_scopes(SCOPE_VITALS_WRITE)),
    active_cycle: MedicalCycle = Depends(_resolve_active_cycle),
    now_provider: Callable[[], datetime] = Depends(get_wellness_now_provider),
) -> WellnessTimezoneResponse:
    svc = WellnessDailyService(db=db, now_provider=now_provider)
    try:
        setting = svc.save_patient_timezone(
            cycle_id=active_cycle.cycle_id,
            timezone_name=payload.timezone,
            patient_id=session.patient_id,
            commit=True,
        )
    except ValueError as ve:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(ve),
        ) from ve
    except ConsiliumCycleInactiveError as cie:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(cie),
        ) from cie
    return WellnessTimezoneResponse(
        cycle_id=setting.cycle_id,
        timezone=setting.timezone,
        updated_at_utc=setting.updated_at_utc,
    )
