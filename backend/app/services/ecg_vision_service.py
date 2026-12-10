import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import logging
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid
from fastapi import UploadFile
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.consilium import (
    AegisAgentRole,
    EcgVisionIntakeClientResponse,
    VisionEcgModelOutput,
)
from app.schemas.privacy import PrivacyLevel
from app.services.audit_trail_service import audit_scope
from app.services.consilium_prompts import (
    build_vision_ecg_prompt,
    build_vision_ecg_prompt_parts,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
    resolve_gateway_report_model,
)
from app.services.lab_vision_ocr_service import detect_image_mime_type_from_bytes
from app.services.primary_consilium_service import (
    ConsiliumConcurrencyConflictError,
    ConsiliumCycleNotFoundError,
    ConsiliumError,
    ConsiliumIdempotencyKeyConflictError,
    PREPARATORY_ECG_REPORT_TYPE,
    PrimaryConsiliumService,
)

logger = logging.getLogger("aegis.vision_ecg")

MAX_ECG_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB per ECG image
TELEMETRY_ECG_MAX_PHOTOS = 3
TELEMETRY_ECG_MAX_ATTEMPTS = TELEMETRY_ECG_MAX_PHOTOS
TELEMETRY_ECG_ATTEMPT_REPORT_TYPE = "telemetry_ecg_analysis_attempt"
ECG_VISION_IN_FLIGHT_LOCK_REPORT_TYPE = "ecg_vision_in_flight_lock"
ECG_VISION_LOCK_TTL_SECONDS = 120
ECG_VISION_LOCK_HEARTBEAT_SECONDS = 2.0
ECG_VISION_RETRY_AFTER_SECONDS = 3


class EcgVisionValidationError(ConsiliumError):
    """Raised when uploaded electrocardiogram image fails file format, size, magic bytes, or content validation."""


class EcgUnrelatedImageError(EcgVisionValidationError):
    """Raised when P-04 determines the uploaded image does not contain an electrocardiogram recording."""

    def __init__(
        self,
        message: str,
        *,
        cycle_id: Optional[str] = None,
        attempts_used: Optional[int] = None,
        attempts_max: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = "ecg_unrelated_image"
        self.cycle_id = cycle_id
        self.attempts_used = attempts_used
        self.attempts_max = attempts_max

    def to_error_detail(self) -> Dict[str, Any]:
        detail: Dict[str, Any] = {
            "code": self.code,
            "error": self.code,
            "reason": self.code,
            "message": str(self),
        }
        if self.cycle_id is not None:
            detail["cycle_id"] = self.cycle_id
        if self.attempts_max is not None and self.attempts_used is not None:
            detail["attempts_used"] = self.attempts_used
            detail["attempts_max"] = self.attempts_max
            detail["attempts_remaining"] = max(0, self.attempts_max - self.attempts_used)
        return detail


class EcgUploadLimitExceededError(EcgVisionValidationError):
    """Raised when the telemetry ECG intake stage has reached its maximum allowed AI analysis attempts."""

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        max_photos: int = TELEMETRY_ECG_MAX_PHOTOS,
        accepted_count: int = 0,
        attempts_used: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = "ecg_upload_limit_exceeded"
        self.cycle_id = cycle_id
        self.max_photos = max_photos
        self.accepted_count = accepted_count
        self.attempts_used = attempts_used if attempts_used is not None else max(accepted_count, max_photos)

    def to_error_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "error": self.code,
            "reason": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
            "max_photos": self.max_photos,
            "accepted_count": self.accepted_count,
            "attempts_used": self.attempts_used,
            "attempts_max": self.max_photos,
            "attempts_remaining": max(0, self.max_photos - self.attempts_used),
        }


class EcgVisionInFlightError(ConsiliumConcurrencyConflictError):
    """
    Raised when a Vision ECG analysis is already in-flight for the target medical cycle.
    Maps to HTTP 409 Conflict with machine-readable code `ecg_in_flight`.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        image_hash: Optional[str] = None,
        in_flight_image_hash: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        in_flight_idempotency_key: Optional[str] = None,
        target_version: Optional[int] = None,
        expires_at_utc: Optional[str] = None,
        retry_after_seconds: int = ECG_VISION_RETRY_AFTER_SECONDS,
    ) -> None:
        super().__init__(message)
        self.code = "ecg_in_flight"
        self.cycle_id = cycle_id
        self.patient_id = patient_id
        self.image_hash = image_hash
        self.in_flight_image_hash = in_flight_image_hash
        self.same_image = bool(
            image_hash
            and in_flight_image_hash
            and image_hash == in_flight_image_hash
        )
        self.same_payload = self.same_image
        self.idempotency_key = idempotency_key
        self.in_flight_idempotency_key = in_flight_idempotency_key
        self.same_idempotency_key = bool(
            idempotency_key
            and in_flight_idempotency_key
            and idempotency_key == in_flight_idempotency_key
        )
        self.target_version = target_version
        self.expires_at_utc = expires_at_utc
        self.retry_after_seconds = max(1, int(retry_after_seconds))

    def to_conflict_detail(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "error": self.code,
            "reason": self.code,
            "message": str(self),
            "cycle_id": self.cycle_id,
            "patient_id": self.patient_id,
            "in_flight": True,
            "same_image": self.same_image,
            "same_payload": self.same_payload,
            "same_idempotency_key": self.same_idempotency_key,
            "image_hash": self.image_hash,
            "in_flight_image_hash": self.in_flight_image_hash,
            "idempotency_key": self.idempotency_key,
            "in_flight_idempotency_key": self.in_flight_idempotency_key,
            "target_version": self.target_version,
            "expires_at_utc": self.expires_at_utc,
            "retry_after_seconds": self.retry_after_seconds,
        }


class EcgIdempotencyKeyConflictError(ConsiliumIdempotencyKeyConflictError):
    """
    Raised when a client supplies an invalid Idempotency-Key or reuses an Idempotency-Key
    with a different ECG image_hash on the same cycle.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        idempotency_key: str,
        code: str = "idempotency_key_payload_mismatch",
        expected_image_hash: Optional[str] = None,
        actual_image_hash: Optional[str] = None,
    ) -> None:
        super().__init__(
            message,
            cycle_id=cycle_id,
            idempotency_key=idempotency_key,
            code=code,
            expected_payload_hash=expected_image_hash,
            actual_payload_hash=actual_image_hash,
        )
        self.expected_image_hash = expected_image_hash
        self.actual_image_hash = actual_image_hash

    def to_conflict_detail(self) -> Dict[str, Any]:
        detail = super().to_conflict_detail()
        detail["expected_image_hash"] = self.expected_image_hash
        detail["actual_image_hash"] = self.actual_image_hash
        return detail


_ecg_intake_locks: Dict[str, asyncio.Lock] = {}


class EcgVisionService:
    """
    Server-side orchestrator for Stage 4.1C & C2-D3.1 — Vision ECG Electrocardiogram Intake:
    1. Validates uploaded ECG image file (format, magic bytes, 10MB size limit).
    2. Enforces cross-process idempotency and single-flight execution via SQLite lease
       (`lock_ecg_{cycle_id}`), background heartbeat renewal, and uncommitted fencing delete.
    3. Supports optional client `Idempotency-Key` header while remaining backwards-compatible
       with legacy clients via SHA-256 `image_hash` deduplication.
    4. Invokes Gemini 3.8 Flash Vision (role='vision_ecg') outside SQLite transactions.
    5. Persists the structured result as a server_only preparatory report (`preparatory_vision_ecg`).
    6. Returns safe client confirmation metadata without exposing internal AI hypotheses, raw images, or CoT.
    """

    _default_intake_locks: Dict[str, asyncio.Lock] = _ecg_intake_locks

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        lock_registry: Optional[Dict[str, asyncio.Lock]] = None,
        lease_ttl_seconds: int = ECG_VISION_LOCK_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = ECG_VISION_LOCK_HEARTBEAT_SECONDS,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.cycle_repo = MedicalCycleRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.primary_service = PrimaryConsiliumService(db=db, gateway=self.gateway)
        self._intake_locks = (
            lock_registry if lock_registry is not None else self._default_intake_locks
        )
        self.lease_ttl_seconds = max(1, int(lease_ttl_seconds))
        self.lease_heartbeat_interval_seconds = max(
            0.001, float(lease_heartbeat_interval_seconds)
        )

    def _get_intake_lock(self, cycle_id: str) -> asyncio.Lock:
        if cycle_id not in self._intake_locks:
            self._intake_locks[cycle_id] = asyncio.Lock()
        return self._intake_locks[cycle_id]

    def _now_utc(self) -> datetime:
        dt = self.now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def _parse_iso_utc(iso_str: Optional[str]) -> Optional[datetime]:
        if not iso_str or not isinstance(iso_str, str):
            return None
        try:
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _ecg_lock_report_id(cycle_id: str) -> str:
        return f"lock_ecg_{cycle_id}"[:64]

    @staticmethod
    def _normalize_idempotency_key(
        idempotency_key: Optional[str],
        *,
        cycle_id: str,
    ) -> Optional[str]:
        if idempotency_key is None:
            return None
        if not isinstance(idempotency_key, str):
            raise EcgIdempotencyKeyConflictError(
                "Idempotency-Key must be a valid string.",
                cycle_id=cycle_id,
                idempotency_key=str(idempotency_key),
                code="invalid_idempotency_key",
            )
        cleaned = idempotency_key.strip()
        if not cleaned:
            raise EcgIdempotencyKeyConflictError(
                "Idempotency-Key header cannot be empty or whitespace-only when provided.",
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                code="invalid_idempotency_key",
            )
        if len(cleaned) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise EcgIdempotencyKeyConflictError(
                "Idempotency-Key header contains invalid characters or exceeds 128 characters.",
                cycle_id=cycle_id,
                idempotency_key=cleaned[:128],
                code="invalid_idempotency_key",
            )
        return cleaned

    def get_active_ecg_in_flight_lock(self, cycle_id: str) -> Optional[ModelReport]:
        """
        Checks for an active cross-process Vision ECG execution lease row in `model_reports`.
        If an expired ECG lease row exists from a crashed or stalled worker (> TTL without renewal),
        atomically deletes it matching exact stale `lease_owner_id` and `expires_at_utc`.
        """
        lock_id = self._ecg_lock_report_id(cycle_id)
        now_dt = self._now_utc()

        lock_row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        if lock_row is not None:
            lock_content = lock_row.content or {}
            stale_owner_id = lock_content.get("lease_owner_id")
            stale_expires_iso = lock_content.get("expires_at_utc")
            expires_dt = self._parse_iso_utc(stale_expires_iso)
            if (
                expires_dt is not None
                and expires_dt <= now_dt
                and stale_owner_id
                and stale_expires_iso
            ):
                stmt = (
                    delete(ModelReport)
                    .where(ModelReport.report_id == lock_id)
                    .where(ModelReport.content["lease_owner_id"].as_string() == stale_owner_id)
                    .where(ModelReport.content["expires_at_utc"].as_string() == stale_expires_iso)
                )
                self.db.execute(stmt)
                self.db.commit()
                lock_row = None

        fresh_lock = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        if fresh_lock is not None:
            exp = self._parse_iso_utc((fresh_lock.content or {}).get("expires_at_utc"))
            if exp is not None and exp > now_dt:
                return fresh_lock
        return None

    def _raise_ecg_in_flight_from_lock(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        image_hash: Optional[str],
        idempotency_key: Optional[str],
        lock_row: ModelReport,
    ) -> None:
        lock_content = lock_row.content or {}
        in_flight_hash = lock_content.get("image_hash")
        in_flight_idem_key = lock_content.get("idempotency_key")
        if (
            idempotency_key
            and in_flight_idem_key
            and idempotency_key == in_flight_idem_key
            and in_flight_hash
            and image_hash
            and in_flight_hash != image_hash
        ):
            raise EcgIdempotencyKeyConflictError(
                f"Idempotency-Key '{idempotency_key}' is already in-flight for cycle '{cycle_id}' "
                "with a different ECG image_hash.",
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                expected_image_hash=in_flight_hash,
                actual_image_hash=image_hash,
            )
        expires_iso = lock_content.get("expires_at_utc")
        target_ver = lock_content.get("target_version")
        raise EcgVisionInFlightError(
            f"Vision ECG intake for cycle '{cycle_id}' is currently in progress "
            f"(ecg_in_flight, lease active until {expires_iso}).",
            cycle_id=cycle_id,
            patient_id=patient_id or lock_content.get("patient_id"),
            image_hash=image_hash,
            in_flight_image_hash=in_flight_hash,
            idempotency_key=idempotency_key,
            in_flight_idempotency_key=in_flight_idem_key,
            target_version=int(target_ver) if isinstance(target_ver, int) else None,
            expires_at_utc=expires_iso,
        )

    def _acquire_ecg_cross_process_lease(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        image_hash: str,
        target_version: int,
        idempotency_key: Optional[str] = None,
    ) -> str:
        """
        Atomically acquires the SQLite execution lease `lock_ecg_{cycle_id}` in `model_reports`.
        Stores strictly non-medical operational metadata (no raw ECG image bytes, base64, or findings).
        Commits immediately so no SQLite write transaction is held during the Gemini Vision call.
        """
        active_lock = self.get_active_ecg_in_flight_lock(cycle_id)
        if active_lock is not None:
            self._raise_ecg_in_flight_from_lock(
                cycle_id=cycle_id,
                patient_id=patient_id,
                image_hash=image_hash,
                idempotency_key=idempotency_key,
                lock_row=active_lock,
            )

        now_dt = self._now_utc()
        ecg_ttl = min(self.lease_ttl_seconds, ECG_VISION_LOCK_TTL_SECONDS)
        expires_dt = now_dt + timedelta(seconds=ecg_ttl)
        lock_id = self._ecg_lock_report_id(cycle_id)
        lease_owner_id = f"lease_ecg_{uuid.uuid4().hex}"

        try:
            lock_report = ModelReport(
                report_id=lock_id,
                cycle_id=cycle_id,
                sprint_id=None,
                session_id=None,
                model="aegis-concurrency-guard",
                report_type=ECG_VISION_IN_FLIGHT_LOCK_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=1,
                content={
                    "lease_owner_id": lease_owner_id,
                    "operation": "vision_ecg",
                    "patient_id": patient_id,
                    "cycle_id": cycle_id,
                    "image_hash": image_hash,
                    "idempotency_key": idempotency_key,
                    "target_version": int(target_version),
                    "acquired_at_utc": now_dt.isoformat(),
                    "renewed_at_utc": now_dt.isoformat(),
                    "expires_at_utc": expires_dt.isoformat(),
                    "renewal_count": 0,
                },
                created_at=now_dt,
            )
            self.db.add(lock_report)
            self.db.commit()
            return lease_owner_id
        except IntegrityError as exc:
            self.db.rollback()
            active_lock = self.get_active_ecg_in_flight_lock(cycle_id)
            if active_lock is not None:
                self._raise_ecg_in_flight_from_lock(
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    image_hash=image_hash,
                    idempotency_key=idempotency_key,
                    lock_row=active_lock,
                )
            raise EcgVisionInFlightError(
                f"Vision ECG intake for cycle '{cycle_id}' is currently in progress (ecg_in_flight).",
                cycle_id=cycle_id,
                patient_id=patient_id,
                image_hash=image_hash,
                idempotency_key=idempotency_key,
                target_version=target_version,
            ) from exc
        except OperationalError as exc:
            self.db.rollback()
            try:
                active_lock = self.get_active_ecg_in_flight_lock(cycle_id)
            except Exception:
                active_lock = None
            if active_lock is not None:
                self._raise_ecg_in_flight_from_lock(
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    image_hash=image_hash,
                    idempotency_key=idempotency_key,
                    lock_row=active_lock,
                )
            raise ConsiliumConcurrencyConflictError(
                f"Concurrent ECG intake transaction conflict for cycle '{cycle_id}': {exc}"
            ) from exc

    def _renew_ecg_cross_process_lease(
        self, cycle_id: str, lease_owner_id: str, db: Optional[Session] = None
    ) -> None:
        target_db = db or self.db
        lock_id = self._ecg_lock_report_id(cycle_id)
        lock_row = (
            target_db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        lock_content = dict(lock_row.content or {}) if lock_row is not None else {}
        if lock_row is None or lock_content.get("lease_owner_id") != lease_owner_id:
            raise ConsiliumConcurrencyConflictError(
                f"Vision ECG lease '{lease_owner_id}' for cycle '{cycle_id}' is no longer "
                "owned by this worker; aborting stale ECG execution."
            )

        now_dt = self._now_utc()
        ecg_ttl = min(self.lease_ttl_seconds, ECG_VISION_LOCK_TTL_SECONDS)
        new_expires_dt = now_dt + timedelta(seconds=ecg_ttl)
        updated_content = dict(lock_content)
        updated_content["renewed_at_utc"] = now_dt.isoformat()
        updated_content["expires_at_utc"] = new_expires_dt.isoformat()
        updated_content["renewal_count"] = int(updated_content.get("renewal_count", 0)) + 1

        stmt = (
            update(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            .values(content=updated_content, version=ModelReport.version + 1)
        )
        res = target_db.execute(stmt)
        if res.rowcount != 1:
            target_db.rollback()
            raise ConsiliumConcurrencyConflictError(
                f"Vision ECG lease '{lease_owner_id}' for cycle '{cycle_id}' was lost "
                f"(expected 1 lock row renewed, got {res.rowcount}); aborting stale ECG execution."
            )
        target_db.commit()

    async def _execute_ecg_with_lease_renewal(
        self,
        cycle_id: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        stop_event = asyncio.Event()
        heartbeat_error: List[Exception] = []
        engine = self.db.get_bind()

        call_task = asyncio.create_task(coro_factory())

        async def _heartbeat() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self.lease_heartbeat_interval_seconds,
                    )
                    break
                except asyncio.TimeoutError:
                    if not stop_event.is_set():
                        try:
                            with Session(bind=engine, autocommit=False, autoflush=False) as hb_session:
                                self._renew_ecg_cross_process_lease(
                                    cycle_id, lease_owner_id, db=hb_session
                                )
                        except Exception as exc:
                            heartbeat_error.append(exc)
                            call_task.cancel()
                            break

        hb_task = asyncio.create_task(_heartbeat())
        try:
            try:
                result = await call_task
            except asyncio.CancelledError:
                if heartbeat_error:
                    raise heartbeat_error[0]
                raise
        finally:
            stop_event.set()
            await hb_task

        if heartbeat_error:
            raise heartbeat_error[0]

        return result

    def _verify_and_delete_ecg_cross_process_lease_uncommitted(
        self, cycle_id: str, lease_owner_id: str
    ) -> None:
        """
        Fencing check before final atomic persistence of Vision ECG report:
        verifies and deletes `lock_ecg_{cycle_id}` in the uncommitted transaction matching `lease_owner_id`.
        If rowcount != 1, the lease expired and was lost or superseded; raises ConsiliumConcurrencyConflictError
        to prevent a stale worker from overwriting or duplicating a newer owner's result.
        """
        lock_id = self._ecg_lock_report_id(cycle_id)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
        )
        res = self.db.execute(stmt)
        if res.rowcount != 1:
            raise ConsiliumConcurrencyConflictError(
                f"Cannot commit Vision ECG for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner."
            )

    def _release_ecg_cross_process_lease_safe(
        self, cycle_id: str, lease_owner_id: str
    ) -> None:
        try:
            lock_id = self._ecg_lock_report_id(cycle_id)
            stmt = (
                delete(ModelReport)
                .where(ModelReport.report_id == lock_id)
                .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            )
            with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as safe_session:
                safe_session.execute(stmt)
                safe_session.commit()
        except Exception:
            pass

    def _list_ecg_reports_fresh(self, cycle_id: str) -> List[ModelReport]:
        return (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == PREPARATORY_ECG_REPORT_TYPE,
                ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
            )
            .order_by(ModelReport.version.desc(), ModelReport.created_at.desc())
            .populate_existing()
            .all()
        )

    def _check_idempotency_key_history_for_cycle(
        self,
        *,
        cycle_id: str,
        idempotency_key: Optional[str],
        image_hash: str,
        reports: Optional[List[ModelReport]] = None,
    ) -> None:
        if not idempotency_key:
            return
        ecg_reports = reports if reports is not None else self._list_ecg_reports_fresh(cycle_id)
        for rep in ecg_reports:
            if not isinstance(rep.content, dict):
                continue
            rep_key = rep.content.get("idempotency_key")
            if rep_key and rep_key == idempotency_key:
                rep_hash = rep.content.get("image_hash")
                if rep_hash and rep_hash != image_hash:
                    raise EcgIdempotencyKeyConflictError(
                        f"Idempotency-Key '{idempotency_key}' was already used for cycle '{cycle_id}' "
                        "with a different ECG image_hash.",
                        cycle_id=cycle_id,
                        idempotency_key=idempotency_key,
                        expected_image_hash=str(rep_hash),
                        actual_image_hash=image_hash,
                    )

    def find_ecg_report_for_cycle(
        self,
        cycle_id: str,
        *,
        image_hash: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Optional[ModelReport]:
        """
        Finds a committed `preparatory_vision_ecg` report for `cycle_id`.
        - If `image_hash` or `idempotency_key` is specified, strictly matches that specific document/operation
          (never returning a different ECG document's report!).
        - If neither is specified, returns the latest version.
        """
        clean_hash = image_hash.strip().lower() if image_hash and image_hash.strip() else None
        clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        reports = self._list_ecg_reports_fresh(cycle_id)
        if not reports:
            return None

        if clean_hash is None and clean_idem is None:
            return reports[0]

        for rep in reports:
            content = rep.content or {}
            rep_hash = str(content.get("image_hash") or "").strip().lower()
            rep_idem = str(content.get("idempotency_key") or "").strip()
            if clean_hash and clean_idem:
                if rep_hash == clean_hash and (not rep_idem or rep_idem == clean_idem):
                    return rep
            elif clean_hash:
                if rep_hash == clean_hash:
                    return rep
            elif clean_idem:
                if rep_idem == clean_idem:
                    return rep
        return None

    def _list_telemetry_ecg_attempts_fresh(self, cycle_id: str) -> List[ModelReport]:
        """Lists persistent non-medical telemetry ECG AI-analysis attempt rows for `cycle_id`."""
        return (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == TELEMETRY_ECG_ATTEMPT_REPORT_TYPE,
                ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
            )
            .order_by(ModelReport.version.desc())
            .populate_existing()
            .all()
        )

    def get_telemetry_ecg_attempt_quota(
        self,
        cycle_id: str,
        *,
        max_attempts: int = TELEMETRY_ECG_MAX_ATTEMPTS,
    ) -> Dict[str, int]:
        """
        Returns authoritative cycle-scoped telemetry ECG AI-analysis attempt counts.
        Counts persistent attempt reservations (genuine ECGs, rejected unrelated images,
        and post-dispatch invalid model outputs), and falls back to existing accepted
        `preparatory_vision_ecg` rows for backward compatibility with pre-existing cycles.
        """
        attempt_rows = self._list_telemetry_ecg_attempts_fresh(cycle_id)
        ecg_reports = self._list_ecg_reports_fresh(cycle_id)
        max_attempt_version = max((r.version for r in attempt_rows), default=0)
        attempts_used = max(max_attempt_version, len(attempt_rows), len(ecg_reports))
        return {
            "attempts_used": attempts_used,
            "attempts_max": max_attempts,
            "attempts_remaining": max(0, max_attempts - attempts_used),
            "accepted_count": len(ecg_reports),
        }

    def _reserve_telemetry_ecg_attempt_atomic(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        image_hash: str,
        idempotency_key: Optional[str],
        max_attempts: int,
        accepted_reports_count: int,
    ) -> int:
        """
        Atomically reserves 1 telemetry ECG AI-analysis attempt slot (version 1..max_attempts)
        in SQLite BEFORE invoking Gemini. Uses the existing `model_reports` table and its
        `UNIQUE(cycle_id, report_type, privacy_level, version)` constraint (zero DB migrations).
        Committed before network I/O so accepted ECGs, rejected unrelated images, and invalid
        model outputs after AI dispatch all permanently consume the reserved attempt.
        """
        for _ in range(max_attempts + 1):
            attempt_rows = self._list_telemetry_ecg_attempts_fresh(cycle_id)
            max_attempt_version = max((r.version for r in attempt_rows), default=0)
            current_used = max(max_attempt_version, len(attempt_rows), accepted_reports_count)
            if current_used >= max_attempts:
                raise EcgUploadLimitExceededError(
                    f"Maximum of {max_attempts} ECG AI analysis attempts reached for this telemetry intake stage "
                    f"({current_used}/{max_attempts} used). Existing accepted ECG records remain available, "
                    "and you may continue telemetry without uploading another ECG.",
                    cycle_id=cycle_id,
                    max_photos=max_attempts,
                    accepted_count=accepted_reports_count,
                    attempts_used=current_used,
                )

            next_attempt = current_used + 1
            now_dt = self._now_utc()
            deterministic_suffix = hashlib.sha256(
                f"{cycle_id}:{next_attempt}".encode("utf-8")
            ).hexdigest()[:24]
            attempt_report = ModelReport(
                report_id=f"ecg_att_{deterministic_suffix}",
                cycle_id=cycle_id,
                sprint_id=None,
                session_id=None,
                model="aegis-telemetry-ecg-quota",
                report_type=TELEMETRY_ECG_ATTEMPT_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY.value,
                version=next_attempt,
                content={
                    "attempt_number": next_attempt,
                    "cycle_id": cycle_id,
                    "patient_id": patient_id,
                    "image_hash": image_hash,
                    "idempotency_key": idempotency_key,
                    "reserved_at_utc": now_dt.isoformat(),
                },
                created_at=now_dt,
            )
            try:
                self.db.add(attempt_report)
                self.db.commit()
                return next_attempt
            except IntegrityError:
                self.db.rollback()
                continue

        # Exhausted retries due to concurrent reservations filling all slots
        quota = self.get_telemetry_ecg_attempt_quota(cycle_id, max_attempts=max_attempts)
        raise EcgUploadLimitExceededError(
            f"Maximum of {max_attempts} ECG AI analysis attempts reached for this telemetry intake stage "
            f"({quota['attempts_used']}/{max_attempts} used). Existing accepted ECG records remain available, "
            "and you may continue telemetry without uploading another ECG.",
            cycle_id=cycle_id,
            max_photos=max_attempts,
            accepted_count=quota["accepted_count"],
            attempts_used=quota["attempts_used"],
        )

    def build_client_response_from_report(
        self,
        report: ModelReport,
        *,
        patient_id: Optional[str] = None,
        primary_concluded: Optional[bool] = None,
        idempotent_replay: bool = False,
        is_in_flight: bool = False,
        override_idempotency_key: Optional[str] = None,
        attempts_used: Optional[int] = None,
        attempts_max: Optional[int] = None,
    ) -> EcgVisionIntakeClientResponse:
        content = report.content or {}
        now_iso = self._now_utc().isoformat()
        created_at_iso = (
            report.created_at.replace(tzinfo=timezone.utc).isoformat()
            if report.created_at and report.created_at.tzinfo is None
            else (
                report.created_at.astimezone(timezone.utc).isoformat()
                if report.created_at
                else now_iso
            )
        )
        resolved_primary = (
            primary_concluded
            if primary_concluded is not None
            else self.primary_service.is_primary_consilium_completed(report.cycle_id)
        )
        resolved_patient_id = patient_id
        if resolved_patient_id is None:
            cyc = self.cycle_repo.get(report.cycle_id)
            resolved_patient_id = cyc.patient_id if cyc is not None else None

        stored_hash = content.get("image_hash")
        stored_idem = content.get("idempotency_key") or override_idempotency_key

        attempts_remaining = (
            max(0, attempts_max - attempts_used)
            if attempts_max is not None and attempts_used is not None
            else None
        )

        return EcgVisionIntakeClientResponse(
            cycle_id=report.cycle_id,
            patient_id=resolved_patient_id,
            report_id=report.report_id,
            status="processed",
            intake_version=report.version,
            recording_type=str(content.get("recording_type", "unknown")),
            recording_quality=str(content.get("recording_quality", "moderate")),
            created_at_utc=created_at_iso,
            image_hash=str(stored_hash) if stored_hash else None,
            idempotency_key=str(stored_idem) if stored_idem else None,
            idempotent_replay=idempotent_replay,
            is_in_flight=is_in_flight,
            primary_consilium_concluded=resolved_primary,
            telemetry_ecg_attempts_used=attempts_used,
            telemetry_ecg_attempts_max=attempts_max,
            telemetry_ecg_attempts_remaining=attempts_remaining,
        )

    async def validate_and_read_image_file(self, file: UploadFile) -> Tuple[str, bytes]:
        """
        Validates file presence, size limits, and authoritative magic bytes.
        Returns (mime_type, raw_bytes).
        """
        if not file or not file.filename:
            raise EcgVisionValidationError("No file uploaded or file has empty filename.")

        try:
            content = await file.read()
        except Exception as exc:
            raise EcgVisionValidationError(f"Failed to read uploaded file '{file.filename}': {exc}") from exc

        if not content:
            raise EcgVisionValidationError(f"File '{file.filename}' is empty (0 bytes).")

        if len(content) > MAX_ECG_IMAGE_BYTES:
            max_mb = MAX_ECG_IMAGE_BYTES // (1024 * 1024)
            raise EcgVisionValidationError(
                f"File '{file.filename}' exceeds maximum allowed size of {max_mb} MB "
                f"({len(content)} bytes)."
            )

        detected_mime = detect_image_mime_type_from_bytes(content)
        if not detected_mime:
            raise EcgVisionValidationError(
                f"File '{file.filename}' is not a supported valid image format. "
                "Supported formats are JPEG, PNG, WEBP, and HEIC/HEIF with authentic magic bytes."
            )

        return detected_mime, content

    async def process_ecg_image(
        self,
        cycle_id: str,
        file: UploadFile,
        record_date_override: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        max_uploads_for_stage: Optional[int] = None,
    ) -> EcgVisionIntakeClientResponse:
        """
        Executes end-to-end server-side ECG vision intake with cross-process SQLite lease:
        1. Validates medical cycle existence.
        2. Validates optional Idempotency-Key and image file format, size, and magic bytes.
        3. Enforces idempotency via image SHA-256 hash and optional Idempotency-Key.
        4. Acquires cross-process SQLite lease `lock_ecg_{cycle_id}` BEFORE invoking Gemini Vision
           (raising EcgVisionInFlightError -> HTTP 409 `ecg_in_flight` on concurrent requests).
        5. Invokes Gemini Vision outside SQLite write transactions with background lease heartbeat.
        6. Verifies & deletes the lease in the final uncommitted transaction (fencing guard) and
           persists `preparatory_vision_ecg` report atomically.
        """
        cycle = self.cycle_repo.get_fresh(cycle_id)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        clean_idempotency_key = self._normalize_idempotency_key(
            idempotency_key,
            cycle_id=cycle_id,
        )

        # 1. Validate and read image
        mime_type, raw_bytes = await self.validate_and_read_image_file(file)
        image_hash = hashlib.sha256(raw_bytes).hexdigest()

        gate_lock = self._get_intake_lock(cycle_id)
        async with gate_lock:
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.rollback()
                self.db.expire_all()

            primary_concluded = self.primary_service.is_primary_consilium_completed(cycle_id)
            existing_reports = self._list_ecg_reports_fresh(cycle_id)

            # 2a. Check if client reused an Idempotency-Key with a different ECG image on this cycle
            self._check_idempotency_key_history_for_cycle(
                cycle_id=cycle_id,
                idempotency_key=clean_idempotency_key,
                image_hash=image_hash,
                reports=existing_reports,
            )

            # 2b. Check for idempotent re-upload of identical ECG image (never consumes a new attempt)
            for report in existing_reports:
                report_content = report.content or {}
                if report_content.get("image_hash") == image_hash:
                    logger.info(
                        "Idempotent ECG upload detected for cycle '%s' (version %d, hash %.10s).",
                        cycle_id,
                        report.version,
                        image_hash,
                    )
                    quota = (
                        self.get_telemetry_ecg_attempt_quota(cycle_id, max_attempts=max_uploads_for_stage)
                        if max_uploads_for_stage is not None
                        else None
                    )
                    return self.build_client_response_from_report(
                        report,
                        patient_id=cycle.patient_id,
                        primary_concluded=primary_concluded,
                        idempotent_replay=True,
                        override_idempotency_key=clean_idempotency_key,
                        attempts_used=quota["attempts_used"] if quota else None,
                        attempts_max=quota["attempts_max"] if quota else None,
                    )

            # 2c. Enforce stage-scoped 3-attempt limit BEFORE lease / Gemini (idempotent replays handled in 2b above)
            if max_uploads_for_stage is not None:
                pre_quota = self.get_telemetry_ecg_attempt_quota(
                    cycle_id,
                    max_attempts=max_uploads_for_stage,
                )
                if pre_quota["attempts_used"] >= max_uploads_for_stage:
                    raise EcgUploadLimitExceededError(
                        f"Maximum of {max_uploads_for_stage} ECG AI analysis attempts reached for this telemetry intake stage "
                        f"({pre_quota['attempts_used']}/{max_uploads_for_stage} used). Existing accepted ECG records remain available, "
                        "and you may continue telemetry without uploading another ECG.",
                        cycle_id=cycle_id,
                        max_photos=max_uploads_for_stage,
                        accepted_count=pre_quota["accepted_count"],
                        attempts_used=pre_quota["attempts_used"],
                    )

            base_version = max((r.version for r in existing_reports), default=0)
            target_version = base_version + 1

            # 3. Acquire cross-process SQLite lease BEFORE calling Gemini Vision
            lease_owner_id = self._acquire_ecg_cross_process_lease(
                cycle_id=cycle_id,
                patient_id=cycle.patient_id,
                image_hash=image_hash,
                target_version=target_version,
                idempotency_key=clean_idempotency_key,
            )

            # Double-check after lease acquisition in case a prior owner committed right before lease check
            post_lock_reports = self._list_ecg_reports_fresh(cycle_id)
            try:
                self._check_idempotency_key_history_for_cycle(
                    cycle_id=cycle_id,
                    idempotency_key=clean_idempotency_key,
                    image_hash=image_hash,
                    reports=post_lock_reports,
                )
            except Exception:
                self._release_ecg_cross_process_lease_safe(cycle_id, lease_owner_id)
                raise

            for report in post_lock_reports:
                report_content = report.content or {}
                if report_content.get("image_hash") == image_hash:
                    self._release_ecg_cross_process_lease_safe(cycle_id, lease_owner_id)
                    quota = (
                        self.get_telemetry_ecg_attempt_quota(cycle_id, max_attempts=max_uploads_for_stage)
                        if max_uploads_for_stage is not None
                        else None
                    )
                    return self.build_client_response_from_report(
                        report,
                        patient_id=cycle.patient_id,
                        primary_concluded=primary_concluded,
                        idempotent_replay=True,
                        override_idempotency_key=clean_idempotency_key,
                        attempts_used=quota["attempts_used"] if quota else None,
                        attempts_max=quota["attempts_max"] if quota else None,
                    )

            reserved_attempt_number: Optional[int] = None
            if max_uploads_for_stage is not None:
                try:
                    reserved_attempt_number = self._reserve_telemetry_ecg_attempt_atomic(
                        cycle_id=cycle_id,
                        patient_id=cycle.patient_id,
                        image_hash=image_hash,
                        idempotency_key=clean_idempotency_key,
                        max_attempts=max_uploads_for_stage,
                        accepted_reports_count=len(post_lock_reports),
                    )
                except Exception:
                    self._release_ecg_cross_process_lease_safe(cycle_id, lease_owner_id)
                    raise

            post_base_version = max((r.version for r in post_lock_reports), default=0)
            if post_base_version != base_version:
                base_version = post_base_version
                target_version = base_version + 1

            # Close any read transaction before network I/O
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.rollback()

        # 4. Multimodal Gemini Vision call OUTSIDE in-process lock and OUTSIDE SQLite transactions
        try:
            inline_images = [{
                "mime_type": mime_type,
                "data_base64": base64.b64encode(raw_bytes).decode("ascii"),
            }]
            system_instruction, user_prompt = build_vision_ecg_prompt_parts()
            with audit_scope(
                patient_id=cycle.patient_id or "unassigned_patient",
                cycle_id=cycle_id,
                stage="preparatory_vision_ecg",
                prompt_builder="consilium_prompts.build_vision_ecg_prompt_parts",
                multimodal_refs=[
                    {
                        "source_reference": f"preparatory_vision_ecg:sha256:{image_hash}",
                        "original_recoverable": False,
                        "recovery_limitation": (
                            "ECG image SHA-256 hash, MIME type, and byte size are recorded; "
                            "original raw ECG image bytes are not separately persisted in SQLite after intake."
                        ),
                    }
                ],
                audit_service=getattr(self.gateway, "audit_service", None),
            ) as ecg_audit_ctx:
                parsed_output: VisionEcgModelOutput = await self._execute_ecg_with_lease_renewal(
                    cycle_id=cycle_id,
                    lease_owner_id=lease_owner_id,
                    coro_factory=lambda: self.gateway.generate_structured(
                        system_instruction=system_instruction,
                        prompt=user_prompt,
                        response_schema=VisionEcgModelOutput,
                        model=GeminiModelRole.VISION,
                        clinical_task=GeminiClinicalTask.ECG_VISION,
                        inline_images=inline_images,
                    ),
                )
                ecg_audit_call_id = (
                    ecg_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
                )
                ecg_audit_svc = ecg_audit_ctx.audit_service or getattr(self.gateway, "audit_service", None)

            # Reject unrelated non-ECG images before persisting any preparatory_vision_ecg report
            # (the reserved AI-analysis attempt remains permanently consumed)
            if not parsed_output.is_ecg_image:
                raise EcgUnrelatedImageError(
                    "The uploaded image does not appear to contain an electrocardiogram (ECG) recording. "
                    "Please upload a valid ECG tracing image.",
                    cycle_id=cycle_id,
                    attempts_used=reserved_attempt_number,
                    attempts_max=max_uploads_for_stage,
                )
        except Exception:
            self._release_ecg_cross_process_lease_safe(cycle_id, lease_owner_id)
            raise

        # 5. Atomic DB commit with uncommitted lease fencing verification
        async with gate_lock:
            now_dt = self._now_utc()
            now_iso = now_dt.isoformat()
            primary_concluded = self.primary_service.is_primary_consilium_completed(cycle_id)

            resolved_record_date = (
                record_date_override.strip()
                if record_date_override and record_date_override.strip()
                else now_iso[:10]
            )

            ecg_payload: Dict[str, Any] = {
                "agent_role": AegisAgentRole.VISION_ECG.value,
                "ecg_summary": parsed_output.ecg_summary,
                "recording_type": parsed_output.recording_type,
                "recording_quality": parsed_output.recording_quality,
                "lead_name": parsed_output.lead_name,
                "heart_rate_bpm": parsed_output.heart_rate_bpm,
                "rhythm_type": parsed_output.rhythm_type,
                "rhythm_regularity": parsed_output.rhythm_regularity,
                "intervals": {
                    "pr_interval_ms": parsed_output.pr_interval_ms,
                    "qrs_duration_ms": parsed_output.qrs_duration_ms,
                    "qt_interval_ms": parsed_output.qt_interval_ms,
                    "qtc_interval_ms": parsed_output.qtc_interval_ms,
                },
                "electrical_axis": parsed_output.electrical_axis,
                "st_segment_findings": parsed_output.st_segment_findings,
                "t_wave_findings": parsed_output.t_wave_findings,
                "limitations": parsed_output.limitations,
                "uncertainties": parsed_output.uncertainties,
                "potential_urgent_warning": parsed_output.potential_urgent_warning,
                "raw_unresolved_metrics": parsed_output.raw_unresolved_metrics,
                "record_date": resolved_record_date,
                "image_hash": image_hash,
                "lease_owner_id": lease_owner_id,
                "ingested_at": now_iso,
            }
            if ecg_audit_call_id:
                ecg_payload["audit_call_id"] = ecg_audit_call_id
            if clean_idempotency_key:
                ecg_payload["idempotency_key"] = clean_idempotency_key

            try:
                self._verify_and_delete_ecg_cross_process_lease_uncommitted(
                    cycle_id, lease_owner_id
                )
                with audit_scope(
                    patient_id=cycle.patient_id or "unassigned_patient",
                    cycle_id=cycle_id,
                    stage="preparatory_vision_ecg",
                    audit_service=ecg_audit_svc,
                ):
                    new_report = self.report_repo.create_next_version(
                        cycle_id=cycle_id,
                        model=resolve_gateway_report_model(
                            self.gateway,
                            GeminiModelRole.VISION,
                            GeminiClinicalTask.ECG_VISION,
                        ),
                        report_type=PREPARATORY_ECG_REPORT_TYPE,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                        content=ecg_payload,
                        created_at=now_dt,
                        commit=False,
                    )
                self.db.commit()
            except Exception:
                self.db.rollback()
                self._release_ecg_cross_process_lease_safe(cycle_id, lease_owner_id)
                raise

            return self.build_client_response_from_report(
                new_report,
                patient_id=cycle.patient_id,
                primary_concluded=primary_concluded,
                idempotent_replay=False,
                attempts_used=reserved_attempt_number,
                attempts_max=max_uploads_for_stage,
            )
