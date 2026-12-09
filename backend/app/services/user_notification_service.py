"""
NOTIF-01 — Backend User Notification Outbox & FCM HTTP v1 Dispatcher.

Supports strictly three user-facing notification types:
1. `athena_message` — new proactive Athena message (1 unique notification per message_id)
2. `wellness_daily` — persisted CLIENT_FACING `user_wellness_daily_report` (status == ready)
3. `weekly_medical_update` — single consolidated notification after Weekly Consilium completion

Security, Privacy & Isolation Invariants:
- ZERO medical text, summaries, or PHI in push payloads or outbox rows.
- Push payloads contain ONLY opaque routing/dedup identifiers (`notification_id`,
  `notification_type`, `patient_hash`, `cycle_id`, `entity_id`, `chat_id`/`message_id`/
  `report_id`/`calendar_week`/`calendar_day`/`sprint_id`/`sprint_number`, `created_at_utc`).
- Strict patient isolation: device push token registration deactivates prior bindings of the
  same physical FCM token on other patients/devices; dispatch joins active `Device` rows
  matching `event.patient_id`; pending/ack endpoints filter strictly by `session.patient_id`.
- Deterministic `notification_id` + DB unique constraint guarantees idempotency and zero
  duplicate events on retries.
- NEVER logs private keys, OAuth access tokens, or raw FCM tokens.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import threading
from typing import Any, Callable, Dict, List, Optional, Protocol

import httpx
from sqlalchemy import and_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import BACKEND_ROOT, settings
from app.database import is_test_execution_context
from app.models.device import Device
from app.models.medical_cycle import MedicalCycle
from app.models.user_notification import DevicePushToken, UserNotificationEvent
from app.schemas.notifications import (
    PendingUserNotificationItem,
    UserNotificationType,
)

logger = logging.getLogger("aegis.user_notifications")

NOTIF_TYPE_ATHENA_MESSAGE: UserNotificationType = "athena_message"
NOTIF_TYPE_WELLNESS_DAILY: UserNotificationType = "wellness_daily"
NOTIF_TYPE_WEEKLY_MEDICAL_UPDATE: UserNotificationType = "weekly_medical_update"

VALID_NOTIFICATION_TYPES = frozenset(
    {
        NOTIF_TYPE_ATHENA_MESSAGE,
        NOTIF_TYPE_WELLNESS_DAILY,
        NOTIF_TYPE_WEEKLY_MEDICAL_UPDATE,
    }
)

FCM_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_FCM_SERVICE_ACCOUNT_FILENAME = "firebase-service-account.json"


def compute_notification_patient_hash(patient_id: str) -> str:
    """Deterministic SHA-256 hash matching Android `UserNotificationStorage.patientHash`."""
    return hashlib.sha256(
        f"aegis_notif_patient:{patient_id.strip()}".encode("utf-8")
    ).hexdigest()


def compute_deterministic_notification_id(
    *,
    patient_id: str,
    cycle_id: str,
    notification_type: str,
    entity_id: str,
) -> str:
    """Deterministic unique notification ID per independent event."""
    digest = hashlib.sha256(
        f"{patient_id.strip()}|{cycle_id.strip()}|{notification_type.strip()}|{entity_id.strip()}".encode(
            "utf-8"
        )
    ).hexdigest()
    return f"ntf_{digest[:32]}"


def _token_fingerprint(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:10]


@dataclass(frozen=True)
class FcmDeliveryResult:
    ok: bool
    status_code: int = 0
    invalid_token: bool = False
    error_code: Optional[str] = None
    message_name: Optional[str] = None


class FcmPushSender(Protocol):
    def send_data_message(
        self,
        *,
        fcm_token: str,
        data: Dict[str, str],
    ) -> FcmDeliveryResult: ...


class GoogleFcmV1Sender:
    """
    Lightweight, zero-extra-dependency FCM HTTP v1 sender using `google-auth` + `httpx`.
    Caches OAuth2 credentials thread-safely and never logs private keys or bearer tokens.
    """

    def __init__(
        self,
        service_account_path: Path,
        project_id: Optional[str] = None,
        timeout_seconds: float = 10.0,
    ):
        self._service_account_path = service_account_path
        self._timeout_seconds = max(2.0, float(timeout_seconds))
        self._lock = threading.Lock()
        self._credentials: Any = None
        self._project_id: Optional[str] = (project_id or "").strip() or None

    def _ensure_credentials(self) -> tuple[str, str]:
        with self._lock:
            from google.auth.transport.requests import Request
            from google.oauth2 import service_account

            if self._credentials is None:
                raw_json = json.loads(
                    self._service_account_path.read_text(encoding="utf-8")
                )
                if not self._project_id:
                    self._project_id = str(raw_json.get("project_id") or "").strip()
                if not self._project_id:
                    raise RuntimeError("FCM service account JSON missing project_id.")
                self._credentials = service_account.Credentials.from_service_account_info(
                    raw_json,
                    scopes=[FCM_SCOPE],
                )
            if not self._credentials.valid or self._credentials.expired:
                self._credentials.refresh(Request())
            token = self._credentials.token
            if not token:
                raise RuntimeError("Failed to obtain FCM OAuth2 access token.")
            return self._project_id, token

    def send_data_message(
        self,
        *,
        fcm_token: str,
        data: Dict[str, str],
    ) -> FcmDeliveryResult:
        try:
            project_id, bearer = self._ensure_credentials()
        except Exception as exc:
            logger.warning("FCM credentials unavailable: %s", type(exc).__name__)
            return FcmDeliveryResult(ok=False, status_code=0, error_code=type(exc).__name__)

        url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
        payload = {
            "message": {
                "token": fcm_token,
                "android": {
                    "priority": "HIGH",
                    "ttl": "86400s",
                },
                "data": {str(k): str(v) for k, v in data.items()},
            }
        }
        try:
            resp = httpx.post(
                url,
                headers={
                    "Authorization": f"Bearer {bearer}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                json=payload,
                timeout=self._timeout_seconds,
            )
        except Exception as exc:
            logger.warning(
                "FCM network error for token_fp=%s: %s",
                _token_fingerprint(fcm_token),
                type(exc).__name__,
            )
            return FcmDeliveryResult(ok=False, status_code=0, error_code=type(exc).__name__)

        if 200 <= resp.status_code < 300:
            msg_name = None
            try:
                msg_name = resp.json().get("name")
            except Exception:
                pass
            return FcmDeliveryResult(
                ok=True,
                status_code=resp.status_code,
                message_name=msg_name,
            )

        err_code = f"HTTP_{resp.status_code}"
        invalid_token = resp.status_code == 404
        try:
            err_body = resp.json().get("error", {})
            err_status = str(err_body.get("status") or "").strip()
            err_msg = str(err_body.get("message") or "").strip()
            details = err_body.get("details") or []
            fcm_detail_code = None
            for d in details:
                if isinstance(d, dict) and d.get("errorCode"):
                    fcm_detail_code = str(d["errorCode"]).strip()
                    break
            err_code = fcm_detail_code or err_status or err_code
            if fcm_detail_code in ("UNREGISTERED", "SENDER_ID_MISMATCH"):
                invalid_token = True
            elif resp.status_code == 400 and "registration token" in err_msg.lower():
                invalid_token = True
        except Exception:
            pass

        logger.warning(
            "FCM delivery rejected for token_fp=%s: status=%d code=%s invalid_token=%s",
            _token_fingerprint(fcm_token),
            resp.status_code,
            err_code,
            invalid_token,
        )
        return FcmDeliveryResult(
            ok=False,
            status_code=resp.status_code,
            invalid_token=invalid_token,
            error_code=err_code,
        )


_default_sender_lock = threading.Lock()
_cached_default_sender: Optional[GoogleFcmV1Sender] = None
_cached_default_sender_path: Optional[str] = None
_override_sender_for_testing: Optional[FcmPushSender] = None


def set_notification_push_sender_override(sender: Optional[FcmPushSender]) -> None:
    """Allows deterministic tests or isolated harnesses to inject a custom FCM sender."""
    global _override_sender_for_testing
    _override_sender_for_testing = sender


def resolve_default_fcm_sender() -> Optional[FcmPushSender]:
    """
    Resolves the active FCM HTTP v1 sender:
    - Returns explicit test override if installed.
    - Returns None if `enable_fcm_push` is False.
    - Checks `AEGIS_FCM_SERVICE_ACCOUNT_PATH` (env or settings).
    - Outside automated pytest contexts, auto-detects `backend/firebase-service-account.json`.
    """
    if _override_sender_for_testing is not None:
        return _override_sender_for_testing

    env_flag = os.environ.get("AEGIS_ENABLE_FCM_PUSH", "").strip().lower()
    if env_flag in ("0", "false", "no", "off"):
        return None
    if not settings.enable_fcm_push and env_flag not in ("1", "true", "yes", "on"):
        return None

    configured_path = (
        os.environ.get("AEGIS_FCM_SERVICE_ACCOUNT_PATH")
        or settings.fcm_service_account_path
        or ""
    ).strip()

    candidate: Optional[Path] = None
    if configured_path:
        p = Path(configured_path)
        candidate = p if p.is_absolute() else (BACKEND_ROOT / p).resolve()
    elif not is_test_execution_context():
        default_file = (BACKEND_ROOT / DEFAULT_FCM_SERVICE_ACCOUNT_FILENAME).resolve()
        if default_file.exists():
            candidate = default_file

    if candidate is None or not candidate.exists():
        return None

    project_id = (
        os.environ.get("AEGIS_FCM_PROJECT_ID") or settings.fcm_project_id or ""
    ).strip() or None

    global _cached_default_sender, _cached_default_sender_path
    with _default_sender_lock:
        resolved_str = str(candidate)
        if _cached_default_sender is None or _cached_default_sender_path != resolved_str:
            _cached_default_sender = GoogleFcmV1Sender(
                service_account_path=candidate,
                project_id=project_id,
            )
            _cached_default_sender_path = resolved_str
        return _cached_default_sender


class UserNotificationService:
    """
    Manages device FCM token binding, idempotent NOTIF-01 outbox creation,
    immediate FCM HTTP v1 push dispatch, and patient-isolated pending/ack sync.
    """

    def __init__(
        self,
        db: Session,
        *,
        sender: Optional[FcmPushSender] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ):
        self.db = db
        self._explicit_sender = sender
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))

    def _now_utc(self) -> datetime:
        dt = self.now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _get_sender(self) -> Optional[FcmPushSender]:
        if self._explicit_sender is not None:
            return self._explicit_sender
        return resolve_default_fcm_sender()

    # ------------------------------------------------------------------
    # 1. Device FCM Token Lifecycle (Strictly Patient-Isolated)
    # ------------------------------------------------------------------

    def register_device_token(
        self,
        *,
        device_id: str,
        patient_id: str,
        fcm_token: str,
        platform: str = "android",
        commit: bool = True,
    ) -> DevicePushToken:
        clean_device = device_id.strip()
        clean_patient = patient_id.strip()
        clean_token = fcm_token.strip()
        clean_platform = (platform or "android").strip().lower() or "android"
        if not clean_device or not clean_patient or not clean_token:
            raise ValueError("device_id, patient_id, and fcm_token are required.")

        now_dt = self._now_utc()

        # Patient isolation: deactivate any other binding of this exact physical FCM token
        self.db.execute(
            update(DevicePushToken)
            .where(
                and_(
                    DevicePushToken.fcm_token == clean_token,
                    DevicePushToken.is_active.is_(True),
                    DevicePushToken.device_id != clean_device,
                )
            )
            .values(is_active=False, updated_at=now_dt)
        )

        existing = self.db.execute(
            select(DevicePushToken).where(
                and_(
                    DevicePushToken.device_id == clean_device,
                    DevicePushToken.platform == clean_platform,
                )
            )
        ).scalar_one_or_none()

        if existing is not None:
            existing.patient_id = clean_patient
            existing.fcm_token = clean_token
            existing.is_active = True
            existing.last_error = None
            existing.updated_at = now_dt
            row = existing
        else:
            row = DevicePushToken(
                device_id=clean_device,
                patient_id=clean_patient,
                fcm_token=clean_token,
                platform=clean_platform,
                is_active=True,
                created_at=now_dt,
                updated_at=now_dt,
            )
            self.db.add(row)

        if commit:
            self.db.commit()
            self.db.refresh(row)
        else:
            self.db.flush()
        logger.info(
            "Registered FCM token for device=%s platform=%s token_fp=%s",
            clean_device,
            clean_platform,
            _token_fingerprint(clean_token),
        )
        return row

    def unregister_device_tokens(
        self,
        *,
        device_id: str,
        patient_id: Optional[str] = None,
        commit: bool = True,
    ) -> int:
        clean_device = device_id.strip()
        if not clean_device:
            return 0
        now_dt = self._now_utc()
        cond = [DevicePushToken.device_id == clean_device, DevicePushToken.is_active.is_(True)]
        if patient_id and patient_id.strip():
            cond.append(DevicePushToken.patient_id == patient_id.strip())
        res = self.db.execute(
            update(DevicePushToken)
            .where(and_(*cond))
            .values(is_active=False, updated_at=now_dt)
        )
        if commit:
            self.db.commit()
        return int(res.rowcount or 0)

    # ------------------------------------------------------------------
    # 2. Durable Outbox Creation & Zero-PHI Payload Serialization
    # ------------------------------------------------------------------

    @staticmethod
    def build_zero_phi_fcm_data(event: UserNotificationEvent) -> Dict[str, str]:
        created_dt = event.created_at
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        created_iso = created_dt.astimezone(timezone.utc).isoformat()
        return {
            "schema_version": "1",
            "notification_id": event.notification_id,
            "notification_type": event.notification_type,
            "patient_hash": compute_notification_patient_hash(event.patient_id),
            "cycle_id": event.cycle_id,
            "entity_id": event.entity_id,
            "chat_id": event.chat_id or "",
            "message_id": event.message_id or "",
            "report_id": event.report_id or "",
            "calendar_week": str(event.calendar_week) if event.calendar_week is not None else "",
            "calendar_day": str(event.calendar_day) if event.calendar_day is not None else "",
            "sprint_id": event.sprint_id or "",
            "sprint_number": str(event.sprint_number) if event.sprint_number is not None else "",
            "created_at_utc": created_iso,
        }

    @staticmethod
    def to_pending_item(event: UserNotificationEvent) -> PendingUserNotificationItem:
        created_dt = event.created_at
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=timezone.utc)
        created_iso = created_dt.astimezone(timezone.utc).isoformat()
        return PendingUserNotificationItem(
            schema_version="1",
            notification_id=event.notification_id,
            notification_type=event.notification_type,  # type: ignore[arg-type]
            patient_hash=compute_notification_patient_hash(event.patient_id),
            cycle_id=event.cycle_id,
            entity_id=event.entity_id,
            chat_id=event.chat_id,
            message_id=event.message_id,
            report_id=event.report_id,
            calendar_week=event.calendar_week,
            calendar_day=event.calendar_day,
            sprint_id=event.sprint_id,
            sprint_number=event.sprint_number,
            created_at_utc=created_iso,
        )

    def _create_or_get_event(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        notification_type: UserNotificationType,
        entity_id: str,
        chat_id: Optional[str] = None,
        message_id: Optional[str] = None,
        report_id: Optional[str] = None,
        calendar_week: Optional[int] = None,
        calendar_day: Optional[int] = None,
        sprint_id: Optional[str] = None,
        sprint_number: Optional[int] = None,
    ) -> tuple[UserNotificationEvent, bool]:
        if notification_type not in VALID_NOTIFICATION_TYPES:
            raise ValueError(f"Unsupported notification_type: {notification_type}")
        clean_patient = patient_id.strip()
        clean_cycle = cycle_id.strip()
        clean_entity = entity_id.strip()
        if not clean_patient or not clean_cycle or not clean_entity:
            raise ValueError("patient_id, cycle_id, and entity_id are required.")

        notif_id = compute_deterministic_notification_id(
            patient_id=clean_patient,
            cycle_id=clean_cycle,
            notification_type=notification_type,
            entity_id=clean_entity,
        )
        existing = self.db.execute(
            select(UserNotificationEvent).where(
                UserNotificationEvent.notification_id == notif_id
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing, False

        now_dt = self._now_utc()
        event = UserNotificationEvent(
            notification_id=notif_id,
            patient_id=clean_patient,
            cycle_id=clean_cycle,
            notification_type=notification_type,
            entity_id=clean_entity,
            chat_id=(chat_id or "").strip() or None,
            message_id=(message_id or "").strip() or None,
            report_id=(report_id or "").strip() or None,
            calendar_week=calendar_week,
            calendar_day=calendar_day,
            sprint_id=(sprint_id or "").strip() or None,
            sprint_number=sprint_number,
            push_status="pending",
            push_attempts=0,
            created_at=now_dt,
        )
        self.db.add(event)
        try:
            self.db.commit()
            self.db.refresh(event)
            return event, True
        except IntegrityError:
            self.db.rollback()
            existing = self.db.execute(
                select(UserNotificationEvent).where(
                    UserNotificationEvent.notification_id == notif_id
                )
            ).scalar_one()
            return existing, False

    def dispatch_event(
        self,
        event: UserNotificationEvent,
        *,
        force_redeliver: bool = False,
    ) -> UserNotificationEvent:
        """
        Dispatches a committed `UserNotificationEvent` via FCM HTTP v1 to all active
        Android devices belonging strictly to `event.patient_id`.
        """
        if not force_redeliver and event.push_status == "sent":
            return event

        tokens = (
            self.db.execute(
                select(DevicePushToken)
                .join(Device, Device.device_id == DevicePushToken.device_id)
                .where(
                    and_(
                        DevicePushToken.patient_id == event.patient_id,
                        DevicePushToken.is_active.is_(True),
                        Device.patient_id == event.patient_id,
                        Device.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        )

        now_dt = self._now_utc()
        if not tokens:
            event.push_status = "no_tokens"
            event.last_push_attempt_at = now_dt
            self.db.commit()
            return event

        sender = self._get_sender()
        if sender is None:
            event.push_status = "pending"
            event.last_push_attempt_at = now_dt
            event.last_push_error = "fcm_sender_not_configured"
            self.db.commit()
            return event

        data = self.build_zero_phi_fcm_data(event)
        sent_count = 0
        fail_count = 0
        last_err: Optional[str] = None

        for tok in tokens:
            res = sender.send_data_message(fcm_token=tok.fcm_token, data=data)
            if res.ok:
                sent_count += 1
                tok.last_error = None
                tok.updated_at = now_dt
            else:
                fail_count += 1
                last_err = res.error_code or f"HTTP_{res.status_code}"
                tok.last_error = last_err
                tok.updated_at = now_dt
                if res.invalid_token:
                    tok.is_active = False

        event.push_attempts = int(event.push_attempts or 0) + 1
        event.last_push_attempt_at = now_dt
        event.last_push_error = None if fail_count == 0 else last_err
        if sent_count > 0 and fail_count == 0:
            event.push_status = "sent"
        elif sent_count > 0:
            event.push_status = "partial"
        else:
            event.push_status = "failed"
        self.db.commit()
        return event

    # ------------------------------------------------------------------
    # 3. Three Approved Post-Commit Notification Emitters (Non-Fatal)
    # ------------------------------------------------------------------

    def emit_athena_proactive_message(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        chat_id: str,
        message_id: str,
    ) -> Optional[UserNotificationEvent]:
        """Emits ONE unique notification for a newly committed proactive Athena message."""
        try:
            event, created = self._create_or_get_event(
                patient_id=patient_id,
                cycle_id=cycle_id,
                notification_type=NOTIF_TYPE_ATHENA_MESSAGE,
                entity_id=message_id,
                chat_id=chat_id,
                message_id=message_id,
            )
            if created or event.push_status in ("pending", "failed"):
                self.dispatch_event(event)
            return event
        except Exception as exc:
            logger.warning(
                "Non-fatal NOTIF-01 emit_athena_proactive_message failure (cycle=%s, msg=%s): %s",
                cycle_id,
                message_id,
                exc,
            )
            try:
                self.db.rollback()
            except Exception:
                pass
            return None

    def emit_wellness_daily_ready(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        report_id: str,
        calendar_week: int,
        calendar_day: int,
    ) -> Optional[UserNotificationEvent]:
        """Emits ONE unique notification after persisting a READY CLIENT_FACING user_wellness_daily_report."""
        try:
            event, created = self._create_or_get_event(
                patient_id=patient_id,
                cycle_id=cycle_id,
                notification_type=NOTIF_TYPE_WELLNESS_DAILY,
                entity_id=report_id,
                report_id=report_id,
                calendar_week=int(calendar_week),
                calendar_day=int(calendar_day),
            )
            if created or event.push_status in ("pending", "failed"):
                self.dispatch_event(event)
            return event
        except Exception as exc:
            logger.warning(
                "Non-fatal NOTIF-01 emit_wellness_daily_ready failure (cycle=%s, report=%s): %s",
                cycle_id,
                report_id,
                exc,
            )
            try:
                self.db.rollback()
            except Exception:
                pass
            return None

    def emit_weekly_medical_update(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        sprint_id: str,
        sprint_number: Optional[int] = None,
    ) -> Optional[UserNotificationEvent]:
        """Emits ONE consolidated notification after Weekly Consilium saves updated client reports."""
        try:
            event, created = self._create_or_get_event(
                patient_id=patient_id,
                cycle_id=cycle_id,
                notification_type=NOTIF_TYPE_WEEKLY_MEDICAL_UPDATE,
                entity_id=sprint_id,
                sprint_id=sprint_id,
                sprint_number=int(sprint_number) if sprint_number is not None else None,
            )
            if created or event.push_status in ("pending", "failed"):
                self.dispatch_event(event)
            return event
        except Exception as exc:
            logger.warning(
                "Non-fatal NOTIF-01 emit_weekly_medical_update failure (cycle=%s, sprint=%s): %s",
                cycle_id,
                sprint_id,
                exc,
            )
            try:
                self.db.rollback()
            except Exception:
                pass
            return None

    # ------------------------------------------------------------------
    # 4. Offline Recovery & Acknowledgement (Strictly Patient-Isolated)
    # ------------------------------------------------------------------

    def list_pending_for_patient(
        self,
        *,
        patient_id: str,
        cycle_id: Optional[str] = None,
        limit: int = 50,
    ) -> tuple[Optional[str], List[PendingUserNotificationItem]]:
        clean_patient = patient_id.strip()
        if not clean_patient:
            return None, []

        resolved_cycle_id = (cycle_id or "").strip() or None
        if resolved_cycle_id is None:
            active_cycle = self.db.execute(
                select(MedicalCycle)
                .where(
                    and_(
                        MedicalCycle.patient_id == clean_patient,
                        MedicalCycle.status == "active",
                    )
                )
                .order_by(MedicalCycle.started_at.desc())
            ).scalars().first()
            if active_cycle is None:
                return None, []
            resolved_cycle_id = active_cycle.cycle_id

        safe_limit = max(1, min(int(limit), 100))
        rows = (
            self.db.execute(
                select(UserNotificationEvent)
                .where(
                    and_(
                        UserNotificationEvent.patient_id == clean_patient,
                        UserNotificationEvent.cycle_id == resolved_cycle_id,
                        UserNotificationEvent.acknowledged_at.is_(None),
                    )
                )
                .order_by(UserNotificationEvent.created_at.asc())
                .limit(safe_limit)
            )
            .scalars()
            .all()
        )
        return resolved_cycle_id, [self.to_pending_item(r) for r in rows]

    def acknowledge_notifications(
        self,
        *,
        patient_id: str,
        notification_ids: List[str],
        commit: bool = True,
    ) -> int:
        clean_patient = patient_id.strip()
        clean_ids = sorted({nid.strip() for nid in notification_ids if nid and nid.strip()})
        if not clean_patient or not clean_ids:
            return 0
        now_dt = self._now_utc()
        res = self.db.execute(
            update(UserNotificationEvent)
            .where(
                and_(
                    UserNotificationEvent.patient_id == clean_patient,
                    UserNotificationEvent.notification_id.in_(clean_ids),
                    UserNotificationEvent.acknowledged_at.is_(None),
                )
            )
            .values(acknowledged_at=now_dt)
        )
        if commit:
            self.db.commit()
        return int(res.rowcount or 0)
