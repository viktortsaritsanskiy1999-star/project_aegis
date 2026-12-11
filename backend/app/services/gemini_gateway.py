import asyncio
import base64
import contextvars
import hashlib
import json
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, Type, TypeVar
import httpx
from pydantic import BaseModel, ValidationError
from app.config import settings
from app.schemas.audit import AuditAttemptRecord, AuditMultimodalAttachment
from app.services.audit_trail_service import (
    AuditContext,
    AuditRecord,
    AuditTrailService,
    get_audit_trail_service,
    get_current_audit_context,
    get_git_revision,
)

logger = logging.getLogger("aegis.gemini_gateway")

T = TypeVar("T", bound=BaseModel)


class GeminiModelRole(str, Enum):
    """Standard AI model roles in Project Aegis cascade architecture."""
    FLASH_LITE = "flash_lite"
    FLASH = "flash"
    PRO = "pro"
    VISION = "vision"


class GeminiThinkingLevel(str, Enum):
    """Supported qualitative thinking tiers for Gemini 3.5 and Gemini 4 models (v1beta)."""
    MINIMAL = "minimal"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"


class GeminiClinicalTask(str, Enum):
    """
    Fine-grained clinical task identifiers in Project Aegis (C5 Clinical Role Routing).
    Allows independent assignment of Gemini models and thinking levels per clinical task
    without modifying medical prompts, Pydantic schemas, or service business logic.
    """
    ORGAN_SPECIALIST = "organ_specialist"
    LAB_OCR_STAGE1 = "lab_ocr_stage1"
    ECG_VISION = "ecg_vision"
    LAB_RECONCILER = "lab_reconciler"
    ANAMNESIS_M1 = "anamnesis_m1"
    DEPUTY_SYNTHESIS = "deputy_synthesis"
    PRIMARY_DEPUTY = "primary_deputy"
    NEO_DEPUTY = "neo_deputy"
    WEEKLY_DEPUTY = "weekly_deputy"
    LAB_REVISION_DEPUTY = "lab_revision_deputy"
    REFERRAL_EXTRACTOR = "referral_extractor"
    ATHENA_GREETING = "athena_greeting"
    ATHENA_CHAT_TURN = "athena_chat_turn"
    ATHENA_MODE2_ALERT = "athena_mode2_alert"
    ATHENA_WEEKLY_PLAN = "athena_weekly_plan"
    ATHENA_DAILY_JOURNAL = "athena_daily_journal"
    ATHENA_ARCHIVIST = "athena_archivist"
    ATHENA_CYCLE_ARCHIVIST = "athena_cycle_archivist"
    WELLNESS_DAILY = "wellness_daily"
    PRIMARY_CHIEF = "primary_chief"
    NEO_CHIEF = "neo_chief"
    LAB_REVISION_CHIEF = "lab_revision_chief"
    WEEKLY_CHIEF = "weekly_chief"
    REFERRAL_CHIEF = "referral_chief"


_DEPUTY_CLINICAL_TASKS: Tuple[GeminiClinicalTask, ...] = (
    GeminiClinicalTask.PRIMARY_DEPUTY,
    GeminiClinicalTask.NEO_DEPUTY,
    GeminiClinicalTask.WEEKLY_DEPUTY,
    GeminiClinicalTask.LAB_REVISION_DEPUTY,
)

# Per-coroutine contextvars tracking the exact HTTP model ID, call_id, and usage diagnostics
# per async task, preventing concurrent tasks sharing a GeminiGateway instance from overwriting
# each other's attribution.
_CTX_LAST_RESOLVED_MODELS_BY_TASK: contextvars.ContextVar[Optional[Dict[GeminiClinicalTask, str]]] = (
    contextvars.ContextVar("aegis_ctx_last_resolved_models_by_task", default=None)
)
_CTX_REQUESTED_CALL_ID: contextvars.ContextVar[Optional[str]] = (
    contextvars.ContextVar("aegis_ctx_requested_call_id", default=None)
)
_CTX_LAST_CALL_ID: contextvars.ContextVar[Optional[str]] = (
    contextvars.ContextVar("aegis_ctx_last_call_id", default=None)
)
_CTX_LAST_CALL_IDS_BY_TASK: contextvars.ContextVar[Optional[Dict[GeminiClinicalTask, str]]] = (
    contextvars.ContextVar("aegis_ctx_last_call_ids_by_task", default=None)
)
_CTX_LAST_RESOLVED_MODEL: contextvars.ContextVar[Optional[str]] = (
    contextvars.ContextVar("aegis_ctx_last_resolved_model", default=None)
)
_CTX_LAST_DIAGNOSTIC_INFO: contextvars.ContextVar[Optional[str]] = (
    contextvars.ContextVar("aegis_ctx_last_diagnostic_info", default=None)
)
_CTX_LAST_EXECUTION_TRACE: contextvars.ContextVar[Optional[Dict[str, Any]]] = (
    contextvars.ContextVar("aegis_ctx_last_execution_trace", default=None)
)


def allocate_task_call_id(explicit_call_id: Optional[str] = None) -> str:
    """
    Allocates a unique call_id for the current async task/coroutine context and binds it
    in `_CTX_REQUESTED_CALL_ID` and `_CTX_LAST_CALL_ID` so the next `GeminiGateway` call
    within this coroutine uses this exact call_id without relying on shared mutable state.
    """
    cid = (
        explicit_call_id.strip()
        if isinstance(explicit_call_id, str) and explicit_call_id.strip()
        else f"call_{uuid.uuid4().hex}"
    )
    _CTX_REQUESTED_CALL_ID.set(cid)
    _CTX_LAST_CALL_ID.set(cid)
    return cid


def get_current_task_call_id() -> Optional[str]:
    """Returns the call_id isolated to the current coroutine/task context."""
    return _CTX_LAST_CALL_ID.get()

# Authoritative C5.3-C Task-to-Model Default Assignment Matrix
C5_3C_DEFAULT_TASK_MODELS: Dict[GeminiClinicalTask, str] = {
    GeminiClinicalTask.ORGAN_SPECIALIST: "gemini-3.5-flash-lite",
    GeminiClinicalTask.LAB_OCR_STAGE1: "gemini-3.5-flash-lite",
    GeminiClinicalTask.ANAMNESIS_M1: "gemini-4-hydrogen",
    GeminiClinicalTask.ECG_VISION: "gemini-4-hydrogen",
    GeminiClinicalTask.LAB_RECONCILER: "gemini-4-hydrogen",
    GeminiClinicalTask.REFERRAL_EXTRACTOR: "gemini-4-hydrogen",
    GeminiClinicalTask.ATHENA_GREETING: "gemini-4-hydrogen",
    GeminiClinicalTask.ATHENA_CHAT_TURN: "gemini-4-hydrogen",
    GeminiClinicalTask.ATHENA_MODE2_ALERT: "gemini-4-hydrogen",
    GeminiClinicalTask.ATHENA_WEEKLY_PLAN: "gemini-4-hydrogen",
    GeminiClinicalTask.ATHENA_DAILY_JOURNAL: "gemini-4-hydrogen",
    GeminiClinicalTask.ATHENA_ARCHIVIST: "gemini-4-hydrogen",
    GeminiClinicalTask.ATHENA_CYCLE_ARCHIVIST: "gemini-4-hydrogen",
    GeminiClinicalTask.WELLNESS_DAILY: "gemini-4-hydrogen",
    GeminiClinicalTask.DEPUTY_SYNTHESIS: "gemini-4-neon",
    GeminiClinicalTask.PRIMARY_DEPUTY: "gemini-4-neon",
    GeminiClinicalTask.NEO_DEPUTY: "gemini-4-neon",
    GeminiClinicalTask.WEEKLY_DEPUTY: "gemini-4-neon",
    GeminiClinicalTask.LAB_REVISION_DEPUTY: "gemini-4-neon",
    GeminiClinicalTask.PRIMARY_CHIEF: "gemini-4-argon",
    GeminiClinicalTask.NEO_CHIEF: "gemini-4-argon",
    GeminiClinicalTask.WEEKLY_CHIEF: "gemini-4-argon",
    GeminiClinicalTask.LAB_REVISION_CHIEF: "gemini-4-argon",
    GeminiClinicalTask.REFERRAL_CHIEF: "gemini-4-argon",
}

# Authoritative C5.3-D Task-to-Thinking-Level Default Assignment Matrix
C5_3D_DEFAULT_TASK_THINKING_LEVELS: Dict[GeminiClinicalTask, str] = {
    GeminiClinicalTask.ORGAN_SPECIALIST: "medium",
    GeminiClinicalTask.LAB_OCR_STAGE1: "minimal",
    GeminiClinicalTask.ANAMNESIS_M1: "medium",
    GeminiClinicalTask.ECG_VISION: "medium",
    GeminiClinicalTask.LAB_RECONCILER: "medium",
    GeminiClinicalTask.REFERRAL_EXTRACTOR: "medium",
    GeminiClinicalTask.ATHENA_GREETING: "low",
    GeminiClinicalTask.ATHENA_CHAT_TURN: "medium",
    GeminiClinicalTask.ATHENA_MODE2_ALERT: "high",
    GeminiClinicalTask.ATHENA_WEEKLY_PLAN: "medium",
    GeminiClinicalTask.ATHENA_DAILY_JOURNAL: "medium",
    GeminiClinicalTask.ATHENA_ARCHIVIST: "medium",
    GeminiClinicalTask.ATHENA_CYCLE_ARCHIVIST: "medium",
    GeminiClinicalTask.WELLNESS_DAILY: "low",
    GeminiClinicalTask.DEPUTY_SYNTHESIS: "high",
    GeminiClinicalTask.PRIMARY_DEPUTY: "high",
    GeminiClinicalTask.NEO_DEPUTY: "high",
    GeminiClinicalTask.WEEKLY_DEPUTY: "high",
    GeminiClinicalTask.LAB_REVISION_DEPUTY: "high",
    GeminiClinicalTask.PRIMARY_CHIEF: "high",
    GeminiClinicalTask.NEO_CHIEF: "high",
    GeminiClinicalTask.WEEKLY_CHIEF: "high",
    GeminiClinicalTask.LAB_REVISION_CHIEF: "high",
    GeminiClinicalTask.REFERRAL_CHIEF: "high",
}


# Supported thinking levels per official Gemini 3.5 / Gemini 4 model family
MODEL_SUPPORTED_THINKING_LEVELS: Dict[str, Tuple[str, ...]] = {
    "gemini-3.5-flash-lite": ("minimal", "low", "medium", "high"),
    "gemini-3.8-flash": ("minimal", "low", "medium", "high"),
    "gemini-4-hydrogen": ("low", "medium", "high", "xhigh"),
    "gemini-4-neon": ("low", "medium", "high", "xhigh"),
    "gemini-4-carbon": ("low", "medium", "high"),
    "gemini-4-argon": ("low", "medium", "high"),
}

# Canonical C5 Candidate Matrix mapping clinical tasks -> (candidate_model, candidate_thinking_level)
C5_CANDIDATE_ROUTING_MATRIX: Dict[GeminiClinicalTask, Tuple[str, str]] = {
    # 1. 8 Organ Agents & Stage 1 Lab OCR -> gemini-3.5-flash-lite
    GeminiClinicalTask.ORGAN_SPECIALIST: ("gemini-3.5-flash-lite", "minimal"),
    GeminiClinicalTask.LAB_OCR_STAGE1: ("gemini-3.5-flash-lite", "minimal"),
    # 2. ECG Vision & Stage 2 Lab Reconciler -> gemini-4-hydrogen
    GeminiClinicalTask.ECG_VISION: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.LAB_RECONCILER: ("gemini-4-hydrogen", "medium"),
    # 3. M1 Anamnesis, Deputies & Referral Extractor
    GeminiClinicalTask.ANAMNESIS_M1: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.DEPUTY_SYNTHESIS: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.PRIMARY_DEPUTY: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.NEO_DEPUTY: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.WEEKLY_DEPUTY: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.LAB_REVISION_DEPUTY: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.REFERRAL_EXTRACTOR: ("gemini-4-hydrogen", "medium"),
    # 4. Athena Chat, Weekly Plan, Mode 2, Daily Journal, Wellness -> gemini-4-hydrogen with task-specific thinking
    GeminiClinicalTask.ATHENA_GREETING: ("gemini-4-hydrogen", "low"),
    GeminiClinicalTask.ATHENA_CHAT_TURN: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.ATHENA_MODE2_ALERT: ("gemini-4-hydrogen", "high"),
    GeminiClinicalTask.ATHENA_WEEKLY_PLAN: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.ATHENA_DAILY_JOURNAL: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.ATHENA_ARCHIVIST: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.ATHENA_CYCLE_ARCHIVIST: ("gemini-4-hydrogen", "medium"),
    GeminiClinicalTask.WELLNESS_DAILY: ("gemini-4-hydrogen", "low"),
    # 5. Chief Pro in Primary, Neo & Lab Revision -> gemini-4-carbon
    GeminiClinicalTask.PRIMARY_CHIEF: ("gemini-4-carbon", "high"),
    GeminiClinicalTask.NEO_CHIEF: ("gemini-4-carbon", "high"),
    GeminiClinicalTask.LAB_REVISION_CHIEF: ("gemini-4-carbon", "high"),
    # 6. Weekly Consilium Chief -> gemini-4-neon
    GeminiClinicalTask.WEEKLY_CHIEF: ("gemini-4-neon", "high"),
    # 7. Referral Doctor Document Chief -> gemini-4-argon (or gemini-4-carbon via comparison selector)
    GeminiClinicalTask.REFERRAL_CHIEF: ("gemini-4-argon", "high"),
}


class GeminiGatewayError(Exception):
    """Base exception for all Gemini Gateway errors."""


class GeminiConfigurationError(GeminiGatewayError):
    """Raised when server configuration (such as GEMINI_API_KEY) is missing or invalid."""


class GeminiAuthOrBillingError(GeminiGatewayError):
    """
    Raised on authentication (401/403), invalid API key, or billing/payment errors (402 / billing disabled).
    Strictly non-retryable.
    """


class GeminiValidationError(GeminiGatewayError):
    """
    Raised on invalid request payload (400/404/422) or invalid JSON / Pydantic schema in response.
    Strictly non-retryable.
    """


class GeminiTransientError(GeminiGatewayError):
    """
    Raised when transient errors (429 rate limit, 503 overload, network timeout)
    persist after exhausting all configured retries.
    """


# Markers in error payloads that indicate permanent auth or billing/payment issues even on 429/403
_NON_RETRYABLE_AUTH_BILLING_MARKERS = (
    "billing_disabled",
    "billing account",
    "payment_required",
    "api_key_invalid",
    "invalid api key",
    "permission_denied",
    "unauthenticated",
    "account_disabled",
)


class GeminiGateway:
    """
    Server-side gateway to Google Gemini REST API.
    Isolates API credentials on the server, enforces timeouts, performs bounded retries
    exclusively on transient 429/503/timeout failures, and validates structured JSON responses
    without mutating medical text.
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        flash_lite_model: Optional[str] = None,
        flash_model: Optional[str] = None,
        pro_model: Optional[str] = None,
        vision_model: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        max_retries: Optional[int] = None,
        initial_backoff_seconds: Optional[float] = None,
        base_url: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        sleep_func: Callable[[float], Awaitable[None]] = asyncio.sleep,
        audit_service: Optional[AuditTrailService] = None,
        task_models: Optional[Dict[GeminiClinicalTask | str, str]] = None,
        task_thinking_levels: Optional[Dict[GeminiClinicalTask | str, str]] = None,
    ) -> None:
        self._api_key = api_key if api_key is not None else settings.gemini_api_key
        self.flash_lite_model = flash_lite_model or settings.gemini_flash_lite_model
        self.flash_model = flash_model or settings.gemini_flash_model
        self.pro_model = pro_model or settings.gemini_pro_model
        self.vision_model = vision_model or getattr(settings, "gemini_vision_model", "gemini-3.8-flash")
        self.task_models: Dict[GeminiClinicalTask, str] = self._init_task_models(task_models)
        self.task_thinking_levels: Dict[GeminiClinicalTask, str] = self._init_task_thinking_levels(
            task_thinking_levels
        )
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else settings.gemini_timeout_seconds
        )
        self.max_retries = (
            max_retries if max_retries is not None else settings.gemini_max_retries
        )
        self.initial_backoff_seconds = (
            initial_backoff_seconds
            if initial_backoff_seconds is not None
            else settings.gemini_initial_backoff_seconds
        )
        self.base_url = (base_url or settings.gemini_base_url).rstrip("/")
        self._transport = transport
        self._sleep_func = sleep_func

        if audit_service is not None:
            self.audit_service = audit_service
        elif settings.enable_clinical_audit:
            self.audit_service = get_audit_trail_service()
        else:
            self.audit_service = None
        self._last_call_id: Optional[str] = None
        self._last_resolved_model: Optional[str] = None
        self._last_diagnostic_info: Optional[str] = None
        self.last_resolved_models_by_task: Dict[GeminiClinicalTask, str] = {}
        self.last_call_ids_by_task: Dict[GeminiClinicalTask, str] = {}
        self.usage_records: List[Dict[str, Any]] = []

        if self.max_retries < 1:
            raise GeminiConfigurationError("max_retries must be at least 1.")
        if self.timeout_seconds <= 0:
            raise GeminiConfigurationError("timeout_seconds must be positive.")

    @property
    def last_call_id(self) -> Optional[str]:
        ctx_cid = _CTX_LAST_CALL_ID.get()
        if ctx_cid is not None:
            return ctx_cid
        return self._last_call_id

    @last_call_id.setter
    def last_call_id(self, value: Optional[str]) -> None:
        self._last_call_id = value
        _CTX_LAST_CALL_ID.set(value)

    @property
    def last_resolved_model(self) -> Optional[str]:
        ctx_mod = _CTX_LAST_RESOLVED_MODEL.get()
        if ctx_mod is not None:
            return ctx_mod
        return self._last_resolved_model

    @last_resolved_model.setter
    def last_resolved_model(self, value: Optional[str]) -> None:
        self._last_resolved_model = value
        _CTX_LAST_RESOLVED_MODEL.set(value)

    def _resolve_or_create_call_id(self, call_id: Optional[str] = None) -> str:
        """
        Deterministically resolves or generates a unique call_id for the current coroutine,
        consuming any pre-allocated `_CTX_REQUESTED_CALL_ID` and binding `_CTX_LAST_CALL_ID`
        in the coroutine's isolated context.
        """
        if isinstance(call_id, str) and call_id.strip():
            resolved = call_id.strip()
            _CTX_REQUESTED_CALL_ID.set(None)
        else:
            requested = _CTX_REQUESTED_CALL_ID.get()
            if isinstance(requested, str) and requested.strip():
                resolved = requested.strip()
                _CTX_REQUESTED_CALL_ID.set(None)
            else:
                resolved = f"call_{uuid.uuid4().hex}"
        self._last_call_id = resolved
        _CTX_LAST_CALL_ID.set(resolved)
        return resolved

    def is_audit_enabled(self) -> bool:
        """Checks if clinical audit logging is active."""
        return self.audit_service is not None and getattr(self.audit_service, "enabled", True)

    @staticmethod
    def _extract_provider_token_usage(payload: Any) -> Optional[Dict[str, Optional[int]]]:
        """
        Extracts provider-reported token usage fields strictly when present in
        Gemini's `usageMetadata`. Returns None when absent; never fabricates counts.
        """
        if not isinstance(payload, dict):
            return None
        um = payload.get("usageMetadata")
        if not isinstance(um, dict) or not um:
            return None
        mapping = {
            "prompt_tokens": um.get("promptTokenCount"),
            "candidates_tokens": um.get("candidatesTokenCount"),
            "thoughts_tokens": um.get("thoughtsTokenCount"),
            "cached_tokens": um.get("cachedContentTokenCount"),
            "total_tokens": um.get("totalTokenCount"),
        }
        cleaned: Dict[str, Optional[int]] = {}
        for k, v in mapping.items():
            if isinstance(v, int) and not isinstance(v, bool):
                cleaned[k] = v
        return cleaned if cleaned else None

    @staticmethod
    def _extract_finish_reason(payload: Any) -> Optional[str]:
        if not isinstance(payload, dict):
            return None
        candidates = payload.get("candidates")
        if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict):
            fr = candidates[0].get("finishReason")
            if isinstance(fr, str) and fr.strip():
                return fr.strip()
        return None

    @staticmethod
    def _sanitize_contents_and_extract_multimodal(
        request_contents: List[Dict[str, Any]],
        multimodal_refs: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[List[Dict[str, Any]], List[AuditMultimodalAttachment]]:
        """
        Produces a structured, non-flattened copy of Gemini `contents` (never `str(contents)`)
        while replacing inline base64 binaries with compact immutable reference objects
        and returning ordered `AuditMultimodalAttachment` metadata.
        """
        sanitized: List[Dict[str, Any]] = []
        attachments: List[AuditMultimodalAttachment] = []
        refs = multimodal_refs if isinstance(multimodal_refs, list) else []
        img_idx = 0

        for turn in request_contents:
            if not isinstance(turn, dict):
                continue
            role = turn.get("role")
            raw_parts = turn.get("parts")
            clean_parts: List[Dict[str, Any]] = []
            if isinstance(raw_parts, list):
                for part in raw_parts:
                    if not isinstance(part, dict):
                        continue
                    if isinstance(part.get("inlineData"), dict):
                        inline = part["inlineData"]
                        mime_type = str(inline.get("mimeType") or "application/octet-stream")
                        b64_data = inline.get("data")
                        raw_bytes = b""
                        if isinstance(b64_data, str) and b64_data:
                            try:
                                raw_bytes = base64.b64decode(b64_data, validate=False)
                            except Exception:
                                raw_bytes = b64_data.encode("utf-8", errors="ignore")
                        digest = hashlib.sha256(raw_bytes).hexdigest()
                        size_bytes = len(raw_bytes)

                        ref_meta = refs[img_idx] if img_idx < len(refs) and isinstance(refs[img_idx], dict) else {}
                        source_ref = ref_meta.get("source_reference")
                        orig_rec = bool(ref_meta.get("original_recoverable", False))
                        rec_lim = ref_meta.get("recovery_limitation")
                        if not orig_rec and not rec_lim:
                            rec_lim = (
                                "SHA-256 hash and attachment metadata recorded; original binary bytes "
                                "are not separately duplicated in the audit trail and cannot be reconstructed from hash alone."
                            )

                        att = AuditMultimodalAttachment(
                            index=img_idx,
                            sha256=digest,
                            mime_type=mime_type,
                            size_bytes=size_bytes,
                            source_reference=str(source_ref) if source_ref else None,
                            original_recoverable=orig_rec,
                            recovery_limitation=str(rec_lim) if rec_lim else None,
                        )
                        attachments.append(att)
                        clean_parts.append(
                            {
                                "inlineDataRef": {
                                    "index": img_idx,
                                    "sha256": digest,
                                    "mimeType": mime_type,
                                    "sizeBytes": size_bytes,
                                    "sourceReference": att.source_reference,
                                    "originalRecoverable": orig_rec,
                                }
                            }
                        )
                        img_idx += 1
                    else:
                        clean_parts.append(dict(part))
            sanitized.append({"role": role, "parts": clean_parts})

        return sanitized, attachments

    @staticmethod
    def _compute_prompt_sha256(
        system_instruction: Optional[str],
        structured_contents: Optional[List[Dict[str, Any]]],
        prompt: Optional[str],
    ) -> str:
        canonical_obj = {
            "system_instruction": (system_instruction or "").strip(),
            "structured_contents": structured_contents if structured_contents is not None else (
                [{"role": "user", "parts": [{"text": prompt or ""}]}]
            ),
        }
        encoded = json.dumps(
            canonical_obj,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _extract_last_user_text(contents: Optional[List[Dict[str, Any]]]) -> Optional[str]:
        if not isinstance(contents, list):
            return None
        for turn in reversed(contents):
            if isinstance(turn, dict) and turn.get("role") == "user":
                parts = turn.get("parts")
                if isinstance(parts, list):
                    texts = [
                        p["text"]
                        for p in parts
                        if isinstance(p, dict) and isinstance(p.get("text"), str)
                    ]
                    if texts:
                        return "\n".join(texts)
        return None

    def _record_audit_event(
        self,
        call_id: str,
        ctx: Optional[AuditContext],
        model: GeminiModelRole | str,
        system_instruction: Optional[str],
        prompt: Optional[str],
        raw_response_text: str,
        cleaned_json_text: Optional[str],
        parsed_json: Optional[Dict[str, Any]],
        status: str,
        schema_name: Optional[str],
        validation_error: Optional[str],
        latency_ms: float,
        attempt: int = 1,
        total_attempts: int = 1,
        diagnostic_log: Optional[str] = None,
        clinical_task: Optional[GeminiClinicalTask | str] = None,
        thinking_level: Optional[GeminiThinkingLevel | str] = None,
        contents: Optional[List[Dict[str, Any]]] = None,
        *,
        started_at_utc: Optional[str] = None,
        max_output_tokens: Optional[int] = None,
        response_mime_type: Optional[str] = None,
        request_params: Optional[Dict[str, Any]] = None,
        token_usage: Optional[Dict[str, Optional[int]]] = None,
        finish_reason: Optional[str] = None,
        prompt_builder: Optional[str] = None,
        prompt_sha256: Optional[str] = None,
        structured_contents: Optional[List[Dict[str, Any]]] = None,
        multimodal_attachments: Optional[List[AuditMultimodalAttachment]] = None,
        attempts: Optional[List[AuditAttemptRecord]] = None,
        append_logical_attempt: bool = False,
    ) -> None:
        """Internal helper to dispatch audit record creation to AuditTrailService."""
        if not self.is_audit_enabled() or not self.audit_service:
            return

        if ctx:
            ctx.last_call_id = call_id
            if hasattr(ctx, "call_ids") and ctx.call_ids is not None:
                if call_id not in ctx.call_ids:
                    ctx.call_ids.append(call_id)
            if self.audit_service:
                ctx.audit_service = self.audit_service

        patient_id = (ctx.patient_id if (ctx and ctx.patient_id) else "unassigned_patient")
        cycle_id = (ctx.cycle_id if (ctx and ctx.cycle_id) else "unassigned_cycle")
        sprint_id = ctx.sprint_id if ctx else None
        session_id = ctx.session_id if ctx else None
        thread_id = getattr(ctx, "thread_id", None) if ctx else None
        episode_id = getattr(ctx, "episode_id", None) if ctx else None
        stage = ctx.stage if ctx else "general"
        input_summary = ctx.input_context_summary if ctx else None
        report_id = ctx.report_id if ctx else None
        eff_prompt_builder = prompt_builder or (getattr(ctx, "prompt_builder", None) if ctx else None)
        src_report_ids = list(getattr(ctx, "source_report_ids", None) or []) if ctx else []
        src_call_ids = list(getattr(ctx, "source_call_ids", None) or []) if ctx else []

        role_str = model.value if isinstance(model, GeminiModelRole) else str(model)
        resolved_task, resolved_name, resolved_thinking = self.resolve_clinical_routing(
            model,
            clinical_task=clinical_task,
            thinking_level=thinking_level,
            schema_name=schema_name,
            stage=stage,
            prompt=prompt,
            system_instruction=system_instruction,
            contents=contents,
        )
        thinking_cfg = self.build_thinking_config(resolved_name, resolved_thinking)
        eff_thinking_str = (
            thinking_cfg.get("thinkingLevel")
            if isinstance(thinking_cfg, dict) and thinking_cfg.get("thinkingLevel")
            else resolved_thinking
        )
        resolved_task_str = (
            resolved_task.value
            if isinstance(resolved_task, GeminiClinicalTask)
            else (str(clinical_task) if clinical_task else None)
        )
        if isinstance(resolved_task, GeminiClinicalTask):
            self.last_call_ids_by_task[resolved_task] = call_id
            prev_cid_map = _CTX_LAST_CALL_IDS_BY_TASK.get()
            new_cid_map = dict(prev_cid_map) if prev_cid_map is not None else {}
            new_cid_map[resolved_task] = call_id
            _CTX_LAST_CALL_IDS_BY_TASK.set(new_cid_map)

        completed_iso = datetime.now(timezone.utc).isoformat()
        eff_attempts = list(attempts) if attempts else []
        phys_count = len(eff_attempts) if eff_attempts else max(1, int(attempt))
        eff_attempt_num = len(eff_attempts) if eff_attempts else max(1, int(attempt))
        eff_total_attempts = len(eff_attempts) if eff_attempts else max(1, int(total_attempts))

        eff_structured_contents = structured_contents
        eff_attachments = list(multimodal_attachments) if multimodal_attachments else []
        if eff_structured_contents is None and contents is not None:
            eff_structured_contents, eff_attachments = self._sanitize_contents_and_extract_multimodal(
                contents,
                multimodal_refs=getattr(ctx, "multimodal_refs", None) if ctx else None,
            )

        eff_prompt_sha = prompt_sha256 or self._compute_prompt_sha256(
            system_instruction=system_instruction,
            structured_contents=eff_structured_contents,
            prompt=prompt,
        )

        eff_req_params = request_params
        if eff_req_params is None:
            eff_req_params = {
                "max_output_tokens": max_output_tokens,
                "response_mime_type": response_mime_type,
                "thinking_level": eff_thinking_str,
                "temperature": None,
                "top_p": None,
                "top_k": None,
                "timeout_seconds": self.timeout_seconds,
                "max_retries": self.max_retries,
                "base_url": self.base_url,
            }

        record = AuditRecord(
            call_id=call_id,
            patient_id=patient_id,
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            session_id=session_id,
            thread_id=thread_id,
            episode_id=episode_id,
            stage=stage,
            model_role=role_str,
            model_name=resolved_name,
            clinical_task=resolved_task_str,
            thinking_level=eff_thinking_str,
            max_output_tokens=max_output_tokens,
            response_mime_type=response_mime_type,
            request_params=eff_req_params,
            git_revision=get_git_revision(),
            prompt_builder=eff_prompt_builder,
            prompt_sha256=eff_prompt_sha,
            system_instruction=system_instruction,
            prompt=prompt,
            structured_contents=eff_structured_contents,
            multimodal_attachments=eff_attachments,
            input_context_summary=input_summary,
            raw_response_text=raw_response_text,
            cleaned_json_text=cleaned_json_text,
            parsed_json=parsed_json,
            status=status,
            schema_name=schema_name,
            validation_error=validation_error,
            token_usage=token_usage,
            finish_reason=finish_reason,
            started_at_utc=started_at_utc or completed_iso,
            completed_at_utc=completed_iso,
            latency_ms=round(latency_ms, 2),
            created_at_utc=completed_iso,
            report_id=report_id,
            privacy_level=None,
            source_report_ids=src_report_ids,
            source_call_ids=src_call_ids,
            attempt_number=eff_attempt_num,
            total_attempts=eff_total_attempts,
            physical_attempts_count=phys_count,
            attempts=eff_attempts,
            error_diagnostic_log=diagnostic_log,
        )
        if append_logical_attempt and hasattr(self.audit_service, "append_attempt_to_call"):
            self.audit_service.append_attempt_to_call(record)
        else:
            self.audit_service.record_call(record)

    def resolve_model_name(self, model_or_role: GeminiModelRole | str) -> str:
        """Resolves a GeminiModelRole or explicit model identifier into a target model string."""
        if isinstance(model_or_role, GeminiModelRole):
            role = model_or_role
        else:
            cleaned = model_or_role.strip()
            if not cleaned:
                raise GeminiValidationError("Model name cannot be empty.")
            try:
                role = GeminiModelRole(cleaned)
            except ValueError:
                return cleaned

        if role == GeminiModelRole.FLASH_LITE:
            return self.flash_lite_model
        if role == GeminiModelRole.FLASH:
            return self.flash_model
        if role == GeminiModelRole.PRO:
            return self.pro_model
        if role == GeminiModelRole.VISION:
            return self.vision_model
        raise GeminiValidationError(f"Unsupported model role: {model_or_role}")

    @staticmethod
    def _init_task_models(
        explicit_map: Optional[Dict[GeminiClinicalTask | str, str]] = None,
    ) -> Dict[GeminiClinicalTask, str]:
        """
        Resolves task-specific model assignments according to the C5.3-C 4-tier precedence order:
        1. Explicit constructor `task_models` (`explicit_map`, including `DEPUTY_SYNTHESIS` group key).
        2. Task-specific Settings / environment override (`AEGIS_GEMINI_<TASK>_MODEL`).
        3. Group Settings / environment fallback (`AEGIS_GEMINI_DEPUTY_MODEL` for the 4 Deputies,
           `AEGIS_GEMINI_ATHENA_MODEL` for Athena tasks, `AEGIS_GEMINI_PRIMARY_CHIEF_MODEL` for Neo/LabRev Chief).
        4. Authoritative C5.3-C default task matrix (`C5_3C_DEFAULT_TASK_MODELS`) / `settings`.
        """
        fields_set = getattr(settings, "model_fields_set", set()) or set()

        def _get_override(attr_name: str, env_name: str) -> Optional[str]:
            env_val = os.environ.get(env_name)
            if isinstance(env_val, str) and env_val.strip():
                return env_val.strip()
            if attr_name in fields_set:
                val = getattr(settings, attr_name, None)
                if isinstance(val, str) and val.strip():
                    return val.strip()
            return None

        def _get_default(attr_name: str, task: GeminiClinicalTask) -> Optional[str]:
            val = getattr(settings, attr_name, None)
            if isinstance(val, str) and val.strip():
                return val.strip()
            return C5_3C_DEFAULT_TASK_MODELS.get(task)

        deputy_group_ovr = _get_override("gemini_deputy_model", "AEGIS_GEMINI_DEPUTY_MODEL")
        athena_group_ovr = _get_override("gemini_athena_model", "AEGIS_GEMINI_ATHENA_MODEL")
        primary_chief_ovr = _get_override("gemini_primary_chief_model", "AEGIS_GEMINI_PRIMARY_CHIEF_MODEL")

        settings_map: Dict[GeminiClinicalTask, Optional[str]] = {
            GeminiClinicalTask.ORGAN_SPECIALIST: (
                _get_override("gemini_organ_specialist_model", "AEGIS_GEMINI_ORGAN_SPECIALIST_MODEL")
                or _get_default("gemini_organ_specialist_model", GeminiClinicalTask.ORGAN_SPECIALIST)
            ),
            GeminiClinicalTask.LAB_OCR_STAGE1: (
                _get_override("gemini_lab_ocr_stage1_model", "AEGIS_GEMINI_LAB_OCR_STAGE1_MODEL")
                or _get_default("gemini_lab_ocr_stage1_model", GeminiClinicalTask.LAB_OCR_STAGE1)
            ),
            GeminiClinicalTask.ECG_VISION: (
                _get_override("gemini_ecg_vision_model", "AEGIS_GEMINI_ECG_VISION_MODEL")
                or _get_default("gemini_ecg_vision_model", GeminiClinicalTask.ECG_VISION)
            ),
            GeminiClinicalTask.LAB_RECONCILER: (
                _get_override("gemini_lab_reconciler_model", "AEGIS_GEMINI_LAB_RECONCILER_MODEL")
                or _get_default("gemini_lab_reconciler_model", GeminiClinicalTask.LAB_RECONCILER)
            ),
            GeminiClinicalTask.ANAMNESIS_M1: (
                _get_override("gemini_anamnesis_m1_model", "AEGIS_GEMINI_ANAMNESIS_M1_MODEL")
                or _get_default("gemini_anamnesis_m1_model", GeminiClinicalTask.ANAMNESIS_M1)
            ),
            GeminiClinicalTask.DEPUTY_SYNTHESIS: (
                deputy_group_ovr
                or _get_default("gemini_deputy_model", GeminiClinicalTask.DEPUTY_SYNTHESIS)
            ),
            GeminiClinicalTask.PRIMARY_DEPUTY: (
                _get_override("gemini_primary_deputy_model", "AEGIS_GEMINI_PRIMARY_DEPUTY_MODEL")
                or deputy_group_ovr
                or _get_default("gemini_primary_deputy_model", GeminiClinicalTask.PRIMARY_DEPUTY)
            ),
            GeminiClinicalTask.NEO_DEPUTY: (
                _get_override("gemini_neo_deputy_model", "AEGIS_GEMINI_NEO_DEPUTY_MODEL")
                or deputy_group_ovr
                or _get_default("gemini_neo_deputy_model", GeminiClinicalTask.NEO_DEPUTY)
            ),
            GeminiClinicalTask.WEEKLY_DEPUTY: (
                _get_override("gemini_weekly_deputy_model", "AEGIS_GEMINI_WEEKLY_DEPUTY_MODEL")
                or deputy_group_ovr
                or _get_default("gemini_weekly_deputy_model", GeminiClinicalTask.WEEKLY_DEPUTY)
            ),
            GeminiClinicalTask.LAB_REVISION_DEPUTY: (
                _get_override("gemini_lab_revision_deputy_model", "AEGIS_GEMINI_LAB_REVISION_DEPUTY_MODEL")
                or deputy_group_ovr
                or _get_default("gemini_lab_revision_deputy_model", GeminiClinicalTask.LAB_REVISION_DEPUTY)
            ),
            GeminiClinicalTask.REFERRAL_EXTRACTOR: (
                _get_override("gemini_referral_extractor_model", "AEGIS_GEMINI_REFERRAL_EXTRACTOR_MODEL")
                or _get_default("gemini_referral_extractor_model", GeminiClinicalTask.REFERRAL_EXTRACTOR)
            ),
            GeminiClinicalTask.ATHENA_GREETING: (
                _get_override("gemini_athena_greeting_model", "AEGIS_GEMINI_ATHENA_GREETING_MODEL")
                or athena_group_ovr
                or _get_default("gemini_athena_greeting_model", GeminiClinicalTask.ATHENA_GREETING)
            ),
            GeminiClinicalTask.ATHENA_CHAT_TURN: (
                _get_override("gemini_athena_chat_model", "AEGIS_GEMINI_ATHENA_CHAT_MODEL")
                or athena_group_ovr
                or _get_default("gemini_athena_chat_model", GeminiClinicalTask.ATHENA_CHAT_TURN)
            ),
            GeminiClinicalTask.ATHENA_MODE2_ALERT: (
                _get_override("gemini_athena_mode2_model", "AEGIS_GEMINI_ATHENA_MODE2_MODEL")
                or athena_group_ovr
                or _get_default("gemini_athena_mode2_model", GeminiClinicalTask.ATHENA_MODE2_ALERT)
            ),
            GeminiClinicalTask.ATHENA_WEEKLY_PLAN: (
                _get_override("gemini_athena_plan_model", "AEGIS_GEMINI_ATHENA_PLAN_MODEL")
                or athena_group_ovr
                or _get_default("gemini_athena_plan_model", GeminiClinicalTask.ATHENA_WEEKLY_PLAN)
            ),
            GeminiClinicalTask.ATHENA_DAILY_JOURNAL: (
                _get_override("gemini_daily_journal_model", "AEGIS_GEMINI_DAILY_JOURNAL_MODEL")
                or athena_group_ovr
                or _get_default("gemini_daily_journal_model", GeminiClinicalTask.ATHENA_DAILY_JOURNAL)
            ),
            GeminiClinicalTask.ATHENA_ARCHIVIST: (
                _get_override("gemini_athena_archivist_model", "AEGIS_GEMINI_ATHENA_ARCHIVIST_MODEL")
                or athena_group_ovr
                or _get_default("gemini_athena_archivist_model", GeminiClinicalTask.ATHENA_ARCHIVIST)
            ),
            GeminiClinicalTask.ATHENA_CYCLE_ARCHIVIST: (
                _get_override("gemini_athena_cycle_archivist_model", "AEGIS_GEMINI_ATHENA_CYCLE_ARCHIVIST_MODEL")
                or _get_override("gemini_athena_archivist_model", "AEGIS_GEMINI_ATHENA_ARCHIVIST_MODEL")
                or athena_group_ovr
                or _get_default("gemini_athena_cycle_archivist_model", GeminiClinicalTask.ATHENA_CYCLE_ARCHIVIST)
            ),
            GeminiClinicalTask.WELLNESS_DAILY: (
                _get_override("gemini_wellness_model", "AEGIS_GEMINI_WELLNESS_MODEL")
                or _get_default("gemini_wellness_model", GeminiClinicalTask.WELLNESS_DAILY)
            ),
            GeminiClinicalTask.PRIMARY_CHIEF: (
                primary_chief_ovr
                or _get_default("gemini_primary_chief_model", GeminiClinicalTask.PRIMARY_CHIEF)
            ),
            GeminiClinicalTask.NEO_CHIEF: (
                _get_override("gemini_neo_chief_model", "AEGIS_GEMINI_NEO_CHIEF_MODEL")
                or primary_chief_ovr
                or _get_default("gemini_neo_chief_model", GeminiClinicalTask.NEO_CHIEF)
            ),
            GeminiClinicalTask.LAB_REVISION_CHIEF: (
                _get_override("gemini_lab_revision_chief_model", "AEGIS_GEMINI_LAB_REVISION_CHIEF_MODEL")
                or primary_chief_ovr
                or _get_default("gemini_lab_revision_chief_model", GeminiClinicalTask.LAB_REVISION_CHIEF)
            ),
            GeminiClinicalTask.WEEKLY_CHIEF: (
                _get_override("gemini_weekly_chief_model", "AEGIS_GEMINI_WEEKLY_CHIEF_MODEL")
                or _get_default("gemini_weekly_chief_model", GeminiClinicalTask.WEEKLY_CHIEF)
            ),
            GeminiClinicalTask.REFERRAL_CHIEF: (
                _get_override("gemini_referral_chief_model", "AEGIS_GEMINI_REFERRAL_CHIEF_MODEL")
                or _get_default("gemini_referral_chief_model", GeminiClinicalTask.REFERRAL_CHIEF)
            ),
        }
        resolved: Dict[GeminiClinicalTask, str] = {}
        for task, val in settings_map.items():
            if isinstance(val, str) and val.strip():
                resolved[task] = val.strip()
        if explicit_map:
            parsed_explicit: Dict[GeminiClinicalTask, str] = {}
            for k, v in explicit_map.items():
                if isinstance(v, str) and v.strip():
                    task_enum = k if isinstance(k, GeminiClinicalTask) else GeminiClinicalTask(str(k).strip())
                    parsed_explicit[task_enum] = v.strip()
            # If caller explicitly passed DEPUTY_SYNTHESIS in task_models without individual Deputy keys,
            # propagate it to the 4 Deputy tasks (never REFERRAL_EXTRACTOR).
            if GeminiClinicalTask.DEPUTY_SYNTHESIS in parsed_explicit:
                dep_val = parsed_explicit[GeminiClinicalTask.DEPUTY_SYNTHESIS]
                for dep_task in _DEPUTY_CLINICAL_TASKS:
                    if dep_task not in parsed_explicit:
                        resolved[dep_task] = dep_val
            resolved.update(parsed_explicit)
        return resolved

    @staticmethod
    def _init_task_thinking_levels(
        explicit_map: Optional[Dict[GeminiClinicalTask | str, str]] = None,
    ) -> Dict[GeminiClinicalTask, str]:
        """
        Resolves task-specific thinking levels according to the C5.3-D 4-tier precedence order:
        1. Explicit constructor `task_thinking_levels` (`explicit_map`, including `DEPUTY_SYNTHESIS` group key).
        2. Task-specific Settings / environment override (`AEGIS_GEMINI_<TASK>_THINKING_LEVEL`).
        3. Group Settings / environment fallback (`AEGIS_GEMINI_DEPUTY_THINKING_LEVEL` for the 4 Deputies,
           `AEGIS_GEMINI_PRIMARY_CHIEF_THINKING_LEVEL` for Neo/LabRev Chief).
        4. Authoritative C5.3-D default task thinking matrix (`C5_3D_DEFAULT_TASK_THINKING_LEVELS`) / `settings`.
        """
        fields_set = getattr(settings, "model_fields_set", set()) or set()

        def _get_override(attr_name: str, env_name: str) -> Optional[str]:
            env_val = os.environ.get(env_name)
            if isinstance(env_val, str) and env_val.strip():
                return env_val.strip().lower()
            if attr_name in fields_set:
                val = getattr(settings, attr_name, None)
                if isinstance(val, str) and val.strip():
                    return val.strip().lower()
            return None

        def _get_default(attr_name: str, task: GeminiClinicalTask) -> Optional[str]:
            val = getattr(settings, attr_name, None)
            if isinstance(val, str) and val.strip():
                return val.strip().lower()
            return C5_3D_DEFAULT_TASK_THINKING_LEVELS.get(task)

        deputy_group_ovr = _get_override("gemini_deputy_thinking_level", "AEGIS_GEMINI_DEPUTY_THINKING_LEVEL")
        primary_chief_ovr = _get_override(
            "gemini_primary_chief_thinking_level", "AEGIS_GEMINI_PRIMARY_CHIEF_THINKING_LEVEL"
        )

        settings_map: Dict[GeminiClinicalTask, Optional[str]] = {
            GeminiClinicalTask.ORGAN_SPECIALIST: (
                _get_override("gemini_organ_specialist_thinking_level", "AEGIS_GEMINI_ORGAN_SPECIALIST_THINKING_LEVEL")
                or _get_default("gemini_organ_specialist_thinking_level", GeminiClinicalTask.ORGAN_SPECIALIST)
            ),
            GeminiClinicalTask.LAB_OCR_STAGE1: (
                _get_override("gemini_lab_ocr_stage1_thinking_level", "AEGIS_GEMINI_LAB_OCR_STAGE1_THINKING_LEVEL")
                or _get_default("gemini_lab_ocr_stage1_thinking_level", GeminiClinicalTask.LAB_OCR_STAGE1)
            ),
            GeminiClinicalTask.ECG_VISION: (
                _get_override("gemini_ecg_vision_thinking_level", "AEGIS_GEMINI_ECG_VISION_THINKING_LEVEL")
                or _get_default("gemini_ecg_vision_thinking_level", GeminiClinicalTask.ECG_VISION)
            ),
            GeminiClinicalTask.LAB_RECONCILER: (
                _get_override("gemini_lab_reconciler_thinking_level", "AEGIS_GEMINI_LAB_RECONCILER_THINKING_LEVEL")
                or _get_default("gemini_lab_reconciler_thinking_level", GeminiClinicalTask.LAB_RECONCILER)
            ),
            GeminiClinicalTask.ANAMNESIS_M1: (
                _get_override("gemini_anamnesis_m1_thinking_level", "AEGIS_GEMINI_ANAMNESIS_M1_THINKING_LEVEL")
                or _get_default("gemini_anamnesis_m1_thinking_level", GeminiClinicalTask.ANAMNESIS_M1)
            ),
            GeminiClinicalTask.DEPUTY_SYNTHESIS: (
                deputy_group_ovr
                or _get_default("gemini_deputy_thinking_level", GeminiClinicalTask.DEPUTY_SYNTHESIS)
            ),
            GeminiClinicalTask.PRIMARY_DEPUTY: (
                _get_override("gemini_primary_deputy_thinking_level", "AEGIS_GEMINI_PRIMARY_DEPUTY_THINKING_LEVEL")
                or deputy_group_ovr
                or _get_default("gemini_primary_deputy_thinking_level", GeminiClinicalTask.PRIMARY_DEPUTY)
            ),
            GeminiClinicalTask.NEO_DEPUTY: (
                _get_override("gemini_neo_deputy_thinking_level", "AEGIS_GEMINI_NEO_DEPUTY_THINKING_LEVEL")
                or deputy_group_ovr
                or _get_default("gemini_neo_deputy_thinking_level", GeminiClinicalTask.NEO_DEPUTY)
            ),
            GeminiClinicalTask.WEEKLY_DEPUTY: (
                _get_override("gemini_weekly_deputy_thinking_level", "AEGIS_GEMINI_WEEKLY_DEPUTY_THINKING_LEVEL")
                or deputy_group_ovr
                or _get_default("gemini_weekly_deputy_thinking_level", GeminiClinicalTask.WEEKLY_DEPUTY)
            ),
            GeminiClinicalTask.LAB_REVISION_DEPUTY: (
                _get_override(
                    "gemini_lab_revision_deputy_thinking_level", "AEGIS_GEMINI_LAB_REVISION_DEPUTY_THINKING_LEVEL"
                )
                or deputy_group_ovr
                or _get_default("gemini_lab_revision_deputy_thinking_level", GeminiClinicalTask.LAB_REVISION_DEPUTY)
            ),
            GeminiClinicalTask.REFERRAL_EXTRACTOR: (
                _get_override(
                    "gemini_referral_extractor_thinking_level", "AEGIS_GEMINI_REFERRAL_EXTRACTOR_THINKING_LEVEL"
                )
                or _get_default("gemini_referral_extractor_thinking_level", GeminiClinicalTask.REFERRAL_EXTRACTOR)
            ),
            GeminiClinicalTask.ATHENA_GREETING: (
                _get_override("gemini_athena_greeting_thinking_level", "AEGIS_GEMINI_ATHENA_GREETING_THINKING_LEVEL")
                or _get_default("gemini_athena_greeting_thinking_level", GeminiClinicalTask.ATHENA_GREETING)
            ),
            GeminiClinicalTask.ATHENA_CHAT_TURN: (
                _get_override("gemini_athena_chat_thinking_level", "AEGIS_GEMINI_ATHENA_CHAT_THINKING_LEVEL")
                or _get_default("gemini_athena_chat_thinking_level", GeminiClinicalTask.ATHENA_CHAT_TURN)
            ),
            GeminiClinicalTask.ATHENA_MODE2_ALERT: (
                _get_override("gemini_athena_mode2_thinking_level", "AEGIS_GEMINI_ATHENA_MODE2_THINKING_LEVEL")
                or _get_default("gemini_athena_mode2_thinking_level", GeminiClinicalTask.ATHENA_MODE2_ALERT)
            ),
            GeminiClinicalTask.ATHENA_WEEKLY_PLAN: (
                _get_override("gemini_athena_plan_thinking_level", "AEGIS_GEMINI_ATHENA_PLAN_THINKING_LEVEL")
                or _get_default("gemini_athena_plan_thinking_level", GeminiClinicalTask.ATHENA_WEEKLY_PLAN)
            ),
            GeminiClinicalTask.ATHENA_DAILY_JOURNAL: (
                _get_override("gemini_daily_journal_thinking_level", "AEGIS_GEMINI_DAILY_JOURNAL_THINKING_LEVEL")
                or _get_default("gemini_daily_journal_thinking_level", GeminiClinicalTask.ATHENA_DAILY_JOURNAL)
            ),
            GeminiClinicalTask.ATHENA_ARCHIVIST: (
                _get_override("gemini_athena_archivist_thinking_level", "AEGIS_GEMINI_ATHENA_ARCHIVIST_THINKING_LEVEL")
                or _get_default("gemini_athena_archivist_thinking_level", GeminiClinicalTask.ATHENA_ARCHIVIST)
            ),
            GeminiClinicalTask.ATHENA_CYCLE_ARCHIVIST: (
                _get_override(
                    "gemini_athena_cycle_archivist_thinking_level",
                    "AEGIS_GEMINI_ATHENA_CYCLE_ARCHIVIST_THINKING_LEVEL",
                )
                or _get_override("gemini_athena_archivist_thinking_level", "AEGIS_GEMINI_ATHENA_ARCHIVIST_THINKING_LEVEL")
                or _get_default("gemini_athena_cycle_archivist_thinking_level", GeminiClinicalTask.ATHENA_CYCLE_ARCHIVIST)
            ),
            GeminiClinicalTask.WELLNESS_DAILY: (
                _get_override("gemini_wellness_thinking_level", "AEGIS_GEMINI_WELLNESS_THINKING_LEVEL")
                or _get_default("gemini_wellness_thinking_level", GeminiClinicalTask.WELLNESS_DAILY)
            ),
            GeminiClinicalTask.PRIMARY_CHIEF: (
                primary_chief_ovr
                or _get_default("gemini_primary_chief_thinking_level", GeminiClinicalTask.PRIMARY_CHIEF)
            ),
            GeminiClinicalTask.NEO_CHIEF: (
                _get_override("gemini_neo_chief_thinking_level", "AEGIS_GEMINI_NEO_CHIEF_THINKING_LEVEL")
                or primary_chief_ovr
                or _get_default("gemini_neo_chief_thinking_level", GeminiClinicalTask.NEO_CHIEF)
            ),
            GeminiClinicalTask.LAB_REVISION_CHIEF: (
                _get_override(
                    "gemini_lab_revision_chief_thinking_level", "AEGIS_GEMINI_LAB_REVISION_CHIEF_THINKING_LEVEL"
                )
                or primary_chief_ovr
                or _get_default("gemini_lab_revision_chief_thinking_level", GeminiClinicalTask.LAB_REVISION_CHIEF)
            ),
            GeminiClinicalTask.WEEKLY_CHIEF: (
                _get_override("gemini_weekly_chief_thinking_level", "AEGIS_GEMINI_WEEKLY_CHIEF_THINKING_LEVEL")
                or _get_default("gemini_weekly_chief_thinking_level", GeminiClinicalTask.WEEKLY_CHIEF)
            ),
            GeminiClinicalTask.REFERRAL_CHIEF: (
                _get_override("gemini_referral_chief_thinking_level", "AEGIS_GEMINI_REFERRAL_CHIEF_THINKING_LEVEL")
                or _get_default("gemini_referral_chief_thinking_level", GeminiClinicalTask.REFERRAL_CHIEF)
            ),
        }
        resolved: Dict[GeminiClinicalTask, str] = {}
        for task, val in settings_map.items():
            if isinstance(val, str) and val.strip():
                resolved[task] = val.strip().lower()
        if explicit_map:
            parsed_explicit: Dict[GeminiClinicalTask, str] = {}
            for k, v in explicit_map.items():
                if isinstance(v, str) and v.strip():
                    task_enum = k if isinstance(k, GeminiClinicalTask) else GeminiClinicalTask(str(k).strip())
                    parsed_explicit[task_enum] = v.strip().lower()
            if GeminiClinicalTask.DEPUTY_SYNTHESIS in parsed_explicit:
                dep_val = parsed_explicit[GeminiClinicalTask.DEPUTY_SYNTHESIS]
                for dep_task in _DEPUTY_CLINICAL_TASKS:
                    if dep_task not in parsed_explicit:
                        resolved[dep_task] = dep_val
            resolved.update(parsed_explicit)
        return resolved

    @classmethod
    def from_c5_candidate_matrix(
        cls,
        *,
        referral_chief_model: str = "gemini-4-argon",
        **kwargs: Any,
    ) -> "GeminiGateway":
        """
        Builds a GeminiGateway configured with the full C5 Candidate Matrix and per-task thinking levels.
        Allows switching Referral Doctor Document Chief between 'gemini-4-argon' and 'gemini-4-carbon'.
        """
        if referral_chief_model not in ("gemini-4-argon", "gemini-4-carbon"):
            raise GeminiValidationError(
                f"referral_chief_model must be 'gemini-4-argon' or 'gemini-4-carbon', got '{referral_chief_model}'."
            )
        task_models = {task: model for task, (model, _) in C5_CANDIDATE_ROUTING_MATRIX.items()}
        task_models[GeminiClinicalTask.REFERRAL_CHIEF] = referral_chief_model
        task_thinking = {task: level for task, (_, level) in C5_CANDIDATE_ROUTING_MATRIX.items()}
        return cls(
            flash_lite_model="gemini-3.5-flash-lite",
            flash_model="gemini-4-hydrogen",
            pro_model="gemini-4-carbon",
            vision_model="gemini-4-hydrogen",
            task_models=task_models,
            task_thinking_levels=task_thinking,
            **kwargs,
        )

    @staticmethod
    def infer_clinical_task(
        *,
        model: GeminiModelRole | str,
        schema_name: Optional[str] = None,
        stage: Optional[str] = None,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        contents: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[GeminiClinicalTask]:
        """
        Deterministically maps a GeminiGateway request to its GeminiClinicalTask
        based on Pydantic response schema, audit stage, or Athena turn context.
        """
        sname = (schema_name or "").strip()
        stg = (stage or "").strip().lower()

        if sname in ("SystemAgentOutput", "NeoSystemAgentOutput"):
            return GeminiClinicalTask.ORGAN_SPECIALIST
        if sname == "VisionOcrPageExtraction":
            return GeminiClinicalTask.LAB_OCR_STAGE1
        if sname == "VisionEcgModelOutput" or stg == "preparatory_vision_ecg":
            return GeminiClinicalTask.ECG_VISION
        if sname in ("VisionOcrReconciliationOutput", "VisionOcrBatchReconciliationOutput"):
            return GeminiClinicalTask.LAB_RECONCILER
        if sname == "AnamnesisModelOutput" or stg == "preparatory_anamnesis_m1":
            return GeminiClinicalTask.ANAMNESIS_M1
        if sname == "FlashMasterOutput":
            return GeminiClinicalTask.PRIMARY_DEPUTY
        if sname == "NeoFlashMasterOutput":
            return GeminiClinicalTask.NEO_DEPUTY
        if sname == "WeeklyFlashMasterOutput":
            return GeminiClinicalTask.WEEKLY_DEPUTY
        if sname in ("LabRevisionFlashMasterOutput", "BackgroundLabRevisionDeputyOutput"):
            return GeminiClinicalTask.LAB_REVISION_DEPUTY
        if sname == "ReferralClinicalHistoryExtraction":
            return GeminiClinicalTask.REFERRAL_EXTRACTOR
        if sname == "AthenaWeeklyPlanRecord":
            return GeminiClinicalTask.ATHENA_WEEKLY_PLAN
        if sname in ("AthenaWeeklyWrapupOutput", "AthenaReferralReminderOutput"):
            return GeminiClinicalTask.ATHENA_GREETING
        if sname == "AthenaDailyAssessmentModelOutput":
            return GeminiClinicalTask.ATHENA_DAILY_JOURNAL
        if sname == "AthenaCycleArchivistModelOutput" or stg == "athena_cycle_archivist":
            return GeminiClinicalTask.ATHENA_CYCLE_ARCHIVIST
        if sname == "AthenaArchivistModelOutput" or stg == "athena_archivist":
            return GeminiClinicalTask.ATHENA_ARCHIVIST
        if sname == "WellnessModelOutput":
            return GeminiClinicalTask.WELLNESS_DAILY
        if sname == "NeoProMasterOutput":
            return GeminiClinicalTask.NEO_CHIEF
        if sname == "BackgroundLabRevisionChiefOutput":
            return GeminiClinicalTask.LAB_REVISION_CHIEF
        if sname == "ProMasterOutput":
            if "lab_revision" in stg or (prompt and "DETERMINISTIC LABORATORY DIFF" in prompt):
                return GeminiClinicalTask.LAB_REVISION_CHIEF
            return GeminiClinicalTask.PRIMARY_CHIEF
        if sname == "WeeklyProMasterOutput":
            return GeminiClinicalTask.WEEKLY_CHIEF
        if sname in ("ReferralDoctorDocumentOutput", "ReferralDoctorDocumentIntake"):
            return GeminiClinicalTask.REFERRAL_CHIEF

        # Fallback inference for text/plain Athena chat turns when explicit clinical_task is not passed.
        # Inspects only the current turn prompt (never static system_instruction or arbitrary user message text).
        turn_text = prompt or ""
        if not turn_text and contents:
            last_turn = contents[-1]
            if isinstance(last_turn, dict):
                for p in last_turn.get("parts") or []:
                    if isinstance(p, dict) and isinstance(p.get("text"), str):
                        turn_text += "\n" + p["text"]
        upper_turn = turn_text.upper()
        # Strip quoted patient message lines (`User replied: "..."` / `User sent ...: "..."`)
        # so arbitrary patient words like "Mode 2" or "vitals alert" never spoof clinical task routing.
        lines_without_patient_quote = [
            ln
            for ln in upper_turn.splitlines()
            if not (
                ln.strip().startswith("USER REPLIED")
                or ln.strip().startswith("USER SENT AN OUT-OF-TURN")
                or ln.strip().startswith("- PATIENT'S CURRENT")
            )
        ]
        server_turn_directives = "\n".join(lines_without_patient_quote)
        if (
            "YOUR INSTRUCTION (MODE 2" in server_turn_directives
            or "MODE 2 OPERATIONAL VITALS UPDATE" in server_turn_directives
            or "MODE 2 VITALS ALERT" in server_turn_directives
            or "HEART RATE SPIKE DETECTED" in server_turn_directives
            or "WEARABLE BIOMETRIC ALERT" in server_turn_directives
            or "WEARABLE BIOMETRIC EVENT" in server_turn_directives
            or "SERVICE PULSE: VITALS ALERT" in server_turn_directives
        ):
            return GeminiClinicalTask.ATHENA_MODE2_ALERT
        if (
            "INITIAL INTRODUCTION (T0)" in server_turn_directives
            or "NEO REASSESSMENT INTRODUCTION (T0)" in server_turn_directives
            or "FIRST PLANNED QUESTION" in server_turn_directives
            or "A NEW DAY HAS COME (ROUTINE MODE)" in server_turn_directives
            or "ALL WEEKLY OBSERVATION GOALS COMPLETED" in server_turn_directives
        ):
            return GeminiClinicalTask.ATHENA_GREETING
        upper_all = upper_turn + "\n" + (system_instruction or "").upper()
        if "[CLINICAL_REPORT]" in upper_all or "[GOAL_PROGRESSION]" in upper_all or "ATHENA" in upper_all:
            return GeminiClinicalTask.ATHENA_CHAT_TURN
        return None

    @staticmethod
    def build_thinking_config(
        resolved_model: str,
        thinking_level: Optional[GeminiThinkingLevel | str],
    ) -> Optional[Dict[str, Any]]:
        """
        Validates and builds `generationConfig.thinkingConfig` (`{"thinkingLevel": ...}`)
        for Gemini 3.5 and Gemini 4 models. Never sends deprecated `thinkingBudget` to Gemini 4.
        """
        if thinking_level is None:
            return None
        clean_level = (
            thinking_level.value
            if isinstance(thinking_level, GeminiThinkingLevel)
            else str(thinking_level).strip().lower()
        )
        if not clean_level:
            return None
        try:
            level_enum = GeminiThinkingLevel(clean_level)
        except ValueError as exc:
            raise GeminiValidationError(
                f"Unsupported thinking_level '{thinking_level}'. "
                f"Allowed values: {[e.value for e in GeminiThinkingLevel]}."
            ) from exc

        supported = MODEL_SUPPORTED_THINKING_LEVELS.get(resolved_model)
        if supported is not None and level_enum.value not in supported:
            raise GeminiValidationError(
                f"Model '{resolved_model}' does not support thinking_level='{level_enum.value}'. "
                f"Supported levels for '{resolved_model}': {list(supported)}."
            )
        return {"thinkingLevel": level_enum.value.upper()}

    def resolve_clinical_routing(
        self,
        model_or_role: GeminiModelRole | str,
        *,
        task: Optional[GeminiClinicalTask | str] = None,
        clinical_task: Optional[GeminiClinicalTask | str] = None,
        thinking_level: Optional[GeminiThinkingLevel | str] = None,
        schema_name: Optional[str] = None,
        stage: Optional[str] = None,
        prompt: Optional[str] = None,
        system_instruction: Optional[str] = None,
        contents: Optional[List[Dict[str, Any]]] = None,
    ) -> Tuple[Optional[GeminiClinicalTask], str, Optional[str]]:
        """
        Resolves `(clinical_task, target_model_id, target_thinking_level)` for a request:
        - Explicit `clinical_task` (or `task`) is authoritative when provided.
        - Explicit non-role model string takes precedence over task/role defaults.
        - Task-specific model override in `self.task_models` takes precedence over base `GeminiModelRole`.
        - For the 4 Deputy tasks (`PRIMARY_DEPUTY`, `NEO_DEPUTY`, `WEEKLY_DEPUTY`, `LAB_REVISION_DEPUTY`),
          falls back to `GeminiClinicalTask.DEPUTY_SYNTHESIS` if present in `self.task_models`.
          (`REFERRAL_EXTRACTOR` never falls back to `DEPUTY_SYNTHESIS`).
        - Explicit `thinking_level` takes precedence over `self.task_thinking_levels`.
        """
        effective_task_arg = clinical_task if clinical_task is not None else task
        resolved_task: Optional[GeminiClinicalTask] = None
        if effective_task_arg is not None:
            resolved_task = (
                effective_task_arg
                if isinstance(effective_task_arg, GeminiClinicalTask)
                else GeminiClinicalTask(str(effective_task_arg).strip())
            )
        else:
            resolved_task = self.infer_clinical_task(
                model=model_or_role,
                schema_name=schema_name,
                stage=stage,
                prompt=prompt,
                system_instruction=system_instruction,
                contents=contents,
            )

        is_role = isinstance(model_or_role, GeminiModelRole)
        if not is_role and isinstance(model_or_role, str):
            try:
                GeminiModelRole(model_or_role.strip())
                is_role = True
            except ValueError:
                is_role = False

        if is_role and resolved_task is not None:
            if resolved_task in self.task_models:
                target_model = self.task_models[resolved_task]
            elif (
                resolved_task in _DEPUTY_CLINICAL_TASKS
                and GeminiClinicalTask.DEPUTY_SYNTHESIS in self.task_models
            ):
                target_model = self.task_models[GeminiClinicalTask.DEPUTY_SYNTHESIS]
            else:
                target_model = self.resolve_model_name(model_or_role)
        else:
            target_model = self.resolve_model_name(model_or_role)

        eff_thinking: Optional[str] = None
        if thinking_level is not None:
            eff_thinking = (
                thinking_level.value
                if isinstance(thinking_level, GeminiThinkingLevel)
                else str(thinking_level).strip().lower()
            )
        elif resolved_task is not None:
            if resolved_task in self.task_thinking_levels:
                eff_thinking = self.task_thinking_levels[resolved_task]
            elif (
                resolved_task in _DEPUTY_CLINICAL_TASKS
                and GeminiClinicalTask.DEPUTY_SYNTHESIS in self.task_thinking_levels
            ):
                eff_thinking = self.task_thinking_levels[GeminiClinicalTask.DEPUTY_SYNTHESIS]

        return resolved_task, target_model, eff_thinking

    def get_effective_task_model(
        self,
        model_or_role: GeminiModelRole | str,
        clinical_task: Optional[GeminiClinicalTask | str] = None,
        *,
        schema_name: Optional[str] = None,
    ) -> str:
        """
        Returns the effective model ID used for `clinical_task` (or `schema_name`),
        preferring the per-coroutine ContextVar record of the exact model ID sent over HTTP
        (isolated from concurrent tasks sharing this gateway), then `self.last_resolved_models_by_task`,
        and falling back to `resolve_clinical_routing()`.
        """
        resolved_task, routed_model, _ = self.resolve_clinical_routing(
            model_or_role,
            clinical_task=clinical_task,
            schema_name=schema_name,
        )
        if resolved_task is not None:
            ctx_map = _CTX_LAST_RESOLVED_MODELS_BY_TASK.get()
            if ctx_map is not None and resolved_task in ctx_map:
                return ctx_map[resolved_task]
            if resolved_task in self.last_resolved_models_by_task:
                return self.last_resolved_models_by_task[resolved_task]
        return routed_model

    def _require_api_key(self) -> str:
        key = (self._api_key or "").strip()
        if not key or key == "YOUR_API_KEY_HERE":
            raise GeminiConfigurationError(
                "GEMINI_API_KEY is not configured on the server."
            )
        return key

    @staticmethod
    def _strip_outer_markdown_fence(raw_text: str) -> str:
        """
        Removes only outer ```json ... ``` or ``` ... ``` markdown code fences if present.
        Never performs regex replacements inside the JSON payload or medical strings.
        """
        stripped = raw_text.strip()
        if not stripped.startswith("```"):
            return stripped

        lines = stripped.splitlines()
        if len(lines) >= 2 and lines[0].strip().startswith("```") and lines[-1].strip() == "```":
            first_Fence = lines[0].strip()
            if first_Fence in ("```", "```json", "```JSON"):
                return "\n".join(lines[1:-1]).strip()
        return stripped

    @classmethod
    def parse_json_object(cls, raw_text: str) -> Dict[str, Any]:
        """
        Parses a JSON object from model text output using standard json.loads.
        Strictly forbids aggressive regex replacements on medical content.
        """
        if not isinstance(raw_text, str) or not raw_text.strip():
            raise GeminiValidationError("Model returned an empty text response.")

        cleaned = cls._strip_outer_markdown_fence(raw_text)
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError as e:
            raise GeminiValidationError(
                f"Model output is not valid JSON (line {e.lineno}, col {e.colno}): {e.msg}"
            ) from e

        if not isinstance(parsed, dict):
            raise GeminiValidationError(
                f"Expected top-level JSON object (dict), got {type(parsed).__name__}."
            )
        return parsed

    @staticmethod
    def _classify_http_error(status_code: int, response_text: str) -> Exception:
        """
        Classifies an HTTP error status and body into retryable vs non-retryable exceptions.
        Does not include sensitive patient data in exception messages.
        """
        lowered = (response_text or "").lower()

        # Check explicit auth / billing / payment markers first
        if status_code in (401, 402, 403):
            return GeminiAuthOrBillingError(
                f"Gemini API authentication or billing error (HTTP {status_code})."
            )

        if any(marker in lowered for marker in _NON_RETRYABLE_AUTH_BILLING_MARKERS):
            return GeminiAuthOrBillingError(
                f"Gemini API rejected request due to auth or billing status (HTTP {status_code})."
            )

        # Validation / client request errors (non-retryable)
        if status_code in (400, 404, 422):
            return GeminiValidationError(
                f"Gemini API request validation error (HTTP {status_code})."
            )

        # Transient rate limit or server unavailability (retryable)
        if status_code in (429, 502, 503, 504):
            return GeminiTransientError(
                f"Gemini API transient unavailability or rate limit (HTTP {status_code})."
            )

        # Other 4xx errors are non-retryable client errors
        if 400 <= status_code < 500:
            return GeminiValidationError(
                f"Gemini API client error (HTTP {status_code})."
            )

        # 500+ server errors
        return GeminiTransientError(
            f"Gemini API server error (HTTP {status_code})."
        )

    @staticmethod
    def _extract_text_from_response_payload(payload: Any) -> str:
        """Extracts generated text from standard Gemini generateContent JSON response."""
        if not isinstance(payload, dict):
            raise GeminiValidationError("Gemini API response payload is not a JSON object.")

        candidates = payload.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise GeminiValidationError("Gemini API response contains no candidates.")

        first_candidate = candidates[0]
        if not isinstance(first_candidate, dict):
            raise GeminiValidationError("Invalid candidate structure in Gemini API response.")

        content = first_candidate.get("content")
        if not isinstance(content, dict):
            raise GeminiValidationError("Missing content in Gemini API candidate.")

        parts = content.get("parts")
        if not isinstance(parts, list) or not parts:
            raise GeminiValidationError("Missing parts in Gemini API candidate content.")

        text_chunks: list[str] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            # Skip internal reasoning/thought summary parts (`{"thought": True, "text": "..."}`)
            # so thinking models never pollute structured JSON or patient-facing text.
            if part.get("thought") is True:
                continue
            if isinstance(part.get("text"), str):
                text_chunks.append(part["text"])

        combined = "".join(text_chunks).strip()
        if not combined:
            raise GeminiValidationError("Gemini API returned empty text in candidate parts.")
        return combined

    async def generate_raw_text(
        self,
        prompt: Optional[str] = None,
        model: GeminiModelRole | str = GeminiModelRole.FLASH,
        system_instruction: Optional[str] = None,
        response_mime_type: str = "application/json",
        max_output_tokens: int = 16384,
        inline_images: Optional[List[Dict[str, str]]] = None,
        contents: Optional[List[Dict[str, Any]]] = None,
        audit_context: Optional[AuditContext] = None,
        call_id: Optional[str] = None,
        _skip_audit_record: bool = False,
        task: Optional[GeminiClinicalTask | str] = None,
        clinical_task: Optional[GeminiClinicalTask | str] = None,
        thinking_level: Optional[GeminiThinkingLevel | str] = None,
        _schema_name: Optional[str] = None,
        prompt_builder: Optional[str] = None,
        logical_call_id: Optional[str] = None,
    ) -> str:
        """
        Executes a call to Gemini generateContent endpoint with bounded retries on transient 429/503/timeout.
        Supports multimodal requests with inline base64 images and multi-turn contents sequences.
        Never retries auth, billing, or validation errors.
        Records every physically executed attempt into `_CTX_LAST_EXECUTION_TRACE` and encrypted `AuditRecord`.
        """
        _CTX_LAST_EXECUTION_TRACE.set(None)
        api_key = self._require_api_key()

        if contents is not None:
            if not isinstance(contents, list) or not contents:
                raise GeminiValidationError("contents must be a non-empty list of turn objects.")
            request_contents = contents
        else:
            if not isinstance(prompt, str) or not prompt.strip():
                raise GeminiValidationError("Prompt must be a non-empty string when contents is not provided.")

            parts: List[Dict[str, Any]] = []
            if inline_images:
                for img in inline_images:
                    parts.append({
                        "inlineData": {
                            "mimeType": img["mime_type"],
                            "data": img["data_base64"],
                        }
                    })
            parts.append({"text": prompt})
            request_contents = [
                {
                    "role": "user",
                    "parts": parts,
                }
            ]

        active_ctx = audit_context or get_current_audit_context()
        resolved_task, resolved_model, resolved_thinking = self.resolve_clinical_routing(
            model,
            task=task,
            clinical_task=clinical_task,
            thinking_level=thinking_level,
            schema_name=_schema_name,
            stage=active_ctx.stage if active_ctx else None,
            prompt=prompt,
            system_instruction=system_instruction,
            contents=request_contents,
        )
        thinking_cfg = self.build_thinking_config(resolved_model, resolved_thinking)
        eff_thinking_str = (
            thinking_cfg.get("thinkingLevel")
            if isinstance(thinking_cfg, dict) and thinking_cfg.get("thinkingLevel")
            else resolved_thinking
        )
        url = f"{self.base_url}/models/{resolved_model}:generateContent"

        gen_config: Dict[str, Any] = {
            "responseMimeType": response_mime_type,
            "maxOutputTokens": max_output_tokens,
        }
        if thinking_cfg is not None:
            gen_config["thinkingConfig"] = thinking_cfg

        request_body: Dict[str, Any] = {
            "contents": request_contents,
            "generationConfig": gen_config,
        }
        if system_instruction and system_instruction.strip():
            request_body["systemInstruction"] = {
                "parts": [{"text": system_instruction.strip()}]
            }

        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        }

        append_mode = bool(isinstance(logical_call_id, str) and logical_call_id.strip())
        call_id = self._resolve_or_create_call_id(logical_call_id if append_mode else call_id)
        _CTX_LAST_DIAGNOSTIC_INFO.set(None)

        sanitized_contents, multimodal_attachments = self._sanitize_contents_and_extract_multimodal(
            request_contents,
            multimodal_refs=getattr(active_ctx, "multimodal_refs", None) if active_ctx else None,
        )
        prompt_sha256 = self._compute_prompt_sha256(
            system_instruction=system_instruction,
            structured_contents=sanitized_contents,
            prompt=prompt,
        )
        eff_prompt_for_record = prompt if prompt is not None else self._extract_last_user_text(sanitized_contents)
        request_params: Dict[str, Any] = {
            "max_output_tokens": max_output_tokens,
            "response_mime_type": response_mime_type,
            "thinking_level": eff_thinking_str,
            "temperature": None,
            "top_p": None,
            "top_k": None,
            "timeout_seconds": self.timeout_seconds,
            "max_retries": self.max_retries,
            "base_url": self.base_url,
        }

        logical_started_utc = datetime.now(timezone.utc).isoformat()
        start_time = time.perf_counter()
        attempts_log: List[AuditAttemptRecord] = []
        final_token_usage: Optional[Dict[str, Optional[int]]] = None
        final_finish_reason: Optional[str] = None
        final_http_status: Optional[int] = None
        final_raw_http_text: str = ""

        backoff = self.initial_backoff_seconds
        last_transient_error: Optional[Exception] = None
        current_attempt_num: int = 0
        current_att_started_utc: str = logical_started_utc
        current_att_t0: float = start_time

        def _publish_exec_trace() -> None:
            _CTX_LAST_EXECUTION_TRACE.set(
                {
                    "call_id": call_id,
                    "started_at_utc": logical_started_utc,
                    "attempts": list(attempts_log),
                    "token_usage": final_token_usage,
                    "finish_reason": final_finish_reason,
                    "http_status": final_http_status,
                    "raw_http_text": final_raw_http_text,
                    "max_output_tokens": max_output_tokens,
                    "response_mime_type": response_mime_type,
                    "request_params": request_params,
                    "structured_contents": sanitized_contents,
                    "multimodal_attachments": multimodal_attachments,
                    "prompt_sha256": prompt_sha256,
                    "resolved_task": resolved_task,
                    "resolved_model": resolved_model,
                    "resolved_thinking": eff_thinking_str,
                }
            )

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout_seconds),
                transport=self._transport,
            ) as client:
                for attempt in range(1, self.max_retries + 1):
                    att_started_utc = datetime.now(timezone.utc).isoformat()
                    att_t0 = time.perf_counter()
                    current_attempt_num = attempt
                    current_att_started_utc = att_started_utc
                    current_att_t0 = att_t0
                    try:
                        response = await client.post(url, json=request_body, headers=headers)
                    except (httpx.TimeoutException, httpx.NetworkError) as net_err:
                        att_completed_utc = datetime.now(timezone.utc).isoformat()
                        att_ms = round((time.perf_counter() - att_t0) * 1000.0, 2)
                        is_to = isinstance(net_err, httpx.TimeoutException)
                        err_outcome = "TIMEOUT" if is_to else "TRANSPORT_ERROR"
                        last_transient_error = GeminiTransientError(
                            f"Network or timeout error communicating with Gemini API ({type(net_err).__name__})."
                        )
                        will_retry = attempt < self.max_retries
                        attempts_log.append(
                            AuditAttemptRecord(
                                attempt_number=attempt,
                                started_at_utc=att_started_utc,
                                completed_at_utc=att_completed_utc,
                                latency_ms=att_ms,
                                model_name=resolved_model,
                                http_status=None,
                                outcome=err_outcome,
                                retry_reason=("timeout" if is_to else "transport_error") if will_retry else None,
                                error_message=str(last_transient_error),
                                token_usage=None,
                                finish_reason=None,
                                raw_response_text=None,
                            )
                        )
                        if will_retry:
                            logger.warning(
                                "Transient network error on model '%s' (attempt %d/%d). Retrying...",
                                resolved_model,
                                attempt,
                                self.max_retries,
                            )
                            if backoff > 0:
                                await self._sleep_func(backoff)
                                backoff *= 2
                            continue

                        if not _skip_audit_record and self.is_audit_enabled():
                            latency_ms = (time.perf_counter() - start_time) * 1000.0
                            ctx = audit_context or get_current_audit_context()
                            self._record_audit_event(
                                call_id=call_id,
                                ctx=ctx,
                                model=model,
                                system_instruction=system_instruction,
                                prompt=eff_prompt_for_record,
                                raw_response_text="",
                                cleaned_json_text=None,
                                parsed_json=None,
                                status=err_outcome,
                                schema_name=None,
                                validation_error=str(last_transient_error),
                                latency_ms=latency_ms,
                                attempt=attempt,
                                total_attempts=len(attempts_log),
                                diagnostic_log=f"Exhausted retries: {last_transient_error}",
                                clinical_task=resolved_task,
                                contents=request_contents,
                                started_at_utc=logical_started_utc,
                                max_output_tokens=max_output_tokens,
                                response_mime_type=response_mime_type,
                                request_params=request_params,
                                token_usage=None,
                                finish_reason=None,
                                prompt_builder=prompt_builder,
                                prompt_sha256=prompt_sha256,
                                structured_contents=sanitized_contents,
                                multimodal_attachments=multimodal_attachments,
                                attempts=attempts_log,
                                append_logical_attempt=append_mode,
                            )
                        raise last_transient_error from net_err

                    final_http_status = response.status_code
                    final_raw_http_text = response.text or ""
                    if response.status_code != 200:
                        att_completed_utc = datetime.now(timezone.utc).isoformat()
                        att_ms = round((time.perf_counter() - att_t0) * 1000.0, 2)
                        classified_err = self._classify_http_error(
                            response.status_code,
                            response.text,
                        )
                        is_transient = isinstance(classified_err, GeminiTransientError)
                        will_retry = is_transient and attempt < self.max_retries
                        err_outcome = (
                            "AUTH_OR_BILLING_ERROR"
                            if isinstance(classified_err, GeminiAuthOrBillingError)
                            else "HTTP_ERROR"
                        )
                        attempts_log.append(
                            AuditAttemptRecord(
                                attempt_number=attempt,
                                started_at_utc=att_started_utc,
                                completed_at_utc=att_completed_utc,
                                latency_ms=att_ms,
                                model_name=resolved_model,
                                http_status=response.status_code,
                                outcome=err_outcome,
                                retry_reason=f"http_{response.status_code}" if will_retry else None,
                                error_message=str(classified_err),
                                token_usage=None,
                                finish_reason=None,
                                raw_response_text=response.text or None,
                            )
                        )
                        if is_transient:
                            last_transient_error = classified_err
                            if will_retry:
                                logger.warning(
                                    "Transient HTTP %d on model '%s' (attempt %d/%d). Retrying...",
                                    response.status_code,
                                    resolved_model,
                                    attempt,
                                    self.max_retries,
                                )
                                if backoff > 0:
                                    await self._sleep_func(backoff)
                                    backoff *= 2
                                continue
                        # Non-retryable error OR retries exhausted
                        if not _skip_audit_record and self.is_audit_enabled():
                            latency_ms = (time.perf_counter() - start_time) * 1000.0
                            ctx = audit_context or get_current_audit_context()
                            self._record_audit_event(
                                call_id=call_id,
                                ctx=ctx,
                                model=model,
                                system_instruction=system_instruction,
                                prompt=eff_prompt_for_record,
                                raw_response_text=response.text,
                                cleaned_json_text=None,
                                parsed_json=None,
                                status="HTTP_ERROR",
                                schema_name=None,
                                validation_error=str(classified_err),
                                latency_ms=latency_ms,
                                attempt=attempt,
                                total_attempts=len(attempts_log),
                                diagnostic_log=f"HTTP {response.status_code}: {classified_err}",
                                clinical_task=resolved_task,
                                contents=request_contents,
                                started_at_utc=logical_started_utc,
                                max_output_tokens=max_output_tokens,
                                response_mime_type=response_mime_type,
                                request_params=request_params,
                                token_usage=None,
                                finish_reason=None,
                                prompt_builder=prompt_builder,
                                prompt_sha256=prompt_sha256,
                                structured_contents=sanitized_contents,
                                multimodal_attachments=multimodal_attachments,
                                attempts=attempts_log,
                                append_logical_attempt=append_mode,
                            )
                        raise classified_err

                    try:
                        payload = response.json()
                    except ValueError as json_err:
                        att_completed_utc = datetime.now(timezone.utc).isoformat()
                        att_ms = round((time.perf_counter() - att_t0) * 1000.0, 2)
                        attempts_log.append(
                            AuditAttemptRecord(
                                attempt_number=attempt,
                                started_at_utc=att_started_utc,
                                completed_at_utc=att_completed_utc,
                                latency_ms=att_ms,
                                model_name=resolved_model,
                                http_status=200,
                                outcome="JSON_DECODE_ERROR",
                                retry_reason=None,
                                error_message="Gemini API HTTP 200 response was not valid JSON.",
                                token_usage=None,
                                finish_reason=None,
                                raw_response_text=response.text or None,
                            )
                        )
                        if not _skip_audit_record and self.is_audit_enabled():
                            latency_ms = (time.perf_counter() - start_time) * 1000.0
                            ctx = audit_context or get_current_audit_context()
                            self._record_audit_event(
                                call_id=call_id,
                                ctx=ctx,
                                model=model,
                                system_instruction=system_instruction,
                                prompt=eff_prompt_for_record,
                                raw_response_text=response.text,
                                cleaned_json_text=None,
                                parsed_json=None,
                                status="JSON_DECODE_ERROR",
                                schema_name=None,
                                validation_error="Gemini API HTTP 200 response was not valid JSON.",
                                latency_ms=latency_ms,
                                attempt=attempt,
                                total_attempts=len(attempts_log),
                                clinical_task=resolved_task,
                                contents=request_contents,
                                started_at_utc=logical_started_utc,
                                max_output_tokens=max_output_tokens,
                                response_mime_type=response_mime_type,
                                request_params=request_params,
                                token_usage=None,
                                finish_reason=None,
                                prompt_builder=prompt_builder,
                                prompt_sha256=prompt_sha256,
                                structured_contents=sanitized_contents,
                                multimodal_attachments=multimodal_attachments,
                                attempts=attempts_log,
                                append_logical_attempt=append_mode,
                            )
                        raise GeminiValidationError(
                            "Gemini API HTTP 200 response was not valid JSON."
                        ) from json_err

                    att_completed_utc = datetime.now(timezone.utc).isoformat()
                    att_ms = round((time.perf_counter() - att_t0) * 1000.0, 2)
                    final_token_usage = self._extract_provider_token_usage(payload)
                    final_finish_reason = self._extract_finish_reason(payload)

                    try:
                        raw_text = self._extract_text_from_response_payload(payload)
                    except GeminiValidationError as ext_err:
                        attempts_log.append(
                            AuditAttemptRecord(
                                attempt_number=attempt,
                                started_at_utc=att_started_utc,
                                completed_at_utc=att_completed_utc,
                                latency_ms=att_ms,
                                model_name=resolved_model,
                                http_status=200,
                                outcome="VALIDATION_ERROR",
                                retry_reason=None,
                                error_message=str(ext_err),
                                token_usage=final_token_usage,
                                finish_reason=final_finish_reason,
                                raw_response_text=response.text or None,
                            )
                        )
                        if not _skip_audit_record and self.is_audit_enabled():
                            latency_ms = (time.perf_counter() - start_time) * 1000.0
                            ctx = audit_context or get_current_audit_context()
                            self._record_audit_event(
                                call_id=call_id,
                                ctx=ctx,
                                model=model,
                                system_instruction=system_instruction,
                                prompt=eff_prompt_for_record,
                                raw_response_text=response.text or "",
                                cleaned_json_text=None,
                                parsed_json=None,
                                status="VALIDATION_ERROR",
                                schema_name=None,
                                validation_error=str(ext_err),
                                latency_ms=latency_ms,
                                attempt=attempt,
                                total_attempts=len(attempts_log),
                                clinical_task=resolved_task,
                                contents=request_contents,
                                started_at_utc=logical_started_utc,
                                max_output_tokens=max_output_tokens,
                                response_mime_type=response_mime_type,
                                request_params=request_params,
                                token_usage=final_token_usage,
                                finish_reason=final_finish_reason,
                                prompt_builder=prompt_builder,
                                prompt_sha256=prompt_sha256,
                                structured_contents=sanitized_contents,
                                multimodal_attachments=multimodal_attachments,
                                attempts=attempts_log,
                                append_logical_attempt=append_mode,
                            )
                        raise

                    attempts_log.append(
                        AuditAttemptRecord(
                            attempt_number=attempt,
                            started_at_utc=att_started_utc,
                            completed_at_utc=att_completed_utc,
                            latency_ms=att_ms,
                            model_name=resolved_model,
                            http_status=200,
                            outcome="SUCCESS",
                            retry_reason=None,
                            error_message=None,
                            token_usage=final_token_usage,
                            finish_reason=final_finish_reason,
                            raw_response_text=raw_text,
                        )
                    )

                    self.last_resolved_model = resolved_model
                    if resolved_task is not None:
                        self.last_resolved_models_by_task[resolved_task] = resolved_model
                        self.last_call_ids_by_task[resolved_task] = call_id
                        prev_ctx_map = _CTX_LAST_RESOLVED_MODELS_BY_TASK.get()
                        new_ctx_map = dict(prev_ctx_map) if prev_ctx_map is not None else {}
                        new_ctx_map[resolved_task] = resolved_model
                        _CTX_LAST_RESOLVED_MODELS_BY_TASK.set(new_ctx_map)
                        prev_cid_map = _CTX_LAST_CALL_IDS_BY_TASK.get()
                        new_cid_map = dict(prev_cid_map) if prev_cid_map is not None else {}
                        new_cid_map[resolved_task] = call_id
                        _CTX_LAST_CALL_IDS_BY_TASK.set(new_cid_map)
                    latency_ms = (time.perf_counter() - start_time) * 1000.0
                    ctx = audit_context or get_current_audit_context()

                    diagnostic_info = None
                    if final_token_usage is not None or final_finish_reason is not None:
                        p_tok = final_token_usage.get("prompt_tokens") if final_token_usage else None
                        c_tok = final_token_usage.get("candidates_tokens") if final_token_usage else None
                        th_tok = final_token_usage.get("thoughts_tokens") if final_token_usage else None
                        tot_tok = final_token_usage.get("total_tokens") if final_token_usage else None
                        cached_tok = final_token_usage.get("cached_tokens") if final_token_usage else None
                        diagnostic_info = (
                            f"[USAGE] prompt={p_tok}, candidates={c_tok}, thoughts={th_tok}, "
                            f"total={tot_tok}, cached={cached_tok}, finish_reason={final_finish_reason}"
                        )
                        self._last_diagnostic_info = diagnostic_info
                        _CTX_LAST_DIAGNOSTIC_INFO.set(diagnostic_info)
                        if final_token_usage is not None:
                            if not hasattr(self, "usage_records") or self.usage_records is None:
                                self.usage_records = []
                            # HR-05 Phase 3 (R-6): Keep in-memory diagnostics only; NEVER write
                            # hardcoded plaintext backend/data/synthetic_patient_001_gemini_usage.jsonl.
                            # All durable usage metadata is persisted inside encrypted AuditRecord.
                            rec = {
                                "call_id": call_id,
                                "model_role": model.value if isinstance(model, GeminiModelRole) else str(model),
                                "model_name": resolved_model,
                                "task_key": resolved_task.value if resolved_task is not None else None,
                                "thinking_level": eff_thinking_str,
                                "prompt_tokens": p_tok,
                                "candidates_tokens": c_tok,
                                "thoughts_tokens": th_tok,
                                "cached_tokens": cached_tok,
                                "total_tokens": tot_tok,
                                "finish_reason": final_finish_reason,
                                "latency_ms": round(latency_ms, 2),
                                "stage": ctx.stage if ctx else "unknown",
                            }
                            self.usage_records.append(rec)

                    if not _skip_audit_record and self.is_audit_enabled():
                        self._record_audit_event(
                            call_id=call_id,
                            ctx=ctx,
                            model=model,
                            system_instruction=system_instruction,
                            prompt=eff_prompt_for_record,
                            raw_response_text=raw_text,
                            cleaned_json_text=None,
                            parsed_json=None,
                            status="SUCCESS",
                            schema_name=None,
                            validation_error=None,
                            latency_ms=latency_ms,
                            attempt=attempt,
                            total_attempts=len(attempts_log),
                            diagnostic_log=diagnostic_info,
                            clinical_task=resolved_task,
                            contents=request_contents,
                            started_at_utc=logical_started_utc,
                            max_output_tokens=max_output_tokens,
                            response_mime_type=response_mime_type,
                            request_params=request_params,
                            token_usage=final_token_usage,
                            finish_reason=final_finish_reason,
                            prompt_builder=prompt_builder,
                            prompt_sha256=prompt_sha256,
                            structured_contents=sanitized_contents,
                            multimodal_attachments=multimodal_attachments,
                            attempts=attempts_log,
                            append_logical_attempt=append_mode,
                        )
                    return raw_text

            final_err = last_transient_error or GeminiTransientError(
                f"Failed to receive response from Gemini after {self.max_retries} attempts."
            )
            if not _skip_audit_record and self.is_audit_enabled():
                latency_ms = (time.perf_counter() - start_time) * 1000.0
                ctx = audit_context or get_current_audit_context()
                self._record_audit_event(
                    call_id=call_id,
                    ctx=ctx,
                    model=model,
                    system_instruction=system_instruction,
                    prompt=eff_prompt_for_record,
                    raw_response_text="",
                    cleaned_json_text=None,
                    parsed_json=None,
                    status="TRANSIENT_EXHAUSTED",
                    schema_name=None,
                    validation_error=str(final_err),
                    latency_ms=latency_ms,
                    attempt=len(attempts_log) or self.max_retries,
                    total_attempts=len(attempts_log) or self.max_retries,
                    clinical_task=resolved_task,
                    contents=request_contents,
                    started_at_utc=logical_started_utc,
                    max_output_tokens=max_output_tokens,
                    response_mime_type=response_mime_type,
                    request_params=request_params,
                    token_usage=None,
                    finish_reason=None,
                    prompt_builder=prompt_builder,
                    prompt_sha256=prompt_sha256,
                    structured_contents=sanitized_contents,
                    multimodal_attachments=multimodal_attachments,
                    attempts=attempts_log,
                    append_logical_attempt=append_mode,
                )
            raise final_err
        except asyncio.CancelledError:
            cancel_completed_utc = datetime.now(timezone.utc).isoformat()
            cancel_latency_ms = (time.perf_counter() - start_time) * 1000.0
            att_num = max(1, current_attempt_num or (len(attempts_log) + 1))
            if not attempts_log or attempts_log[-1].attempt_number < att_num:
                attempts_log.append(
                    AuditAttemptRecord(
                        attempt_number=att_num,
                        started_at_utc=current_att_started_utc,
                        completed_at_utc=cancel_completed_utc,
                        latency_ms=round((time.perf_counter() - current_att_t0) * 1000.0, 2),
                        model_name=resolved_model,
                        http_status=None,
                        outcome="CANCELLED",
                        retry_reason=None,
                        error_message="Gemini API invocation cancelled by caller deadline.",
                        token_usage=None,
                        finish_reason=None,
                        raw_response_text=None,
                    )
                )
            if not _skip_audit_record and self.is_audit_enabled():
                ctx = audit_context or get_current_audit_context()
                self._record_audit_event(
                    call_id=call_id,
                    ctx=ctx,
                    model=model,
                    system_instruction=system_instruction,
                    prompt=eff_prompt_for_record,
                    raw_response_text=final_raw_http_text or "",
                    cleaned_json_text=None,
                    parsed_json=None,
                    status="CANCELLED",
                    schema_name=None,
                    validation_error="Gemini API invocation cancelled by caller deadline.",
                    latency_ms=cancel_latency_ms,
                    attempt=len(attempts_log) or att_num,
                    total_attempts=len(attempts_log) or att_num,
                    diagnostic_log="Cancelled by caller deadline before completion.",
                    clinical_task=resolved_task,
                    contents=request_contents,
                    started_at_utc=logical_started_utc,
                    max_output_tokens=max_output_tokens,
                    response_mime_type=response_mime_type,
                    request_params=request_params,
                    token_usage=None,
                    finish_reason=None,
                    prompt_builder=prompt_builder,
                    prompt_sha256=prompt_sha256,
                    structured_contents=sanitized_contents,
                    multimodal_attachments=multimodal_attachments,
                    attempts=attempts_log,
                    append_logical_attempt=append_mode,
                )
            raise
        finally:
            _publish_exec_trace()

    async def generate_json(
        self,
        prompt: str,
        model: GeminiModelRole | str = GeminiModelRole.FLASH,
        system_instruction: Optional[str] = None,
        max_output_tokens: int = 16384,
        inline_images: Optional[List[Dict[str, str]]] = None,
        audit_context: Optional[AuditContext] = None,
        _skip_audit_record: bool = False,
        task: Optional[GeminiClinicalTask | str] = None,
        clinical_task: Optional[GeminiClinicalTask | str] = None,
        thinking_level: Optional[GeminiThinkingLevel | str] = None,
        _schema_name: Optional[str] = None,
        prompt_builder: Optional[str] = None,
        logical_call_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Generates content and parses the response into a validated Python dictionary."""
        eff_task = clinical_task if clinical_task is not None else task
        if not self.is_audit_enabled() or _skip_audit_record:
            raw_text = await self.generate_raw_text(
                prompt=prompt,
                model=model,
                system_instruction=system_instruction,
                response_mime_type="application/json",
                max_output_tokens=max_output_tokens,
                inline_images=inline_images,
                audit_context=audit_context,
                _skip_audit_record=True,
                task=eff_task,
                clinical_task=clinical_task,
                thinking_level=thinking_level,
                _schema_name=_schema_name,
                prompt_builder=prompt_builder,
                logical_call_id=logical_call_id,
            )
            return self.parse_json_object(raw_text)

        _CTX_LAST_EXECUTION_TRACE.set(None)
        append_mode = bool(isinstance(logical_call_id, str) and logical_call_id.strip())
        call_id = self._resolve_or_create_call_id(logical_call_id if append_mode else None)
        start_time = time.perf_counter()
        ctx = audit_context or get_current_audit_context()

        try:
            raw_text = await self.generate_raw_text(
                prompt=prompt,
                model=model,
                system_instruction=system_instruction,
                response_mime_type="application/json",
                max_output_tokens=max_output_tokens,
                inline_images=inline_images,
                audit_context=audit_context,
                call_id=call_id,
                _skip_audit_record=True,
                task=eff_task,
                clinical_task=clinical_task,
                thinking_level=thinking_level,
                _schema_name=_schema_name,
                prompt_builder=prompt_builder,
            )
        except Exception as net_err:
            trace = _CTX_LAST_EXECUTION_TRACE.get() or {}
            trace_attempts: List[AuditAttemptRecord] = list(trace.get("attempts") or [])
            latency_ms = (time.perf_counter() - start_time) * 1000.0
            if trace_attempts and trace_attempts[-1].outcome in (
                "HTTP_ERROR",
                "AUTH_OR_BILLING_ERROR",
                "JSON_DECODE_ERROR",
                "TIMEOUT",
                "TRANSPORT_ERROR",
                "VALIDATION_ERROR",
            ):
                err_status = trace_attempts[-1].outcome
            else:
                err_status = "TIMEOUT" if "timeout" in str(net_err).lower() else "TRANSPORT_ERROR"
            self._record_audit_event(
                call_id=call_id,
                ctx=ctx,
                model=model,
                system_instruction=system_instruction,
                prompt=prompt,
                raw_response_text=str(trace.get("raw_http_text") or ""),
                cleaned_json_text=None,
                parsed_json=None,
                status=err_status,
                schema_name=None,
                validation_error=str(net_err),
                latency_ms=latency_ms,
                attempt=len(trace_attempts) or 1,
                total_attempts=len(trace_attempts) or self.max_retries,
                clinical_task=eff_task,
                started_at_utc=trace.get("started_at_utc"),
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                request_params=trace.get("request_params"),
                token_usage=trace.get("token_usage"),
                finish_reason=trace.get("finish_reason"),
                prompt_builder=prompt_builder,
                prompt_sha256=trace.get("prompt_sha256"),
                structured_contents=trace.get("structured_contents"),
                multimodal_attachments=trace.get("multimodal_attachments"),
                attempts=trace_attempts,
                append_logical_attempt=append_mode,
            )
            raise

        trace = _CTX_LAST_EXECUTION_TRACE.get() or {}
        trace_attempts = [a.model_copy(deep=True) for a in (trace.get("attempts") or [])]

        cleaned = self._strip_outer_markdown_fence(raw_text)
        try:
            parsed = self.parse_json_object(raw_text)
        except GeminiValidationError as json_err:
            if trace_attempts:
                trace_attempts[-1].outcome = "JSON_DECODE_ERROR"
                trace_attempts[-1].error_message = str(json_err)
            latency_ms = (time.perf_counter() - start_time) * 1000.0
            self._record_audit_event(
                call_id=call_id,
                ctx=ctx,
                model=model,
                system_instruction=system_instruction,
                prompt=prompt,
                raw_response_text=raw_text,
                cleaned_json_text=cleaned,
                parsed_json=None,
                status="JSON_DECODE_ERROR",
                schema_name=None,
                validation_error=str(json_err),
                latency_ms=latency_ms,
                attempt=len(trace_attempts) or 1,
                total_attempts=len(trace_attempts) or 1,
                diagnostic_log=_CTX_LAST_DIAGNOSTIC_INFO.get() or getattr(self, "_last_diagnostic_info", None),
                clinical_task=eff_task,
                started_at_utc=trace.get("started_at_utc"),
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                request_params=trace.get("request_params"),
                token_usage=trace.get("token_usage"),
                finish_reason=trace.get("finish_reason"),
                prompt_builder=prompt_builder,
                prompt_sha256=trace.get("prompt_sha256"),
                structured_contents=trace.get("structured_contents"),
                multimodal_attachments=trace.get("multimodal_attachments"),
                attempts=trace_attempts,
                append_logical_attempt=append_mode,
            )
            raise json_err

        latency_ms = (time.perf_counter() - start_time) * 1000.0
        self._record_audit_event(
            call_id=call_id,
            ctx=ctx,
            model=model,
            system_instruction=system_instruction,
            prompt=prompt,
            raw_response_text=raw_text,
            cleaned_json_text=cleaned,
            parsed_json=parsed,
            status="SUCCESS",
            schema_name=None,
            validation_error=None,
            latency_ms=latency_ms,
            attempt=len(trace_attempts) or 1,
            total_attempts=len(trace_attempts) or 1,
            diagnostic_log=_CTX_LAST_DIAGNOSTIC_INFO.get() or getattr(self, "_last_diagnostic_info", None),
            clinical_task=eff_task,
            started_at_utc=trace.get("started_at_utc"),
            max_output_tokens=max_output_tokens,
            response_mime_type="application/json",
            request_params=trace.get("request_params"),
            token_usage=trace.get("token_usage"),
            finish_reason=trace.get("finish_reason"),
            prompt_builder=prompt_builder,
            prompt_sha256=trace.get("prompt_sha256"),
            structured_contents=trace.get("structured_contents"),
            multimodal_attachments=trace.get("multimodal_attachments"),
            attempts=trace_attempts,
            append_logical_attempt=append_mode,
        )
        return parsed

    async def generate_structured(
        self,
        prompt: str,
        response_schema: Type[T],
        model: GeminiModelRole | str = GeminiModelRole.FLASH,
        system_instruction: Optional[str] = None,
        max_output_tokens: int = 16384,
        inline_images: Optional[List[Dict[str, str]]] = None,
        audit_context: Optional[AuditContext] = None,
        task: Optional[GeminiClinicalTask | str] = None,
        clinical_task: Optional[GeminiClinicalTask | str] = None,
        thinking_level: Optional[GeminiThinkingLevel | str] = None,
        prompt_builder: Optional[str] = None,
        logical_call_id: Optional[str] = None,
    ) -> T:
        """
        Generates content, parses JSON strictly, and validates against a Pydantic BaseModel schema.
        Raises GeminiValidationError if the response does not conform to response_schema.
        Preserves raw text, full physical retry history, and schema validation errors for clinical auditability.
        """
        eff_task = clinical_task if clinical_task is not None else task
        schema_name = getattr(response_schema, "__name__", str(response_schema))
        if not self.is_audit_enabled():
            parsed_dict = await self.generate_json(
                prompt=prompt,
                model=model,
                system_instruction=system_instruction,
                max_output_tokens=max_output_tokens,
                inline_images=inline_images,
                _skip_audit_record=True,
                task=eff_task,
                clinical_task=clinical_task,
                thinking_level=thinking_level,
                _schema_name=schema_name,
                prompt_builder=prompt_builder,
                logical_call_id=logical_call_id,
            )
            try:
                return response_schema.model_validate(parsed_dict)
            except ValidationError as val_err:
                raise GeminiValidationError(
                    f"Model response failed structured schema validation for {response_schema.__name__}: {val_err}"
                ) from val_err

        _CTX_LAST_EXECUTION_TRACE.set(None)
        append_mode = bool(isinstance(logical_call_id, str) and logical_call_id.strip())
        call_id = self._resolve_or_create_call_id(logical_call_id if append_mode else None)
        start_time = time.perf_counter()
        ctx = audit_context or get_current_audit_context()

        try:
            raw_text = await self.generate_raw_text(
                prompt=prompt,
                model=model,
                system_instruction=system_instruction,
                response_mime_type="application/json",
                max_output_tokens=max_output_tokens,
                inline_images=inline_images,
                audit_context=audit_context,
                call_id=call_id,
                _skip_audit_record=True,
                task=eff_task,
                clinical_task=clinical_task,
                thinking_level=thinking_level,
                _schema_name=schema_name,
                prompt_builder=prompt_builder,
            )
        except Exception as net_err:
            trace = _CTX_LAST_EXECUTION_TRACE.get() or {}
            trace_attempts: List[AuditAttemptRecord] = list(trace.get("attempts") or [])
            latency_ms = (time.perf_counter() - start_time) * 1000.0
            if trace_attempts and trace_attempts[-1].outcome in (
                "HTTP_ERROR",
                "AUTH_OR_BILLING_ERROR",
                "JSON_DECODE_ERROR",
                "TIMEOUT",
                "TRANSPORT_ERROR",
                "VALIDATION_ERROR",
            ):
                err_status = trace_attempts[-1].outcome
            else:
                err_status = "TIMEOUT" if "timeout" in str(net_err).lower() else "TRANSPORT_ERROR"
            self._record_audit_event(
                call_id=call_id,
                ctx=ctx,
                model=model,
                system_instruction=system_instruction,
                prompt=prompt,
                raw_response_text=str(trace.get("raw_http_text") or ""),
                cleaned_json_text=None,
                parsed_json=None,
                status=err_status,
                schema_name=response_schema.__name__,
                validation_error=str(net_err),
                latency_ms=latency_ms,
                attempt=len(trace_attempts) or 1,
                total_attempts=len(trace_attempts) or self.max_retries,
                clinical_task=eff_task,
                started_at_utc=trace.get("started_at_utc"),
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                request_params=trace.get("request_params"),
                token_usage=trace.get("token_usage"),
                finish_reason=trace.get("finish_reason"),
                prompt_builder=prompt_builder,
                prompt_sha256=trace.get("prompt_sha256"),
                structured_contents=trace.get("structured_contents"),
                multimodal_attachments=trace.get("multimodal_attachments"),
                attempts=trace_attempts,
                append_logical_attempt=append_mode,
            )
            raise
        except asyncio.CancelledError:
            trace = _CTX_LAST_EXECUTION_TRACE.get() or {}
            trace_attempts = list(trace.get("attempts") or [])
            latency_ms = (time.perf_counter() - start_time) * 1000.0
            self._record_audit_event(
                call_id=call_id,
                ctx=ctx,
                model=model,
                system_instruction=system_instruction,
                prompt=prompt,
                raw_response_text=str(trace.get("raw_http_text") or ""),
                cleaned_json_text=None,
                parsed_json=None,
                status="CANCELLED",
                schema_name=response_schema.__name__,
                validation_error="Gemini structured invocation cancelled by caller deadline.",
                latency_ms=latency_ms,
                attempt=len(trace_attempts) or 1,
                total_attempts=len(trace_attempts) or 1,
                diagnostic_log="Cancelled by caller deadline before completion.",
                clinical_task=eff_task,
                started_at_utc=trace.get("started_at_utc"),
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                request_params=trace.get("request_params"),
                token_usage=trace.get("token_usage"),
                finish_reason=trace.get("finish_reason"),
                prompt_builder=prompt_builder,
                prompt_sha256=trace.get("prompt_sha256"),
                structured_contents=trace.get("structured_contents"),
                multimodal_attachments=trace.get("multimodal_attachments"),
                attempts=trace_attempts,
                append_logical_attempt=append_mode,
            )
            raise

        trace = _CTX_LAST_EXECUTION_TRACE.get() or {}
        trace_attempts = [a.model_copy(deep=True) for a in (trace.get("attempts") or [])]

        cleaned = self._strip_outer_markdown_fence(raw_text)
        try:
            parsed_dict = self.parse_json_object(raw_text)
        except GeminiValidationError as json_err:
            if trace_attempts:
                trace_attempts[-1].outcome = "JSON_DECODE_ERROR"
                trace_attempts[-1].error_message = str(json_err)
            latency_ms = (time.perf_counter() - start_time) * 1000.0
            self._record_audit_event(
                call_id=call_id,
                ctx=ctx,
                model=model,
                system_instruction=system_instruction,
                prompt=prompt,
                raw_response_text=raw_text,
                cleaned_json_text=cleaned,
                parsed_json=None,
                status="JSON_DECODE_ERROR",
                schema_name=response_schema.__name__,
                validation_error=str(json_err),
                latency_ms=latency_ms,
                attempt=len(trace_attempts) or 1,
                total_attempts=len(trace_attempts) or 1,
                diagnostic_log=_CTX_LAST_DIAGNOSTIC_INFO.get() or getattr(self, "_last_diagnostic_info", None),
                clinical_task=eff_task,
                started_at_utc=trace.get("started_at_utc"),
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                request_params=trace.get("request_params"),
                token_usage=trace.get("token_usage"),
                finish_reason=trace.get("finish_reason"),
                prompt_builder=prompt_builder,
                prompt_sha256=trace.get("prompt_sha256"),
                structured_contents=trace.get("structured_contents"),
                multimodal_attachments=trace.get("multimodal_attachments"),
                attempts=trace_attempts,
                append_logical_attempt=append_mode,
            )
            raise json_err

        try:
            validated = response_schema.model_validate(parsed_dict)
        except ValidationError as val_err:
            latency_ms = (time.perf_counter() - start_time) * 1000.0
            val_msg = (
                f"Model response failed structured schema validation for {response_schema.__name__}: {val_err}"
            )
            if trace_attempts:
                trace_attempts[-1].outcome = "SCHEMA_ERROR"
                trace_attempts[-1].error_message = val_msg
            self._record_audit_event(
                call_id=call_id,
                ctx=ctx,
                model=model,
                system_instruction=system_instruction,
                prompt=prompt,
                raw_response_text=raw_text,
                cleaned_json_text=cleaned,
                parsed_json=parsed_dict,
                status="SCHEMA_ERROR",
                schema_name=response_schema.__name__,
                validation_error=val_msg,
                latency_ms=latency_ms,
                attempt=len(trace_attempts) or 1,
                total_attempts=len(trace_attempts) or 1,
                diagnostic_log=_CTX_LAST_DIAGNOSTIC_INFO.get() or getattr(self, "_last_diagnostic_info", None),
                clinical_task=eff_task,
                started_at_utc=trace.get("started_at_utc"),
                max_output_tokens=max_output_tokens,
                response_mime_type="application/json",
                request_params=trace.get("request_params"),
                token_usage=trace.get("token_usage"),
                finish_reason=trace.get("finish_reason"),
                prompt_builder=prompt_builder,
                prompt_sha256=trace.get("prompt_sha256"),
                structured_contents=trace.get("structured_contents"),
                multimodal_attachments=trace.get("multimodal_attachments"),
                attempts=trace_attempts,
                append_logical_attempt=append_mode,
            )
            raise GeminiValidationError(val_msg) from val_err

        latency_ms = (time.perf_counter() - start_time) * 1000.0
        self._record_audit_event(
            call_id=call_id,
            ctx=ctx,
            model=model,
            system_instruction=system_instruction,
            prompt=prompt,
            raw_response_text=raw_text,
            cleaned_json_text=cleaned,
            parsed_json=parsed_dict,
            status="SUCCESS",
            schema_name=response_schema.__name__,
            validation_error=None,
            latency_ms=latency_ms,
            attempt=len(trace_attempts) or 1,
            total_attempts=len(trace_attempts) or 1,
            diagnostic_log=_CTX_LAST_DIAGNOSTIC_INFO.get() or getattr(self, "_last_diagnostic_info", None),
            clinical_task=eff_task,
            started_at_utc=trace.get("started_at_utc"),
            max_output_tokens=max_output_tokens,
            response_mime_type="application/json",
            request_params=trace.get("request_params"),
            token_usage=trace.get("token_usage"),
            finish_reason=trace.get("finish_reason"),
            prompt_builder=prompt_builder,
            prompt_sha256=trace.get("prompt_sha256"),
            structured_contents=trace.get("structured_contents"),
            multimodal_attachments=trace.get("multimodal_attachments"),
            attempts=trace_attempts,
            append_logical_attempt=append_mode,
        )
        return validated

    async def run_neo_system_specialist(
        self,
        prompt: str,
    ) -> Any:
        """Executes Gemini Flash-Lite for an organ specialist in Neo mode."""
        from app.schemas.consilium import NeoSystemAgentOutput

        return await self.generate_structured(
            prompt=prompt,
            response_schema=NeoSystemAgentOutput,
            model=GeminiModelRole.FLASH_LITE,
        )

    async def run_neo_flash_master(
        self,
        prompt: str,
    ) -> Any:
        """Executes Gemini Flash in Neo mode for Deputy Chief Physician intersystem synthesis & longitudinal audit."""
        from app.schemas.consilium import NeoFlashMasterOutput

        return await self.generate_structured(
            prompt=prompt,
            response_schema=NeoFlashMasterOutput,
            model=GeminiModelRole.FLASH,
        )

    async def run_neo_pro_master(
        self,
        prompt: str,
    ) -> Any:
        """Executes Gemini Pro in Neo mode for Chief Physician clinical verdict & quality gate."""
        from app.schemas.consilium import NeoProMasterOutput

        return await self.generate_structured(
            prompt=prompt,
            response_schema=NeoProMasterOutput,
            model=GeminiModelRole.PRO,
        )


def resolve_gateway_report_model(
    gateway: Any,
    role: GeminiModelRole | str,
    clinical_task: Optional[GeminiClinicalTask | str] = None,
    *,
    schema_name: Optional[str] = None,
) -> str:
    """
    Unified helper for resolving the exact model ID to store in `ModelReport.model`.
    - For `GeminiGateway`, returns `get_effective_task_model(...)` (which prefers the exact
      model ID sent over HTTP for `clinical_task`, or the task-routed model ID).
    - Safely supports duck-typed test gateways that only define `resolve_model_name(...)`
      or `.flash_model` / `.pro_model` / `.flash_lite_model` / `.vision_model`.
    """
    if hasattr(gateway, "get_effective_task_model") and callable(gateway.get_effective_task_model):
        return gateway.get_effective_task_model(
            role,
            clinical_task=clinical_task,
            schema_name=schema_name,
        )
    if hasattr(gateway, "resolve_clinical_routing") and callable(gateway.resolve_clinical_routing):
        _, target_model, _ = gateway.resolve_clinical_routing(
            role,
            clinical_task=clinical_task,
            schema_name=schema_name,
        )
        return target_model
    if hasattr(gateway, "resolve_model_name") and callable(gateway.resolve_model_name):
        return gateway.resolve_model_name(role)

    role_enum = role if isinstance(role, GeminiModelRole) else GeminiModelRole(str(role).strip())
    if role_enum == GeminiModelRole.FLASH_LITE:
        return getattr(gateway, "flash_lite_model", settings.gemini_flash_lite_model)
    if role_enum == GeminiModelRole.FLASH:
        return getattr(gateway, "flash_model", settings.gemini_flash_model)
    if role_enum == GeminiModelRole.PRO:
        return getattr(gateway, "pro_model", settings.gemini_pro_model)
    if role_enum == GeminiModelRole.VISION:
        return getattr(gateway, "vision_model", getattr(settings, "gemini_vision_model", "gemini-3.8-flash"))
    return str(role)
