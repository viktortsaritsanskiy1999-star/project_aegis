from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
import tarfile
import tempfile
import threading
from typing import TYPE_CHECKING, Any, Dict, Generator, List, Mapping, Optional, Tuple
import uuid

from app.config import settings
from app.schemas.audit import (
    AuditAttemptRecord,
    AuditLinkedReportRef,
    AuditRecord,
    AuditRecordSummary,
    ClinicalReviewStatus,
)

if TYPE_CHECKING:
    from app.security.encryption import EncryptionContext, EncryptionService

logger = logging.getLogger("aegis.audit_trail")

_SAFE_ID_REGEX = re.compile(r"^[a-zA-Z0-9_\-]+$")

_SECRET_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z\-_]{35}"),  # Google API keys
    re.compile(r"Bearer\s+[A-Za-z0-9\-\._~\+\/]+=*", re.IGNORECASE),  # Bearer tokens
    re.compile(r"eyJ[A-Za-z0-9\-_=]+\.eyJ[A-Za-z0-9\-_=]+\.[A-Za-z0-9\-_=]+"),  # JWT tokens
    re.compile(r"(x-goog-api-key\s*[:=]\s*)[^\s,;\"']+", re.IGNORECASE),
    re.compile(r"(authorization\s*[:=]\s*)[^\r\n,;\"']+", re.IGNORECASE),
]

_EMERGENCY_CRITICAL_STAGES = frozenset(
    {
        "athena_mode2_alert",
        "athena_manual_sos",
        "athena_emergency",
        "mode2_alert",
    }
)

_CALL_LOCKS_GUARD = threading.Lock()
_CALL_LOCKS: Dict[str, threading.Lock] = {}

_GIT_REVISION_CACHED: Optional[str] = None
_GIT_REVISION_RESOLVED: bool = False


def _get_call_lock(call_id: str) -> threading.Lock:
    with _CALL_LOCKS_GUARD:
        lock = _CALL_LOCKS.get(call_id)
        if lock is None:
            # Bound cache growth in long-lived server processes without evicting held locks
            if len(_CALL_LOCKS) > 8192:
                unlocked_keys = [k for k, lk in _CALL_LOCKS.items() if not lk.locked()]
                for k in unlocked_keys[: len(unlocked_keys) // 2 or len(unlocked_keys)]:
                    _CALL_LOCKS.pop(k, None)
            lock = threading.Lock()
            _CALL_LOCKS[call_id] = lock
        return lock


def get_git_revision() -> Optional[str]:
    """
    Returns the current Git commit SHA or build revision without spawning subprocesses.
    Checks AEGIS_BUILD_REVISION / GIT_COMMIT env vars first, then walks up to `.git/HEAD`.
    Returns None cleanly if unavailable (never fabricates a revision).
    """
    global _GIT_REVISION_CACHED, _GIT_REVISION_RESOLVED
    if _GIT_REVISION_RESOLVED:
        return _GIT_REVISION_CACHED

    for env_key in ("AEGIS_BUILD_REVISION", "GIT_COMMIT", "AEGIS_GIT_COMMIT"):
        val = os.environ.get(env_key, "").strip()
        if val:
            _GIT_REVISION_CACHED = val[:64]
            _GIT_REVISION_RESOLVED = True
            return _GIT_REVISION_CACHED

    try:
        cur = Path(__file__).resolve()
        for parent in [cur.parent, *cur.parents]:
            git_dir = parent / ".git"
            if git_dir.is_dir():
                head_file = git_dir / "HEAD"
                if head_file.is_file():
                    head_txt = head_file.read_text(encoding="utf-8", errors="ignore").strip()
                    if head_txt.startswith("ref:"):
                        ref_rel = head_txt.split(":", 1)[1].strip()
                        ref_path = git_dir / ref_rel
                        if ref_path.is_file():
                            sha = ref_path.read_text(encoding="utf-8", errors="ignore").strip()
                            if sha:
                                _GIT_REVISION_CACHED = sha[:64]
                                _GIT_REVISION_RESOLVED = True
                                return _GIT_REVISION_CACHED
                        packed_refs = git_dir / "packed-refs"
                        if packed_refs.is_file():
                            for line in packed_refs.read_text(encoding="utf-8", errors="ignore").splitlines():
                                if line.startswith("#") or not line.strip():
                                    continue
                                parts = line.split()
                                if len(parts) >= 2 and parts[1] == ref_rel:
                                    _GIT_REVISION_CACHED = parts[0][:64]
                                    _GIT_REVISION_RESOLVED = True
                                    return _GIT_REVISION_CACHED
                    elif re.fullmatch(r"[0-9a-fA-F]{7,64}", head_txt):
                        _GIT_REVISION_CACHED = head_txt[:64]
                        _GIT_REVISION_RESOLVED = True
                        return _GIT_REVISION_CACHED
                break
    except Exception:
        pass

    _GIT_REVISION_CACHED = None
    _GIT_REVISION_RESOLVED = True
    return None


def redact_sensitive_text(text: Optional[str]) -> Optional[str]:
    """Redacts API keys, tokens, authorization headers, and secrets from text."""
    if not text or not isinstance(text, str):
        return text
    scrubbed = text
    for secret in (
        getattr(settings, "gemini_api_key", None),
        getattr(settings, "api_secret", None),
        getattr(settings, "pairing_secret", None),
        getattr(settings, "jwt_secret", None),
    ):
        if secret and len(secret) > 4 and secret != "YOUR_API_KEY_HERE":
            scrubbed = scrubbed.replace(secret, "[REDACTED_SECRET]")
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 1:
            scrubbed = pat.sub(r"\1[REDACTED_CREDENTIAL]", scrubbed)
        else:
            scrubbed = pat.sub("[REDACTED_CREDENTIAL]", scrubbed)
    return scrubbed


def redact_sensitive_data(data: Any) -> Any:
    """Recursively redacts secrets in dicts, lists, and strings."""
    if isinstance(data, str):
        return redact_sensitive_text(data)
    elif isinstance(data, dict):
        return {k: redact_sensitive_data(v) for k, v in data.items()}
    elif isinstance(data, list):
        return [redact_sensitive_data(v) for v in data]
    return data


def _is_emergency_critical_record(record: AuditRecord) -> bool:
    """
    Identifies critical emergency / Mode 2 invocations where audit storage failure
    must degrade safely (never writing plaintext and never claiming success) without
    blocking the life-safety medical response.
    """
    stage_l = (record.stage or "").strip().lower()
    task_l = (record.clinical_task or "").strip().lower()
    return (
        stage_l in _EMERGENCY_CRITICAL_STAGES
        or task_l == "athena_mode2_alert"
        or bool(record.episode_id and "emergency" in stage_l)
    )


class AuditStorageError(Exception):
    """Raised when atomic audit trail write or retrieval fails."""


@dataclass
class AuditContext:
    """Thread-safe / async-safe inference context propagated across service calls."""

    patient_id: str
    cycle_id: str
    sprint_id: Optional[str] = None
    session_id: Optional[str] = None
    stage: str = "general"
    input_context_summary: Optional[Dict[str, Any]] = None
    report_id: Optional[str] = None
    last_call_id: Optional[str] = None
    call_ids: Optional[List[str]] = None
    audit_service: Optional[Any] = None
    # HR-05 Phase 3 traceability metadata
    thread_id: Optional[str] = None
    episode_id: Optional[str] = None
    prompt_builder: Optional[str] = None
    source_report_ids: Optional[List[str]] = None
    source_call_ids: Optional[List[str]] = None
    multimodal_refs: Optional[List[Dict[str, Any]]] = None
    audit_degraded: bool = False
    audit_error: Optional[str] = None

    def __post_init__(self):
        if self.call_ids is None:
            self.call_ids = []
        if self.source_report_ids is None:
            self.source_report_ids = []
        if self.source_call_ids is None:
            self.source_call_ids = []


# ContextVar for async-safe propagation
_current_audit_context: ContextVar[Optional[AuditContext]] = ContextVar(
    "_current_audit_context", default=None
)


def get_current_audit_context() -> Optional[AuditContext]:
    """Retrieves the active audit context from ContextVar if set."""
    return _current_audit_context.get()


def set_current_audit_context(context: Optional[AuditContext]):
    """Sets the active audit context."""
    return _current_audit_context.set(context)


def reset_current_audit_context(token):
    """Resets the active audit context using the token returned by set_current_audit_context."""
    if token is not None:
        _current_audit_context.reset(token)


@contextmanager
def audit_scope(
    patient_id: str,
    cycle_id: str,
    sprint_id: Optional[str] = None,
    session_id: Optional[str] = None,
    stage: str = "general",
    input_context_summary: Optional[Dict[str, Any]] = None,
    report_id: Optional[str] = None,
    *,
    thread_id: Optional[str] = None,
    episode_id: Optional[str] = None,
    prompt_builder: Optional[str] = None,
    source_report_ids: Optional[List[str]] = None,
    source_call_ids: Optional[List[str]] = None,
    multimodal_refs: Optional[List[Dict[str, Any]]] = None,
    audit_service: Optional[Any] = None,
) -> Generator[AuditContext, None, None]:
    """
    Context manager to bind an inference session to patient/cycle/stage/thread/episode
    for transparent, zero-signature-break audit recording.
    Inherits `audit_service` from an enclosing `AuditContext` when nested.
    """
    parent_ctx = _current_audit_context.get()
    inherited_svc = audit_service if audit_service is not None else (
        parent_ctx.audit_service if parent_ctx is not None else None
    )
    ctx = AuditContext(
        patient_id=patient_id,
        cycle_id=cycle_id,
        sprint_id=sprint_id,
        session_id=session_id,
        stage=stage,
        input_context_summary=input_context_summary,
        report_id=report_id,
        audit_service=inherited_svc,
        thread_id=thread_id,
        episode_id=episode_id,
        prompt_builder=prompt_builder,
        source_report_ids=list(source_report_ids) if source_report_ids else [],
        source_call_ids=list(source_call_ids) if source_call_ids else [],
        multimodal_refs=list(multimodal_refs) if multimodal_refs else None,
    )
    token = _current_audit_context.set(ctx)
    try:
        yield ctx
    finally:
        # Propagate call_ids upward if nested inside a parent audit scope
        if parent_ctx is not None and ctx.call_ids:
            if parent_ctx.call_ids is None:
                parent_ctx.call_ids = []
            for cid in ctx.call_ids:
                if cid not in parent_ctx.call_ids:
                    parent_ctx.call_ids.append(cid)
            if ctx.last_call_id:
                parent_ctx.last_call_id = ctx.last_call_id
        _current_audit_context.reset(token)


class AuditTrailService:
    """
    Local file-based encrypted clinical audit trail service.
    Guarantees:
    - Path traversal prevention
    - AES-256-GCM AEAD encryption at rest with AAD bound to (clinical_ai_audit_trail, call_id, patient_id, cycle_id)
    - Zero silent plaintext fallback in target server configuration or when encryption is required
    - Atomic write via unique temporary file + fsync + os.replace
    - Overwrite protection (FileExistsError unless overwrite=True)
    - Per-call_id locking for concurrent one-to-many report linking and retry append
    - Separate verbatim raw model output, structured output, retry history, and multimodal refs
    - Safe non-blocking degradation for emergency/Mode 2 if audit storage is unavailable
    """

    def __init__(
        self,
        storage_dir: Optional[str | Path] = None,
        enabled: Optional[bool] = None,
        strict_test_mode: Optional[bool] = None,
        encryption_service: Optional["EncryptionService"] = None,
    ) -> None:
        from app.database import is_test_execution_context

        if (
            storage_dir is None
            and settings.audit_storage_dir == "backend/data/audit_trail"
            and not os.environ.get("AEGIS_AUDIT_STORAGE_DIR", "").strip()
            and is_test_execution_context()
        ):
            self.storage_dir = (
                Path(tempfile.gettempdir()) / f"aegis_test_audit_trail_{os.getpid()}"
            ).resolve()
        else:
            raw_path = str(storage_dir or settings.audit_storage_dir)
            path_obj = Path(raw_path)
            if not path_obj.is_absolute():
                backend_dir = Path(__file__).resolve().parents[2]
                clean_rel = raw_path.replace("\\", "/")
                if clean_rel.startswith("backend/"):
                    clean_rel = clean_rel[8:]
                self.storage_dir = (backend_dir / clean_rel).resolve()
            else:
                self.storage_dir = path_obj.resolve()
        self.enabled = (
            enabled if enabled is not None else settings.enable_clinical_audit
        )
        self.strict_test_mode = (
            strict_test_mode
            if strict_test_mode is not None
            else settings.audit_strict_test_mode
        )
        self._encryption_service = encryption_service
        self.last_write_succeeded: Optional[bool] = None
        self.last_write_error: Optional[str] = None

    def validate_startup_configuration(self) -> None:
        """
        Fail-closed startup check for target server configuration:
        When clinical audit is enabled in non-test runtime (or when require_data_encryption=True),
        an active AES-256-GCM encryption service MUST be configured so clinical audit records
        can never fall back to plaintext on disk.
        """
        if not self.enabled:
            return
        from app.database import is_test_execution_context
        from app.security.encryption import EncryptionError

        enc = self._get_encryption_service()
        if enc is None and (bool(settings.require_data_encryption) or not is_test_execution_context()):
            raise EncryptionError(
                "Clinical AI Audit Trail startup check failed: AEGIS_ENABLE_CLINICAL_AUDIT=true "
                "requires active AES-256-GCM encryption (AEGIS_DATA_ENCRYPTION_KEYS / "
                "AEGIS_ACTIVE_ENCRYPTION_KID). Plaintext fallback is forbidden."
            )

    def _get_encryption_service(self) -> Optional["EncryptionService"]:
        if self._encryption_service is not None:
            return self._encryption_service
        from app.security.orm_encryption import get_active_encryption_service

        return get_active_encryption_service()

    def _build_audit_encryption_context(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        call_id: str,
    ) -> "EncryptionContext":
        from app.security.encryption import EncryptionContext

        return EncryptionContext(
            table="clinical_ai_audit_trail",
            record_id=self.validate_identifier(call_id, "call_id"),
            patient_id=self.validate_identifier(patient_id, "patient_id"),
            cycle_id=self.validate_identifier(cycle_id, "cycle_id"),
        )

    def _read_and_decrypt_record_dict(self, file_path: Path) -> Dict[str, Any]:
        """
        Reads an audit trail JSON file from disk and decrypts its AES-256-GCM AEAD envelope
        when encryption is active.
        - Fails closed (raises EncryptionError) on missing key, wrong key, unknown kid,
          tampered ciphertext, AAD mismatch (file moved across patient/cycle/call_id),
          or plaintext legacy files when allow_plaintext_legacy_read is False.
        - Never leaks plaintext medical content or key material in exception messages.
        """
        from app.security.encryption import (
            ENVELOPE_MARKER_KEY,
            EncryptionConfigurationError,
            EncryptionFormatError,
            is_encrypted_envelope,
        )

        with open(file_path, "r", encoding="utf-8") as f:
            raw_data = json.load(f)

        file_call = file_path.stem
        file_cyc = file_path.parent.name
        file_pat = file_path.parent.parent.name
        ctx = self._build_audit_encryption_context(
            patient_id=file_pat,
            cycle_id=file_cyc,
            call_id=file_call,
        )
        svc = self._get_encryption_service()
        if svc is None:
            if is_encrypted_envelope(raw_data) or (
                isinstance(raw_data, Mapping) and ENVELOPE_MARKER_KEY in raw_data
            ):
                raise EncryptionConfigurationError(
                    "Encrypted clinical audit record encountered while data encryption keys are not configured."
                )
            if not isinstance(raw_data, dict):
                raise EncryptionFormatError("Clinical audit record is not a valid JSON object.")
            return raw_data

        decoded, _ = svc.decrypt_json_for_migration(
            raw_data,
            context=ctx,
            allow_plaintext_legacy=bool(settings.allow_plaintext_legacy_read),
        )
        if not isinstance(decoded, dict):
            raise EncryptionFormatError("Decrypted clinical audit record is not a valid JSON object.")
        return decoded

    def validate_identifier(self, identifier: str, param_name: str = "identifier") -> str:
        """
        Validates an identifier to strictly forbid path traversal, separators, or invalid characters.
        """
        if not isinstance(identifier, str) or not identifier.strip():
            raise ValueError(f"Invalid {param_name}: identifier must be a non-empty string.")

        clean = identifier.strip()
        if ".." in clean or "/" in clean or "\\" in clean or "\0" in clean:
            raise ValueError(
                f"Path traversal detected in {param_name}: '{identifier}' contains forbidden characters."
            )

        if not _SAFE_ID_REGEX.match(clean):
            raise ValueError(
                f"Invalid {param_name}: '{identifier}' contains characters outside [a-zA-Z0-9_-]."
            )

        return clean

    def _resolve_record_path(self, patient_id: str, cycle_id: str, call_id: str) -> Path:
        """Resolves target file path and strictly verifies it remains within storage_dir."""
        clean_pat = self.validate_identifier(patient_id, "patient_id")
        clean_cyc = self.validate_identifier(cycle_id, "cycle_id")
        clean_call = self.validate_identifier(call_id, "call_id")

        target_dir = self.storage_dir / clean_pat / clean_cyc
        target_path = target_dir / f"{clean_call}.json"

        # Verify no escape from storage_dir
        try:
            target_path.resolve().relative_to(self.storage_dir)
        except ValueError as exc:
            raise ValueError(
                f"Path traversal detected: resolved path escapes audit root: {target_path}"
            ) from exc

        return target_path

    @staticmethod
    def _redact_record_in_place(record: AuditRecord) -> None:
        """Redacts credentials and secrets across all fields of an AuditRecord."""
        record.prompt = redact_sensitive_text(record.prompt)
        record.system_instruction = redact_sensitive_text(record.system_instruction)
        record.raw_response_text = redact_sensitive_text(record.raw_response_text) or ""
        record.cleaned_json_text = redact_sensitive_text(record.cleaned_json_text)
        record.validation_error = redact_sensitive_text(record.validation_error)
        if record.parsed_json is not None:
            record.parsed_json = redact_sensitive_data(record.parsed_json)
        if record.input_context_summary is not None:
            record.input_context_summary = redact_sensitive_data(record.input_context_summary)
        if record.structured_contents is not None:
            record.structured_contents = redact_sensitive_data(record.structured_contents)
        if record.request_params is not None:
            record.request_params = redact_sensitive_data(record.request_params)
        if record.error_diagnostic_log:
            record.error_diagnostic_log = redact_sensitive_text(record.error_diagnostic_log)
        if record.attempts:
            for att in record.attempts:
                if att.raw_response_text is not None:
                    att.raw_response_text = redact_sensitive_text(att.raw_response_text)
                if att.error_message is not None:
                    att.error_message = redact_sensitive_text(att.error_message)

    def _mark_active_context_degraded(self, error_msg: str) -> None:
        self.last_write_succeeded = False
        self.last_write_error = error_msg
        active_ctx = get_current_audit_context()
        if active_ctx is not None:
            active_ctx.audit_degraded = True
            active_ctx.audit_error = error_msg

    def record_call(
        self,
        record: AuditRecord,
        overwrite: bool = False,
    ) -> Path:
        """
        Atomically records an audit record to disk.
        Uses write-to-temp + fsync + os.replace pattern.
        - Never allows silent plaintext fallback when encryption is required or in target
          server configuration (non-test runtime).
        - For emergency/Mode 2 critical invocations, never blocks clinical response on
          audit storage unavailability, while NEVER writing plaintext and NEVER claiming success.
        """
        if not self.enabled:
            self.last_write_succeeded = False
            self.last_write_error = "clinical_audit_disabled"
            return Path("")

        from app.database import is_test_execution_context
        from app.security.encryption import EncryptionError

        temp_path: Optional[Path] = None
        is_emergency = _is_emergency_critical_record(record)
        try:
            target_path = self._resolve_record_path(
                patient_id=record.patient_id,
                cycle_id=record.cycle_id,
                call_id=record.call_id,
            )

            if target_path.exists() and not overwrite:
                raise FileExistsError(
                    f"Audit record already exists for call_id '{record.call_id}' and overwrite is False."
                )

            target_dir = target_path.parent
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
            except OSError as mkdir_err:
                raise AuditStorageError(
                    f"Unable to initialize audit storage directory for call '{record.call_id}': {type(mkdir_err).__name__}"
                ) from mkdir_err

            # Populate git_revision and completed_at_utc if not yet set
            if record.git_revision is None:
                record.git_revision = get_git_revision()
            if record.completed_at_utc is None:
                record.completed_at_utc = record.created_at_utc

            self._redact_record_in_place(record)

            svc = self._get_encryption_service()
            if svc is not None:
                ctx = self._build_audit_encryption_context(
                    patient_id=record.patient_id,
                    cycle_id=record.cycle_id,
                    call_id=record.call_id,
                )
                envelope = svc.encrypt_json(record.model_dump(), context=ctx)
                payload_str = json.dumps(envelope, ensure_ascii=False, indent=2)
            elif settings.require_data_encryption or not is_test_execution_context():
                err_msg = (
                    "Clinical audit trail encryption keys are required; "
                    "refusing plaintext fallback for clinical audit record."
                )
                if is_emergency and not self.strict_test_mode:
                    self._mark_active_context_degraded(err_msg)
                    logger.critical(
                        "CRITICAL AUDIT DEGRADATION (Mode 2 / Emergency non-blocking): %s (call_id=%s)",
                        err_msg,
                        record.call_id,
                    )
                    return Path("")
                raise EncryptionError(err_msg)
            else:
                payload_str = record.model_dump_json(indent=2)

            temp_path = target_dir / f"{target_path.name}.tmp.{uuid.uuid4().hex}"

            with open(temp_path, "w", encoding="utf-8") as f:
                f.write(payload_str)
                f.flush()
                os.fsync(f.fileno())

            os.replace(temp_path, target_path)
            self.last_write_succeeded = True
            self.last_write_error = None
            logger.debug("Audit record written atomically to: %s", target_path.name)
            return target_path

        except (FileExistsError, EncryptionError):
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink(missing_ok=True)
                except Exception:
                    pass
            self.last_write_succeeded = False
            raise
        except Exception as exc:
            if temp_path is not None and temp_path.exists():
                try:
                    temp_path.unlink(missing_ok=True)
                except Exception:
                    pass
            error_msg = f"Failed to record clinical audit trail for call '{record.call_id}': {type(exc).__name__}"
            self._mark_active_context_degraded(error_msg)
            if is_emergency:
                logger.critical(
                    "CRITICAL AUDIT STORAGE FAILURE (Mode 2 / Emergency non-blocking): %s",
                    error_msg,
                )
            else:
                logger.error(error_msg)
            if self.strict_test_mode:
                raise AuditStorageError(error_msg) from exc
            return Path("")

    def append_attempt_to_call(
        self,
        record: AuditRecord,
    ) -> Path:
        """
        Records a logical call or appends newly executed physical attempt(s) to an
        existing logical `call_id` (e.g., outer caller retry sequence such as
        503 -> invalid JSON -> SUCCESS sharing one logical call_id).
        Preserves strict `record_call(..., overwrite=False)` uniqueness for normal calls.
        """
        if not self.enabled:
            self.last_write_succeeded = False
            self.last_write_error = "clinical_audit_disabled"
            return Path("")

        clean_call = self.validate_identifier(record.call_id, "call_id")
        lock = _get_call_lock(clean_call)
        with lock:
            target_path = self._resolve_record_path(
                patient_id=record.patient_id,
                cycle_id=record.cycle_id,
                call_id=clean_call,
            )
            if not target_path.exists():
                return self.record_call(record, overwrite=False)

            existing_dict = self._read_and_decrypt_record_dict(target_path)
            existing = AuditRecord.model_validate(existing_dict)

            # Merge prior physical attempts + newly executed attempts with continuous numbering
            merged_attempts: List[AuditAttemptRecord] = list(existing.attempts or [])
            if not merged_attempts:
                merged_attempts.append(
                    AuditAttemptRecord(
                        attempt_number=1,
                        started_at_utc=existing.started_at_utc or existing.created_at_utc,
                        completed_at_utc=existing.completed_at_utc or existing.created_at_utc,
                        latency_ms=existing.latency_ms,
                        model_name=existing.model_name,
                        outcome=existing.status,
                        retry_reason=existing.status.lower(),
                        error_message=existing.validation_error,
                        token_usage=existing.token_usage,
                        finish_reason=existing.finish_reason,
                        raw_response_text=existing.raw_response_text or None,
                    )
                )

            incoming_attempts = list(record.attempts or [])
            if not incoming_attempts:
                incoming_attempts.append(
                    AuditAttemptRecord(
                        attempt_number=1,
                        started_at_utc=record.started_at_utc or record.created_at_utc,
                        completed_at_utc=record.completed_at_utc or record.created_at_utc,
                        latency_ms=record.latency_ms,
                        model_name=record.model_name,
                        outcome=record.status,
                        retry_reason=None,
                        error_message=record.validation_error,
                        token_usage=record.token_usage,
                        finish_reason=record.finish_reason,
                        raw_response_text=record.raw_response_text or None,
                    )
                )

            # Mark prior last attempt with retry_reason if unset
            if merged_attempts and not merged_attempts[-1].retry_reason:
                merged_attempts[-1].retry_reason = (
                    merged_attempts[-1].outcome.lower()
                )

            base_num = len(merged_attempts)
            for idx, att in enumerate(incoming_attempts, start=1):
                cloned = att.model_copy(deep=True)
                cloned.attempt_number = base_num + idx
                merged_attempts.append(cloned)

            # Preserve earliest started_at_utc, existing linked reports, and source lineage
            merged_linked = list(existing.linked_reports or [])
            seen_links = {(lr.report_id, lr.privacy_level) for lr in merged_linked}
            for lr in record.linked_reports or []:
                if (lr.report_id, lr.privacy_level) not in seen_links:
                    merged_linked.append(lr)
                    seen_links.add((lr.report_id, lr.privacy_level))

            merged_src_reports = list(existing.source_report_ids or [])
            for rid in record.source_report_ids or []:
                if rid not in merged_src_reports:
                    merged_src_reports.append(rid)

            merged_src_calls = list(existing.source_call_ids or [])
            for cid in record.source_call_ids or []:
                if cid not in merged_src_calls:
                    merged_src_calls.append(cid)

            record.started_at_utc = existing.started_at_utc or record.started_at_utc
            record.attempts = merged_attempts
            record.physical_attempts_count = len(merged_attempts)
            record.attempt_number = len(merged_attempts)
            record.total_attempts = len(merged_attempts)
            record.latency_ms = round(existing.latency_ms + record.latency_ms, 2)
            record.linked_reports = merged_linked
            record.source_report_ids = merged_src_reports
            record.source_call_ids = merged_src_calls
            if existing.report_id and not record.report_id:
                record.report_id = existing.report_id
                record.privacy_level = existing.privacy_level

            return self.record_call(record, overwrite=True)

    def link_report(
        self,
        call_id: str,
        report_id: str,
        patient_id: Optional[str] = None,
        cycle_id: Optional[str] = None,
        privacy_level: Optional[str] = None,
        report_type: Optional[str] = None,
        version: Optional[int] = None,
    ) -> bool:
        """
        Atomically links a persisted SQLite ModelReport to an existing audit record.
        Supports one-to-many linking (e.g., server_only + client_facing reports created
        from one logical call) safely under concurrent threads via per-call_id locking.
        Returns True ONLY when the updated record was actually persisted to disk.
        """
        if not self.enabled:
            return False

        clean_call = self.validate_identifier(call_id, "call_id")
        clean_rep = self.validate_identifier(report_id, "report_id")

        lock = _get_call_lock(clean_call)
        with lock:
            record_path: Optional[Path] = None
            if patient_id and cycle_id:
                record_path = self._resolve_record_path(patient_id, cycle_id, clean_call)
            else:
                matches = list(self.storage_dir.glob(f"*/*/{clean_call}.json"))
                if matches:
                    record_path = matches[0]

            if not record_path or not record_path.exists():
                if self.strict_test_mode:
                    raise AuditStorageError(
                        f"Cannot link report: audit file for '{call_id}' not found."
                    )
                return False

            from app.security.encryption import EncryptionError

            try:
                data = self._read_and_decrypt_record_dict(record_path)
                existing_record = AuditRecord.model_validate(data)

                # Backward-compatible primary report_id / privacy_level fields
                existing_record.report_id = clean_rep
                if privacy_level:
                    existing_record.privacy_level = privacy_level

                # One-to-many linked_reports tracking (preserving BOTH server_only and client_facing)
                now_iso = datetime.now(timezone.utc).isoformat()
                already_linked = False
                for ref in existing_record.linked_reports:
                    if ref.report_id == clean_rep:
                        if privacy_level and not ref.privacy_level:
                            ref.privacy_level = privacy_level
                        if report_type and not ref.report_type:
                            ref.report_type = report_type
                        if version is not None and ref.version is None:
                            ref.version = version
                        already_linked = True
                        break
                if not already_linked:
                    existing_record.linked_reports.append(
                        AuditLinkedReportRef(
                            report_id=clean_rep,
                            report_type=report_type,
                            privacy_level=privacy_level,
                            version=version,
                            linked_at_utc=now_iso,
                        )
                    )

                written = self.record_call(existing_record, overwrite=True)
                return written != Path("") and written.exists()
            except EncryptionError:
                raise
            except Exception as exc:
                error_msg = f"Failed to link report '{clean_rep}' to call '{clean_call}': {type(exc).__name__}"
                logger.error(error_msg)
                if self.strict_test_mode:
                    raise AuditStorageError(error_msg) from exc
                return False

    def get_call(
        self,
        call_id: str,
        patient_id: Optional[str] = None,
        cycle_id: Optional[str] = None,
    ) -> Optional[AuditRecord]:
        """Reads a specific audit record from storage."""
        from app.security.encryption import EncryptionError

        clean_call = self.validate_identifier(call_id, "call_id")

        if patient_id and cycle_id:
            target_path = self._resolve_record_path(patient_id, cycle_id, clean_call)
            if not target_path.exists():
                return None
            try:
                data = self._read_and_decrypt_record_dict(target_path)
                return AuditRecord.model_validate(data)
            except EncryptionError:
                raise
            except Exception as exc:
                logger.error("Failed to read audit record from %s: %s", target_path.name, type(exc).__name__)
                return None

        matches = list(self.storage_dir.glob(f"*/*/{clean_call}.json"))
        if not matches:
            return None

        target_path = matches[0]
        try:
            data = self._read_and_decrypt_record_dict(target_path)
            return AuditRecord.model_validate(data)
        except EncryptionError:
            raise
        except Exception as exc:
            logger.error("Failed to read audit record from %s: %s", target_path.name, type(exc).__name__)
            return None

    def list_patients(self) -> List[str]:
        """Lists all patient identifiers that have audit records."""
        if not self.storage_dir.exists():
            return []
        patients: List[str] = []
        for entry in self.storage_dir.iterdir():
            if entry.is_dir() and _SAFE_ID_REGEX.match(entry.name):
                patients.append(entry.name)
        return sorted(patients)

    def list_cycles(self, patient_id: str) -> List[str]:
        """Lists all cycle identifiers for a specific patient."""
        clean_pat = self.validate_identifier(patient_id, "patient_id")
        patient_dir = self.storage_dir / clean_pat
        if not patient_dir.exists() or not patient_dir.is_dir():
            return []
        cycles: List[str] = []
        for entry in patient_dir.iterdir():
            if entry.is_dir() and _SAFE_ID_REGEX.match(entry.name):
                cycles.append(entry.name)
        return sorted(cycles)

    def list_calls(
        self,
        patient_id: Optional[str] = None,
        cycle_id: Optional[str] = None,
        stage: Optional[str] = None,
        sprint_id: Optional[str] = None,
    ) -> List[AuditRecordSummary]:
        """Lists audit record summaries with optional filtering."""
        if not self.storage_dir.exists():
            return []

        from app.security.encryption import EncryptionError

        search_pattern = "*/*/*.json"
        if patient_id and cycle_id:
            clean_pat = self.validate_identifier(patient_id, "patient_id")
            clean_cyc = self.validate_identifier(cycle_id, "cycle_id")
            search_pattern = f"{clean_pat}/{clean_cyc}/*.json"
        elif patient_id:
            clean_pat = self.validate_identifier(patient_id, "patient_id")
            search_pattern = f"{clean_pat}/*/*.json"

        summaries: List[AuditRecordSummary] = []
        for file_path in self.storage_dir.glob(search_pattern):
            if file_path.name.endswith(".tmp") or ".tmp." in file_path.name:
                continue
            try:
                data = self._read_and_decrypt_record_dict(file_path)

                if patient_id and data.get("patient_id") != patient_id:
                    continue
                if cycle_id and data.get("cycle_id") != cycle_id:
                    continue
                if stage and data.get("stage") != stage:
                    continue
                if sprint_id and data.get("sprint_id") != sprint_id:
                    continue

                linked_ids: List[str] = []
                raw_linked = data.get("linked_reports")
                if isinstance(raw_linked, list):
                    for item in raw_linked:
                        if isinstance(item, dict) and isinstance(item.get("report_id"), str):
                            if item["report_id"] not in linked_ids:
                                linked_ids.append(item["report_id"])
                primary_rep = data.get("report_id")
                if isinstance(primary_rep, str) and primary_rep and primary_rep not in linked_ids:
                    linked_ids.insert(0, primary_rep)

                attempts_raw = data.get("attempts")
                phys_count = int(
                    data.get("physical_attempts_count")
                    or (len(attempts_raw) if isinstance(attempts_raw, list) and attempts_raw else 1)
                )

                summaries.append(
                    AuditRecordSummary(
                        call_id=data.get("call_id", file_path.stem),
                        patient_id=data.get("patient_id", file_path.parent.parent.name),
                        cycle_id=data.get("cycle_id", file_path.parent.name),
                        sprint_id=data.get("sprint_id"),
                        thread_id=data.get("thread_id"),
                        episode_id=data.get("episode_id"),
                        stage=data.get("stage", "general"),
                        model_role=data.get("model_role", "unknown"),
                        model_name=data.get("model_name", "unknown"),
                        clinical_task=data.get("clinical_task"),
                        thinking_level=data.get("thinking_level"),
                        prompt_builder=data.get("prompt_builder"),
                        prompt_sha256=data.get("prompt_sha256"),
                        status=data.get("status", "UNKNOWN"),
                        schema_name=data.get("schema_name"),
                        latency_ms=data.get("latency_ms", 0.0),
                        created_at_utc=data.get("created_at_utc", ""),
                        report_id=primary_rep,
                        linked_report_ids=linked_ids,
                        physical_attempts_count=phys_count,
                        token_usage=data.get("token_usage"),
                        finish_reason=data.get("finish_reason"),
                        review_status=ClinicalReviewStatus.NOT_REVIEWED.value,
                    )
                )
            except EncryptionError:
                raise
            except Exception as exc:
                logger.warning("Skipping malformed audit file %s: %s", file_path.name, type(exc).__name__)

        return sorted(summaries, key=lambda s: s.created_at_utc)


def inspect_audit_trail_encryption_state(
    audit_dir: Path | str,
    *,
    active_kid: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Inspects all clinical audit record JSON files on disk and reports encrypted,
    plaintext, and rekey-pending counts without decrypting or logging PHI.
    """
    from app.security.encryption import is_encrypted_envelope

    root = Path(audit_dir).resolve()
    total = encrypted = plaintext = needs_rekey = 0
    if root.exists():
        for fp in root.glob("*/*/*.json"):
            if fp.name.endswith(".tmp") or ".tmp." in fp.name:
                continue
            total += 1
            with open(fp, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if is_encrypted_envelope(raw):
                encrypted += 1
                if active_kid and raw.get("kid") != active_kid:
                    needs_rekey += 1
            else:
                plaintext += 1
    return {
        "audit_dir": str(root),
        "total": total,
        "encrypted": encrypted,
        "plaintext": plaintext,
        "needs_rekey": needs_rekey,
        "is_fully_encrypted": plaintext == 0,
        "all_on_active_kid": plaintext == 0 and needs_rekey == 0,
    }


def rekey_audit_trail_directory(
    audit_dir: Path | str,
    *,
    svc: Optional["EncryptionService"] = None,
    rekey: bool = True,
    allow_plaintext_migration: bool = False,
) -> Dict[str, int]:
    """
    Atomically encrypts plaintext (when allowed) or rotates AES-256-GCM key IDs (k1 -> k2)
    across all clinical audit record files in `audit_dir`, verifying strict AAD binding
    and preserving every field verbatim.
    """
    from app.security.encryption import EncryptionConfigurationError, is_encrypted_envelope
    from app.security.orm_encryption import get_active_encryption_service

    eff_svc = svc if svc is not None else get_active_encryption_service()
    if eff_svc is None:
        raise EncryptionConfigurationError(
            "Cannot rekey clinical audit trail: active AES encryption keys are not configured."
        )
    active_kid = eff_svc._key_provider.get_active_kid()
    audit_svc = AuditTrailService(
        storage_dir=audit_dir,
        enabled=True,
        strict_test_mode=True,
        encryption_service=eff_svc,
    )
    root = audit_svc.storage_dir
    stats = {"total": 0, "newly_encrypted": 0, "rekeyed": 0, "already_active": 0}
    if not root.exists():
        return stats

    prev_legacy = settings.allow_plaintext_legacy_read
    if allow_plaintext_migration:
        settings.allow_plaintext_legacy_read = True
    try:
        for fp in sorted(root.glob("*/*/*.json")):
            if fp.name.endswith(".tmp") or ".tmp." in fp.name:
                continue
            stats["total"] += 1
            with open(fp, "r", encoding="utf-8") as f:
                raw = json.load(f)
            is_enc = is_encrypted_envelope(raw)
            cur_kid = raw.get("kid") if is_enc else None
            if is_enc and (cur_kid == active_kid or not rekey):
                stats["already_active"] += 1
                continue
            if not is_enc and not allow_plaintext_migration:
                from app.security.encryption import EncryptionFormatError

                raise EncryptionFormatError(
                    "Plaintext clinical audit record encountered during rekey while plaintext migration is disabled."
                )
            decoded = audit_svc._read_and_decrypt_record_dict(fp)
            rec = AuditRecord.model_validate(decoded)
            audit_svc.record_call(rec, overwrite=True)
            if is_enc:
                stats["rekeyed"] += 1
            else:
                stats["newly_encrypted"] += 1
    finally:
        settings.allow_plaintext_legacy_read = prev_legacy

    return stats


def create_audit_trail_backup(
    audit_dir: Path | str,
    backup_dir: Path | str,
) -> Path:
    """
    Creates an atomic `.tar.gz` backup archive of the encrypted clinical audit trail
    directory (`patient_id/cycle_id/call_id.json` layout), skipping any `.tmp` files.
    """
    src_root = Path(audit_dir).resolve()
    dst_dir = Path(backup_dir).resolve()
    dst_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    archive_path = dst_dir / f"aegis_audit_trail_backup_{ts}_{uuid.uuid4().hex[:6]}.tar.gz"
    tmp_archive = dst_dir / f"{archive_path.name}.tmp.{uuid.uuid4().hex}"
    try:
        with tarfile.open(tmp_archive, mode="w:gz") as tf:
            if src_root.exists():
                for fp in sorted(src_root.glob("*/*/*.json")):
                    if fp.name.endswith(".tmp") or ".tmp." in fp.name:
                        continue
                    rel = fp.relative_to(src_root)
                    tf.add(fp, arcname=rel.as_posix())
        os.replace(tmp_archive, archive_path)
        return archive_path
    except Exception:
        if tmp_archive.exists():
            tmp_archive.unlink(missing_ok=True)
        raise


def restore_audit_trail_backup(
    backup_archive: Path | str,
    target_audit_dir: Path | str,
) -> int:
    """
    Safely restores an audit trail `.tar.gz` backup archive into `target_audit_dir`,
    enforcing strict path-traversal rejection on every archive member.
    Returns the number of restored audit JSON files.
    """
    arc_path = Path(backup_archive).resolve()
    if not arc_path.exists():
        raise FileNotFoundError(f"Audit backup archive not found: {arc_path}")
    dst_root = Path(target_audit_dir).resolve()
    dst_root.mkdir(parents=True, exist_ok=True)

    restored = 0
    with tarfile.open(arc_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"Path traversal detected in audit backup archive member: {member.name!r}")
            target_file = (dst_root / member_path).resolve()
            try:
                target_file.relative_to(dst_root)
            except ValueError as exc:
                raise ValueError(f"Archive member escapes target directory: {member.name!r}") from exc
            target_file.parent.mkdir(parents=True, exist_ok=True)
            src_stream = tf.extractfile(member)
            if src_stream is None:
                continue
            data = src_stream.read()
            tmp_f = target_file.parent / f"{target_file.name}.tmp.{uuid.uuid4().hex}"
            try:
                with open(tmp_f, "wb") as out:
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(tmp_f, target_file)
                restored += 1
            except Exception:
                if tmp_f.exists():
                    tmp_f.unlink(missing_ok=True)
                raise
    return restored


# Singleton factory
_audit_trail_service: Optional[AuditTrailService] = None


def get_audit_trail_service() -> AuditTrailService:
    global _audit_trail_service
    if _audit_trail_service is None:
        _audit_trail_service = AuditTrailService()
    return _audit_trail_service


def reset_audit_trail_service_cache() -> None:
    """Resets the cached AuditTrailService singleton (for test/config isolation)."""
    global _audit_trail_service
    _audit_trail_service = None
