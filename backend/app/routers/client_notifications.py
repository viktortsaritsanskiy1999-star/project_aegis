"""
NOTIF-01 — Authenticated Client Notification Registration & Offline Recovery Router.

Endpoints:
- POST /api/v1/client/notifications/device-token — registers/updates device FCM token for session patient.
- DELETE /api/v1/client/notifications/device-token — deactivates device FCM token on logout/switch.
- GET /api/v1/client/notifications/pending — returns unacknowledged zero-PHI notification events for
  the authenticated patient's active medical cycle (used for offline reconnect recovery).
- POST /api/v1/client/notifications/ack — marks notification IDs delivered/acknowledged for session patient.
"""

from datetime import datetime, timezone
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.database import get_db
from app.schemas.notifications import (
    AckUserNotificationsRequest,
    AckUserNotificationsResponse,
    PendingUserNotificationsResponse,
    PushTokenRegisterRequest,
    PushTokenRegisterResponse,
    PushTokenUnregisterResponse,
)
from app.security.auth import DeviceSession, require_device_session
from app.services.user_notification_service import UserNotificationService

router = APIRouter(
    prefix="/api/v1/client/notifications",
    tags=["Client Notifications"],
)


@router.post(
    "/device-token",
    response_model=PushTokenRegisterResponse,
    summary="Register or refresh Android FCM token for authenticated device",
)
def register_device_push_token(
    payload: PushTokenRegisterRequest,
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
) -> PushTokenRegisterResponse:
    svc = UserNotificationService(db=db)
    row = svc.register_device_token(
        device_id=session.device_id,
        patient_id=session.patient_id,
        fcm_token=payload.fcm_token,
        platform=payload.platform,
    )
    updated_dt = row.updated_at
    if updated_dt.tzinfo is None:
        updated_dt = updated_dt.replace(tzinfo=timezone.utc)
    return PushTokenRegisterResponse(
        registered=True,
        device_id=row.device_id,
        platform=row.platform,
        updated_at_utc=updated_dt.astimezone(timezone.utc).isoformat(),
    )


@router.delete(
    "/device-token",
    response_model=PushTokenUnregisterResponse,
    summary="Deactivate FCM token for authenticated device (logout / patient switch)",
)
def unregister_device_push_token(
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
) -> PushTokenUnregisterResponse:
    svc = UserNotificationService(db=db)
    svc.unregister_device_tokens(
        device_id=session.device_id,
        patient_id=session.patient_id,
    )
    return PushTokenUnregisterResponse(
        unregistered=True,
        device_id=session.device_id,
    )


@router.get(
    "/pending",
    response_model=PendingUserNotificationsResponse,
    summary="Fetch unacknowledged zero-PHI notification events for offline recovery",
)
def get_pending_user_notifications(
    limit: int = Query(default=50, ge=1, le=100),
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
) -> PendingUserNotificationsResponse:
    svc = UserNotificationService(db=db)
    cycle_id, items = svc.list_pending_for_patient(
        patient_id=session.patient_id,
        limit=limit,
    )
    return PendingUserNotificationsResponse(
        cycle_id=cycle_id,
        notifications=items,
        server_time_utc=datetime.now(timezone.utc).isoformat(),
    )


@router.post(
    "/ack",
    response_model=AckUserNotificationsResponse,
    summary="Acknowledge delivered user notification events for authenticated patient",
)
def acknowledge_user_notifications(
    payload: AckUserNotificationsRequest,
    db: Session = Depends(get_db),
    session: DeviceSession = Depends(require_device_session),
) -> AckUserNotificationsResponse:
    svc = UserNotificationService(db=db)
    count = svc.acknowledge_notifications(
        patient_id=session.patient_id,
        notification_ids=payload.notification_ids,
    )
    return AckUserNotificationsResponse(acknowledged_count=count)
