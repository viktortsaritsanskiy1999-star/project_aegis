from datetime import datetime, timezone
from typing import Callable, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaChatResponse,
    AthenaChatHistoryResponse,
    AthenaChatThreadListResponse,
    AthenaDailyQuotaStatusResponse,
    AthenaEmergencyEpisodeCloseRequest,
    AthenaEmergencyEpisodeCloseResponse,
    AthenaManualSosRequest,
    AthenaManualSosResponse,
)
from app.security.auth import DeviceSession, require_device_session, require_scopes
from app.security.tokens import SCOPE_CHAT_READ, SCOPE_CHAT_WRITE
from app.services.athena_chat_service import (
    AthenaChatArchivedError,
    AthenaChatIdempotencyConflictError,
    AthenaChatInFlightError,
    AthenaChatLeaseLostError,
    AthenaChatRolloverPendingError,
    AthenaChatService,
)
from app.services.gemini_gateway import GeminiGateway

router = APIRouter(
    prefix="/api/v1/client/chat",
    tags=["Client Athena Chat"],
)

# Dependency injection for GeminiGateway
def get_gemini_gateway() -> GeminiGateway:
    return GeminiGateway()


def get_server_now_provider() -> Callable[[], datetime]:
    return lambda: datetime.now(timezone.utc)


@router.post(
    "/athena",
    response_model=AthenaChatResponse,
    status_code=status.HTTP_200_OK,
    summary="Interactive conversational turn with Athena wellness curator",
    description=(
        "Sends a user message, pulse alert, or daily check-in to Athena. "
        "Server strictly resolves patientId and active clinical cycle from authenticated DeviceSession. "
        "Client cannot forge or substitute foreign patient or cycle IDs. "
        "Separately persists hidden clinical reports and returns strictly sanitized conversational text."
    ),
)
async def athena_chat_turn_endpoint(
    payload: AthenaChatRequest,
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CHAT_WRITE)),
    db: Session = Depends(get_db),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> AthenaChatResponse:
    # HR-03A Hardening (G-01 / M-04):
    # `first_planned_question` is strictly server-owned via ClinicalAutomationService, and
    # client-originated `daily_pulse` must NOT run before Consilium + ATHENA Stage 1+2 complete.
    raw_event_type = (payload.event_type or "").strip().lower()
    if raw_event_type == "first_planned_question":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "server_owned_event_type_forbidden",
                "message": "event_type='first_planned_question' is server-managed and cannot be triggered by clients.",
            },
        )
    if raw_event_type == "daily_pulse":
        from app.repositories.cycle_repository import MedicalCycleRepository
        from app.services.mode2_vitals_service import Mode2VitalsMonitoringService

        active_cycle = MedicalCycleRepository(db).get_active_for_patient(
            session.patient_id, include_pending_reassessment=True
        )
        if active_cycle is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "athena_init_incomplete",
                    "message": "Cannot execute daily_pulse without an active initialized cycle.",
                },
            )
        gate_allowed, gate_status = Mode2VitalsMonitoringService(
            db=db, gateway=gateway, now_provider=now_provider
        ).evaluate_monitoring_activation_gate(active_cycle.cycle_id)
        if not gate_allowed:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "athena_init_incomplete",
                    "activation_gate_status": gate_status,
                    "message": (
                        "Cannot execute daily_pulse before Primary/NEO Consilium and "
                        "ATHENA two-stage initialization complete."
                    ),
                },
            )

    service = AthenaChatService(db=db, gateway=gateway, now_provider=now_provider)
    try:
        return await service.handle_turn(
            patient_id=session.patient_id,
            request=payload,
        )
    except AthenaChatInFlightError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "athena_chat_in_flight",
                "message": str(exc),
                "cycle_id": exc.cycle_id,
                "idempotency_key": exc.idempotency_key,
                "in_flight": True,
                "same_key": exc.same_key,
                "expires_at_utc": exc.expires_at_utc,
                "retry_after_seconds": exc.retry_after_seconds,
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except AthenaChatIdempotencyConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "athena_chat_idempotency_conflict",
                "message": str(exc),
                "cycle_id": exc.cycle_id,
                "idempotency_key": exc.idempotency_key,
            },
        ) from exc
    except AthenaChatLeaseLostError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "athena_chat_lease_lost",
                "message": str(exc),
                "cycle_id": exc.cycle_id,
            },
        ) from exc
    except AthenaChatArchivedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "athena_chat_archived_read_only",
                "message": str(exc),
                "cycle_id": exc.cycle_id,
                "chat_id": exc.chat_id,
            },
        ) from exc
    except AthenaChatRolloverPendingError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "athena_weekly_rollover_pending",
                "message": str(exc),
                "cycle_id": exc.cycle_id,
                "weekly_rollover_pending": True,
                "weekly_rollover_status": exc.weekly_rollover_status,
                "rollover_from_week": exc.rollover_from_week,
                "rollover_to_week": exc.rollover_to_week,
                "retry_after_seconds": exc.retry_after_seconds,
            },
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc


@router.get(
    "/athena/threads",
    response_model=AthenaChatThreadListResponse,
    status_code=status.HTTP_200_OK,
    summary="List weekly and emergency Athena chat threads and rollover state",
    description=(
        "Returns the chronological list of weekly and emergency Athena chat threads "
        "for the patient's active cycle, the authoritative active weekly chat ID, "
        "and whether a weekly boundary rollover transition is currently in progress."
    ),
)
def athena_chat_threads_endpoint(
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CHAT_READ)),
    db: Session = Depends(get_db),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> AthenaChatThreadListResponse:
    service = AthenaChatService(db=db, now_provider=now_provider)
    return service.get_chat_threads_for_patient(patient_id=session.patient_id)


@router.get(
    "/athena/history",
    response_model=AthenaChatHistoryResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve sanitized dialogue history for Athena curator",
    description=(
        "Returns the chronological conversation history of the patient's active cycle. "
        "Strictly contains user and curator dialogue turns, with zero leakage of hidden "
        "clinical reports, internal prompts, or medical grading."
    ),
)
def athena_chat_history_endpoint(
    chat_id: Optional[str] = None,
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CHAT_READ)),
    db: Session = Depends(get_db),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> AthenaChatHistoryResponse:
    service = AthenaChatService(db=db, now_provider=now_provider)
    return service.get_sanitized_history(patient_id=session.patient_id, chat_id=chat_id)


@router.post(
    "/athena/emergency/close",
    response_model=AthenaEmergencyEpisodeCloseResponse,
    status_code=status.HTTP_200_OK,
    summary="Explicitly close an active Athena emergency episode and archive its emergency chat",
    description=(
        "Closes an active Athena emergency episode for the authenticated patient's active cycle, "
        "records the closure initiator, reason, and medical resolution status (distinguishing "
        "patient-initiated exit from medical stabilization), and archives chat_{cycle_id}_emg_{episode_id} "
        "to ARCHIVED_READ_ONLY."
    ),
)
def athena_close_emergency_episode_endpoint(
    payload: AthenaEmergencyEpisodeCloseRequest,
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CHAT_WRITE)),
    db: Session = Depends(get_db),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> AthenaEmergencyEpisodeCloseResponse:
    service = AthenaChatService(db=db, gateway=gateway, now_provider=now_provider)
    return service.close_emergency_episode(
        patient_id=session.patient_id,
        request=payload,
    )


@router.get(
    "/athena/quota",
    response_model=AthenaDailyQuotaStatusResponse,
    status_code=status.HTTP_200_OK,
    summary="Retrieve authoritative server daily regular message quota status for Athena chat",
    description=(
        "Returns the patient's daily regular message limit (5), messages used today, remaining "
        "messages, current local calendar date in the patient's server-configured IANA timezone, "
        "next local midnight reset timestamp in UTC, and free-first-answer eligibility."
    ),
)
def athena_daily_quota_status_endpoint(
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CHAT_READ)),
    db: Session = Depends(get_db),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> AthenaDailyQuotaStatusResponse:
    service = AthenaChatService(db=db, now_provider=now_provider)
    return service.get_daily_quota_status(patient_id=session.patient_id)


@router.post(
    "/athena/emergency/sos",
    response_model=AthenaManualSosResponse,
    status_code=status.HTTP_200_OK,
    summary="Manual SOS confirmation and emergency Athena session initiation",
    description=(
        "Handles the Manual SOS confirmation dialog ('I understand — Start Emergency Chat' vs 'Cancel'). "
        "If cancelled (confirmed=False), returns 0 Gemini calls and creates no episode. "
        "If confirmed (confirmed=True), starts or reuses an Emergency Episode with trigger_kind='manual_sos' "
        "and routes through Emergency Athena (ATHENA_MODE2_ALERT, HIGH) even when the 5/5 daily quota is exhausted "
        "or a weekly rollover is pending."
    ),
)
async def athena_manual_sos_endpoint(
    payload: AthenaManualSosRequest,
    session: DeviceSession = Depends(require_device_session),
    _scope: DeviceSession = Depends(require_scopes(SCOPE_CHAT_WRITE)),
    db: Session = Depends(get_db),
    gateway: GeminiGateway = Depends(get_gemini_gateway),
    now_provider: Callable[[], datetime] = Depends(get_server_now_provider),
) -> AthenaManualSosResponse:
    service = AthenaChatService(db=db, gateway=gateway, now_provider=now_provider)
    return await service.initiate_manual_sos(
        patient_id=session.patient_id,
        request=payload,
    )
