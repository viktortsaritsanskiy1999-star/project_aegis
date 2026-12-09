import asyncio
import base64
import contextvars
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import threading
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid
import weakref
from fastapi import UploadFile
from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import (
    ModelReportRepository,
    ReportVersionConflictError,
)
from app.schemas.consilium import (
    AegisAgentRole,
    LabDocumentStatusSummary,
    LabEventType,
    LabLedgerStateResponse,
    LabMarkerMutationItem,
    LabReferenceRange,
    LabVisionIntakeClientResponse,
    VisionOcrDocumentMetadata,
    VisionOcrMarkerItem,
    VisionOcrModelOutput,
    VisionOcrPageExtraction,
    VisionOcrReconciliationOutput,
    VisionOcrStudyLinkage,
    normalize_lab_date,
)
from app.schemas.lab_scheduling import (
    LabDocumentRecord,
    LabDocumentStatus,
    LabRevisionPendingTask,
)
from app.schemas.privacy import PrivacyLevel
from app.services.audit_trail_service import audit_scope
from app.services.consilium_prompts import (
    build_lab_vision_ocr_page_prompt,
    build_lab_vision_ocr_page_prompt_parts,
    build_lab_vision_ocr_prompt,
    build_lab_vision_ocr_reconciliation_prompt,
    build_lab_vision_ocr_reconciliation_prompt_parts,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiGatewayError,
    GeminiModelRole,
    resolve_gateway_report_model,
)
from app.services.lab_revision_consilium_service import (
    LABORATORY_LEDGER_REPORT_TYPE,
    LAB_REVISION_EXECUTION_LOG_REPORT_TYPE,
    LabRevisionConsiliumService,
    PREPARATORY_OCR_REPORT_TYPE,
)
from app.services.pdf_extraction_service import (
    LabVisionValidationError,
    PdfExtractionService,
    PreparedDocumentPage,
    detect_document_mime_type_from_bytes,
)
from app.services.primary_consilium_service import (
    ConsiliumConcurrencyConflictError,
    ConsiliumCycleNotFoundError,
    ConsiliumError,
    ConsiliumIdempotencyKeyConflictError,
)

logger = logging.getLogger("aegis.lab_vision_ocr")

MAX_SINGLE_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
MAX_TOTAL_IMAGES_BYTES = 30 * 1024 * 1024  # 30 MB
MAX_IMAGE_COUNT = 15

LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE = "lab_ocr_in_flight_lock"
LAB_OCR_LOCK_TTL_SECONDS = 180
LAB_OCR_LOCK_HEARTBEAT_SECONDS = 2.0
LAB_OCR_RETRY_AFTER_SECONDS = 3

LAB_DOCUMENT_REPORT_TYPE = "lab_document_record"
LAB_REVISION_PENDING_TASK_REPORT_TYPE = "lab_revision_pending_task"
BACKGROUND_LAB_REVISION_COOLDOWN_HOURS: int = 72
LAB_REVISION_DEBOUNCE_MINUTES: int = 15


_GLOBAL_INTAKE_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)
_INTAKE_LOCKS_META_LOCK = threading.Lock()

_STAGE1_PAGE_CACHE_VAR: contextvars.ContextVar[Optional[Dict[str, VisionOcrPageExtraction]]] = (
    contextvars.ContextVar("_stage1_page_cache", default=None)
)


class LabOcrInFlightError(ConsiliumConcurrencyConflictError):
    """
    Raised when a Laboratory Vision OCR operation is already in-flight for the target medical cycle
    and logical operation signature / idempotency key.
    Maps to HTTP 409 Conflict with machine-readable code `lab_ocr_in_flight`.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        operation_id: Optional[str] = None,
        in_flight_operation_id: Optional[str] = None,
        document_fingerprint: Optional[str] = None,
        in_flight_document_fingerprint: Optional[str] = None,
        operation_signature: Optional[str] = None,
        in_flight_operation_signature: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        in_flight_idempotency_key: Optional[str] = None,
        target_version: Optional[int] = None,
        expires_at_utc: Optional[str] = None,
        retry_after_seconds: int = LAB_OCR_RETRY_AFTER_SECONDS,
    ) -> None:
        super().__init__(message)
        self.code = "lab_ocr_in_flight"
        self.cycle_id = cycle_id
        self.patient_id = patient_id
        self.operation_id = operation_id
        self.in_flight_operation_id = in_flight_operation_id
        self.document_fingerprint = document_fingerprint
        self.in_flight_document_fingerprint = in_flight_document_fingerprint
        self.operation_signature = operation_signature
        self.in_flight_operation_signature = in_flight_operation_signature
        self.same_document = bool(
            document_fingerprint
            and in_flight_document_fingerprint
            and document_fingerprint == in_flight_document_fingerprint
        )
        self.same_payload = bool(
            (
                operation_signature
                and in_flight_operation_signature
                and operation_signature == in_flight_operation_signature
            )
            or self.same_document
        )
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
            "operation_id": self.operation_id,
            "in_flight_operation_id": self.in_flight_operation_id,
            "document_fingerprint": self.document_fingerprint,
            "in_flight_document_fingerprint": self.in_flight_document_fingerprint,
            "operation_signature": self.operation_signature,
            "in_flight_operation_signature": self.in_flight_operation_signature,
            "idempotency_key": self.idempotency_key,
            "in_flight_idempotency_key": self.in_flight_idempotency_key,
            "same_document": self.same_document,
            "same_payload": self.same_payload,
            "same_idempotency_key": self.same_idempotency_key,
            "target_version": self.target_version,
            "expires_at_utc": self.expires_at_utc,
            "retry_after_seconds": self.retry_after_seconds,
        }


class LabOcrIdempotencyKeyConflictError(ConsiliumIdempotencyKeyConflictError):
    """
    Raised when a client supplies an invalid Idempotency-Key or reuses an Idempotency-Key
    with a different laboratory document payload or different operation semantics
    (is_correction / sample_date) on the same cycle.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        idempotency_key: str,
        code: str = "idempotency_key_payload_mismatch",
        expected_document_fingerprint: Optional[str] = None,
        actual_document_fingerprint: Optional[str] = None,
        expected_operation_signature: Optional[str] = None,
        actual_operation_signature: Optional[str] = None,
    ) -> None:
        super().__init__(
            message,
            cycle_id=cycle_id,
            idempotency_key=idempotency_key,
            code=code,
            expected_payload_hash=expected_operation_signature or expected_document_fingerprint,
            actual_payload_hash=actual_operation_signature or actual_document_fingerprint,
        )
        self.expected_document_fingerprint = expected_document_fingerprint
        self.actual_document_fingerprint = actual_document_fingerprint
        self.expected_operation_signature = expected_operation_signature
        self.actual_operation_signature = actual_operation_signature

    def to_conflict_detail(self) -> Dict[str, Any]:
        detail = super().to_conflict_detail()
        detail["expected_document_fingerprint"] = self.expected_document_fingerprint
        detail["actual_document_fingerprint"] = self.actual_document_fingerprint
        detail["expected_operation_signature"] = self.expected_operation_signature
        detail["actual_operation_signature"] = self.actual_operation_signature
        return detail


def detect_image_mime_type_from_bytes(data: bytes) -> Optional[str]:
    """
    Validates real image file content against authoritative magic byte signatures.
    Strictly rejects text files, shell scripts, executables, HTML, and forged extensions.
    """
    if len(data) < 12:
        return None
    # JPEG: starts with FF D8 FF
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    # PNG: starts with 89 50 4E 47 0D 0A 1A 0A
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    # WEBP: starts with RIFF and bytes 8..12 are WEBP
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    # HEIC / HEIF: offset 4 is 'ftyp'
    if data[4:8] == b"ftyp":
        major_brand = data[8:12].lower()
        if major_brand in (b"heic", b"heix", b"hevc", b"heim", b"heis", b"mif1", b"msf1"):
            return "image/heic"
    return None


class LabVisionOcrService:
    """
    Server-side orchestrator for Stage 4.1B & C2-D3.2 — Vision OCR Laboratory Intake:
    1. Validates multiple uploaded report pages (PDFs and/or images, magic bytes, resource limits).
    2. Enforces cross-process idempotency and single-flight execution via SQLite lease
       (`lab_ocr_in_flight_lock`), background heartbeat renewal, and uncommitted fencing delete.
    3. Preserves intentional corrections (`is_correction=True`) and `sample_date` overrides by
       binding logical operation identity (`operation_signature`) to both `document_fingerprint`
       and normalized operation parameters.
    4. Invokes Stage 1 Gemini 3.5 Flash-Lite and Stage 2 Gemini 3.8 Flash Reconciler outside
       SQLite write transactions.
    5. Supports multi-document batches (PDF + JPEG) and partial batch success without re-running
       OCR for already processed documents.
    6. Persists verified raw Vision OCR extraction (including `unconfirmed_markers`) as an
       encrypted `server_only` preparatory report (`preparatory_vision_ocr`) and synchronizes
       confirmed markers into the versioned `laboratory_ledger`.
    """

    _GLOBAL_INTAKE_LOCKS = _GLOBAL_INTAKE_LOCKS
    _INTAKE_META_LOCK = _INTAKE_LOCKS_META_LOCK

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        intake_lock_registry: Optional[Any] = None,
        ledger_lock_registry: Optional[Dict[str, Any]] = None,
        lease_ttl_seconds: int = LAB_OCR_LOCK_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = LAB_OCR_LOCK_HEARTBEAT_SECONDS,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self._intake_locks = intake_lock_registry
        self.lease_ttl_seconds = max(1, int(lease_ttl_seconds))
        self.lease_heartbeat_interval_seconds = max(
            0.001, float(lease_heartbeat_interval_seconds)
        )
        self.cycle_repo = MedicalCycleRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.lab_revision_service = LabRevisionConsiliumService(
            db=db,
            gateway=self.gateway,
            now_provider=self.now_provider,
            ledger_lock_registry=ledger_lock_registry,
        )

    def _get_intake_lock(self, cycle_id: str) -> asyncio.Lock:
        """
        Returns an asyncio.Lock for cycle_id isolated to the caller's running event loop.
        Never shares asyncio.Lock across distinct event loops or threads.
        """
        loop = asyncio.get_running_loop()
        with self._INTAKE_META_LOCK:
            registry = (
                self._intake_locks
                if self._intake_locks is not None
                else self._GLOBAL_INTAKE_LOCKS
            )
            loop_locks = registry.get(loop)
            if loop_locks is None:
                loop_locks = {}
                registry[loop] = loop_locks
            lock = loop_locks.get(cycle_id)
            if lock is None:
                lock = asyncio.Lock()
                loop_locks[cycle_id] = lock
            return lock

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
    def _normalize_sample_date_override(sample_date_override: Optional[str]) -> Optional[str]:
        if not sample_date_override or not sample_date_override.strip():
            return None
        norm_d, is_valid = normalize_lab_date(sample_date_override)
        return norm_d if is_valid else sample_date_override.strip()

    @classmethod
    def compute_operation_signature(
        cls,
        document_fingerprint: str,
        *,
        is_correction: bool = False,
        sample_date_override: Optional[str] = None,
    ) -> str:
        norm_sample_date = cls._normalize_sample_date_override(sample_date_override)
        canonical = json.dumps(
            {
                "document_fingerprint": document_fingerprint,
                "is_correction": bool(is_correction),
                "sample_date_override": norm_sample_date,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def compute_operation_id(operation_signature: str) -> str:
        return f"lab_op_{operation_signature[:24]}"

    @staticmethod
    def _lab_ocr_lock_report_id(cycle_id: str, operation_signature: str) -> str:
        digest = hashlib.sha256(
            f"{cycle_id}:{operation_signature}".encode("utf-8")
        ).hexdigest()[:40]
        return f"lock_lab_ocr_{digest}"

    @staticmethod
    def _normalize_idempotency_key(
        idempotency_key: Optional[str],
        *,
        cycle_id: str,
    ) -> Optional[str]:
        if idempotency_key is None:
            return None
        if not isinstance(idempotency_key, str):
            raise LabOcrIdempotencyKeyConflictError(
                "Idempotency-Key must be a valid string.",
                cycle_id=cycle_id,
                idempotency_key=str(idempotency_key),
                code="invalid_idempotency_key",
            )
        cleaned = idempotency_key.strip()
        if not cleaned:
            raise LabOcrIdempotencyKeyConflictError(
                "Idempotency-Key header cannot be empty or whitespace-only when provided.",
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                code="invalid_idempotency_key",
            )
        if len(cleaned) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise LabOcrIdempotencyKeyConflictError(
                "Idempotency-Key header contains invalid characters or exceeds 128 characters.",
                cycle_id=cycle_id,
                idempotency_key=cleaned[:128],
                code="invalid_idempotency_key",
            )
        return cleaned

    # =========================================================================
    # CROSS-PROCESS SQLITE LEASE & FENCING
    # =========================================================================

    def _cleanup_or_validate_lock_row(self, lock_row: ModelReport) -> Optional[ModelReport]:
        now_dt = self._now_utc()
        content = lock_row.content if isinstance(lock_row.content, dict) else {}
        expires_raw = content.get("expires_at_utc")
        owner_id = content.get("lease_owner_id")
        expires_dt = self._parse_iso_utc(expires_raw)

        if expires_dt is not None and now_dt < expires_dt:
            return lock_row

        stmt = delete(ModelReport).where(ModelReport.report_id == lock_row.report_id)
        if owner_id is not None:
            stmt = stmt.where(ModelReport.content["lease_owner_id"].as_string() == str(owner_id))
        if expires_raw is not None:
            stmt = stmt.where(ModelReport.content["expires_at_utc"].as_string() == str(expires_raw))

        try:
            self.db.execute(stmt)
            self.db.commit()
        except Exception:
            self.db.rollback()

        current_row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_row.report_id)
            .populate_existing()
            .first()
        )
        if current_row is None:
            return None
        curr_content = current_row.content if isinstance(current_row.content, dict) else {}
        curr_exp_dt = self._parse_iso_utc(curr_content.get("expires_at_utc"))
        if curr_exp_dt is not None and now_dt < curr_exp_dt:
            return current_row
        return None

    def list_active_lab_ocr_in_flight_locks(self, cycle_id: str) -> List[ModelReport]:
        """Returns all non-expired cross-process Lab OCR execution lease rows for `cycle_id`."""
        rows = (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE,
            )
            .order_by(ModelReport.created_at.desc())
            .populate_existing()
            .all()
        )
        active: List[ModelReport] = []
        for r in rows:
            valid = self._cleanup_or_validate_lock_row(r)
            if valid is not None:
                active.append(valid)
        return active

    def get_active_lab_ocr_in_flight_lock(
        self,
        cycle_id: str,
        *,
        operation_signature: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        operation_id: Optional[str] = None,
        document_fingerprint: Optional[str] = None,
    ) -> Optional[ModelReport]:
        """
        Checks for an active cross-process Lab OCR execution lease row in `model_reports`.
        Automatically cleans up expired leases (> TTL without heartbeat renewal).
        """
        if operation_signature:
            lock_id = self._lab_ocr_lock_report_id(cycle_id, operation_signature)
            lock_row = (
                self.db.query(ModelReport)
                .filter(ModelReport.report_id == lock_id)
                .populate_existing()
                .first()
            )
            if lock_row is not None:
                valid = self._cleanup_or_validate_lock_row(lock_row)
                if valid is not None:
                    return valid

        active_locks = self.list_active_lab_ocr_in_flight_locks(cycle_id)
        if not active_locks:
            return None

        if not operation_signature and not idempotency_key and not operation_id and not document_fingerprint:
            return active_locks[0]

        for lk in active_locks:
            c = lk.content if isinstance(lk.content, dict) else {}
            if operation_signature and c.get("operation_signature") == operation_signature:
                return lk
            if idempotency_key and c.get("idempotency_key") == idempotency_key:
                return lk
            if operation_id and c.get("operation_id") == operation_id:
                return lk
            if document_fingerprint and c.get("document_fingerprint") == document_fingerprint:
                return lk
        return None

    def _raise_in_flight_from_lock(
        self,
        lock_row: ModelReport,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        operation_id: str,
        document_fingerprint: str,
        operation_signature: str,
        idempotency_key: Optional[str],
        target_version: int,
    ) -> None:
        lock_content = lock_row.content if isinstance(lock_row.content, dict) else {}
        in_flight_idem = lock_content.get("idempotency_key")
        in_flight_sig = lock_content.get("operation_signature")
        in_flight_fp = lock_content.get("document_fingerprint")
        in_flight_op_id = lock_content.get("operation_id")

        if (
            idempotency_key
            and in_flight_idem
            and idempotency_key == in_flight_idem
            and in_flight_sig
            and in_flight_sig != operation_signature
        ):
            raise LabOcrIdempotencyKeyConflictError(
                f"Idempotency-Key '{idempotency_key}' is currently in-flight for cycle '{cycle_id}' "
                "with a different laboratory document payload or operation semantics.",
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                expected_document_fingerprint=str(in_flight_fp) if in_flight_fp else None,
                actual_document_fingerprint=document_fingerprint,
                expected_operation_signature=str(in_flight_sig),
                actual_operation_signature=operation_signature,
            )

        raise LabOcrInFlightError(
            f"Laboratory Vision OCR operation is already in progress for cycle '{cycle_id}'.",
            cycle_id=cycle_id,
            patient_id=patient_id,
            operation_id=operation_id,
            in_flight_operation_id=str(in_flight_op_id) if in_flight_op_id else None,
            document_fingerprint=document_fingerprint,
            in_flight_document_fingerprint=str(in_flight_fp) if in_flight_fp else None,
            operation_signature=operation_signature,
            in_flight_operation_signature=str(in_flight_sig) if in_flight_sig else None,
            idempotency_key=idempotency_key,
            in_flight_idempotency_key=str(in_flight_idem) if in_flight_idem else None,
            target_version=(
                int(lock_content["target_version"])
                if lock_content.get("target_version") is not None
                else target_version
            ),
            expires_at_utc=lock_content.get("expires_at_utc"),
        )

    def _acquire_lab_ocr_cross_process_lease(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        operation_id: str,
        document_fingerprint: str,
        operation_signature: str,
        file_hashes: List[str],
        page_count: int,
        is_correction: bool,
        target_version: int,
        idempotency_key: Optional[str] = None,
    ) -> str:
        """
        Atomically acquires the cross-process SQLite lease for `(cycle_id, operation_signature)`.
        Stores strictly technical non-medical metadata (zero PHI, zero filenames, zero PDF/image content).
        """
        active_lock = self.get_active_lab_ocr_in_flight_lock(
            cycle_id,
            operation_signature=operation_signature,
            idempotency_key=idempotency_key,
        )
        if active_lock is not None:
            self._raise_in_flight_from_lock(
                active_lock,
                cycle_id=cycle_id,
                patient_id=patient_id,
                operation_id=operation_id,
                document_fingerprint=document_fingerprint,
                operation_signature=operation_signature,
                idempotency_key=idempotency_key,
                target_version=target_version,
            )

        now_dt = self._now_utc()
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(seconds=self.lease_ttl_seconds)).isoformat()
        lease_owner_id = f"lab_ocr_lease_{uuid.uuid4().hex}"
        lock_id = self._lab_ocr_lock_report_id(cycle_id, operation_signature)

        lock_content: Dict[str, Any] = {
            "lease_owner_id": lease_owner_id,
            "cycle_id": cycle_id,
            "operation_id": operation_id,
            "document_fingerprint": document_fingerprint,
            "operation_signature": operation_signature,
            "file_hashes": list(file_hashes),
            "page_count": int(page_count),
            "is_correction": bool(is_correction),
            "target_version": int(target_version),
            "acquired_at_utc": now_iso,
            "heartbeat_at_utc": now_iso,
            "expires_at_utc": expires_iso,
        }
        if idempotency_key:
            lock_content["idempotency_key"] = idempotency_key

        lock_version = max(1, int(operation_signature[:7], 16))
        lock_row = ModelReport(
            report_id=lock_id,
            cycle_id=cycle_id,
            model="aegis-lab-ocr-lease",
            report_type=LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE,
            version=lock_version,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content=lock_content,
            created_at=now_dt,
        )
        try:
            self.db.add(lock_row)
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            active_after = self.get_active_lab_ocr_in_flight_lock(
                cycle_id,
                operation_signature=operation_signature,
                idempotency_key=idempotency_key,
            )
            if active_after is not None:
                self._raise_in_flight_from_lock(
                    active_after,
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    operation_id=operation_id,
                    document_fingerprint=document_fingerprint,
                    operation_signature=operation_signature,
                    idempotency_key=idempotency_key,
                    target_version=target_version,
                )
            raise ConsiliumConcurrencyConflictError(
                f"Concurrent Lab Vision OCR lock acquisition conflict for cycle '{cycle_id}'."
            ) from exc
        except OperationalError as exc:
            self.db.rollback()
            try:
                active_after = self.get_active_lab_ocr_in_flight_lock(
                    cycle_id,
                    operation_signature=operation_signature,
                    idempotency_key=idempotency_key,
                )
            except OperationalError:
                active_after = None
            if active_after is not None:
                self._raise_in_flight_from_lock(
                    active_after,
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    operation_id=operation_id,
                    document_fingerprint=document_fingerprint,
                    operation_signature=operation_signature,
                    idempotency_key=idempotency_key,
                    target_version=target_version,
                )
            raise
        except Exception:
            self.db.rollback()
            raise

        # Post-insert verification in case another lock with the same Idempotency-Key was inserted concurrently
        if idempotency_key:
            for lk in self.list_active_lab_ocr_in_flight_locks(cycle_id):
                if lk.report_id == lock_id:
                    continue
                c = lk.content if isinstance(lk.content, dict) else {}
                if c.get("idempotency_key") == idempotency_key:
                    self._release_lab_ocr_cross_process_lease_safe(
                        cycle_id, operation_signature, lease_owner_id
                    )
                    self._raise_in_flight_from_lock(
                        lk,
                        cycle_id=cycle_id,
                        patient_id=patient_id,
                        operation_id=operation_id,
                        document_fingerprint=document_fingerprint,
                        operation_signature=operation_signature,
                        idempotency_key=idempotency_key,
                        target_version=target_version,
                    )

        return lease_owner_id

    async def _execute_ocr_with_lease_renewal(
        self,
        *,
        cycle_id: str,
        operation_signature: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        """
        Executes the Gemini Vision OCR pipeline while a background heartbeat task periodically
        renews `expires_at_utc` on the SQLite lease row. If the lease is lost or superseded,
        cancels the in-flight coroutine immediately.
        """
        lock_id = self._lab_ocr_lock_report_id(cycle_id, operation_signature)
        stop_event = asyncio.Event()
        heartbeat_error: List[Exception] = []
        call_task: asyncio.Task = asyncio.create_task(coro_factory())

        async def _heartbeat() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(
                        stop_event.wait(),
                        timeout=self.lease_heartbeat_interval_seconds,
                    )
                    break
                except asyncio.TimeoutError:
                    if stop_event.is_set() or call_task.done():
                        break
                    now_dt = self._now_utc()
                    new_expires_iso = (
                        now_dt + timedelta(seconds=self.lease_ttl_seconds)
                    ).isoformat()
                    try:
                        with Session(
                            bind=self.db.get_bind(),
                            autocommit=False,
                            autoflush=False,
                        ) as hb_session:
                            row = (
                                hb_session.query(ModelReport)
                                .filter(ModelReport.report_id == lock_id)
                                .populate_existing()
                                .first()
                            )
                            if row is None or not isinstance(row.content, dict):
                                raise ConsiliumConcurrencyConflictError(
                                    f"Lab Vision OCR execution lease '{lease_owner_id}' for cycle '{cycle_id}' "
                                    "was lost during active execution."
                                )
                            if row.content.get("lease_owner_id") != lease_owner_id:
                                raise ConsiliumConcurrencyConflictError(
                                    f"Lab Vision OCR execution lease '{lease_owner_id}' for cycle '{cycle_id}' "
                                    "was superseded by another owner."
                                )
                            updated_content = dict(row.content)
                            updated_content["expires_at_utc"] = new_expires_iso
                            updated_content["heartbeat_at_utc"] = now_dt.isoformat()
                            stmt = (
                                update(ModelReport)
                                .where(ModelReport.report_id == lock_id)
                                .where(
                                    ModelReport.content["lease_owner_id"].as_string()
                                    == lease_owner_id
                                )
                                .values(content=updated_content)
                            )
                            res = hb_session.execute(stmt)
                            hb_session.commit()
                            if res.rowcount != 1:
                                raise ConsiliumConcurrencyConflictError(
                                    f"Lab Vision OCR execution lease '{lease_owner_id}' for cycle '{cycle_id}' "
                                    "could not be renewed (lost ownership)."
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

    def _verify_and_delete_lab_ocr_cross_process_lease_uncommitted(
        self,
        cycle_id: str,
        operation_signature: str,
        lease_owner_id: str,
    ) -> None:
        """
        Fencing check before final atomic commit of `preparatory_vision_ocr` and `laboratory_ledger`:
        verifies and deletes the SQLite lease row in the uncommitted transaction matching `lease_owner_id`.
        If rowcount != 1, the lease expired and was lost or superseded; raises ConsiliumConcurrencyConflictError.
        """
        lock_id = self._lab_ocr_lock_report_id(cycle_id, operation_signature)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
        )
        res = self.db.execute(stmt)
        if res.rowcount != 1:
            raise ConsiliumConcurrencyConflictError(
                f"Cannot commit Lab Vision OCR for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner."
            )

    def _release_lab_ocr_cross_process_lease_safe(
        self,
        cycle_id: str,
        operation_signature: str,
        lease_owner_id: str,
    ) -> None:
        try:
            lock_id = self._lab_ocr_lock_report_id(cycle_id, operation_signature)
            stmt = (
                delete(ModelReport)
                .where(ModelReport.report_id == lock_id)
                .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
            )
            with Session(
                bind=self.db.get_bind(),
                autocommit=False,
                autoflush=False,
            ) as safe_session:
                safe_session.execute(stmt)
                safe_session.commit()
        except Exception:
            pass

    # =========================================================================
    # OPERATION RECOVERY & IDEMPOTENCY LOOKUP HELPERS
    # =========================================================================

    def _list_ocr_reports_fresh(self, cycle_id: str) -> List[ModelReport]:
        return (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == PREPARATORY_OCR_REPORT_TYPE,
                ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
            )
            .order_by(ModelReport.version.desc(), ModelReport.created_at.desc())
            .populate_existing()
            .all()
        )

    def _get_document_records_fresh(self, cycle_id: str) -> List[LabDocumentRecord]:
        reports = (
            self.db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == cycle_id,
                ModelReport.report_type == LAB_DOCUMENT_REPORT_TYPE,
                ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
            )
            .order_by(ModelReport.version.desc(), ModelReport.created_at.desc())
            .populate_existing()
            .all()
        )
        records: List[LabDocumentRecord] = []
        seen_ids: set[str] = set()
        for r in reports:
            if isinstance(r.content, dict):
                try:
                    rec = LabDocumentRecord.model_validate(r.content)
                    if rec.document_id not in seen_ids:
                        seen_ids.add(rec.document_id)
                        records.append(rec)
                except Exception:
                    pass
        return records

    def _check_idempotency_key_history_for_cycle(
        self,
        *,
        cycle_id: str,
        idempotency_key: Optional[str],
        document_fingerprint: str,
        operation_signature: str,
        reports: Optional[List[ModelReport]] = None,
    ) -> None:
        if not idempotency_key:
            return

        ocr_reports = reports if reports is not None else self._list_ocr_reports_fresh(cycle_id)
        for rep in ocr_reports:
            if not isinstance(rep.content, dict):
                continue
            rep_key = rep.content.get("idempotency_key")
            if rep_key and rep_key == idempotency_key:
                rep_sig = rep.content.get("operation_signature")
                rep_fp = rep.content.get("document_fingerprint")
                # Allow retrying a partial_success batch with the same document_fingerprint
                if rep.content.get("status") == "partial_success" and (
                    rep_sig == operation_signature or rep_fp == document_fingerprint
                ):
                    continue
                if rep_sig and rep_sig != operation_signature:
                    raise LabOcrIdempotencyKeyConflictError(
                        f"Idempotency-Key '{idempotency_key}' was already used for cycle '{cycle_id}' "
                        "with a different laboratory document payload or operation semantics.",
                        cycle_id=cycle_id,
                        idempotency_key=idempotency_key,
                        expected_document_fingerprint=str(rep_fp) if rep_fp else None,
                        actual_document_fingerprint=document_fingerprint,
                        expected_operation_signature=str(rep_sig),
                        actual_operation_signature=operation_signature,
                    )
                if not rep_sig and rep_fp and rep_fp != document_fingerprint:
                    raise LabOcrIdempotencyKeyConflictError(
                        f"Idempotency-Key '{idempotency_key}' was already used for cycle '{cycle_id}' "
                        "with a different laboratory document_fingerprint.",
                        cycle_id=cycle_id,
                        idempotency_key=idempotency_key,
                        expected_document_fingerprint=str(rep_fp),
                        actual_document_fingerprint=document_fingerprint,
                    )

        for lk in self.list_active_lab_ocr_in_flight_locks(cycle_id):
            c = lk.content if isinstance(lk.content, dict) else {}
            if c.get("idempotency_key") == idempotency_key:
                lk_sig = c.get("operation_signature")
                lk_fp = c.get("document_fingerprint")
                if lk_sig and lk_sig != operation_signature:
                    raise LabOcrIdempotencyKeyConflictError(
                        f"Idempotency-Key '{idempotency_key}' is currently in-flight for cycle '{cycle_id}' "
                        "with a different laboratory document payload or operation semantics.",
                        cycle_id=cycle_id,
                        idempotency_key=idempotency_key,
                        expected_document_fingerprint=str(lk_fp) if lk_fp else None,
                        actual_document_fingerprint=document_fingerprint,
                        expected_operation_signature=str(lk_sig),
                        actual_operation_signature=operation_signature,
                    )

    def _find_matching_completed_ocr_report(
        self,
        *,
        cycle_id: str,
        document_fingerprint: str,
        operation_signature: str,
        is_correction: bool,
        norm_sample_date: Optional[str],
        idempotency_key: Optional[str],
        reports: Optional[List[ModelReport]] = None,
    ) -> Optional[ModelReport]:
        ocr_reports = reports if reports is not None else self._list_ocr_reports_fresh(cycle_id)
        for rep in ocr_reports:
            content = rep.content if isinstance(rep.content, dict) else {}
            # Do not treat a partial_success report as a completed full-batch idempotent replay
            if content.get("status") == "partial_success":
                continue
            rep_sig = content.get("operation_signature")
            rep_idem = content.get("idempotency_key")
            rep_fp = content.get("document_fingerprint")
            rep_corr = bool(content.get("is_correction", False))
            rep_sdate = content.get("sample_date_override")

            if idempotency_key and rep_idem == idempotency_key:
                if not rep_sig or rep_sig == operation_signature:
                    return rep
            if rep_sig and rep_sig == operation_signature:
                return rep
            if (
                not rep_sig
                and not is_correction
                and not norm_sample_date
                and not rep_corr
                and not rep_sdate
                and rep_fp == document_fingerprint
            ):
                return rep
        return None

    def find_ocr_report_for_cycle(
        self,
        cycle_id: str,
        *,
        operation_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        document_fingerprint: Optional[str] = None,
        operation_signature: Optional[str] = None,
    ) -> Optional[ModelReport]:
        """
        Finds a committed `preparatory_vision_ocr` report for `cycle_id`.
        If filter parameters are provided, strictly matches that specific operation/document.
        If none are provided, returns the latest report.
        """
        clean_op_id = operation_id.strip() if operation_id and operation_id.strip() else None
        clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        clean_fp = (
            document_fingerprint.strip().lower()
            if document_fingerprint and document_fingerprint.strip()
            else None
        )
        clean_sig = (
            operation_signature.strip().lower()
            if operation_signature and operation_signature.strip()
            else None
        )

        reports = self._list_ocr_reports_fresh(cycle_id)
        if not reports:
            return None

        if not clean_op_id and not clean_idem and not clean_fp and not clean_sig:
            return reports[0]

        for rep in reports:
            c = rep.content if isinstance(rep.content, dict) else {}
            rep_op_id = str(c.get("operation_id") or "").strip()
            rep_idem = str(c.get("idempotency_key") or "").strip()
            rep_fp = str(c.get("document_fingerprint") or "").strip().lower()
            rep_sig = str(c.get("operation_signature") or "").strip().lower()
            rep_file_hashes = [str(h).strip().lower() for h in (c.get("file_hashes") or [])]

            if clean_op_id and rep_op_id != clean_op_id:
                continue
            if clean_idem and rep_idem != clean_idem:
                continue
            if clean_sig and rep_sig != clean_sig:
                continue
            if clean_fp and rep_fp != clean_fp and clean_fp not in rep_file_hashes:
                continue
            return rep
        return None

    def build_client_response_from_report(
        self,
        report: ModelReport,
        *,
        patient_id: Optional[str] = None,
        idempotent_replay: bool = False,
        is_in_flight: bool = False,
        override_idempotency_key: Optional[str] = None,
        documents_override: Optional[List[LabDocumentStatusSummary]] = None,
    ) -> LabVisionIntakeClientResponse:
        current_ledger_state = self.lab_revision_service.get_lab_ledger_state(
            report.cycle_id, commit=False
        )
        rep_content = report.content if isinstance(report.content, dict) else {}
        raw_doc_meta = rep_content.get("document_metadata") or {}
        doc_metadata = VisionOcrDocumentMetadata.model_validate(raw_doc_meta)

        raw_markers = rep_content.get("markers") or []
        if raw_markers:
            all_markers = [VisionOcrMarkerItem.model_validate(m) for m in raw_markers]
        else:
            conf = [
                VisionOcrMarkerItem.model_validate(m)
                for m in rep_content.get("confirmed_observations", [])
            ]
            unconf = [
                VisionOcrMarkerItem.model_validate(m)
                for m in rep_content.get("unconfirmed_markers", [])
            ]
            all_markers = conf + unconf

        confirmed_markers = [m for m in all_markers if not m.requires_user_verification]
        unconfirmed_markers = [m for m in all_markers if m.requires_user_verification]

        resolved_patient_id = patient_id
        if resolved_patient_id is None:
            cyc = self.cycle_repo.get(report.cycle_id)
            resolved_patient_id = cyc.patient_id if cyc is not None else None

        doc_fp = rep_content.get("document_fingerprint") or doc_metadata.document_fingerprint
        op_sig = rep_content.get("operation_signature")
        if not op_sig and doc_fp:
            op_sig = self.compute_operation_signature(
                str(doc_fp),
                is_correction=bool(rep_content.get("is_correction", False)),
                sample_date_override=rep_content.get("sample_date_override"),
            )
        op_id = rep_content.get("operation_id") or (
            self.compute_operation_id(str(op_sig)) if op_sig else None
        )
        stored_idem = rep_content.get("idempotency_key") or override_idempotency_key
        status_str = str(rep_content.get("status") or "processed")
        has_partial = bool(rep_content.get("has_partial_errors", False))

        if documents_override is not None:
            doc_summaries = documents_override
        else:
            raw_docs = rep_content.get("documents") or []
            doc_summaries = []
            for d in raw_docs:
                if isinstance(d, dict):
                    try:
                        doc_summaries.append(LabDocumentStatusSummary.model_validate(d))
                    except Exception:
                        pass

        processed_cnt = int(
            rep_content.get(
                "processed_documents_count",
                sum(1 for d in doc_summaries if not d.has_error) or 1,
            )
        )
        failed_cnt = int(
            rep_content.get(
                "failed_documents_count",
                sum(1 for d in doc_summaries if d.has_error),
            )
        )

        return LabVisionIntakeClientResponse(
            cycle_id=report.cycle_id,
            patient_id=resolved_patient_id,
            operation_id=str(op_id) if op_id else None,
            report_id=report.report_id,
            document_fingerprint=str(doc_fp) if doc_fp else None,
            operation_signature=str(op_sig) if op_sig else None,
            idempotency_key=str(stored_idem) if stored_idem else None,
            idempotent_replay=idempotent_replay,
            is_in_flight=is_in_flight,
            status=status_str,
            has_partial_errors=has_partial,
            processed_documents_count=processed_cnt,
            failed_documents_count=failed_cnt,
            ledger_version=current_ledger_state.ledger_version,
            extracted_count=len(all_markers),
            confirmed_count=len(confirmed_markers),
            requires_verification_count=len(unconfirmed_markers),
            document_metadata=doc_metadata,
            markers=all_markers,
            confirmed_markers=confirmed_markers,
            unconfirmed_markers=unconfirmed_markers,
            documents=doc_summaries,
            has_unreviewed_lab_changes=current_ledger_state.has_unreviewed_lab_changes,
        )

    def build_ocr_recovery_fields(
        self,
        cycle_id: str,
        *,
        operation_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        document_fingerprint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Builds operation-level recovery metadata (in-flight lease state, matched or latest OCR
        report, confirmed & unconfirmed markers, and per-document status summaries) for
        `GET /api/v1/client/labs/state` and `GET /api/v1/client/cascade/labs/scheduling-status`.
        """
        clean_op_id = operation_id.strip() if operation_id and operation_id.strip() else None
        clean_idem = idempotency_key.strip() if idempotency_key and idempotency_key.strip() else None
        clean_fp = (
            document_fingerprint.strip().lower()
            if document_fingerprint and document_fingerprint.strip()
            else None
        )
        has_filter = bool(clean_op_id or clean_idem or clean_fp)

        active_locks = self.list_active_lab_ocr_in_flight_locks(cycle_id)
        matched_lock = (
            self.get_active_lab_ocr_in_flight_lock(
                cycle_id,
                operation_id=clean_op_id,
                idempotency_key=clean_idem,
                document_fingerprint=clean_fp,
            )
            if has_filter
            else (active_locks[0] if active_locks else None)
        )
        primary_lock = matched_lock or (active_locks[0] if active_locks else None)
        lock_content = (
            primary_lock.content
            if (primary_lock is not None and isinstance(primary_lock.content, dict))
            else {}
        )
        is_in_flight = (matched_lock is not None) if has_filter else (len(active_locks) > 0)

        matched_report = self.find_ocr_report_for_cycle(
            cycle_id,
            operation_id=clean_op_id,
            idempotency_key=clean_idem,
            document_fingerprint=clean_fp,
        )

        doc_records = self._get_document_records_fresh(cycle_id)
        all_doc_summaries = [d.to_status_summary() for d in doc_records]

        result: Dict[str, Any] = {
            "is_lab_ocr_in_flight": is_in_flight,
            "in_flight_lab_ocr_operation_id": lock_content.get("operation_id") if is_in_flight else None,
            "in_flight_lab_ocr_document_fingerprint": lock_content.get("document_fingerprint") if is_in_flight else None,
            "in_flight_lab_ocr_idempotency_key": lock_content.get("idempotency_key") if is_in_flight else None,
            "lab_ocr_lease_expires_at_utc": lock_content.get("expires_at_utc") if is_in_flight else None,
            "latest_ocr_operation_id": None,
            "latest_ocr_report_id": None,
            "latest_ocr_document_fingerprint": None,
            "latest_ocr_operation_signature": None,
            "latest_ocr_idempotency_key": None,
            "latest_ocr_status": None,
            "latest_ocr_has_partial_errors": False,
            "latest_ocr_extracted_count": 0,
            "latest_ocr_confirmed_count": 0,
            "latest_ocr_requires_verification_count": 0,
            "latest_ocr_document_metadata": None,
            "latest_ocr_confirmed_markers": [],
            "latest_ocr_unconfirmed_markers": [],
            "latest_ocr_markers": [],
            "matched_ocr_operation_found": None,
            "documents": all_doc_summaries,
        }

        if matched_report is not None:
            rep_resp = self.build_client_response_from_report(matched_report)
            result["latest_ocr_operation_id"] = rep_resp.operation_id
            result["latest_ocr_report_id"] = rep_resp.report_id
            result["latest_ocr_document_fingerprint"] = rep_resp.document_fingerprint
            result["latest_ocr_operation_signature"] = rep_resp.operation_signature
            result["latest_ocr_idempotency_key"] = rep_resp.idempotency_key
            result["latest_ocr_status"] = rep_resp.status
            result["latest_ocr_has_partial_errors"] = rep_resp.has_partial_errors
            result["latest_ocr_extracted_count"] = rep_resp.extracted_count
            result["latest_ocr_confirmed_count"] = rep_resp.confirmed_count
            result["latest_ocr_requires_verification_count"] = rep_resp.requires_verification_count
            result["latest_ocr_document_metadata"] = rep_resp.document_metadata
            result["latest_ocr_confirmed_markers"] = rep_resp.confirmed_markers
            result["latest_ocr_unconfirmed_markers"] = rep_resp.unconfirmed_markers
            result["latest_ocr_markers"] = rep_resp.markers
            if has_filter:
                result["matched_ocr_operation_found"] = True
                if rep_resp.documents:
                    result["documents"] = rep_resp.documents
            elif not all_doc_summaries and rep_resp.documents:
                result["documents"] = rep_resp.documents
            return result

        # If no committed preparatory_vision_ocr report matched, check failed LabDocumentRecord or in-flight lease
        if has_filter:
            matching_docs: List[LabDocumentRecord] = []
            for d in doc_records:
                if clean_op_id and d.operation_id == clean_op_id:
                    matching_docs.append(d)
                elif clean_idem and d.idempotency_key == clean_idem:
                    matching_docs.append(d)
                elif clean_fp and (
                    (d.document_fingerprint or "").lower() == clean_fp
                    or d.file_sha256.lower() == clean_fp
                ):
                    matching_docs.append(d)

            if matching_docs:
                result["matched_ocr_operation_found"] = True
                result["documents"] = [d.to_status_summary() for d in matching_docs]
                first_d = matching_docs[0]
                result["latest_ocr_operation_id"] = first_d.operation_id
                result["latest_ocr_document_fingerprint"] = first_d.document_fingerprint or first_d.file_sha256
                result["latest_ocr_idempotency_key"] = first_d.idempotency_key
                if any(d.status == LabDocumentStatus.ERROR for d in matching_docs):
                    result["latest_ocr_status"] = "error"
                else:
                    result["latest_ocr_status"] = (
                        first_d.status.value
                        if isinstance(first_d.status, LabDocumentStatus)
                        else str(first_d.status)
                    )
            elif matched_lock is not None:
                result["matched_ocr_operation_found"] = False
                result["latest_ocr_status"] = "in_flight"
                result["latest_ocr_operation_id"] = lock_content.get("operation_id")
                result["latest_ocr_document_fingerprint"] = lock_content.get("document_fingerprint")
                result["latest_ocr_idempotency_key"] = lock_content.get("idempotency_key")
                result["documents"] = []
            else:
                result["matched_ocr_operation_found"] = False
                result["documents"] = []
        elif is_in_flight:
            result["latest_ocr_status"] = "in_flight"
            result["latest_ocr_operation_id"] = lock_content.get("operation_id")
            result["latest_ocr_document_fingerprint"] = lock_content.get("document_fingerprint")
            result["latest_ocr_idempotency_key"] = lock_content.get("idempotency_key")

        return result

    def enrich_ledger_state_with_ocr_recovery(
        self,
        ledger_state: LabLedgerStateResponse,
        *,
        operation_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        document_fingerprint: Optional[str] = None,
    ) -> LabLedgerStateResponse:
        recovery = self.build_ocr_recovery_fields(
            ledger_state.cycle_id,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            document_fingerprint=document_fingerprint,
        )
        for k, v in recovery.items():
            if hasattr(ledger_state, k):
                setattr(ledger_state, k, v)
        return ledger_state

    # =========================================================================
    # FILE VALIDATION & TWO-STAGE OCR PIPELINE
    # =========================================================================

    async def validate_and_read_image_files(
        self, files: List[UploadFile]
    ) -> List[Tuple[str, bytes]]:
        """
        Validates uploaded image files for count, individual size, cumulative size,
        and real image magic bytes. Never saves files to disk as executable content.
        """
        if not files:
            raise LabVisionValidationError("At least one laboratory report image page must be uploaded.")

        if len(files) > MAX_IMAGE_COUNT:
            raise LabVisionValidationError(
                f"Too many image pages uploaded ({len(files)}). Maximum allowed is {MAX_IMAGE_COUNT}."
            )

        validated_pages: List[Tuple[str, bytes]] = []
        total_bytes = 0

        for idx, file_obj in enumerate(files, start=1):
            filename = file_obj.filename or f"page_{idx}"
            data = await file_obj.read()

            if len(data) == 0:
                raise LabVisionValidationError(f"File '{filename}' is empty (0 bytes).")

            if len(data) > MAX_SINGLE_IMAGE_BYTES:
                raise LabVisionValidationError(
                    f"File '{filename}' exceeds maximum allowed single file size of 10 MB."
                )

            total_bytes += len(data)
            if total_bytes > MAX_TOTAL_IMAGES_BYTES:
                raise LabVisionValidationError(
                    "Cumulative upload size exceeds maximum allowed limit of 30 MB."
                )

            detected_mime = detect_image_mime_type_from_bytes(data)
            if detected_mime is None:
                raise LabVisionValidationError(
                    f"File '{filename}' has invalid image content or unsupported format. "
                    "Only valid JPEG, PNG, WEBP, and HEIC images are accepted."
                )

            validated_pages.append((detected_mime, data))

        return validated_pages

    async def prepare_document_pages(
        self, files: List[UploadFile]
    ) -> List[PreparedDocumentPage]:
        """
        Prepares and normalizes heterogeneous uploaded documents (PDFs and/or images) into
        ordered PreparedDocumentPage objects using PdfExtractionService.
        """
        return await PdfExtractionService.prepare_document_pages_from_upload_files(
            files=files,
            max_document_pages=settings.lab_ocr_max_document_pages,
            max_single_file_bytes=settings.lab_ocr_max_single_file_bytes,
            max_total_bytes=settings.lab_ocr_max_total_bytes,
        )

    async def _extract_single_page_flash_lite(
        self,
        page: PreparedDocumentPage,
        total_pages: int,
        semaphore: asyncio.Semaphore,
    ) -> VisionOcrPageExtraction:
        """
        Executes Stage 1 Flash-Lite OCR extraction on a single PreparedDocumentPage.
        Guarantees backend authority over page provenance and unique row_id assignments.
        Uses request-scoped cache when active so partial batch recovery never re-runs
        Stage 1 on pages that already succeeded.
        """
        cache = _STAGE1_PAGE_CACHE_VAR.get()
        cache_key = f"{page.file_index}:{page.page_index_in_file}:{page.sha256_hash}"
        if cache is not None and cache_key in cache:
            cached = cache[cache_key].model_copy(deep=True)
            cached.page_number = page.global_page_number
            cached.source_filename = page.source_filename
            cached.source_file_id = f"file_{page.file_index}"
            seen_ids: set[str] = set()
            for idx, marker in enumerate(cached.markers, start=1):
                marker.page_number = page.global_page_number
                marker.source_filename = page.source_filename
                if not marker.row_id or marker.row_id in seen_ids:
                    marker.row_id = f"p{page.global_page_number}_r{idx}"
                seen_ids.add(marker.row_id)
            return cached

        async with semaphore:
            b64_str = base64.b64encode(page.raw_bytes).decode("ascii")
            inline_image = {
                "mime_type": page.mime_type,
                "data_base64": b64_str,
            }
            system_instruction, user_prompt = build_lab_vision_ocr_page_prompt_parts(
                page_number=page.global_page_number,
                total_pages=total_pages,
                filename=page.source_filename,
            )

            try:
                from app.services.audit_trail_service import get_current_audit_context

                parent_ctx = get_current_audit_context()
                stage1_refs = [
                    {
                        "source_reference": f"lab_page:{page.page_id}:sha256:{page.sha256_hash}",
                        "original_recoverable": True,
                    }
                ]
                if parent_ctx is not None:
                    with audit_scope(
                        patient_id=parent_ctx.patient_id,
                        cycle_id=parent_ctx.cycle_id,
                        sprint_id=parent_ctx.sprint_id,
                        stage=f"lab_ocr_stage1_p{page.global_page_number}",
                        prompt_builder="consilium_prompts.build_lab_vision_ocr_page_prompt_parts",
                        multimodal_refs=stage1_refs,
                        audit_service=parent_ctx.audit_service or getattr(self.gateway, "audit_service", None),
                    ):
                        extracted: VisionOcrPageExtraction = await self.gateway.generate_structured(
                            system_instruction=system_instruction,
                            prompt=user_prompt,
                            response_schema=VisionOcrPageExtraction,
                            model=GeminiModelRole.FLASH_LITE,
                            clinical_task=GeminiClinicalTask.LAB_OCR_STAGE1,
                            inline_images=[inline_image],
                            max_output_tokens=16384,
                        )
                else:
                    extracted = await self.gateway.generate_structured(
                        system_instruction=system_instruction,
                        prompt=user_prompt,
                        response_schema=VisionOcrPageExtraction,
                        model=GeminiModelRole.FLASH_LITE,
                        clinical_task=GeminiClinicalTask.LAB_OCR_STAGE1,
                        inline_images=[inline_image],
                        max_output_tokens=16384,
                    )
            except Exception as exc:
                # Never log medical filenames or PHI in server logs
                logger.error(
                    "OCR extraction failed on Page %d (page_id=%s, hash=%.12s): %s",
                    page.global_page_number,
                    page.page_id,
                    page.sha256_hash,
                    exc,
                )
                err = LabVisionValidationError(
                    message=f"OCR extraction failed on Page {page.global_page_number} (file: '{page.source_filename}'): {exc}",
                    page_number=page.global_page_number,
                    source_filename=page.source_filename,
                )
                setattr(err, "file_index", page.file_index)
                raise err from exc

            # Enforce backend authoritative provenance (model cannot spoof page or source file)
            extracted.page_number = page.global_page_number
            extracted.source_filename = page.source_filename
            extracted.source_file_id = f"file_{page.file_index}"

            # Guarantee row_id uniqueness and page association for every recognized marker
            seen_row_ids: set[str] = set()
            for idx, marker in enumerate(extracted.markers, start=1):
                marker.page_number = page.global_page_number
                marker.source_filename = page.source_filename
                if not marker.row_id or marker.row_id in seen_row_ids:
                    marker.row_id = f"p{page.global_page_number}_r{idx}"
                seen_row_ids.add(marker.row_id)

            if cache is not None:
                cache[cache_key] = extracted.model_copy(deep=True)

            return extracted

    async def extract_batch_pages_flash_lite(
        self,
        batch_pages: List[PreparedDocumentPage],
        total_pages: int,
        concurrency_limit: Optional[int] = None,
    ) -> List[VisionOcrPageExtraction]:
        """
        Executes parallel Stage 1 Flash-Lite OCR on a single batch of up to 6 pages.
        Limits concurrency via asyncio.Semaphore and guarantees chronological return order.
        If any page fails, cancels remaining batch tasks (unless partial-batch cache is active).
        """
        if not batch_pages:
            return []

        max_batch = settings.lab_ocr_max_batch_size
        if len(batch_pages) > max_batch:
            raise LabVisionValidationError(
                f"Batch page count ({len(batch_pages)}) exceeds maximum batch size of {max_batch} pages."
            )

        limit = concurrency_limit or settings.lab_ocr_concurrency
        semaphore = asyncio.Semaphore(limit)

        tasks = [
            asyncio.create_task(
                self._extract_single_page_flash_lite(
                    page=p,
                    total_pages=total_pages,
                    semaphore=semaphore,
                )
            )
            for p in batch_pages
        ]

        cache = _STAGE1_PAGE_CACHE_VAR.get()
        if cache is not None and len({p.file_index for p in batch_pages}) > 1:
            # Multi-file batch with Stage 1 cache: allow sibling files in this batch to complete
            # so their Stage 1 extractions are cached and not re-sent to Gemini!
            outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            first_exc: Optional[BaseException] = None
            results: List[VisionOcrPageExtraction] = []
            for item in outcomes:
                if isinstance(item, BaseException):
                    if first_exc is None:
                        first_exc = item
                else:
                    results.append(item)
            if first_exc is not None:
                raise first_exc
            return sorted(results, key=lambda r: r.page_number)

        try:
            results = await asyncio.gather(*tasks)
        except Exception:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        return sorted(results, key=lambda r: r.page_number)

    def chunk_document_pages_into_batches(
        self,
        pages: List[PreparedDocumentPage],
        batch_size: Optional[int] = None,
    ) -> List[List[PreparedDocumentPage]]:
        if not pages:
            return []
        sz = batch_size or settings.lab_ocr_max_batch_size
        return [pages[i : i + sz] for i in range(0, len(pages), sz)]

    async def extract_document_stage1_batched(
        self,
        pages: List[PreparedDocumentPage],
        batch_size: Optional[int] = None,
        concurrency_limit: Optional[int] = None,
    ) -> List[List[VisionOcrPageExtraction]]:
        if not pages:
            return []

        total_pages = len(pages)
        batches = self.chunk_document_pages_into_batches(pages, batch_size=batch_size)
        batched_results: List[List[VisionOcrPageExtraction]] = []

        for batch_idx, batch in enumerate(batches, start=1):
            logger.info(
                "Processing Stage 1 OCR Batch %d/%d (%d pages, total %d)",
                batch_idx,
                len(batches),
                len(batch),
                total_pages,
            )
            batch_extractions = await self.extract_batch_pages_flash_lite(
                batch_pages=batch,
                total_pages=total_pages,
                concurrency_limit=concurrency_limit,
            )
            batched_results.append(batch_extractions)

        return batched_results

    @staticmethod
    def _references_materially_differ(
        ref_a: Optional[LabReferenceRange],
        ref_b: Optional[LabReferenceRange],
    ) -> bool:
        if ref_a is None and ref_b is None:
            return False
        if ref_a is None or ref_b is None:
            return True

        def _num_diff(x: Optional[float], y: Optional[float]) -> bool:
            if x is None and y is None:
                return False
            if x is None or y is None:
                return True
            return abs(float(x) - float(y)) > 1e-9

        if _num_diff(ref_a.low, ref_b.low) or _num_diff(ref_a.high, ref_b.high):
            return True

        norm_a = " ".join((ref_a.text or "").split()).lower()
        norm_b = " ".join((ref_b.text or "").split()).lower()
        if norm_a and norm_b and norm_a != norm_b:
            return True
        if bool(norm_a) != bool(norm_b) and ref_a.low is None and ref_a.high is None:
            return True
        return False

    @staticmethod
    def _numeric_values_differ(
        val_a: Optional[float],
        val_b: Optional[float],
    ) -> bool:
        if val_a is None and val_b is None:
            return False
        if val_a is None or val_b is None:
            return True
        return abs(float(val_a) - float(val_b)) > 1e-9

    @staticmethod
    def _norm_meta_token(val: Optional[str]) -> Optional[str]:
        if not val or not isinstance(val, str):
            return None
        cleaned = " ".join(val.split()).strip().lower()
        return cleaned or None

    @classmethod
    def _extract_page_stage1_dates(cls, pe: VisionOcrPageExtraction) -> set[str]:
        dates: set[str] = set()
        if pe.page_sample_date and pe.page_sample_date.strip():
            norm_pd, ok_pd = normalize_lab_date(pe.page_sample_date)
            if ok_pd and norm_pd:
                dates.add(norm_pd)
        for m in pe.markers:
            if m.sample_date and m.sample_date.strip():
                norm_md, ok_md = normalize_lab_date(m.sample_date)
                if ok_md and norm_md:
                    dates.add(norm_md)
        return dates

    @classmethod
    def _pages_belong_to_same_source_file(
        cls,
        page_a: VisionOcrPageExtraction,
        page_b: VisionOcrPageExtraction,
    ) -> bool:
        fid_a = cls._norm_meta_token(page_a.source_file_id)
        fid_b = cls._norm_meta_token(page_b.source_file_id)
        if fid_a and fid_b:
            return fid_a == fid_b
        fn_a = cls._norm_meta_token(page_a.source_filename)
        fn_b = cls._norm_meta_token(page_b.source_filename)
        if fn_a and fn_b:
            return fn_a == fn_b
        return False

    @classmethod
    def _pages_stage1_compatible_for_date_transfer(
        cls,
        src_pe: VisionOcrPageExtraction,
        donor_pe: VisionOcrPageExtraction,
    ) -> Tuple[bool, bool]:
        """
        Independent Stage 1 compatibility check for transferring a specimen date
        from `donor_pe` to an undated marker on `src_pe`.
        Never trusts P-03 `study_linkages` as standalone proof.
        Returns `(is_compatible, has_confirmed_order_id_match)`.
        """
        if src_pe.page_number == donor_pe.page_number:
            return True, False

        src_order = cls._norm_meta_token(src_pe.order_id)
        donor_order = cls._norm_meta_token(donor_pe.order_id)
        src_lab = cls._norm_meta_token(src_pe.laboratory_name)
        donor_lab = cls._norm_meta_token(donor_pe.laboratory_name)

        # 1. Forbid transfer on conflicting known order_id
        if src_order and donor_order and src_order != donor_order:
            return False, False

        # 2. Forbid transfer on conflicting known laboratory_name
        if src_lab and donor_lab and src_lab != donor_lab:
            return False, False

        has_confirmed_order_match = bool(src_order and donor_order and src_order == donor_order)
        same_file = cls._pages_belong_to_same_source_file(src_pe, donor_pe)

        # 3. Forbid transfer across different uploaded files without confirmed matching order_id
        if not same_file and not has_confirmed_order_match:
            return False, False

        return True, has_confirmed_order_match

    @classmethod
    def _resolve_stage1_provenance_dates_for_page(
        cls,
        src_page: Optional[int],
        s1_pages_by_num: Dict[int, VisionOcrPageExtraction],
    ) -> set[str]:
        """
        Determines unambiguous Stage 1 provenance-backed specimen collection date(s)
        valid for an undated marker on `src_page`, relying strictly on Stage 1 metadata:
        order_id, laboratory_name, source_file_id/source_filename, table/page continuity,
        and printed Stage 1 dates — NEVER trusting P-03 `study_linkages` as standalone proof.

        Returns a set of size 1 when a single unambiguous provenance-backed date exists,
        or an empty set when provenance is missing or ambiguous (forcing `sample_date=None`).
        """
        if src_page is None or src_page not in s1_pages_by_num:
            return set()

        src_pe = s1_pages_by_num[src_page]

        # 1. Same-page Stage 1 dates (header or rows on the exact same page)
        src_own_dates = cls._extract_page_stage1_dates(src_pe)
        if len(src_own_dates) == 1:
            return src_own_dates
        if len(src_own_dates) > 1:
            # Multiple conflicting dates printed on the same page -> ambiguous
            return set()

        # 2. Cross-page transfer (src_page itself has zero Stage 1 dates)
        same_file_pages = [
            pe for pe in s1_pages_by_num.values()
            if cls._pages_belong_to_same_source_file(src_pe, pe)
        ]
        same_file_all_dates: set[str] = set()
        same_file_orders: set[str] = set()
        for pe in same_file_pages:
            same_file_all_dates.update(cls._extract_page_stage1_dates(pe))
            norm_o = cls._norm_meta_token(pe.order_id)
            if norm_o:
                same_file_orders.add(norm_o)

        confirmed_order_dates: set[str] = set()
        same_file_structural_dates: set[str] = set()

        for donor_num, donor_pe in s1_pages_by_num.items():
            if donor_num == src_page:
                continue
            is_compat, has_order_match = cls._pages_stage1_compatible_for_date_transfer(
                src_pe, donor_pe
            )
            if not is_compat:
                continue

            donor_dates = cls._extract_page_stage1_dates(donor_pe)
            if len(donor_dates) != 1:
                # Donor page has no date or multiple conflicting dates -> not unambiguous
                continue

            if has_order_match:
                # Confirmed Stage 1 order_id match (valid within same file or across files)
                confirmed_order_dates.update(donor_dates)
                continue

            # Same-file transfer WITHOUT matching order_id on both pages:
            # Belonging to the same file alone NEVER proves same study!
            # Reject if the file contains multiple conflicting dates or multiple distinct order_ids.
            if len(same_file_all_dates) > 1 or len(same_file_orders) > 1:
                continue

            # Require positive Stage 1 structural continuity cue from an earlier/linked page
            is_continuation = (
                src_pe.table_state == "CONTINUATION"
                and donor_num < src_page
            )
            is_cover_header = (
                len(donor_pe.markers) == 0
                and bool(donor_pe.page_sample_date and donor_pe.page_sample_date.strip())
                and donor_num < src_page
            )
            is_printed_page_sequence = (
                src_pe.total_printed_pages is not None
                and donor_pe.total_printed_pages is not None
                and src_pe.total_printed_pages == donor_pe.total_printed_pages
                and src_pe.printed_page_num is not None
                and donor_pe.printed_page_num is not None
                and donor_pe.printed_page_num < src_pe.printed_page_num
            )
            src_lab = cls._norm_meta_token(src_pe.laboratory_name)
            donor_lab = cls._norm_meta_token(donor_pe.laboratory_name)
            is_same_lab_non_new_study = (
                bool(src_lab and donor_lab and src_lab == donor_lab)
                and src_pe.table_state != "START"
                and donor_num < src_page
            )

            if (
                is_continuation
                or is_cover_header
                or is_printed_page_sequence
                or is_same_lab_non_new_study
            ):
                same_file_structural_dates.update(donor_dates)

        if confirmed_order_dates:
            return confirmed_order_dates if len(confirmed_order_dates) == 1 else set()
        if same_file_structural_dates:
            return same_file_structural_dates if len(same_file_structural_dates) == 1 else set()
        return set()

    def validate_and_recover_reconciliation(
        self,
        stage1_extractions: List[VisionOcrPageExtraction],
        flash_reconciliation: VisionOcrReconciliationOutput,
    ) -> VisionOcrReconciliationOutput:
        # 1. Index all Stage 1 markers by unique row_id (along with page section_name, page_number, and Stage 1 page objects)
        s1_rows: Dict[str, VisionOcrMarkerItem] = {}
        s1_row_sections: Dict[str, Optional[str]] = {}
        s1_row_pages: Dict[str, Optional[int]] = {}
        s1_pages_by_num: Dict[int, VisionOcrPageExtraction] = {}
        for pe in stage1_extractions:
            if pe.page_number is not None:
                s1_pages_by_num[pe.page_number] = pe
            for m in pe.markers:
                if m.row_id:
                    s1_rows[m.row_id] = m
                    s1_row_sections[m.row_id] = pe.section_name
                    s1_row_pages[m.row_id] = m.page_number or pe.page_number

        # Build same-study page membership from study_linkages so reference recovery stays strictly
        # within the same study and never borrows references from unrelated studies.
        page_to_study_pages: Dict[int, set[int]] = {}
        for linkage in flash_reconciliation.study_linkages:
            p_set = set(linkage.page_numbers or [])
            for p_num in p_set:
                page_to_study_pages[p_num] = p_set

        accounted_row_ids: set[str] = set()
        validated_markers: List[VisionOcrMarkerItem] = []

        # 2. Audit each marker proposed by Flash Reconciler
        for rm in flash_reconciliation.reconciled_markers:
            valid_source_ids = [rid for rid in rm.source_row_ids if rid in s1_rows]

            if not valid_source_ids and rm.row_id and rm.row_id in s1_rows:
                valid_source_ids = [rm.row_id]

            if not valid_source_ids and rm.marker_key:
                unassigned_matching = [
                    rid for rid, sm in s1_rows.items()
                    if sm.marker_key == rm.marker_key and rid not in accounted_row_ids
                ]
                if len(unassigned_matching) >= 1:
                    valid_source_ids = [unassigned_matching[0]]

            if not valid_source_ids:
                rm.requires_user_verification = True
                rm.is_uncertain = True
                note = "Fabricated or unreferenced indicator from Reconciler (no matching Stage 1 row)"
                rm.uncertainty_note = f"{rm.uncertainty_note}; {note}" if rm.uncertainty_note else note
                validated_markers.append(rm)
                continue

            for rid in valid_source_ids:
                accounted_row_ids.add(rid)

            primary_s1 = s1_rows[valid_source_ids[0]]

            if not rm.page_number and primary_s1.page_number:
                rm.page_number = primary_s1.page_number
            if not rm.source_filename and primary_s1.source_filename:
                rm.source_filename = primary_s1.source_filename

            # 6.2 Protect raw_value, unit, AND numeric_value against silent mutation by P-03
            raw_val_altered = (rm.raw_value or "").strip() != (primary_s1.raw_value or "").strip()
            unit_altered = (rm.unit or "").strip() != (primary_s1.unit or "").strip()
            numeric_val_altered = self._numeric_values_differ(primary_s1.numeric_value, rm.numeric_value)

            if raw_val_altered or unit_altered or numeric_val_altered:
                proposed_val = rm.raw_value
                proposed_num = rm.numeric_value
                rm.raw_value = primary_s1.raw_value
                rm.numeric_value = primary_s1.numeric_value
                rm.unit = primary_s1.unit
                rm.requires_user_verification = True
                rm.is_uncertain = True
                if raw_val_altered or unit_altered:
                    subv_note = f"Preserved Stage 1 raw='{primary_s1.raw_value}' (Reconciler proposed='{proposed_val}')"
                else:
                    subv_note = (
                        f"Preserved Stage 1 numeric_value={primary_s1.numeric_value} "
                        f"(Reconciler proposed={proposed_num})"
                    )
                rm.uncertainty_note = f"{rm.uncertainty_note}; {subv_note}" if rm.uncertainty_note else subv_note

            # 6.4 Independent Stage 1 date provenance enforcement:
            # - Preserve authoritative Stage 1 row-level date when present.
            # - When Stage 1 row had no date, accept or recover ONLY a single unambiguous
            #   Stage 1 provenance-backed date (verified via order_id, laboratory_name,
            #   source_file_id, page/table continuity — NEVER trusting P-03 study_linkages alone).
            # - Otherwise force sample_date=None and requires_user_verification=True.
            s1_source_dates: List[str] = []
            for rid in valid_source_ids:
                raw_s1_d = s1_rows[rid].sample_date
                if raw_s1_d and raw_s1_d.strip():
                    norm_s1_d, ok_s1_d = normalize_lab_date(raw_s1_d)
                    if ok_s1_d and norm_s1_d:
                        s1_source_dates.append(norm_s1_d)

            unique_s1_source_dates = list(dict.fromkeys(s1_source_dates))
            if len(unique_s1_source_dates) == 1:
                rm.sample_date = unique_s1_source_dates[0]
            elif len(unique_s1_source_dates) > 1:
                # Merged rows carried conflicting Stage 1 dates -> do not guess
                rm.sample_date = None
                rm.requires_user_verification = True
            else:
                src_page = s1_row_pages.get(valid_source_ids[0]) or rm.page_number
                provenance_dates = self._resolve_stage1_provenance_dates_for_page(
                    src_page=src_page,
                    s1_pages_by_num=s1_pages_by_num,
                )
                if rm.sample_date and rm.sample_date.strip():
                    proposed_d, ok_prop_d = normalize_lab_date(rm.sample_date)
                    if ok_prop_d and proposed_d and proposed_d in provenance_dates:
                        rm.sample_date = proposed_d
                    else:
                        rm.sample_date = None
                        rm.requires_user_verification = True
                elif len(provenance_dates) == 1:
                    rm.sample_date = next(iter(provenance_dates))
                else:
                    rm.sample_date = None
                    rm.requires_user_verification = True

            # 6.1 Protect authentic Stage 1 reference_range from silent replacement by P-03,
            # while allowing same-study provenance recovery when Stage 1 reference was missing.
            s1_source_refs = [
                s1_rows[rid].reference_range
                for rid in valid_source_ids
                if s1_rows[rid].reference_range is not None
            ]
            if s1_source_refs:
                authoritative_s1_ref = primary_s1.reference_range or s1_source_refs[0]
                if rm.reference_range is None:
                    rm.reference_range = authoritative_s1_ref.model_copy(deep=True)
                elif not any(
                    not self._references_materially_differ(src_ref, rm.reference_range)
                    for src_ref in s1_source_refs
                ):
                    rm.reference_range = authoritative_s1_ref.model_copy(deep=True)
                    rm.requires_user_verification = True
                    rm.is_uncertain = True
                    ref_note = "Preserved Stage 1 reference_range (Reconciler proposed altered reference)"
                    rm.uncertainty_note = (
                        f"{rm.uncertainty_note}; {ref_note}" if rm.uncertainty_note else ref_note
                    )
            elif rm.reference_range is not None:
                # Stage 1 source rows had no reference_range: permit recovery ONLY if backed by
                # another Stage 1 row of the same marker within the confirmed same study.
                src_page = s1_row_pages.get(valid_source_ids[0]) or rm.page_number
                allowed_pages = (
                    page_to_study_pages[src_page]
                    if (src_page is not None and src_page in page_to_study_pages)
                    else ({src_page} if src_page is not None else set())
                )
                provenance_backed = any(
                    (
                        other.marker_key == rm.marker_key
                        and other.reference_range is not None
                        and (
                            not allowed_pages
                            or (s1_row_pages.get(other_rid) in allowed_pages)
                        )
                        and not self._references_materially_differ(other.reference_range, rm.reference_range)
                    )
                    for other_rid, other in s1_rows.items()
                )
                if not provenance_backed:
                    rm.reference_range = None

            # 6.3 Prevent P-03 from silently clearing physical OCR recognition ambiguity set by P-02
            s1_ambiguous_rows = [
                s1_rows[rid] for rid in valid_source_ids if s1_rows[rid].is_recognition_ambiguous
            ]
            if s1_ambiguous_rows:
                rm.is_recognition_ambiguous = True
                rm.is_uncertain = True
                rm.requires_user_verification = True
                s1_note = next((r.uncertainty_note for r in s1_ambiguous_rows if r.uncertainty_note), None)
                if s1_note and (not rm.uncertainty_note or s1_note not in rm.uncertainty_note):
                    rm.uncertainty_note = (
                        f"{s1_note}; {rm.uncertainty_note}" if rm.uncertainty_note else s1_note
                    )

            # Preserve / recover canonical category_id (always apply specimen-first page_section check)
            from app.schemas.lab_categories import LabCategoryId, classify_lab_marker_category

            page_section = s1_row_sections.get(valid_source_ids[0])
            candidate_cat = (
                primary_s1.category_id
                if (rm.category_id == LabCategoryId.OTHER and primary_s1.category_id != LabCategoryId.OTHER)
                else rm.category_id
            )
            rm.category_id = classify_lab_marker_category(
                marker_key=rm.marker_key,
                display_name=rm.original_name,
                explicit_category=candidate_cat,
                legacy_category=rm.category or primary_s1.category,
                section_name=page_section,
            )
            rm.category = rm.category_id.value

            rm.source_row_ids = valid_source_ids
            validated_markers.append(rm)

        # 3. Detect and auto-restore any dropped/omitted Stage 1 rows (Zero Silent Dropping)
        all_s1_ids = list(s1_rows.keys())
        missing_ids = [rid for rid in all_s1_ids if rid not in accounted_row_ids]

        from app.schemas.lab_categories import classify_lab_marker_category as _classify_cat

        for missing_id in missing_ids:
            s1_marker = s1_rows[missing_id]
            restored = s1_marker.model_copy(deep=True)
            restored.category_id = _classify_cat(
                marker_key=restored.marker_key,
                display_name=restored.original_name,
                explicit_category=restored.category_id,
                legacy_category=restored.category,
                section_name=s1_row_sections.get(missing_id),
            )
            restored.category = restored.category_id.value
            restored.requires_user_verification = True
            restored.is_uncertain = True
            omission_note = "Restored by Python safety check: omitted during Flash reconciliation"
            restored.uncertainty_note = (
                f"{restored.uncertainty_note}; {omission_note}"
                if restored.uncertainty_note
                else omission_note
            )
            restored.source_row_ids = [missing_id]
            validated_markers.append(restored)

        flash_reconciliation.reconciled_markers = validated_markers
        return flash_reconciliation

    async def reconcile_document_stage2_flash(
        self,
        stage1_extractions: List[VisionOcrPageExtraction],
    ) -> VisionOcrReconciliationOutput:
        if not stage1_extractions:
            raise LabVisionValidationError("No Stage 1 extractions provided for reconciliation.")

        total_pages = len(stage1_extractions)
        max_allowed = settings.lab_ocr_max_document_pages
        if total_pages > max_allowed:
            raise LabVisionValidationError(
                f"Document page count ({total_pages}) exceeds maximum allowed intake limit of {max_allowed} pages."
            )

        system_instruction, user_prompt = build_lab_vision_ocr_reconciliation_prompt_parts(
            stage1_extractions
        )

        try:
            from app.services.audit_trail_service import get_current_audit_context

            parent_ctx = get_current_audit_context()
            if parent_ctx is not None:
                with audit_scope(
                    patient_id=parent_ctx.patient_id,
                    cycle_id=parent_ctx.cycle_id,
                    sprint_id=parent_ctx.sprint_id,
                    stage="lab_ocr_stage2_reconciliation",
                    prompt_builder="consilium_prompts.build_lab_vision_ocr_reconciliation_prompt_parts",
                    source_call_ids=list(parent_ctx.call_ids or []),
                    audit_service=parent_ctx.audit_service or getattr(self.gateway, "audit_service", None),
                ):
                    raw_reconciliation: VisionOcrReconciliationOutput = await self.gateway.generate_structured(
                        system_instruction=system_instruction,
                        prompt=user_prompt,
                        response_schema=VisionOcrReconciliationOutput,
                        model=GeminiModelRole.FLASH,
                        clinical_task=GeminiClinicalTask.LAB_RECONCILER,
                        max_output_tokens=32768,
                    )
            else:
                raw_reconciliation = await self.gateway.generate_structured(
                    system_instruction=system_instruction,
                    prompt=user_prompt,
                    response_schema=VisionOcrReconciliationOutput,
                    model=GeminiModelRole.FLASH,
                    clinical_task=GeminiClinicalTask.LAB_RECONCILER,
                    max_output_tokens=32768,
                )
        except Exception as exc:
            logger.error("Stage 2 Flash Reconciliation failed across %d pages: %s", total_pages, exc)
            raise LabVisionValidationError(
                f"Flash reconciliation failed across {total_pages} pages: {exc}"
            ) from exc

        validated_output = self.validate_and_recover_reconciliation(
            stage1_extractions=stage1_extractions,
            flash_reconciliation=raw_reconciliation,
        )

        return validated_output

    async def process_document_v2(
        self,
        pages: List[PreparedDocumentPage],
        concurrency_limit: Optional[int] = None,
    ) -> VisionOcrReconciliationOutput:
        if not pages:
            raise LabVisionValidationError("No document pages provided for OCR processing.")

        total_pages = len(pages)
        max_allowed = settings.lab_ocr_max_document_pages
        if total_pages > max_allowed:
            raise LabVisionValidationError(
                f"Document page count ({total_pages}) exceeds maximum allowed intake limit of {max_allowed} pages."
            )

        batched_extractions = await self.extract_document_stage1_batched(
            pages=pages,
            concurrency_limit=concurrency_limit,
        )

        all_extractions: List[VisionOcrPageExtraction] = []
        for batch_list in batched_extractions:
            all_extractions.extend(batch_list)

        # Short-circuit Stage 2 (P-03) when the entire batch contains zero extracted laboratory markers
        # (PROMPT-02/03 Section 4). Cover/continuation pages alongside pages with markers proceed normally.
        total_extracted_markers = sum(len(pe.markers) for pe in all_extractions)
        if total_extracted_markers == 0:
            unreadable_pages = [pe for pe in all_extractions if pe.has_unreadable_regions]
            has_lab_document_cues = any(
                bool(pe.laboratory_name or pe.section_name or pe.table_state or pe.order_id)
                for pe in all_extractions
            )
            first_page = unreadable_pages[0] if unreadable_pages else (all_extractions[0] if all_extractions else None)
            if unreadable_pages:
                unreadable_note = next(
                    (pe.unreadable_regions_note for pe in unreadable_pages if pe.unreadable_regions_note),
                    None,
                )
                detail_suffix = f" ({unreadable_note})" if unreadable_note else ""
                err = LabVisionValidationError(
                    message=(
                        "Unable to extract laboratory indicators: uploaded medical document is unreadable "
                        f"or damaged{detail_suffix}."
                    ),
                    page_number=first_page.page_number if first_page else None,
                    source_filename=first_page.source_filename if first_page else None,
                )
            elif has_lab_document_cues:
                err = LabVisionValidationError(
                    message=(
                        "No laboratory indicators were found on the uploaded laboratory document page(s) "
                        "(e.g., cover page or header without test results)."
                    ),
                    page_number=first_page.page_number if first_page else None,
                    source_filename=first_page.source_filename if first_page else None,
                )
            else:
                err = LabVisionValidationError(
                    message=(
                        "No laboratory indicators detected: uploaded file(s) do not contain recognizable "
                        "laboratory test results."
                    ),
                    page_number=first_page.page_number if first_page else None,
                    source_filename=first_page.source_filename if first_page else None,
                )
            unique_file_indices = {p.file_index for p in pages}
            if len(unique_file_indices) == 1:
                setattr(err, "file_index", next(iter(unique_file_indices)))
            raise err

        reconciled_output = await self.reconcile_document_stage2_flash(all_extractions)
        return reconciled_output

    def _is_reliable_study_duplicate(
        self,
        confirmed_markers: List[VisionOcrMarkerItem],
        doc_metadata: VisionOcrDocumentMetadata,
        ledger_state: Any,
    ) -> bool:
        if not confirmed_markers:
            return False

        date_groups: Dict[Optional[str], List[VisionOcrMarkerItem]] = {}
        for m in confirmed_markers:
            date_groups.setdefault(m.sample_date, []).append(m)

        for s_date, group in date_groups.items():
            if not self.lab_revision_service.is_reliable_study_duplicate(
                markers=group,
                sample_date=s_date,
                study_id=doc_metadata.order_id,
                observations_history=ledger_state.observations_history,
            ):
                return False

        return True

    # =========================================================================
    # DOCUMENT RECORD & PENDING TASK COORDINATION HELPERS
    # =========================================================================

    def _find_cached_file_markers_from_ocr_history(
        self,
        *,
        cycle_id: str,
        file_sha256: str,
        file_page_hashes: List[str],
        reports: List[ModelReport],
    ) -> Optional[Tuple[ModelReport, List[VisionOcrMarkerItem]]]:
        """
        Checks if a specific file in a multi-file batch was already processed in an earlier
        `preparatory_vision_ocr` report (with `is_correction=False` and `sample_date_override=None`).
        Returns (report, markers_for_file) so already-processed files in a retried partial batch
        are never re-sent to Gemini.
        """
        for rep in reports:
            c = rep.content if isinstance(rep.content, dict) else {}
            if c.get("is_correction") or c.get("sample_date_override"):
                continue
            file_markers_map = c.get("file_markers_map")
            if isinstance(file_markers_map, dict) and file_sha256 in file_markers_map:
                raw_list = file_markers_map.get(file_sha256) or []
                return rep, [VisionOcrMarkerItem.model_validate(m) for m in raw_list]
            rep_file_hashes = c.get("file_hashes") or []
            rep_page_hashes = c.get("page_hashes") or []
            if len(rep_file_hashes) == 1 and rep_file_hashes[0] == file_sha256:
                raw_list = c.get("markers") or []
                return rep, [VisionOcrMarkerItem.model_validate(m) for m in raw_list]
            if file_page_hashes and rep_page_hashes and set(file_page_hashes) == set(rep_page_hashes):
                raw_list = c.get("markers") or []
                return rep, [VisionOcrMarkerItem.model_validate(m) for m in raw_list]
        return None

    def _upsert_document_record_uncommitted(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        filename: str,
        mime_type: str,
        file_sha256: str,
        raw_bytes: bytes,
        status: LabDocumentStatus,
        error_message: Optional[str],
        extracted_markers_count: int,
        confirmed_markers_count: int,
        requires_verification_count: int,
        ocr_report_id: Optional[str],
        operation_id: str,
        document_fingerprint: str,
        idempotency_key: Optional[str],
        existing_docs_by_hash: Dict[str, LabDocumentRecord],
        now_dt: datetime,
    ) -> LabDocumentRecord:
        now_iso = now_dt.isoformat()
        existing = existing_docs_by_hash.get(file_sha256)
        doc_id = existing.document_id if existing is not None else f"doc_{file_sha256[:16]}"
        uploaded_iso = existing.uploaded_at_utc if existing is not None else now_iso
        raw_b64 = (
            existing.raw_data_base64
            if (existing is not None and existing.raw_data_base64)
            else base64.b64encode(raw_bytes).decode("ascii")
        )
        rec = LabDocumentRecord(
            document_id=doc_id,
            cycle_id=cycle_id,
            patient_id=patient_id,
            filename=filename,
            mime_type=mime_type,
            file_sha256=file_sha256,
            byte_size=len(raw_bytes),
            raw_data_base64=raw_b64,
            status=status,
            error_message=error_message,
            uploaded_at_utc=uploaded_iso,
            processed_at_utc=now_iso if status in (LabDocumentStatus.PROCESSED, LabDocumentStatus.DUPLICATE) else None,
            extracted_markers_count=extracted_markers_count,
            confirmed_markers_count=confirmed_markers_count,
            requires_verification_count=requires_verification_count,
            ocr_report_id=ocr_report_id,
            operation_id=operation_id,
            document_fingerprint=document_fingerprint,
            idempotency_key=idempotency_key,
            is_duplicate=False,
            duplicate_of_document_id=None,
        )
        # Only write a new version if this document didn't exist or its state/report changed
        if (
            existing is None
            or existing.status != rec.status
            or existing.error_message != rec.error_message
            or existing.ocr_report_id != rec.ocr_report_id
            or existing.extracted_markers_count != rec.extracted_markers_count
            or existing.operation_id != rec.operation_id
        ):
            self.report_repo.create_next_version(
                cycle_id=cycle_id,
                model="aegis-lab-intake",
                report_type=LAB_DOCUMENT_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=rec.model_dump(),
                created_at=now_dt,
                commit=False,
            )
            existing_docs_by_hash[file_sha256] = rec
        return rec

    def _update_pending_task_uncommitted(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        is_meaningful_change: bool,
        target_ledger_version: int,
        has_pending_ocr: bool,
        pending_doc_ids: List[str],
        now_dt: datetime,
    ) -> None:
        now_iso = now_dt.isoformat()
        exec_logs = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=LAB_REVISION_EXECUTION_LOG_REPORT_TYPE,
        )
        last_rev_dt: Optional[datetime] = None
        if exec_logs:
            latest = exec_logs[0]
            c = latest.content or {}
            comp_iso = c.get("completed_at_utc")
            if comp_iso:
                last_rev_dt = self._parse_iso_utc(comp_iso)
            elif latest.created_at:
                raw_created = latest.created_at
                last_rev_dt = (
                    raw_created.replace(tzinfo=timezone.utc)
                    if raw_created.tzinfo is None
                    else raw_created.astimezone(timezone.utc)
                )

        cooldown_until_dt = (
            last_rev_dt + timedelta(hours=BACKGROUND_LAB_REVISION_COOLDOWN_HOURS)
            if last_rev_dt is not None
            else None
        )

        task_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=LAB_REVISION_PENDING_TASK_REPORT_TYPE,
        )
        existing_task: Optional[LabRevisionPendingTask] = None
        if task_reports and isinstance(task_reports[0].content, dict):
            try:
                existing_task = LabRevisionPendingTask.model_validate(task_reports[0].content)
            except Exception:
                existing_task = None

        if not is_meaningful_change and existing_task is None:
            return

        if is_meaningful_change:
            debounce_until_dt = now_dt + timedelta(minutes=LAB_REVISION_DEBOUNCE_MINUTES)
            effective_ready_dt = (
                cooldown_until_dt
                if (cooldown_until_dt is not None and cooldown_until_dt > debounce_until_dt)
                else debounce_until_dt
            )
            first_change_iso = (
                existing_task.first_meaningful_change_at_utc
                if (existing_task and existing_task.first_meaningful_change_at_utc)
                else now_iso
            )
            accumulated = (existing_task.accumulated_changes_count + 1) if existing_task else 1
            summary = list(existing_task.change_summary) if existing_task else []

            task = LabRevisionPendingTask(
                task_id=f"lab_rev_task_{cycle_id}",
                cycle_id=cycle_id,
                patient_id=patient_id,
                status="pending",
                accumulated_changes_count=accumulated,
                first_meaningful_change_at_utc=first_change_iso,
                last_meaningful_change_at_utc=now_iso,
                debounce_until_utc=debounce_until_dt.isoformat(),
                cooldown_until_utc=cooldown_until_dt.isoformat() if cooldown_until_dt else None,
                effective_ready_at_utc=effective_ready_dt.isoformat(),
                has_pending_ocr=has_pending_ocr,
                pending_document_ids=pending_doc_ids,
                target_ledger_version=target_ledger_version,
                change_summary=summary,
                created_at_utc=existing_task.created_at_utc if existing_task else now_iso,
                updated_at_utc=now_iso,
            )
        else:
            assert existing_task is not None
            task = existing_task
            task.has_pending_ocr = has_pending_ocr
            task.pending_document_ids = pending_doc_ids
            task.target_ledger_version = target_ledger_version
            task.updated_at_utc = now_iso

        self.report_repo.create_next_version(
            cycle_id=cycle_id,
            model="aegis-lab-scheduler",
            report_type=LAB_REVISION_PENDING_TASK_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=task.model_dump(),
            created_at=now_dt,
            commit=False,
        )

    # =========================================================================
    # END-TO-END LAB DOCUMENT INTAKE WITH CROSS-PROCESS LEASE & RECOVERY
    # =========================================================================

    async def process_lab_images(
        self,
        cycle_id: str,
        files: List[UploadFile],
        is_correction: bool = False,
        sample_date_override: Optional[str] = None,
        *,
        patient_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        record_documents: bool = False,
    ) -> LabVisionIntakeClientResponse:
        """
        Executes server-side Vision OCR v2 on uploaded laboratory documents (PDFs and/or images)
        with cross-process SQLite lease, operation-level idempotency, and partial batch support:
        1. Validates cycle, optional Idempotency-Key, and document pages (up to 15 pages).
        2. Computes deterministic `document_fingerprint`, `operation_signature` (incorporating
           `is_correction` and `sample_date_override`), and `operation_id`.
        3. Identifies exact operation replays and reuses cached OCR extraction without calling Gemini
           or creating duplicate `LabDocumentRecord` rows.
        4. Acquires cross-process SQLite lease `lock_lab_ocr_{hash}` BEFORE invoking Gemini
           (raising `LabOcrInFlightError` -> HTTP 409 `lab_ocr_in_flight` on concurrent requests).
        5. Runs Stage 1 Flash-Lite and Stage 2 Flash Reconciler outside SQLite transactions with
           background lease heartbeat renewal.
        6. Supports partial batch success across multi-file uploads (PDF + JPEG) without re-running
           OCR on already-succeeded documents.
        7. Executes uncommitted fencing DELETE on the lease and commits `preparatory_vision_ocr`,
           `laboratory_ledger`, and `LabDocumentRecord` in a single atomic transaction.
        """
        cycle = self.cycle_repo.get(cycle_id)
        if not cycle:
            raise ConsiliumCycleNotFoundError(f"Medical cycle '{cycle_id}' not found.")

        resolved_patient_id = patient_id or cycle.patient_id or "unassigned_patient"
        clean_idempotency_key = self._normalize_idempotency_key(
            idempotency_key,
            cycle_id=cycle_id,
        )
        norm_sample_date = self._normalize_sample_date_override(sample_date_override)

        if not files:
            raise LabVisionValidationError("At least one laboratory report document must be uploaded.")

        # Read raw files once
        raw_files: List[Tuple[str, bytes]] = []
        for idx, file_obj in enumerate(files, start=1):
            filename = file_obj.filename or f"upload_{idx}"
            content = await file_obj.read()
            raw_files.append((filename, content))

        limit_pages = settings.lab_ocr_max_document_pages
        limit_single_file_bytes = settings.lab_ocr_max_single_file_bytes
        limit_total_bytes = settings.lab_ocr_max_total_bytes

        # Request-level size and empty-file validation before any DB writes or lease acquisition
        cumulative_bytes = 0
        for file_idx, (filename, file_bytes) in enumerate(raw_files):
            clean_fn = filename or f"file_{file_idx + 1}"
            if len(file_bytes) == 0:
                raise LabVisionValidationError(f"File '{clean_fn}' is empty (0 bytes).")
            if len(file_bytes) > limit_single_file_bytes:
                max_mb = limit_single_file_bytes // (1024 * 1024)
                raise LabVisionValidationError(
                    f"File '{clean_fn}' exceeds maximum allowed single file size of {max_mb} MB."
                )
            cumulative_bytes += len(file_bytes)
            if cumulative_bytes > limit_total_bytes:
                max_total_mb = limit_total_bytes // (1024 * 1024)
                raise LabVisionValidationError(
                    f"Cumulative upload size exceeds maximum allowed limit of {max_total_mb} MB."
                )

        # Prepare pages per file (supporting partial batch isolation when len(raw_files) > 1 and record_documents=True)
        file_hashes: List[str] = [hashlib.sha256(b).hexdigest() for _, b in raw_files]
        file_mimes: List[str] = [
            detect_document_mime_type_from_bytes(b) or "application/octet-stream"
            for _, b in raw_files
        ]
        pages_by_file_idx: Dict[int, List[PreparedDocumentPage]] = {}
        failed_files_by_idx: Dict[int, str] = {}

        if len(raw_files) == 1 or not record_documents:
            prepared_pages = PdfExtractionService.prepare_document_pages(
                files=raw_files,
                max_document_pages=limit_pages,
                max_single_file_bytes=limit_single_file_bytes,
                max_total_bytes=limit_total_bytes,
            )
            for p in prepared_pages:
                pages_by_file_idx.setdefault(p.file_index, []).append(p)
        else:
            prepared_pages = []
            global_page_counter = 1
            first_prep_exc: Optional[LabVisionValidationError] = None
            for file_idx, (fn, f_bytes) in enumerate(raw_files):
                try:
                    sub_pages = PdfExtractionService.prepare_document_pages(
                        files=[(fn, f_bytes)],
                        max_document_pages=limit_pages,
                        max_single_file_bytes=limit_single_file_bytes,
                        max_total_bytes=limit_total_bytes,
                    )
                    if len(prepared_pages) + len(sub_pages) > limit_pages:
                        raise LabVisionValidationError(
                            f"Too many document pages uploaded ({len(prepared_pages) + len(sub_pages)}). "
                            f"Maximum allowed is {limit_pages} pages."
                        )
                    reindexed_sub: List[PreparedDocumentPage] = []
                    for sp in sub_pages:
                        page_id = f"doc{file_idx}_p{sp.page_index_in_file}_{sp.sha256_hash[:8]}"
                        re_p = PreparedDocumentPage(
                            page_id=page_id,
                            source_filename=sp.source_filename,
                            file_index=file_idx,
                            page_index_in_file=sp.page_index_in_file,
                            global_page_number=global_page_counter,
                            mime_type=sp.mime_type,
                            sha256_hash=sp.sha256_hash,
                            raw_bytes=sp.raw_bytes,
                        )
                        global_page_counter += 1
                        prepared_pages.append(re_p)
                        reindexed_sub.append(re_p)
                    pages_by_file_idx[file_idx] = reindexed_sub
                except LabVisionValidationError as exc:
                    if "maximum allowed" in str(exc).lower() or "too many" in str(exc).lower():
                        raise
                    if first_prep_exc is None:
                        first_prep_exc = exc
                    failed_files_by_idx[file_idx] = str(exc)

            if not prepared_pages and first_prep_exc is not None:
                raise first_prep_exc

        # Compute deterministic document_fingerprint, operation_signature, and operation_id
        if prepared_pages and not failed_files_by_idx:
            document_fingerprint = PdfExtractionService.compute_document_fingerprint(prepared_pages)
        else:
            sorted_all_hashes = sorted(
                [p.sha256_hash for p in prepared_pages]
                + [file_hashes[i] for i in failed_files_by_idx]
            )
            document_fingerprint = hashlib.sha256(
                ";".join(sorted_all_hashes).encode("ascii")
            ).hexdigest()

        operation_signature = self.compute_operation_signature(
            document_fingerprint,
            is_correction=is_correction,
            sample_date_override=norm_sample_date,
        )
        operation_id = self.compute_operation_id(operation_signature)

        # Legacy explicit intake_lock_registry support (used by test_vision_ocr_atomic_transactions.py)
        if self._intake_locks is not None:
            async with self._get_intake_lock(cycle_id):
                with self.lab_revision_service._get_ledger_thread_lock(cycle_id):
                    return await self._execute_process_lab_images_core(
                        cycle_id=cycle_id,
                        resolved_patient_id=resolved_patient_id,
                        raw_files=raw_files,
                        file_hashes=file_hashes,
                        file_mimes=file_mimes,
                        prepared_pages=prepared_pages,
                        pages_by_file_idx=pages_by_file_idx,
                        failed_files_by_idx=failed_files_by_idx,
                        document_fingerprint=document_fingerprint,
                        operation_signature=operation_signature,
                        operation_id=operation_id,
                        is_correction=is_correction,
                        sample_date_override=sample_date_override,
                        norm_sample_date=norm_sample_date,
                        clean_idempotency_key=clean_idempotency_key,
                        record_documents=record_documents,
                        hold_gate_lock_during_io=True,
                    )

        return await self._execute_process_lab_images_core(
            cycle_id=cycle_id,
            resolved_patient_id=resolved_patient_id,
            raw_files=raw_files,
            file_hashes=file_hashes,
            file_mimes=file_mimes,
            prepared_pages=prepared_pages,
            pages_by_file_idx=pages_by_file_idx,
            failed_files_by_idx=failed_files_by_idx,
            document_fingerprint=document_fingerprint,
            operation_signature=operation_signature,
            operation_id=operation_id,
            is_correction=is_correction,
            sample_date_override=sample_date_override,
            norm_sample_date=norm_sample_date,
            clean_idempotency_key=clean_idempotency_key,
            record_documents=record_documents,
            hold_gate_lock_during_io=False,
        )

    async def _execute_process_lab_images_core(
        self,
        *,
        cycle_id: str,
        resolved_patient_id: str,
        raw_files: List[Tuple[str, bytes]],
        file_hashes: List[str],
        file_mimes: List[str],
        prepared_pages: List[PreparedDocumentPage],
        pages_by_file_idx: Dict[int, List[PreparedDocumentPage]],
        failed_files_by_idx: Dict[int, str],
        document_fingerprint: str,
        operation_signature: str,
        operation_id: str,
        is_correction: bool,
        sample_date_override: Optional[str],
        norm_sample_date: Optional[str],
        clean_idempotency_key: Optional[str],
        record_documents: bool,
        hold_gate_lock_during_io: bool,
    ) -> LabVisionIntakeClientResponse:
        gate_lock = self._get_intake_lock(cycle_id)

        async def _pre_lease_check_and_acquire() -> Tuple[Optional[LabVisionIntakeClientResponse], Optional[str]]:
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.rollback()
                self.db.expire_all()

            existing_reports = self._list_ocr_reports_fresh(cycle_id)

            # 1. Check Idempotency-Key conflict
            self._check_idempotency_key_history_for_cycle(
                cycle_id=cycle_id,
                idempotency_key=clean_idempotency_key,
                document_fingerprint=document_fingerprint,
                operation_signature=operation_signature,
                reports=existing_reports,
            )

            # 2. Check for completed idempotent replay of this exact operation
            matching_ocr_report = self._find_matching_completed_ocr_report(
                cycle_id=cycle_id,
                document_fingerprint=document_fingerprint,
                operation_signature=operation_signature,
                is_correction=is_correction,
                norm_sample_date=norm_sample_date,
                idempotency_key=clean_idempotency_key,
                reports=existing_reports,
            )
            if matching_ocr_report is not None:
                if record_documents and clean_idempotency_key is None:
                    self._record_legacy_duplicate_if_distinct_filename(
                        cycle_id=cycle_id,
                        patient_id=resolved_patient_id,
                        raw_files=raw_files,
                        file_hashes=file_hashes,
                        file_mimes=file_mimes,
                        ocr_report_id=matching_ocr_report.report_id,
                        operation_id=operation_id,
                        document_fingerprint=document_fingerprint,
                    )
                return (
                    self.build_client_response_from_report(
                        matching_ocr_report,
                        patient_id=resolved_patient_id,
                        idempotent_replay=True,
                        override_idempotency_key=clean_idempotency_key,
                    ),
                    None,
                )

            base_version = max((r.version for r in existing_reports), default=0)
            target_version = base_version + 1

            # 3. Acquire cross-process SQLite lease BEFORE calling Gemini
            lease_owner = self._acquire_lab_ocr_cross_process_lease(
                cycle_id=cycle_id,
                patient_id=resolved_patient_id,
                operation_id=operation_id,
                document_fingerprint=document_fingerprint,
                operation_signature=operation_signature,
                file_hashes=file_hashes,
                page_count=len(prepared_pages),
                is_correction=is_correction,
                target_version=target_version,
                idempotency_key=clean_idempotency_key,
            )

            # 4. Double-check after lease acquisition
            post_lock_reports = self._list_ocr_reports_fresh(cycle_id)
            try:
                self._check_idempotency_key_history_for_cycle(
                    cycle_id=cycle_id,
                    idempotency_key=clean_idempotency_key,
                    document_fingerprint=document_fingerprint,
                    operation_signature=operation_signature,
                    reports=post_lock_reports,
                )
            except Exception:
                self._release_lab_ocr_cross_process_lease_safe(
                    cycle_id, operation_signature, lease_owner
                )
                raise

            matching_after = self._find_matching_completed_ocr_report(
                cycle_id=cycle_id,
                document_fingerprint=document_fingerprint,
                operation_signature=operation_signature,
                is_correction=is_correction,
                norm_sample_date=norm_sample_date,
                idempotency_key=clean_idempotency_key,
                reports=post_lock_reports,
            )
            if matching_after is not None:
                self._release_lab_ocr_cross_process_lease_safe(
                    cycle_id, operation_signature, lease_owner
                )
                return (
                    self.build_client_response_from_report(
                        matching_after,
                        patient_id=resolved_patient_id,
                        idempotent_replay=True,
                        override_idempotency_key=clean_idempotency_key,
                    ),
                    None,
                )

            self.db.rollback()
            return (None, lease_owner)

        if hold_gate_lock_during_io:
            replay_resp, lease_owner_id = await _pre_lease_check_and_acquire()
        else:
            async with gate_lock:
                replay_resp, lease_owner_id = await _pre_lease_check_and_acquire()

        if replay_resp is not None:
            return replay_resp
        assert lease_owner_id is not None

        # Check if any file in a multi-file batch was ALREADY processed in an earlier report
        cached_markers_by_file_idx: Dict[int, List[VisionOcrMarkerItem]] = {}
        cached_report_by_file_idx: Dict[int, ModelReport] = {}
        if len(raw_files) > 1 and not is_correction and not norm_sample_date:
            prior_reports = self._list_ocr_reports_fresh(cycle_id)
            for file_idx, f_pages in list(pages_by_file_idx.items()):
                f_sha = file_hashes[file_idx]
                f_page_hashes = [p.sha256_hash for p in f_pages]
                cached_hit = self._find_cached_file_markers_from_ocr_history(
                    cycle_id=cycle_id,
                    file_sha256=f_sha,
                    file_page_hashes=f_page_hashes,
                    reports=prior_reports,
                )
                if cached_hit is not None:
                    cached_rep, cached_markers = cached_hit
                    cached_report_by_file_idx[file_idx] = cached_rep
                    cached_markers_by_file_idx[file_idx] = cached_markers

            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.rollback()

        # Filter pages that actually need Gemini OCR (excluding pre-failed and already-cached files)
        active_file_indices = [
            idx
            for idx in sorted(pages_by_file_idx.keys())
            if idx not in failed_files_by_idx and idx not in cached_markers_by_file_idx
        ]

        def _build_ocr_pages(file_indices: List[int]) -> Tuple[List[PreparedDocumentPage], Dict[int, int]]:
            pages_list: List[PreparedDocumentPage] = []
            page_to_file: Dict[int, int] = {}
            g_num = 1
            for f_idx in file_indices:
                for p in pages_by_file_idx[f_idx]:
                    re_p = PreparedDocumentPage(
                        page_id=p.page_id,
                        source_filename=p.source_filename,
                        file_index=f_idx,
                        page_index_in_file=p.page_index_in_file,
                        global_page_number=g_num,
                        mime_type=p.mime_type,
                        sha256_hash=p.sha256_hash,
                        raw_bytes=p.raw_bytes,
                    )
                    page_to_file[g_num] = f_idx
                    pages_list.append(re_p)
                    g_num += 1
            return pages_list, page_to_file

        reconciliation_output: Optional[VisionOcrReconciliationOutput] = None
        ocr_call_ids_collected: List[str] = []
        page_num_to_file_idx: Dict[int, int] = {}
        stage1_cache: Dict[str, VisionOcrPageExtraction] = {}
        cache_token = _STAGE1_PAGE_CACHE_VAR.set(stage1_cache)

        try:
            while active_file_indices:
                pages_to_ocr, page_num_to_file_idx = _build_ocr_pages(active_file_indices)
                try:
                    with audit_scope(
                        patient_id=resolved_patient_id,
                        cycle_id=cycle_id,
                        stage="preparatory_vision_ocr",
                        audit_service=getattr(self.gateway, "audit_service", None),
                    ) as ocr_audit_ctx:
                        reconciliation_output = await self._execute_ocr_with_lease_renewal(
                            cycle_id=cycle_id,
                            operation_signature=operation_signature,
                            lease_owner_id=lease_owner_id,
                            coro_factory=lambda p_list=pages_to_ocr: self.process_document_v2(
                                pages=p_list,
                                concurrency_limit=settings.lab_ocr_concurrency,
                            ),
                        )
                        ocr_call_ids_collected = list(ocr_audit_ctx.call_ids or [])
                    break
                except (LabVisionValidationError, GeminiGatewayError) as exc:
                    failed_f_idx = getattr(exc, "file_index", None)
                    if failed_f_idx is None and isinstance(exc, LabVisionValidationError) and exc.page_number is not None:
                        failed_f_idx = page_num_to_file_idx.get(exc.page_number)

                    # Partial batch isolation: if a specific file in a multi-file client batch failed
                    # while other valid files exist (either in active_file_indices or cached_markers_by_file_idx),
                    # isolate the failed file and continue with the remaining valid files!
                    can_isolate_partial = (
                        record_documents
                        and len(raw_files) > 1
                        and failed_f_idx is not None
                        and failed_f_idx in active_file_indices
                        and (len(active_file_indices) > 1 or len(cached_markers_by_file_idx) > 0)
                    )
                    if can_isolate_partial:
                        failed_files_by_idx[int(failed_f_idx)] = str(exc)
                        active_file_indices = [i for i in active_file_indices if i != failed_f_idx]
                        continue

                    # Entire operation failed: record error document records if record_documents=True
                    if record_documents:
                        self._persist_failed_documents_on_error(
                            cycle_id=cycle_id,
                            patient_id=resolved_patient_id,
                            raw_files=raw_files,
                            file_hashes=file_hashes,
                            file_mimes=file_mimes,
                            operation_id=operation_id,
                            document_fingerprint=document_fingerprint,
                            idempotency_key=clean_idempotency_key,
                            error_message=str(exc),
                        )
                    self._release_lab_ocr_cross_process_lease_safe(
                        cycle_id, operation_signature, lease_owner_id
                    )
                    raise
                except Exception as exc:
                    if record_documents:
                        self._persist_failed_documents_on_error(
                            cycle_id=cycle_id,
                            patient_id=resolved_patient_id,
                            raw_files=raw_files,
                            file_hashes=file_hashes,
                            file_mimes=file_mimes,
                            operation_id=operation_id,
                            document_fingerprint=document_fingerprint,
                            idempotency_key=clean_idempotency_key,
                            error_message=str(exc),
                        )
                    self._release_lab_ocr_cross_process_lease_safe(
                        cycle_id, operation_signature, lease_owner_id
                    )
                    raise
        finally:
            _STAGE1_PAGE_CACHE_VAR.reset(cache_token)

        if reconciliation_output is None:
            # All remaining active files failed, leaving only cached files (or none)
            if not cached_markers_by_file_idx:
                self._release_lab_ocr_cross_process_lease_safe(
                    cycle_id, operation_signature, lease_owner_id
                )
                first_err = next(iter(failed_files_by_idx.values()), "Laboratory Vision OCR failed.")
                raise LabVisionValidationError(first_err)
            reconciliation_output = VisionOcrReconciliationOutput(
                total_pages_reconciled=max(1, sum(len(pages_by_file_idx[i]) for i in cached_markers_by_file_idx)),
                document_metadata=VisionOcrDocumentMetadata(
                    page_count=max(1, sum(len(pages_by_file_idx[i]) for i in cached_markers_by_file_idx)),
                ),
                reconciled_markers=[],
                study_linkages=[],
            )

        doc_metadata = reconciliation_output.document_metadata
        doc_metadata.document_fingerprint = document_fingerprint

        # Resolve and normalize dates without blindly defaulting to today
        if sample_date_override and sample_date_override.strip():
            norm_ovr, is_v_ovr = normalize_lab_date(sample_date_override)
            doc_metadata.sample_date = norm_ovr if is_v_ovr else None
        else:
            norm_doc_d, _ = normalize_lab_date(doc_metadata.sample_date)
            doc_metadata.sample_date = norm_doc_d

        # Date assignment in _execute_process_lab_images_core:
        # - Manual `sample_date_override` always applies explicitly.
        # - Otherwise preserve ONLY Stage 1 provenance-verified `marker.sample_date`
        #   already validated by `validate_and_recover_reconciliation()`.
        # - NEVER auto-stamp `doc_metadata.sample_date` or P-03 `study_linkages.sample_date`
        #   onto markers without confirmed Stage 1 provenance (PROMPT-02/03 FAIL #3 fix).
        page_to_study_linkage: Dict[int, VisionOcrStudyLinkage] = {}
        for linkage in reconciliation_output.study_linkages:
            for p_num in linkage.page_numbers:
                page_to_study_linkage[p_num] = linkage
        has_multiple_studies = len(reconciliation_output.study_linkages) > 1

        newly_reconciled_markers: List[VisionOcrMarkerItem] = []
        for marker in reconciliation_output.reconciled_markers:
            if sample_date_override and sample_date_override.strip():
                marker_sample_date = doc_metadata.sample_date
            elif marker.sample_date and marker.sample_date.strip():
                norm_m_d, _ = normalize_lab_date(marker.sample_date)
                marker_sample_date = norm_m_d
            else:
                marker_sample_date = None

            marker.sample_date = marker_sample_date
            marker.evaluate_verification_requirement()
            newly_reconciled_markers.append(marker)

        # Combine cached markers (from previously processed files in a retried partial batch)
        # with newly reconciled markers (from newly processed files)
        cached_all_markers: List[VisionOcrMarkerItem] = []
        for f_idx in sorted(cached_markers_by_file_idx.keys()):
            for cm in cached_markers_by_file_idx[f_idx]:
                cm_copy = cm.model_copy(deep=True)
                cm_copy.evaluate_verification_requirement()
                cached_all_markers.append(cm_copy)

        all_reconciled_markers = cached_all_markers + newly_reconciled_markers
        confirmed_markers = [m for m in all_reconciled_markers if not m.requires_user_verification]
        unconfirmed_markers = [m for m in all_reconciled_markers if m.requires_user_verification]

        # Only newly extracted confirmed markers need to be ingested into laboratory_ledger
        newly_confirmed_markers = [m for m in newly_reconciled_markers if not m.requires_user_verification]
        newly_unconfirmed_markers = [m for m in newly_reconciled_markers if m.requires_user_verification]

        # Attribute markers per file_index for per-document status summaries and caching
        markers_by_file_idx: Dict[int, List[VisionOcrMarkerItem]] = {
            f_idx: list(m_list) for f_idx, m_list in cached_markers_by_file_idx.items()
        }
        for f_idx in active_file_indices:
            markers_by_file_idx.setdefault(f_idx, [])
        for m in newly_reconciled_markers:
            f_idx = page_num_to_file_idx.get(m.page_number or 1)
            if f_idx is None and len(active_file_indices) == 1:
                f_idx = active_file_indices[0]
            if f_idx is not None:
                markers_by_file_idx.setdefault(f_idx, []).append(m)

        file_markers_map: Dict[str, List[Dict[str, Any]]] = {
            file_hashes[f_idx]: [m.model_dump() for m in m_list]
            for f_idx, m_list in markers_by_file_idx.items()
        }
        processed_file_hashes = [
            file_hashes[i] for i in range(len(raw_files)) if i not in failed_files_by_idx
        ]
        processed_page_hashes = [
            p.sha256_hash
            for i in range(len(raw_files))
            if i not in failed_files_by_idx
            for p in pages_by_file_idx.get(i, [])
        ]

        has_partial_errors = len(failed_files_by_idx) > 0
        overall_status = "partial_success" if has_partial_errors else "processed"

        # Final atomic commit under ledger thread lock and uncommitted lease fencing
        def _commit_ocr_and_ledger() -> LabVisionIntakeClientResponse:
            max_intake_retries = 3
            with self.lab_revision_service._get_ledger_thread_lock(cycle_id):
                for intake_attempt in range(max_intake_retries + 1):
                    if intake_attempt > 0:
                        self.db.rollback()
                        self.db.expire_all()
                        time.sleep(0.02 * intake_attempt)

                    try:
                        now_dt = self._now_utc()
                        now_iso = now_dt.isoformat()

                        # 1. Uncommitted fencing check & delete of cross-process SQLite lease
                        self._verify_and_delete_lab_ocr_cross_process_lease_uncommitted(
                            cycle_id,
                            operation_signature,
                            lease_owner_id,
                        )

                        current_ledger_state = self.lab_revision_service.get_lab_ledger_state(
                            cycle_id, commit=False
                        )
                        prev_ledger_version = current_ledger_state.ledger_version
                        active_markers = current_ledger_state.active_markers

                        is_dup_study = (
                            self._is_reliable_study_duplicate(
                                confirmed_markers=newly_confirmed_markers,
                                doc_metadata=doc_metadata,
                                ledger_state=current_ledger_state,
                            )
                            if (
                                not is_correction
                                and current_ledger_state.ledger_version > 0
                                and newly_confirmed_markers
                                and not newly_unconfirmed_markers
                            )
                            else False
                        )

                        sorted_confirmed = sorted(confirmed_markers, key=lambda m: m.sample_date or "")
                        sorted_newly_confirmed = sorted(
                            newly_confirmed_markers, key=lambda m: m.sample_date or ""
                        )

                        shared_labs_table: Dict[str, Any] = {}
                        for marker in sorted_confirmed:
                            ref_dict = (
                                marker.reference_range.model_dump()
                                if marker.reference_range
                                else None
                            )
                            shared_labs_table[marker.marker_key] = {
                                "value": marker.raw_value,
                                "raw_value": marker.raw_value,
                                "numeric_value": marker.numeric_value,
                                "unit": marker.unit,
                                "sample_date": marker.sample_date,
                                "reference_range": ref_dict,
                                "is_critical_flag": marker.is_critical_flag,
                                "category_id": marker.category_id.value,
                                "category": marker.category_id.value,
                                "is_uncertain": marker.is_uncertain,
                                "uncertainty_note": marker.uncertainty_note,
                                "is_recognition_ambiguous": marker.is_recognition_ambiguous,
                                "row_id": marker.row_id,
                                "source_row_ids": marker.source_row_ids,
                                "page_number": marker.page_number,
                                "source_filename": marker.source_filename,
                            }

                        mutations: List[LabMarkerMutationItem] = []
                        if not is_dup_study:
                            for marker in sorted_newly_confirmed:
                                norm_key = self.lab_revision_service._normalize_marker_key(
                                    marker.marker_key
                                )
                                prior_active = active_markers.get(norm_key)

                                if prior_active is not None and is_correction:
                                    is_same_or_corrected_date = (
                                        prior_active.sample_date == marker.sample_date
                                        or prior_active.sample_date is None
                                        or (
                                            sample_date_override is not None
                                            and sample_date_override.strip() != ""
                                        )
                                    )
                                    if is_same_or_corrected_date:
                                        event_type = LabEventType.CORRECTION
                                        supersedes_id = prior_active.observation_id
                                        corr_reason = "Correction verified via laboratory report scan"
                                    else:
                                        event_type = LabEventType.NEW_STUDY
                                        supersedes_id = None
                                        corr_reason = None
                                elif prior_active is not None:
                                    event_type = LabEventType.NEW_STUDY
                                    supersedes_id = None
                                    corr_reason = None
                                else:
                                    event_type = (
                                        LabEventType.INITIAL
                                        if current_ledger_state.ledger_version == 0
                                        else LabEventType.NEW_STUDY
                                    )
                                    supersedes_id = None
                                    corr_reason = None

                                linked_study_for_mut = (
                                    page_to_study_linkage.get(marker.page_number)
                                    if marker.page_number is not None
                                    else None
                                )
                                resolved_marker_study_id = (
                                    linked_study_for_mut.study_id
                                    if linked_study_for_mut is not None
                                    else (None if has_multiple_studies else doc_metadata.order_id)
                                )

                                mutations.append(
                                    LabMarkerMutationItem(
                                        marker_key=marker.marker_key,
                                        display_name=marker.original_name,
                                        event_type=event_type,
                                        value=marker.raw_value,
                                        unit=marker.unit,
                                        sample_date=marker.sample_date,
                                        reference_range=marker.reference_range,
                                        supersedes_observation_id=supersedes_id,
                                        correction_reason=corr_reason,
                                        is_critical_flag=marker.is_critical_flag,
                                        is_uncertain=marker.is_uncertain,
                                        uncertainty_note=marker.uncertainty_note,
                                        is_recognition_ambiguous=marker.is_recognition_ambiguous,
                                        study_id=resolved_marker_study_id,
                                        category_id=marker.category_id,
                                    )
                                )

                        confirmed_observations: List[Dict[str, Any]] = []
                        for marker in sorted_confirmed:
                            linked_study_for_obs = (
                                page_to_study_linkage.get(marker.page_number)
                                if marker.page_number is not None
                                else None
                            )
                            resolved_obs_study_id = (
                                linked_study_for_obs.study_id
                                if linked_study_for_obs is not None
                                else (None if has_multiple_studies else doc_metadata.order_id)
                            )
                            confirmed_observations.append({
                                "marker_key": marker.marker_key,
                                "display_name": marker.original_name,
                                "value": marker.raw_value,
                                "raw_value": marker.raw_value,
                                "numeric_value": marker.numeric_value,
                                "unit": marker.unit,
                                "sample_date": marker.sample_date,
                                "category_id": marker.category_id.value,
                                "reference_range": (
                                    marker.reference_range.model_dump()
                                    if marker.reference_range
                                    else None
                                ),
                                "is_critical_flag": marker.is_critical_flag,
                                "is_uncertain": marker.is_uncertain,
                                "uncertainty_note": marker.uncertainty_note,
                                "is_recognition_ambiguous": marker.is_recognition_ambiguous,
                                "study_id": resolved_obs_study_id,
                                "row_id": marker.row_id,
                                "source_row_ids": marker.source_row_ids,
                                "page_number": marker.page_number,
                                "source_filename": marker.source_filename,
                            })

                        # Build per-document technical status summaries
                        doc_summaries: List[LabDocumentStatusSummary] = []
                        for f_idx, (fn, f_bytes) in enumerate(raw_files):
                            f_sha = file_hashes[f_idx]
                            f_mime = file_mimes[f_idx]
                            doc_id = f"doc_{f_sha[:16]}"
                            if f_idx in failed_files_by_idx:
                                doc_summaries.append(
                                    LabDocumentStatusSummary(
                                        document_id=doc_id,
                                        file_sha256=f_sha,
                                        document_fingerprint=document_fingerprint,
                                        mime_type=f_mime,
                                        status=LabDocumentStatus.ERROR.value,
                                        has_error=True,
                                        error_message=failed_files_by_idx[f_idx],
                                        extracted_markers_count=0,
                                        confirmed_markers_count=0,
                                        requires_verification_count=0,
                                        is_duplicate=False,
                                        operation_id=operation_id,
                                    )
                                )
                            else:
                                f_markers = markers_by_file_idx.get(f_idx, [])
                                f_conf = [m for m in f_markers if not m.requires_user_verification]
                                f_unconf = [m for m in f_markers if m.requires_user_verification]
                                doc_summaries.append(
                                    LabDocumentStatusSummary(
                                        document_id=doc_id,
                                        file_sha256=f_sha,
                                        document_fingerprint=document_fingerprint,
                                        mime_type=f_mime,
                                        status=LabDocumentStatus.PROCESSED.value,
                                        has_error=False,
                                        error_message=None,
                                        extracted_markers_count=len(f_markers),
                                        confirmed_markers_count=len(f_conf),
                                        requires_verification_count=len(f_unconf),
                                        is_duplicate=(f_idx in cached_markers_by_file_idx),
                                        operation_id=operation_id,
                                    )
                                )

                        processed_docs_cnt = sum(1 for d in doc_summaries if not d.has_error)
                        failed_docs_cnt = sum(1 for d in doc_summaries if d.has_error)

                        # 2. Persist server_only preparatory_vision_ocr report (flushed, NOT committed)
                        ocr_payload: Dict[str, Any] = {
                            "agent_role": AegisAgentRole.VISION_OCR.value,
                            "critical_flag_provenance": "source_only_v1",
                            "operation_id": operation_id,
                            "operation_signature": operation_signature,
                            "document_fingerprint": document_fingerprint,
                            "idempotency_key": clean_idempotency_key,
                            "is_correction": bool(is_correction),
                            "sample_date_override": norm_sample_date,
                            "status": overall_status,
                            "has_partial_errors": has_partial_errors,
                            "processed_documents_count": processed_docs_cnt,
                            "failed_documents_count": failed_docs_cnt,
                            "document_metadata": doc_metadata.model_dump(),
                            "extracted_count": len(all_reconciled_markers),
                            "confirmed_count": len(confirmed_markers),
                            "unconfirmed_count": len(unconfirmed_markers),
                            "shared_labs_table": shared_labs_table,
                            "confirmed_observations": confirmed_observations,
                            "unconfirmed_markers": [m.model_dump() for m in unconfirmed_markers],
                            "markers": [m.model_dump() for m in all_reconciled_markers],
                            "study_linkages": [
                                s.model_dump() for s in reconciliation_output.study_linkages
                            ],
                            "file_hashes": processed_file_hashes,
                            "file_markers_map": file_markers_map,
                            "page_hashes": processed_page_hashes,
                            "documents": [d.model_dump() for d in doc_summaries],
                            "lease_owner_id": lease_owner_id,
                            "ingested_at": now_iso,
                        }
                        ocr_report = self.report_repo.create_next_version(
                            cycle_id=cycle_id,
                            model=resolve_gateway_report_model(
                                self.gateway,
                                GeminiModelRole.FLASH,
                                GeminiClinicalTask.LAB_RECONCILER,
                            ),
                            report_type=PREPARATORY_OCR_REPORT_TYPE,
                            privacy_level=PrivacyLevel.SERVER_ONLY,
                            content=ocr_payload,
                            created_at=now_dt,
                            commit=False,
                        )
                        if ocr_call_ids_collected:
                            try:
                                from app.services.audit_trail_service import get_audit_trail_service
                                _ocr_audit_svc = getattr(self.gateway, "audit_service", None) or get_audit_trail_service()
                                if getattr(_ocr_audit_svc, "enabled", False):
                                    for _ocr_cid in ocr_call_ids_collected:
                                        _ocr_audit_svc.link_report(
                                            call_id=_ocr_cid,
                                            report_id=ocr_report.report_id,
                                            patient_id=resolved_patient_id,
                                            cycle_id=cycle_id,
                                            privacy_level=PrivacyLevel.SERVER_ONLY.value,
                                            report_type=PREPARATORY_OCR_REPORT_TYPE,
                                            version=ocr_report.version,
                                        )
                            except Exception:
                                pass

                        for d_sum in doc_summaries:
                            if not d_sum.has_error:
                                d_sum.ocr_report_id = ocr_report.report_id

                        # 3. Ingest ONLY confirmed markers into versioned laboratory_ledger (flushed, NOT committed)
                        if current_ledger_state.ledger_version == 0 and mutations:
                            updated_state = self.lab_revision_service.get_lab_ledger_state(
                                cycle_id, commit=False
                            )
                            ledger_version = updated_state.ledger_version
                            has_unreviewed = updated_state.has_unreviewed_lab_changes
                        elif mutations:
                            updated_state = self.lab_revision_service.upsert_laboratory_markers(
                                cycle_id=cycle_id,
                                mutations=mutations,
                                commit=False,
                            )
                            ledger_version = updated_state.ledger_version
                            has_unreviewed = updated_state.has_unreviewed_lab_changes
                        else:
                            ledger_version = current_ledger_state.ledger_version
                            has_unreviewed = current_ledger_state.has_unreviewed_lab_changes

                        # 4. When record_documents=True (client intake endpoint), persist LabDocumentRecord
                        # and pending task inside the same single atomic transaction!
                        if record_documents:
                            existing_docs = self._get_document_records_fresh(cycle_id)
                            existing_by_hash = {d.file_sha256: d for d in existing_docs}
                            for f_idx, (fn, f_bytes) in enumerate(raw_files):
                                d_sum = doc_summaries[f_idx]
                                self._upsert_document_record_uncommitted(
                                    cycle_id=cycle_id,
                                    patient_id=resolved_patient_id,
                                    filename=fn,
                                    mime_type=d_sum.mime_type,
                                    file_sha256=d_sum.file_sha256,
                                    raw_bytes=f_bytes,
                                    status=(
                                        LabDocumentStatus.ERROR
                                        if d_sum.has_error
                                        else LabDocumentStatus.PROCESSED
                                    ),
                                    error_message=d_sum.error_message,
                                    extracted_markers_count=d_sum.extracted_markers_count,
                                    confirmed_markers_count=d_sum.confirmed_markers_count,
                                    requires_verification_count=d_sum.requires_verification_count,
                                    ocr_report_id=ocr_report.report_id if not d_sum.has_error else None,
                                    operation_id=operation_id,
                                    document_fingerprint=document_fingerprint,
                                    idempotency_key=clean_idempotency_key,
                                    existing_docs_by_hash=existing_by_hash,
                                    now_dt=now_dt,
                                )

                            # Meaningful change only if initial ledger was created or active_markers actually changed
                            # (prevents rejected older/same-date OCR re-uploads over user corrections from resetting debounce)
                            active_changed = (
                                prev_ledger_version == 0
                                or (
                                    mutations
                                    and updated_state.active_markers != current_ledger_state.active_markers
                                )
                            )
                            is_meaningful = (ledger_version > prev_ledger_version) and active_changed
                            pending_doc_ids = [
                                d.document_id
                                for d in existing_by_hash.values()
                                if d.status in (LabDocumentStatus.UPLOADED, LabDocumentStatus.PROCESSING)
                            ]
                            self._update_pending_task_uncommitted(
                                cycle_id=cycle_id,
                                patient_id=resolved_patient_id,
                                is_meaningful_change=is_meaningful,
                                target_ledger_version=ledger_version,
                                has_pending_ocr=len(pending_doc_ids) > 0,
                                pending_doc_ids=pending_doc_ids,
                                now_dt=now_dt,
                            )

                        # 5. Exactly ONE atomic commit at the end of successful intake
                        self.db.commit()
                        break
                    except (
                        ConsiliumConcurrencyConflictError,
                        ReportVersionConflictError,
                        OperationalError,
                        IntegrityError,
                    ) as exc:
                        self.db.rollback()
                        if "execution lease" in str(exc).lower():
                            raise
                        if intake_attempt < max_intake_retries:
                            continue
                        self._release_lab_ocr_cross_process_lease_safe(
                            cycle_id, operation_signature, lease_owner_id
                        )
                        raise
                    except Exception:
                        self.db.rollback()
                        self._release_lab_ocr_cross_process_lease_safe(
                            cycle_id, operation_signature, lease_owner_id
                        )
                        raise

                return LabVisionIntakeClientResponse(
                    cycle_id=cycle_id,
                    patient_id=resolved_patient_id,
                    operation_id=operation_id,
                    report_id=ocr_report.report_id,
                    document_fingerprint=document_fingerprint,
                    operation_signature=operation_signature,
                    idempotency_key=clean_idempotency_key,
                    idempotent_replay=False,
                    is_in_flight=False,
                    status=overall_status,
                    has_partial_errors=has_partial_errors,
                    processed_documents_count=processed_docs_cnt,
                    failed_documents_count=failed_docs_cnt,
                    ledger_version=ledger_version,
                    extracted_count=len(all_reconciled_markers),
                    confirmed_count=len(confirmed_markers),
                    requires_verification_count=len(unconfirmed_markers),
                    document_metadata=doc_metadata,
                    markers=all_reconciled_markers,
                    confirmed_markers=confirmed_markers,
                    unconfirmed_markers=unconfirmed_markers,
                    documents=doc_summaries,
                    has_unreviewed_lab_changes=has_unreviewed,
                )

        if hold_gate_lock_during_io:
            return _commit_ocr_and_ledger()
        async with gate_lock:
            return _commit_ocr_and_ledger()

    def _persist_failed_documents_on_error(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        raw_files: List[Tuple[str, bytes]],
        file_hashes: List[str],
        file_mimes: List[str],
        operation_id: str,
        document_fingerprint: str,
        idempotency_key: Optional[str],
        error_message: str,
    ) -> None:
        try:
            self.db.rollback()
            now_dt = self._now_utc()
            existing_docs = self._get_document_records_fresh(cycle_id)
            existing_by_hash = {d.file_sha256: d for d in existing_docs}
            for f_idx, (fn, f_bytes) in enumerate(raw_files):
                f_sha = file_hashes[f_idx]
                f_mime = file_mimes[f_idx]
                existing = existing_by_hash.get(f_sha)
                # Do not overwrite an already-PROCESSED document record with ERROR
                if existing is not None and existing.status == LabDocumentStatus.PROCESSED:
                    continue
                self._upsert_document_record_uncommitted(
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    filename=fn,
                    mime_type=f_mime,
                    file_sha256=f_sha,
                    raw_bytes=f_bytes,
                    status=LabDocumentStatus.ERROR,
                    error_message=error_message,
                    extracted_markers_count=0,
                    confirmed_markers_count=0,
                    requires_verification_count=0,
                    ocr_report_id=None,
                    operation_id=operation_id,
                    document_fingerprint=document_fingerprint,
                    idempotency_key=idempotency_key,
                    existing_docs_by_hash=existing_by_hash,
                    now_dt=now_dt,
                )
            self.db.commit()
        except Exception:
            self.db.rollback()

    def _record_legacy_duplicate_if_distinct_filename(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        raw_files: List[Tuple[str, bytes]],
        file_hashes: List[str],
        file_mimes: List[str],
        ocr_report_id: Optional[str],
        operation_id: str,
        document_fingerprint: str,
    ) -> None:
        """
        When a legacy client (without Idempotency-Key) uploads an exact byte duplicate under a NEW
        filename (e.g. 'blood_report_1_copy.jpg' vs 'blood_report_1.jpg'), records at most one
        deterministic DUPLICATE LabDocumentRecord for that filename while skipping Gemini OCR.
        Technical retries with the same filename or with an Idempotency-Key never create duplicate records.
        """
        try:
            now_dt = self._now_utc()
            now_iso = now_dt.isoformat()
            existing_docs = self._get_document_records_fresh(cycle_id)
            existing_ids = {d.document_id for d in existing_docs}
            created_any = False

            for f_idx, (fn, f_bytes) in enumerate(raw_files):
                f_sha = file_hashes[f_idx]
                f_mime = file_mimes[f_idx]
                orig = next(
                    (
                        d
                        for d in existing_docs
                        if d.file_sha256 == f_sha
                        and not d.is_duplicate
                        and d.status != LabDocumentStatus.ERROR
                    ),
                    None,
                )
                if orig is None or orig.filename == fn:
                    continue
                fn_hash = hashlib.sha256(fn.encode("utf-8")).hexdigest()[:8]
                dup_id = f"doc_dup_{f_sha[:12]}_{fn_hash}"
                if dup_id in existing_ids:
                    continue
                dup_record = LabDocumentRecord(
                    document_id=dup_id,
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    filename=fn,
                    mime_type=f_mime,
                    file_sha256=f_sha,
                    byte_size=len(f_bytes),
                    raw_data_base64=None,
                    status=LabDocumentStatus.DUPLICATE,
                    error_message=None,
                    uploaded_at_utc=now_iso,
                    processed_at_utc=now_iso,
                    extracted_markers_count=0,
                    confirmed_markers_count=0,
                    requires_verification_count=0,
                    ocr_report_id=ocr_report_id or orig.ocr_report_id,
                    operation_id=operation_id,
                    document_fingerprint=document_fingerprint,
                    idempotency_key=None,
                    is_duplicate=True,
                    duplicate_of_document_id=orig.document_id,
                )
                self.report_repo.create_next_version(
                    cycle_id=cycle_id,
                    model="aegis-lab-intake",
                    report_type=LAB_DOCUMENT_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                    content=dup_record.model_dump(),
                    created_at=now_dt,
                    commit=False,
                )
                existing_ids.add(dup_id)
                created_any = True

            if created_any:
                self.db.commit()
        except Exception:
            self.db.rollback()
