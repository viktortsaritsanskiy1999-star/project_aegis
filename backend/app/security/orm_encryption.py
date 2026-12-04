from __future__ import annotations

import hashlib
import json
import threading
import uuid
import weakref
from typing import Any, FrozenSet, List, Mapping, Optional, Tuple

from sqlalchemy import and_, event, inspect as sa_inspect, or_
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from app.config import settings
from app.security.encryption import (
    ENVELOPE_MARKER_KEY,
    EncryptionConfigurationError,
    EncryptionContext,
    EncryptionContextError,
    EncryptionFormatError,
    EncryptionService,
    is_encrypted_envelope,
)

# Strictly non-medical operational lock/lease report types in `model_reports`
# that require SQL JSON-path queries on `content["lease_owner_id"]` / `["expires_at_utc"]`.
# Every other `ModelReport` record is treated as medical/sensitive and encrypted.
NON_MEDICAL_LOCK_REPORT_TYPES: FrozenSet[str] = frozenset({
    "cycle_consilium_coordination_lock",
    "primary_consilium_in_flight_lock",
    "weekly_consilium_in_flight_lock",
    "lab_revision_in_flight_lock",
    "mode2_vitals_in_flight_lock",
    "anamnesis_m1_in_flight_lock",
    "athena_chat_in_flight_lock",
    "ecg_vision_in_flight_lock",
    "lab_ocr_in_flight_lock",
})
AUTOMATION_JOB_REPORT_PREFIX: str = "auto_job_"

_PENDING_PLAINTEXT_KEY = "_aegis_pending_encrypted_plaintext"
_LEGACY_PLAINTEXT_KEY = "_aegis_legacy_plaintext_instances"

_CACHE_LOCK = threading.Lock()
_CACHED_CONFIG_KEY: Optional[Tuple[str, str, bool, str, str]] = None
_CACHED_SERVICE: Optional[EncryptionService] = None

_HOOKS_LOCK = threading.Lock()
_HOOKS_REGISTERED: bool = False


def is_non_medical_operational_report_type(report_type: Optional[str]) -> bool:
    """
    Returns True strictly for verified non-medical operational lease/lock
    and background automation queue records stored in `model_reports`.
    """
    clean = (report_type or "").strip()
    return (
        clean in NON_MEDICAL_LOCK_REPORT_TYPES
        or clean.startswith(AUTOMATION_JOB_REPORT_PREFIX)
    )


def get_active_encryption_service() -> Optional[EncryptionService]:
    """
    Returns the active `EncryptionService` from current runtime settings,
    refreshing automatically whenever encryption configuration settings change.
    """
    global _CACHED_CONFIG_KEY, _CACHED_SERVICE
    cfg_key = (
        settings.data_encryption_keys,
        settings.active_encryption_kid,
        bool(settings.require_data_encryption),
        settings.blind_index_keys,
        settings.active_blind_index_kid,
    )
    with _CACHE_LOCK:
        if _CACHED_CONFIG_KEY != cfg_key:
            svc = EncryptionService.from_settings()
            _CACHED_SERVICE = svc
            _CACHED_CONFIG_KEY = cfg_key
        return _CACHED_SERVICE


def reset_encryption_service_cache() -> None:
    """Clears the cached EncryptionService instance (useful in tests)."""
    global _CACHED_CONFIG_KEY, _CACHED_SERVICE
    with _CACHE_LOCK:
        _CACHED_CONFIG_KEY = None
        _CACHED_SERVICE = None


def build_anamnesis_draft_context(
    draft: Any,
    *,
    ensure_record_id: bool = False,
) -> EncryptionContext:
    """Builds canonical AAD EncryptionContext for an `AnamnesisDraft` ORM row."""
    record_id = (getattr(draft, "draft_id", None) or "").strip()
    if not record_id:
        if not ensure_record_id:
            raise EncryptionContextError(
                "AnamnesisDraft.draft_id must be populated to verify AAD context."
            )
        record_id = str(uuid.uuid4())
        draft.draft_id = record_id

    patient_id = (getattr(draft, "patient_id", None) or "").strip()
    if not patient_id:
        raise EncryptionContextError(
            "AnamnesisDraft.patient_id must be non-empty for AAD binding."
        )

    return EncryptionContext(
        table="anamnesis_drafts",
        record_id=record_id,
        patient_id=patient_id,
    )


def build_model_report_context(
    report: Any,
    *,
    ensure_version: bool = False,
) -> EncryptionContext:
    """Builds canonical AAD EncryptionContext for a clinical `ModelReport` ORM row."""
    report_id = (getattr(report, "report_id", None) or "").strip()
    cycle_id = (getattr(report, "cycle_id", None) or "").strip()
    report_type = (getattr(report, "report_type", None) or "").strip()
    privacy_level = (getattr(report, "privacy_level", None) or "").strip()
    raw_version = getattr(report, "version", None)
    if raw_version is None and ensure_version:
        raw_version = 1
        report.version = 1

    if not report_id or not cycle_id or not report_type or not privacy_level:
        raise EncryptionContextError(
            "ModelReport must define report_id, cycle_id, report_type, and privacy_level for AAD binding."
        )
    if raw_version is None or int(raw_version) < 1:
        raise EncryptionContextError(
            f"ModelReport.version must be >= 1 for AAD binding (got {raw_version!r})."
        )

    return EncryptionContext(
        table="model_reports",
        record_id=report_id,
        cycle_id=cycle_id,
        report_type=report_type,
        privacy_level=privacy_level,
        version=int(raw_version),
    )


def build_audit_review_context(
    review: Any,
    *,
    ensure_record_id: bool = False,
) -> EncryptionContext:
    """Builds canonical AAD EncryptionContext for a `ClinicalAIAuditReview` ORM row."""
    record_id = (getattr(review, "review_id", None) or "").strip()
    if not record_id:
        if not ensure_record_id:
            raise EncryptionContextError(
                "ClinicalAIAuditReview.review_id must be populated to verify AAD context."
            )
        record_id = f"rev_{uuid.uuid4().hex[:16]}"
        review.review_id = record_id

    patient_id = (getattr(review, "patient_id", None) or "").strip()
    cycle_id = (getattr(review, "cycle_id", None) or "").strip()
    if not patient_id or not cycle_id:
        raise EncryptionContextError(
            "ClinicalAIAuditReview must define non-empty patient_id and cycle_id for AAD binding."
        )

    return EncryptionContext(
        table="clinical_ai_audit_reviews",
        record_id=record_id,
        patient_id=patient_id,
        cycle_id=cycle_id,
    )


def build_google_identity_context(
    identity: Any,
    *,
    ensure_record_id: bool = False,
) -> EncryptionContext:
    """Builds canonical AAD EncryptionContext for a `PatientGoogleIdentity` ORM row."""
    record_id = (getattr(identity, "id", None) or "").strip()
    if not record_id:
        if not ensure_record_id:
            raise EncryptionContextError(
                "PatientGoogleIdentity.id must be populated to verify AAD context."
            )
        record_id = f"gid_{uuid.uuid4().hex[:14]}"
        identity.id = record_id

    patient_id = (getattr(identity, "patient_id", None) or "").strip()
    if not patient_id:
        raise EncryptionContextError(
            "PatientGoogleIdentity.patient_id must be non-empty for AAD binding."
        )

    return EncryptionContext(
        table="patient_google_identities",
        record_id=record_id,
        patient_id=patient_id,
    )


HEALTH_MEASUREMENT_ENCRYPTED_FIELDS: Tuple[str, ...] = (
    "pulse",
    "systolic",
    "diastolic",
    "spo2",
    "note",
    "raw_metadata",
)


def build_health_measurement_context(
    measurement: Any,
    *,
    ensure_record_id: bool = False,
) -> EncryptionContext:
    """Builds canonical AAD EncryptionContext for a `HealthMeasurement` ORM row."""
    record_uuid = (getattr(measurement, "record_uuid", None) or "").strip()
    if not record_uuid:
        if not ensure_record_id:
            raise EncryptionContextError(
                "HealthMeasurement.record_uuid must be populated to verify AAD context."
            )
        record_uuid = str(uuid.uuid4())
        measurement.record_uuid = record_uuid

    cycle_id = (getattr(measurement, "cycle_id", None) or "").strip()
    if not cycle_id:
        session_id = (getattr(measurement, "session_id", None) or "").strip()
        if session_id:
            cycle_id = f"session:{session_id}"
    if not cycle_id:
        raise EncryptionContextError(
            "HealthMeasurement requires cycle_id or session_id for AAD binding."
        )

    return EncryptionContext(
        table="health_measurements",
        record_id=record_uuid,
        cycle_id=cycle_id,
    )


def build_beta_whitelist_context(
    entry: Any,
    *,
    ensure_record_id: bool = False,
) -> EncryptionContext:
    """Builds canonical AAD EncryptionContext for a `BetaAccessWhitelist` ORM row."""
    record_id = (getattr(entry, "id", None) or "").strip()
    if not record_id:
        if not ensure_record_id:
            raise EncryptionContextError(
                "BetaAccessWhitelist.id must be populated to verify AAD context."
            )
        record_id = f"bw_{uuid.uuid4().hex[:14]}"
        entry.id = record_id

    id_type = (getattr(entry, "identifier_type", None) or "").strip().lower()
    if id_type not in ("email", "google_sub"):
        raise EncryptionContextError(
            "BetaAccessWhitelist.identifier_type must be 'email' or 'google_sub' for AAD binding."
        )

    return EncryptionContext(
        table="beta_access_whitelist",
        record_id=record_id,
        patient_id=f"beta_whitelist:{id_type}",
        report_type=id_type,
    )


def build_beta_whitelist_lookup_clause(identifier_type: str, raw_value: str) -> Any:
    """
    Constructs a SQLAlchemy WHERE clause for matching `BetaAccessWhitelist` rows
    without storing or comparing plaintext email addresses when encryption is active.
    Supports active and rotated blind-index keys cleanly.
    """
    from app.models.beta_whitelist import BetaAccessWhitelist

    clean_type = (identifier_type or "").strip().lower()
    norm_val = raw_value.strip().lower() if clean_type == "email" else raw_value.strip()

    svc = get_active_encryption_service()
    if svc is None:
        return and_(
            BetaAccessWhitelist.identifier_type == clean_type,
            BetaAccessWhitelist.identifier_value == norm_val,
        )

    candidates = svc.compute_blind_index_candidates(
        table="beta_access_whitelist",
        field_type=clean_type,
        normalized_value=norm_val,
    )
    if clean_type == "google_sub":
        return and_(
            BetaAccessWhitelist.identifier_type == clean_type,
            or_(
                BetaAccessWhitelist.identifier_blind_index.in_(candidates),
                BetaAccessWhitelist.identifier_value == norm_val,
            ),
        )
    if settings.allow_plaintext_legacy_read:
        return and_(
            BetaAccessWhitelist.identifier_type == clean_type,
            or_(
                BetaAccessWhitelist.identifier_blind_index.in_(candidates),
                and_(
                    BetaAccessWhitelist.identifier_blind_index.is_(None),
                    BetaAccessWhitelist.identifier_value == norm_val,
                ),
            ),
        )
    return and_(
        BetaAccessWhitelist.identifier_type == clean_type,
        BetaAccessWhitelist.identifier_blind_index.in_(candidates),
    )


def _get_legacy_plaintext_set(session: Optional[Session]) -> Optional[weakref.WeakSet[Any]]:
    if session is None:
        return None
    existing = session.info.get(_LEGACY_PLAINTEXT_KEY)
    if existing is None:
        existing = weakref.WeakSet()
        session.info[_LEGACY_PLAINTEXT_KEY] = existing
    return existing


def _decrypt_loaded_attribute(
    target: Any,
    attr_name: str,
    context: EncryptionContext,
    *,
    session: Optional[Session],
) -> None:
    insp = sa_inspect(target)
    if attr_name not in insp.dict:
        return

    raw_val = insp.dict[attr_name]
    svc = get_active_encryption_service()
    if svc is None:
        if is_encrypted_envelope(raw_val):
            raise EncryptionConfigurationError(
                "Encrypted medical record encountered while data encryption keys are not configured."
            )
        return

    plaintext, was_encrypted = svc.decrypt_json_for_migration(
        raw_val,
        context=context,
        allow_plaintext_legacy=bool(settings.allow_plaintext_legacy_read),
    )
    set_committed_value(target, attr_name, plaintext)

    if not was_encrypted:
        effective_session = session or insp.session
        legacy_set = _get_legacy_plaintext_set(effective_session)
        if legacy_set is not None:
            legacy_set.add(target)


def _prepare_encrypted_attribute_for_flush(
    session: Session,
    instance: Any,
    attr_name: str,
    context: EncryptionContext,
    svc: EncryptionService,
    *,
    is_new: bool,
    pending: List[Tuple[Any, str, Any]],
    legacy_set: Optional[weakref.WeakSet[Any]],
) -> None:
    insp = sa_inspect(instance)
    attr_has_changes = insp.attrs[attr_name].history.has_changes()
    is_legacy_plaintext = legacy_set is not None and instance in legacy_set

    if not is_new and not attr_has_changes and not is_legacy_plaintext:
        return

    plaintext_val = getattr(instance, attr_name)
    envelope = svc.encrypt_json(plaintext_val, context=context)
    pending.append((instance, attr_name, plaintext_val))
    setattr(instance, attr_name, envelope)
    if legacy_set is not None and instance in legacy_set:
        legacy_set.discard(instance)


def _looks_like_text_envelope(raw_val: Any) -> bool:
    if not isinstance(raw_val, str):
        return False
    stripped = raw_val.lstrip()
    if not stripped.startswith("{"):
        return False
    try:
        parsed = json.loads(raw_val)
    except json.JSONDecodeError:
        return False
    return isinstance(parsed, Mapping) and ENVELOPE_MARKER_KEY in parsed


def _decrypt_loaded_text_attribute(
    target: Any,
    attr_name: str,
    context: EncryptionContext,
    *,
    session: Optional[Session],
) -> None:
    insp = sa_inspect(target)
    if attr_name not in insp.dict:
        return

    raw_val = insp.dict[attr_name]
    if raw_val is None:
        return

    has_envelope_marker = _looks_like_text_envelope(raw_val)
    svc = get_active_encryption_service()
    if svc is None:
        if has_envelope_marker:
            raise EncryptionConfigurationError(
                "Encrypted medical/identity text field encountered while data encryption keys are not configured."
            )
        return

    if has_envelope_marker:
        plaintext = svc.decrypt_text(raw_val, context=context)
        set_committed_value(target, attr_name, plaintext)
        return

    if not settings.allow_plaintext_legacy_read:
        raise EncryptionFormatError(
            "Expected encrypted AEAD envelope for text field; plaintext fallback is disabled."
        )

    effective_session = session or insp.session
    legacy_set = _get_legacy_plaintext_set(effective_session)
    if legacy_set is not None:
        legacy_set.add(target)


def _prepare_encrypted_text_attribute_for_flush(
    session: Session,
    instance: Any,
    attr_name: str,
    context: EncryptionContext,
    svc: EncryptionService,
    *,
    is_new: bool,
    pending: List[Tuple[Any, str, Any]],
    legacy_set: Optional[weakref.WeakSet[Any]],
) -> None:
    insp = sa_inspect(instance)
    attr_has_changes = insp.attrs[attr_name].history.has_changes()
    is_legacy_plaintext = legacy_set is not None and instance in legacy_set

    if not is_new and not attr_has_changes and not is_legacy_plaintext:
        return

    plaintext_val = getattr(instance, attr_name)
    if plaintext_val is None:
        if legacy_set is not None and instance in legacy_set:
            legacy_set.discard(instance)
        return

    if not isinstance(plaintext_val, str):
        raise EncryptionFormatError(
            f"Expected string payload for encrypted text attribute '{attr_name}'."
        )

    envelope_text = svc.encrypt_text(plaintext_val, context=context)
    pending.append((instance, attr_name, plaintext_val))
    setattr(instance, attr_name, envelope_text)
    if legacy_set is not None and instance in legacy_set:
        legacy_set.discard(instance)


def _decrypt_loaded_health_measurement(
    target: Any,
    *,
    session: Optional[Session],
) -> None:
    insp = sa_inspect(target)
    if "encrypted_payload" not in insp.dict:
        return

    raw_env = insp.dict.get("encrypted_payload")
    svc = get_active_encryption_service()
    if svc is None:
        if raw_env is not None:
            raise EncryptionConfigurationError(
                "Encrypted HealthMeasurement encountered while data encryption keys are not configured."
            )
        return

    if raw_env is not None:
        ctx = build_health_measurement_context(target, ensure_record_id=False)
        decoded = svc.decrypt_json(raw_env, context=ctx)
        if not isinstance(decoded, Mapping) or not set(
            HEALTH_MEASUREMENT_ENCRYPTED_FIELDS
        ).issubset(decoded.keys()):
            raise EncryptionFormatError(
                "Decrypted HealthMeasurement payload has invalid structure."
            )
        for field_name in HEALTH_MEASUREMENT_ENCRYPTED_FIELDS:
            val = decoded[field_name]
            if field_name == "note" and val is None:
                val = ""
            set_committed_value(target, field_name, val)
        return

    if not settings.allow_plaintext_legacy_read:
        raise EncryptionFormatError(
            "Expected encrypted AEAD payload in HealthMeasurement; plaintext fallback is disabled."
        )

    effective_session = session or insp.session
    legacy_set = _get_legacy_plaintext_set(effective_session)
    if legacy_set is not None:
        legacy_set.add(target)


def compute_health_measurement_index_hash(
    *,
    cycle_id: str,
    field_type: str,
    raw_value: Optional[str],
    svc: Optional[EncryptionService] = None,
) -> Optional[str]:
    """
    Computes an O(1) deterministic indexed hash for HealthMeasurement lookup keys
    (`idempotency_key` or `external_record_id` / `hc_record_id`), scoped strictly to `cycle_id`.
    Uses rotatable keyed HMAC-SHA256 blind index when encryption is active, or
    SHA-256 hex digest when encryption is disabled.
    """
    clean_cycle = (cycle_id or "").strip()
    clean_val = (raw_value or "").strip()
    if not clean_cycle or not clean_val:
        return None
    scoped = f"{clean_cycle}:{clean_val}"
    active_svc = svc if svc is not None else get_active_encryption_service()
    if active_svc is not None:
        return active_svc.compute_blind_index(
            table="health_measurements",
            field_type=field_type,
            normalized_value=scoped,
        )
    digest = hashlib.sha256(f"aegis-hm-idx-v1:{field_type}:{scoped}".encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def compute_health_measurement_index_candidates(
    *,
    cycle_id: str,
    field_type: str,
    raw_value: Optional[str],
    svc: Optional[EncryptionService] = None,
) -> List[str]:
    """
    Returns all valid lookup index hash candidates (across all configured blind index
    keys plus plaintext sha256 fallback) so O(1) lookups remain valid across key rotation.
    """
    clean_cycle = (cycle_id or "").strip()
    clean_val = (raw_value or "").strip()
    if not clean_cycle or not clean_val:
        return []
    scoped = f"{clean_cycle}:{clean_val}"
    candidates: List[str] = []
    active_svc = svc if svc is not None else get_active_encryption_service()
    if active_svc is not None:
        candidates.extend(
            active_svc.compute_blind_index_candidates(
                table="health_measurements",
                field_type=field_type,
                normalized_value=scoped,
            )
        )
    sha_token = f"sha256:{hashlib.sha256(f'aegis-hm-idx-v1:{field_type}:{scoped}'.encode('utf-8')).hexdigest()}"
    if sha_token not in candidates:
        candidates.append(sha_token)
    return candidates


def _extract_measurement_lookup_keys(raw_metadata: Any) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(raw_metadata, dict):
        return None, None
    idem_raw = raw_metadata.get("idempotency_key")
    idem_key = str(idem_raw).strip() if idem_raw is not None and str(idem_raw).strip() else None
    ext_raw = raw_metadata.get("hc_record_id") or raw_metadata.get("external_record_id")
    ext_key = str(ext_raw).strip() if ext_raw is not None and str(ext_raw).strip() else None
    return idem_key, ext_key


def _prepare_health_measurement_for_flush(
    session: Session,
    instance: Any,
    svc: EncryptionService,
    *,
    is_new: bool,
    pending: List[Tuple[Any, str, Any]],
    legacy_set: Optional[weakref.WeakSet[Any]],
) -> None:
    insp = sa_inspect(instance)
    has_changes = (
        any(
            insp.attrs[f].history.has_changes()
            for f in HEALTH_MEASUREMENT_ENCRYPTED_FIELDS
        )
        or insp.attrs["record_uuid"].history.has_changes()
        or insp.attrs["cycle_id"].history.has_changes()
        or insp.attrs["session_id"].history.has_changes()
    )
    is_legacy = legacy_set is not None and instance in legacy_set

    if (
        not is_new
        and not has_changes
        and not is_legacy
        and getattr(instance, "encrypted_payload", None) is not None
    ):
        return

    ctx = build_health_measurement_context(instance, ensure_record_id=True)
    # Refresh O(1) blind-index lookup hashes before clearing plaintext raw_metadata
    cycle_scope = (getattr(instance, "cycle_id", None) or "").strip()
    if cycle_scope and isinstance(instance.raw_metadata, dict):
        idem_key, ext_key = _extract_measurement_lookup_keys(instance.raw_metadata)
        if idem_key:
            instance.idempotency_key_hash = compute_health_measurement_index_hash(
                cycle_id=cycle_scope,
                field_type="idempotency_key",
                raw_value=idem_key,
                svc=svc,
            )
        if ext_key:
            instance.external_record_hash = compute_health_measurement_index_hash(
                cycle_id=cycle_scope,
                field_type="external_record_id",
                raw_value=ext_key,
                svc=svc,
            )

    payload = {
        "pulse": instance.pulse,
        "systolic": instance.systolic,
        "diastolic": instance.diastolic,
        "spo2": instance.spo2,
        "note": instance.note if instance.note is not None else "",
        "raw_metadata": instance.raw_metadata,
    }
    envelope = svc.encrypt_json(payload, context=ctx)
    instance.encrypted_payload = envelope
    for attr_name, val in payload.items():
        pending.append((instance, attr_name, val))

    # Clear plaintext columns in DB write so only AEAD ciphertext is stored at rest
    instance.pulse = None
    instance.systolic = None
    instance.diastolic = None
    instance.spo2 = None
    instance.note = ""
    instance.raw_metadata = None
    if legacy_set is not None and instance in legacy_set:
        legacy_set.discard(instance)


def _decrypt_loaded_beta_whitelist(
    target: Any,
    *,
    session: Optional[Session],
) -> None:
    id_type = (getattr(target, "identifier_type", None) or "").strip().lower()
    if id_type != "email":
        return
    ctx = build_beta_whitelist_context(target, ensure_record_id=False)
    _decrypt_loaded_text_attribute(
        target,
        "identifier_value",
        ctx,
        session=session,
    )


def _prepare_beta_whitelist_for_flush(
    session: Session,
    instance: Any,
    svc: EncryptionService,
    *,
    is_new: bool,
    pending: List[Tuple[Any, str, Any]],
    legacy_set: Optional[weakref.WeakSet[Any]],
) -> None:
    id_type = (getattr(instance, "identifier_type", None) or "").strip().lower()
    insp = sa_inspect(instance)
    is_legacy = legacy_set is not None and instance in legacy_set
    val_changed = (
        insp.attrs["identifier_value"].history.has_changes()
        or insp.attrs["identifier_type"].history.has_changes()
    )
    needs_update = (
        is_new
        or val_changed
        or is_legacy
        or not getattr(instance, "identifier_blind_index", None)
    )
    if not needs_update:
        return

    raw_val = (getattr(instance, "identifier_value", None) or "").strip()
    norm_val = raw_val.lower() if id_type == "email" else raw_val
    instance.identifier_type = id_type
    instance.identifier_value = norm_val
    instance.identifier_blind_index = svc.compute_blind_index(
        table="beta_access_whitelist",
        field_type=id_type,
        normalized_value=norm_val,
    )
    if id_type == "email":
        ctx = build_beta_whitelist_context(instance, ensure_record_id=is_new)
        envelope_text = svc.encrypt_text(norm_val, context=ctx)
        pending.append((instance, "identifier_value", norm_val))
        instance.identifier_value = envelope_text
    if legacy_set is not None and instance in legacy_set:
        legacy_set.discard(instance)


def register_orm_encryption() -> None:
    """
    Idempotently registers SQLAlchemy ORM lifecycle listeners for encrypting/decrypting
    `AnamnesisDraft.draft_data` and clinical `ModelReport.content` transparently
    across all ORM repositories, services, and queries.
    """
    global _HOOKS_REGISTERED
    with _HOOKS_LOCK:
        if _HOOKS_REGISTERED:
            return

        from app.models.anamnesis_draft import AnamnesisDraft
        from app.models.audit_review import ClinicalAIAuditReview
        from app.models.beta_whitelist import BetaAccessWhitelist
        from app.models.health_measurement import HealthMeasurement
        from app.models.model_report import ModelReport
        from app.models.patient_google_identity import PatientGoogleIdentity

        @event.listens_for(AnamnesisDraft, "load")
        def _on_draft_load(target: AnamnesisDraft, context: Any) -> None:
            ctx = build_anamnesis_draft_context(target, ensure_record_id=False)
            _decrypt_loaded_attribute(
                target,
                "draft_data",
                ctx,
                session=getattr(context, "session", None),
            )

        @event.listens_for(AnamnesisDraft, "refresh")
        def _on_draft_refresh(target: AnamnesisDraft, context: Any, attrs: Any) -> None:
            if attrs is not None and "draft_data" not in attrs:
                return
            ctx = build_anamnesis_draft_context(target, ensure_record_id=False)
            _decrypt_loaded_attribute(
                target,
                "draft_data",
                ctx,
                session=getattr(context, "session", None),
            )

        @event.listens_for(ModelReport, "load")
        def _on_report_load(target: ModelReport, context: Any) -> None:
            if is_non_medical_operational_report_type(getattr(target, "report_type", None)):
                return
            ctx = build_model_report_context(target, ensure_version=False)
            _decrypt_loaded_attribute(
                target,
                "content",
                ctx,
                session=getattr(context, "session", None),
            )

        @event.listens_for(ModelReport, "refresh")
        def _on_report_refresh(target: ModelReport, context: Any, attrs: Any) -> None:
            if attrs is not None and "content" not in attrs:
                return
            if is_non_medical_operational_report_type(getattr(target, "report_type", None)):
                return
            ctx = build_model_report_context(target, ensure_version=False)
            _decrypt_loaded_attribute(
                target,
                "content",
                ctx,
                session=getattr(context, "session", None),
            )

        @event.listens_for(ClinicalAIAuditReview, "load")
        def _on_review_load(target: ClinicalAIAuditReview, context: Any) -> None:
            ctx = build_audit_review_context(target, ensure_record_id=False)
            _decrypt_loaded_text_attribute(
                target,
                "notes",
                ctx,
                session=getattr(context, "session", None),
            )

        @event.listens_for(ClinicalAIAuditReview, "refresh")
        def _on_review_refresh(
            target: ClinicalAIAuditReview, context: Any, attrs: Any
        ) -> None:
            if attrs is not None and "notes" not in attrs:
                return
            ctx = build_audit_review_context(target, ensure_record_id=False)
            _decrypt_loaded_text_attribute(
                target,
                "notes",
                ctx,
                session=getattr(context, "session", None),
            )

        @event.listens_for(PatientGoogleIdentity, "load")
        def _on_google_identity_load(
            target: PatientGoogleIdentity, context: Any
        ) -> None:
            ctx = build_google_identity_context(target, ensure_record_id=False)
            _decrypt_loaded_text_attribute(
                target,
                "email",
                ctx,
                session=getattr(context, "session", None),
            )

        @event.listens_for(PatientGoogleIdentity, "refresh")
        def _on_google_identity_refresh(
            target: PatientGoogleIdentity, context: Any, attrs: Any
        ) -> None:
            if attrs is not None and "email" not in attrs:
                return
            ctx = build_google_identity_context(target, ensure_record_id=False)
            _decrypt_loaded_text_attribute(
                target,
                "email",
                ctx,
                session=getattr(context, "session", None),
            )

        @event.listens_for(HealthMeasurement, "load")
        def _on_measurement_load(target: HealthMeasurement, context: Any) -> None:
            _decrypt_loaded_health_measurement(
                target,
                session=getattr(context, "session", None),
            )

        @event.listens_for(HealthMeasurement, "refresh")
        def _on_measurement_refresh(
            target: HealthMeasurement, context: Any, attrs: Any
        ) -> None:
            relevant = {"encrypted_payload", *HEALTH_MEASUREMENT_ENCRYPTED_FIELDS}
            if attrs is not None and not relevant.intersection(attrs):
                return
            _decrypt_loaded_health_measurement(
                target,
                session=getattr(context, "session", None),
            )

        @event.listens_for(BetaAccessWhitelist, "load")
        def _on_beta_whitelist_load(
            target: BetaAccessWhitelist, context: Any
        ) -> None:
            _decrypt_loaded_beta_whitelist(
                target,
                session=getattr(context, "session", None),
            )

        @event.listens_for(BetaAccessWhitelist, "refresh")
        def _on_beta_whitelist_refresh(
            target: BetaAccessWhitelist, context: Any, attrs: Any
        ) -> None:
            if attrs is not None and "identifier_value" not in attrs:
                return
            _decrypt_loaded_beta_whitelist(
                target,
                session=getattr(context, "session", None),
            )

        @event.listens_for(Session, "before_flush")
        def _on_before_flush(session: Session, _flush_context: Any, _instances: Any) -> None:
            svc = get_active_encryption_service()
            if svc is None:
                return

            pending: List[Tuple[Any, str, Any]] = session.info.setdefault(
                _PENDING_PLAINTEXT_KEY, []
            )
            legacy_set = session.info.get(_LEGACY_PLAINTEXT_KEY)
            new_set = set(session.new)

            for instance in list(session.new) + list(session.dirty):
                is_new = instance in new_set
                if isinstance(instance, AnamnesisDraft):
                    ctx = build_anamnesis_draft_context(
                        instance, ensure_record_id=is_new
                    )
                    _prepare_encrypted_attribute_for_flush(
                        session,
                        instance,
                        "draft_data",
                        ctx,
                        svc,
                        is_new=is_new,
                        pending=pending,
                        legacy_set=legacy_set,
                    )
                elif isinstance(instance, ModelReport):
                    if is_non_medical_operational_report_type(
                        getattr(instance, "report_type", None)
                    ):
                        continue
                    ctx = build_model_report_context(
                        instance, ensure_version=is_new
                    )
                    _prepare_encrypted_attribute_for_flush(
                        session,
                        instance,
                        "content",
                        ctx,
                        svc,
                        is_new=is_new,
                        pending=pending,
                        legacy_set=legacy_set,
                    )
                elif isinstance(instance, ClinicalAIAuditReview):
                    ctx = build_audit_review_context(
                        instance, ensure_record_id=is_new
                    )
                    _prepare_encrypted_text_attribute_for_flush(
                        session,
                        instance,
                        "notes",
                        ctx,
                        svc,
                        is_new=is_new,
                        pending=pending,
                        legacy_set=legacy_set,
                    )
                elif isinstance(instance, PatientGoogleIdentity):
                    ctx = build_google_identity_context(
                        instance, ensure_record_id=is_new
                    )
                    _prepare_encrypted_text_attribute_for_flush(
                        session,
                        instance,
                        "email",
                        ctx,
                        svc,
                        is_new=is_new,
                        pending=pending,
                        legacy_set=legacy_set,
                    )
                elif isinstance(instance, HealthMeasurement):
                    _prepare_health_measurement_for_flush(
                        session,
                        instance,
                        svc,
                        is_new=is_new,
                        pending=pending,
                        legacy_set=legacy_set,
                    )
                elif isinstance(instance, BetaAccessWhitelist):
                    _prepare_beta_whitelist_for_flush(
                        session,
                        instance,
                        svc,
                        is_new=is_new,
                        pending=pending,
                        legacy_set=legacy_set,
                    )

        @event.listens_for(Session, "after_flush")
        def _on_after_flush(session: Session, _flush_context: Any) -> None:
            pending: Optional[List[Tuple[Any, str, Any]]] = session.info.pop(
                _PENDING_PLAINTEXT_KEY, None
            )
            if not pending:
                return
            for instance, attr_name, plaintext_val in pending:
                set_committed_value(instance, attr_name, plaintext_val)

        @event.listens_for(Session, "after_commit")
        def _on_after_commit(session: Session) -> None:
            session.info.pop(_PENDING_PLAINTEXT_KEY, None)

        @event.listens_for(Session, "after_rollback")
        def _on_after_rollback(session: Session) -> None:
            session.info.pop(_PENDING_PLAINTEXT_KEY, None)
            session.info.pop(_LEGACY_PLAINTEXT_KEY, None)

        @event.listens_for(Session, "after_soft_rollback")
        def _on_after_soft_rollback(session: Session, _previous_transaction: Any) -> None:
            session.info.pop(_PENDING_PLAINTEXT_KEY, None)
            session.info.pop(_LEGACY_PLAINTEXT_KEY, None)

        _HOOKS_REGISTERED = True
