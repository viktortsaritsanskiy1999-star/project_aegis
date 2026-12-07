from __future__ import annotations

import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import io
import json
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Sequence, Tuple
import uuid

from app.config import settings
from app.models.health_measurement import HealthMeasurement
from app.models.telemetry_hr_chunk import TelemetryHrChunk

if TYPE_CHECKING:
    from app.security.encryption import EncryptionContext, EncryptionService

BINARY_AEAD_MAGIC_V1 = b"AHRC1\x00"

CODEC_VERSION_V1 = 1
SUPPORTED_CODEC_VERSIONS = frozenset({CODEC_VERSION_V1})
PLAINTEXT_BLOB_MAGIC_V1 = b"AHRP1\x00"
CHUNK_SYNTHETIC_ID_BASE = 1_000_000_000
CHUNK_SYNTHETIC_ID_STRIDE = 1_000_000
_ABSENT_SENTINEL = "__AEGIS_KEY_ABSENT__"
_GZIP_MAX_DECOMPRESSED_BYTES = 32 * 1024 * 1024  # 32 MiB anti-zip-bomb guard
_EPOCH_UTC_NAIVE = datetime(1970, 1, 1)


class TelemetryChunkCodecError(ValueError):
    """
    Fail-closed error raised when a `TelemetryHrChunk` blob has an unsupported codec
    version, corrupted header, corrupt GZIP stream, invalid JSON, or broken invariants.
    """


@dataclass(frozen=True)
class HrChunkSampleInput:
    """
    Canonical lossless representation of one operational HR measurement prior to
    chunk encoding.
    """

    measured_at: datetime  # naive UTC datetime (microsecond precision preserved)
    ingested_at: datetime  # naive UTC datetime
    pulse: int
    source: str
    phase: str
    note: str
    raw_metadata: Optional[Dict[str, Any]]
    session_id: Optional[str] = None
    is_deleted: bool = False


def make_chunk_synthetic_id(chunk_id: int, sample_index: int) -> int:
    """
    Produces a deterministic, positive integer ID for a reconstructed sample inside
    a `TelemetryHrChunk`, strictly disjoint from `health_measurements.id` and stable
    across replays.
    """
    return CHUNK_SYNTHETIC_ID_BASE + int(chunk_id) * CHUNK_SYNTHETIC_ID_STRIDE + int(sample_index)


def compute_chunk_idem_digest(
    *,
    cycle_id: str,
    idempotency_key: str,
    svc: Optional[EncryptionService] = None,
) -> Optional[bytes]:
    """
    Computes a compact 12-byte blind-index digest for `telemetry_hr_chunk_keys`
    scoped strictly to `cycle_id` and active key ID (rotable across key versions).
    """
    from app.security.orm_encryption import compute_health_measurement_index_hash

    token = compute_health_measurement_index_hash(
        cycle_id=cycle_id,
        field_type="idempotency_key",
        raw_value=idempotency_key,
        svc=svc,
    )
    if not token:
        return None
    return _token_to_12b_digest(token)


def compute_chunk_idem_digest_candidates(
    *,
    cycle_id: str,
    idempotency_key: str,
    svc: Optional[EncryptionService] = None,
) -> List[bytes]:
    """
    Returns all valid 12-byte blind-index digest candidates across active & rotated
    blind-index keys (plus sha256 fallback) for O(log N) lookup in `telemetry_hr_chunk_keys`.
    """
    from app.security.orm_encryption import compute_health_measurement_index_candidates

    tokens = compute_health_measurement_index_candidates(
        cycle_id=cycle_id,
        field_type="idempotency_key",
        raw_value=idempotency_key,
        svc=svc,
    )
    out: List[bytes] = []
    seen: set[bytes] = set()
    for tok in tokens:
        d = _token_to_12b_digest(tok)
        if d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _token_to_12b_digest(token: str) -> bytes:
    # Include the kid prefix inside SHA-256 so distinct kids never collide in 12 bytes
    return hashlib.sha256(token.encode("utf-8")).digest()[:12]


def build_telemetry_chunk_aad_context(
    *,
    chunk_uuid: str,
    cycle_id: str,
    patient_id: Optional[str] = None,
) -> EncryptionContext:
    """
    Constructs canonical AAD context binding a `TelemetryHrChunk` ciphertext to
    `(table="telemetry_hr_chunks", record_id=chunk_uuid, patient_id, cycle_id)`.
    Prevents cross-patient, cross-cycle, and cross-chunk ciphertext transplantation.
    """
    from app.security.encryption import EncryptionContext

    return EncryptionContext(
        table="telemetry_hr_chunks",
        record_id=chunk_uuid,
        patient_id=patient_id,
        cycle_id=cycle_id,
    )


def _dt_to_us(dt: datetime) -> int:
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    delta = dt - _EPOCH_UTC_NAIVE
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _us_to_dt(us: int) -> datetime:
    # Exact naive UTC reconstruction with full microsecond precision
    sec, rem_us = divmod(int(us), 1_000_000)
    days, rem_sec = divmod(sec, 86400)
    from datetime import timedelta

    return _EPOCH_UTC_NAIVE + timedelta(days=days, seconds=rem_sec, microseconds=rem_us)


def _canonical_json_val(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _factor_columnar_str(values: List[str]) -> Tuple[Optional[str], Optional[List[str]]]:
    if not values:
        return None, None
    first = values[0]
    if all(v == first for v in values):
        return first, None
    return None, values


def _encode_delta_int_array(values: List[int]) -> Tuple[int, List[int]]:
    base = values[0]
    deltas: List[int] = [0]
    prev = base
    for v in values[1:]:
        deltas.append(v - prev)
        prev = v
    return base, deltas


def _decode_delta_int_array(base: int, deltas: List[int]) -> List[int]:
    if not deltas:
        return []
    out: List[int] = []
    cur = int(base)
    for idx, d in enumerate(deltas):
        if idx == 0:
            cur = int(base) + int(d)
        else:
            cur += int(d)
        out.append(cur)
    return out


def _encode_codec_v1_payload(samples: Sequence[HrChunkSampleInput]) -> bytes:
    if not samples:
        raise TelemetryChunkCodecError("Cannot encode an empty TelemetryHrChunk.")

    n = len(samples)
    meas_us_list = [_dt_to_us(s.measured_at) for s in samples]
    ing_us_list = [_dt_to_us(s.ingested_at) for s in samples]
    pulses = [int(s.pulse) for s in samples]
    sources = [str(s.source) for s in samples]
    phases = [str(s.phase) for s in samples]
    notes = [str(s.note) for s in samples]
    deleted_indices = [i for i, s in enumerate(samples) if bool(s.is_deleted)]

    base_meas_us, dt_meas_us = _encode_delta_int_array(meas_us_list)
    if all(v == ing_us_list[0] for v in ing_us_list):
        ing_field: Any = ing_us_list[0]
    else:
        ing_base, ing_deltas = _encode_delta_int_array(ing_us_list)
        ing_field = [ing_base, ing_deltas]

    shared_source, var_sources = _factor_columnar_str(sources)
    shared_phase, var_phases = _factor_columnar_str(phases)
    shared_note, var_notes = _factor_columnar_str(notes)

    # 100% lossless automatic common-key metadata factoring
    meta_none_indices: List[int] = []
    per_sample_metas: List[Optional[Dict[str, Any]]] = []
    all_keys: set[str] = set()
    for idx, s in enumerate(samples):
        if s.raw_metadata is None:
            meta_none_indices.append(idx)
            per_sample_metas.append(None)
        elif isinstance(s.raw_metadata, dict):
            per_sample_metas.append(dict(s.raw_metadata))
            all_keys.update(s.raw_metadata.keys())
        else:
            raise TelemetryChunkCodecError("Sample raw_metadata must be dict or None.")

    # Check lossless shortcuts before factoring:
    # 1) external_record_id == idempotency_key on all non-None samples where both exist
    ext_eq_idem = False
    non_none_metas = [m for m in per_sample_metas if m is not None]
    if (
        non_none_metas
        and len(meta_none_indices) == 0
        and all(
            "idempotency_key" in m
            and "external_record_id" in m
            and isinstance(m["idempotency_key"], str)
            and m["external_record_id"] == m["idempotency_key"]
            for m in non_none_metas
        )
    ):
        ext_eq_idem = True
        for m in per_sample_metas:
            if m is not None:
                m.pop("external_record_id", None)
        all_keys.discard("external_record_id")

    # 2) measured_at_original_utc exactly equals canonical ISO-Z or +00:00 of measured_at
    meas_orig_fmt: Optional[str] = None
    if len(meta_none_indices) == 0 and all(
        m is not None and "measured_at_original_utc" in m for m in per_sample_metas
    ):
        matches_z = True
        matches_z_ms = True
        for idx, m in enumerate(per_sample_metas):
            assert m is not None
            val = m["measured_at_original_utc"]
            dt = _us_to_dt(meas_us_list[idx])
            iso_z = dt.isoformat() + "Z"
            ms_part = dt.microsecond // 1000
            iso_z_ms = dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms_part:03d}Z"
            if val != iso_z:
                matches_z = False
            if val != iso_z_ms:
                matches_z_ms = False
        if matches_z_ms:
            meas_orig_fmt = "iso_ms_z"
        elif matches_z:
            meas_orig_fmt = "iso_z"
        if meas_orig_fmt is not None:
            for m in per_sample_metas:
                if m is not None:
                    m.pop("measured_at_original_utc", None)
            all_keys.discard("measured_at_original_utc")

    shared_meta: Dict[str, Any] = {}
    var_meta: Dict[str, Any] = {}
    delta_int_meta_keys: List[str] = []

    for k in sorted(all_keys):
        if len(meta_none_indices) == 0:
            present_all = all(m is not None and k in m for m in per_sample_metas)
        else:
            present_all = False

        if present_all:
            first_val = per_sample_metas[0][k]  # type: ignore[index]
            first_canon = _canonical_json_val(first_val)
            if all(_canonical_json_val(m[k]) == first_canon for m in per_sample_metas):  # type: ignore[index]
                shared_meta[k] = first_val
                continue

            col_vals = [m[k] for m in per_sample_metas]  # type: ignore[index]
            # Delta-encode strictly integer arrays for high-magnitude monotonic timestamps (e.g. sdk_callback_at_utc_ms)
            if (
                n >= 2
                and all(type(v) is int for v in col_vals)
                and any(abs(v) >= 1_000_000_000 for v in col_vals)
            ):
                b_int, d_ints = _encode_delta_int_array(col_vals)
                var_meta[k] = [b_int, d_ints]
                delta_int_meta_keys.append(k)
            else:
                var_meta[k] = col_vals
        else:
            col_vals = []
            for m in per_sample_metas:
                if m is None or k not in m:
                    col_vals.append(_ABSENT_SENTINEL)
                else:
                    col_vals.append(m[k])
            var_meta[k] = col_vals

    doc: Dict[str, Any] = {
        "cv": CODEC_VERSION_V1,
        "n": n,
        "t0": base_meas_us,
        "dt": dt_meas_us,
        "ing": ing_field,
        "bpm": pulses,
    }
    if shared_source is not None:
        doc["src"] = shared_source
    else:
        doc["srcs"] = var_sources
    if shared_phase is not None:
        doc["ph"] = shared_phase
    else:
        doc["phs"] = var_phases
    if shared_note is not None:
        doc["nt"] = shared_note
    else:
        doc["nts"] = var_notes
    if deleted_indices:
        doc["del"] = deleted_indices
    if meta_none_indices:
        doc["mn"] = meta_none_indices
    if ext_eq_idem:
        doc["eei"] = True
    if meas_orig_fmt is not None:
        doc["mof"] = meas_orig_fmt
    if shared_meta:
        doc["sm"] = shared_meta
    if var_meta:
        doc["vm"] = var_meta
    if delta_int_meta_keys:
        doc["dk"] = delta_int_meta_keys

    try:
        raw_json = json.dumps(
            doc,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise TelemetryChunkCodecError(f"Failed to serialize TelemetryHrChunk payload: {exc}") from exc

    return gzip.compress(raw_json, compresslevel=6)


def _decompress_gzip_bounded(gz_bytes: bytes) -> bytes:
    chunks: List[bytes] = []
    total_len = 0
    step = 65536
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(gz_bytes), mode="rb") as gf:
            while True:
                remaining = (_GZIP_MAX_DECOMPRESSED_BYTES + 1) - total_len
                block = gf.read(min(step, remaining))
                if not block:
                    break
                total_len += len(block)
                if total_len > _GZIP_MAX_DECOMPRESSED_BYTES:
                    raise TelemetryChunkCodecError(
                        "Decompressed TelemetryHrChunk exceeds maximum allowed size."
                    )
                chunks.append(block)
    except TelemetryChunkCodecError:
        raise
    except Exception as exc:
        raise TelemetryChunkCodecError("Corrupted GZIP stream in TelemetryHrChunk.") from exc
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def _decode_codec_v1_payload(
    gz_bytes: bytes,
    *,
    expected_sample_count: int,
    chunk: TelemetryHrChunk,
) -> List[HealthMeasurement]:
    raw_json = _decompress_gzip_bounded(gz_bytes)
    try:
        doc = json.loads(raw_json.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TelemetryChunkCodecError("Corrupted UTF-8/JSON in TelemetryHrChunk.") from exc

    if not isinstance(doc, dict):
        raise TelemetryChunkCodecError("TelemetryHrChunk payload must be a JSON object.")

    cv = doc.get("cv")
    if cv not in SUPPORTED_CODEC_VERSIONS:
        raise TelemetryChunkCodecError(f"Unsupported TelemetryHrChunk codec version: {cv!r}.")

    n = doc.get("n")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1 or n != expected_sample_count:
        raise TelemetryChunkCodecError(
            f"TelemetryHrChunk sample count mismatch: header={expected_sample_count}, payload={n!r}."
        )

    t0 = doc.get("t0")
    dt_arr = doc.get("dt")
    bpm_arr = doc.get("bpm")
    if (
        not isinstance(t0, int)
        or not isinstance(dt_arr, list)
        or not isinstance(bpm_arr, list)
        or len(dt_arr) != n
        or len(bpm_arr) != n
    ):
        raise TelemetryChunkCodecError("Corrupted columnar arrays in TelemetryHrChunk.")

    meas_us_list = _decode_delta_int_array(t0, dt_arr)

    ing_field = doc.get("ing")
    if isinstance(ing_field, int) and not isinstance(ing_field, bool):
        ing_us_list = [ing_field] * n
    elif (
        isinstance(ing_field, list)
        and len(ing_field) == 2
        and isinstance(ing_field[0], int)
        and isinstance(ing_field[1], list)
        and len(ing_field[1]) == n
    ):
        ing_us_list = _decode_delta_int_array(ing_field[0], ing_field[1])
    else:
        raise TelemetryChunkCodecError("Corrupted ingested_at field in TelemetryHrChunk.")

    if "src" in doc:
        sources = [str(doc["src"])] * n
    elif isinstance(doc.get("srcs"), list) and len(doc["srcs"]) == n:
        sources = [str(x) for x in doc["srcs"]]
    else:
        raise TelemetryChunkCodecError("Missing source column in TelemetryHrChunk.")

    if "ph" in doc:
        phases = [str(doc["ph"])] * n
    elif isinstance(doc.get("phs"), list) and len(doc["phs"]) == n:
        phases = [str(x) for x in doc["phs"]]
    else:
        raise TelemetryChunkCodecError("Missing phase column in TelemetryHrChunk.")

    if "nt" in doc:
        notes = [str(doc["nt"])] * n
    elif isinstance(doc.get("nts"), list) and len(doc["nts"]) == n:
        notes = [str(x) for x in doc["nts"]]
    else:
        raise TelemetryChunkCodecError("Missing note column in TelemetryHrChunk.")

    deleted_set = set(doc.get("del") or [])
    meta_none_set = set(doc.get("mn") or [])
    ext_eq_idem = bool(doc.get("eei", False))
    meas_orig_fmt = doc.get("mof")
    shared_meta = doc.get("sm") if isinstance(doc.get("sm"), dict) else {}
    var_meta_raw = doc.get("vm") if isinstance(doc.get("vm"), dict) else {}
    delta_keys = set(doc.get("dk") or [])

    decoded_var_meta: Dict[str, List[Any]] = {}
    for k, raw_col in var_meta_raw.items():
        if k in delta_keys:
            if (
                not isinstance(raw_col, list)
                or len(raw_col) != 2
                or not isinstance(raw_col[0], int)
                or not isinstance(raw_col[1], list)
                or len(raw_col[1]) != n
            ):
                raise TelemetryChunkCodecError(f"Corrupted delta metadata column '{k}'.")
            decoded_var_meta[k] = _decode_delta_int_array(raw_col[0], raw_col[1])
        else:
            if not isinstance(raw_col, list) or len(raw_col) != n:
                raise TelemetryChunkCodecError(f"Corrupted variable metadata column '{k}'.")
            decoded_var_meta[k] = raw_col

    shared_mutable_keys = [
        k for k, v in shared_meta.items() if isinstance(v, (dict, list))
    ]
    records: List[HealthMeasurement] = []
    chunk_pk = int(chunk.id or 0)
    for i in range(n):
        meas_dt = _us_to_dt(meas_us_list[i])
        ing_dt = _us_to_dt(ing_us_list[i])
        bpm = bpm_arr[i]
        if not isinstance(bpm, int) or isinstance(bpm, bool):
            raise TelemetryChunkCodecError(f"Corrupted BPM value at sample {i}.")

        if i in meta_none_set:
            meta: Optional[Dict[str, Any]] = None
        else:
            meta = dict(shared_meta)
            for mk in shared_mutable_keys:
                meta[mk] = copy.deepcopy(shared_meta[mk])
            for k, col in decoded_var_meta.items():
                val = col[i]
                if val != _ABSENT_SENTINEL:
                    meta[k] = val
            if ext_eq_idem and "idempotency_key" in meta:
                meta["external_record_id"] = meta["idempotency_key"]
            if meas_orig_fmt == "iso_ms_z":
                ms_part = meas_dt.microsecond // 1000
                meta["measured_at_original_utc"] = (
                    meas_dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms_part:03d}Z"
                )
            elif meas_orig_fmt == "iso_z":
                meta["measured_at_original_utc"] = meas_dt.isoformat() + "Z"
            if not meta and not shared_meta and not decoded_var_meta and not ext_eq_idem and meas_orig_fmt is None:
                # Preserve exact empty dict vs None (meta_none_set distinguishes None)
                meta = {}

        rec = HealthMeasurement(
            id=make_chunk_synthetic_id(chunk_pk, i),
            session_id=chunk.session_id,
            cycle_id=chunk.cycle_id,
            pulse=bpm,
            systolic=None,
            diastolic=None,
            spo2=None,
            source=sources[i],
            is_simulated=False,
            is_historical=False,
            measured_at=meas_dt,
            ingested_at=ing_dt,
            phase=phases[i],
            note=notes[i],
            raw_metadata=meta,
            is_deleted=(i in deleted_set),
        )
        records.append(rec)

    return records


def encode_telemetry_hr_chunk(
    *,
    cycle_id: str,
    patient_id: Optional[str],
    session_id: Optional[str],
    samples: Sequence[HrChunkSampleInput],
    chunk_uuid: Optional[str] = None,
    encryption_service: Optional[EncryptionService] = None,
) -> TelemetryHrChunk:
    """
    Encodes a non-empty list of operational watch HR samples into a `TelemetryHrChunk`
    ORM entity using Codec v1 (GZIP + binary AES-256-GCM AEAD when encryption is active).
    Fails closed if `settings.require_data_encryption` is enabled without keys.
    """
    if not samples:
        raise TelemetryChunkCodecError("Cannot create TelemetryHrChunk with 0 samples.")

    resolved_uuid = (chunk_uuid or "").strip() or str(uuid.uuid4())
    gz_bytes = _encode_codec_v1_payload(samples)

    from app.security.encryption import EncryptionConfigurationError
    from app.security.orm_encryption import get_active_encryption_service

    svc = encryption_service if encryption_service is not None else get_active_encryption_service()
    if svc is not None:
        aad_ctx = build_telemetry_chunk_aad_context(
            chunk_uuid=resolved_uuid,
            cycle_id=cycle_id,
            patient_id=patient_id,
        )
        payload_blob, active_kid = svc.encrypt_binary_blob(gz_bytes, context=aad_ctx)
        is_encrypted = True
        encryption_kid: Optional[str] = active_kid
    else:
        if settings.require_data_encryption:
            raise EncryptionConfigurationError(
                "AEGIS_REQUIRE_DATA_ENCRYPTION is enabled, but encryption keys are missing; "
                "refusing plaintext TelemetryHrChunk write."
            )
        payload_blob = PLAINTEXT_BLOB_MAGIC_V1 + gz_bytes
        is_encrypted = False
        encryption_kid = None

    start_dt = min(s.measured_at for s in samples)
    end_dt = max(s.measured_at for s in samples)
    ing_dt = max(s.ingested_at for s in samples)

    return TelemetryHrChunk(
        chunk_uuid=resolved_uuid,
        patient_id=patient_id,
        cycle_id=cycle_id,
        session_id=session_id,
        source=samples[0].source,
        codec_version=CODEC_VERSION_V1,
        sample_count=len(samples),
        start_measured_at=start_dt,
        end_measured_at=end_dt,
        ingested_at=ing_dt,
        is_encrypted=is_encrypted,
        encryption_kid=encryption_kid,
        payload_blob=payload_blob,
    )


@dataclass(slots=True)
class DecodedHrChunkColumnar:
    """
    Lightweight zero-ORM columnar representation of a decoded CODEC_VERSION_V1 chunk.
    Uses the exact same fail-closed AEAD + GZIP + schema validation as
    `decode_telemetry_hr_chunk` while avoiding per-sample SQLAlchemy ORM instantiation
    during high-volume multi-day telemetry aggregation.
    """

    chunk_pk: int
    n: int
    meas_us: List[int]
    bpms: List[int]
    shared_source: Optional[str]
    var_sources: Optional[List[str]]
    shared_phase: Optional[str]
    var_phases: Optional[List[str]]
    deleted_indices: set[int]
    meta_none_indices: set[int]
    shared_meta: Dict[str, Any]
    var_meta: Dict[str, List[Any]]
    ext_eq_idem: bool
    meas_orig_fmt: Optional[str]


def _decrypt_chunk_gzip_bytes(
    chunk: TelemetryHrChunk,
    *,
    encryption_service: Optional[EncryptionService] = None,
) -> bytes:
    """Shared fail-closed envelope + AEAD + plaintext-policy gate for all decoders."""
    if chunk.codec_version not in SUPPORTED_CODEC_VERSIONS:
        raise TelemetryChunkCodecError(
            f"Unsupported TelemetryHrChunk codec_version={chunk.codec_version!r}."
        )
    blob = chunk.payload_blob
    if not isinstance(blob, (bytes, bytearray, memoryview)) or len(blob) < 6:
        raise TelemetryChunkCodecError("TelemetryHrChunk payload_blob is missing or truncated.")
    data = bytes(blob)

    from app.security.encryption import EncryptionConfigurationError, EncryptionFormatError
    from app.security.orm_encryption import get_active_encryption_service

    svc = encryption_service if encryption_service is not None else get_active_encryption_service()

    if data.startswith(BINARY_AEAD_MAGIC_V1):
        if svc is None:
            raise EncryptionConfigurationError(
                "Encrypted TelemetryHrChunk encountered while data encryption keys are not configured."
            )
        aad_ctx = build_telemetry_chunk_aad_context(
            chunk_uuid=chunk.chunk_uuid,
            cycle_id=chunk.cycle_id,
            patient_id=chunk.patient_id,
        )
        gz_bytes, _kid = svc.decrypt_binary_blob(data, context=aad_ctx)
    elif data.startswith(PLAINTEXT_BLOB_MAGIC_V1):
        if chunk.is_encrypted:
            raise EncryptionFormatError(
                "TelemetryHrChunk is marked is_encrypted=True but payload lacks binary AEAD header."
            )
        if svc is not None and not settings.allow_plaintext_legacy_read:
            raise EncryptionFormatError(
                "Plaintext TelemetryHrChunk encountered while encryption is active; plaintext fallback is disabled."
            )
        gz_bytes = data[len(PLAINTEXT_BLOB_MAGIC_V1) :]
    else:
        if chunk.is_encrypted or svc is not None:
            raise EncryptionFormatError("Unrecognized or corrupted TelemetryHrChunk binary envelope magic.")
        raise TelemetryChunkCodecError("Unrecognized TelemetryHrChunk binary payload magic.")
    return gz_bytes


def decode_telemetry_hr_chunk_columnar(
    chunk: TelemetryHrChunk,
    *,
    encryption_service: Optional[EncryptionService] = None,
) -> DecodedHrChunkColumnar:
    """
    Fail-closed zero-ORM columnar decoder for `TelemetryHrChunk`.
    Identical security & validation guarantees to `decode_telemetry_hr_chunk`.
    """
    gz_bytes = _decrypt_chunk_gzip_bytes(chunk, encryption_service=encryption_service)
    raw_json = _decompress_gzip_bounded(gz_bytes)
    try:
        doc = json.loads(raw_json.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TelemetryChunkCodecError("Corrupted UTF-8/JSON in TelemetryHrChunk.") from exc

    if not isinstance(doc, dict):
        raise TelemetryChunkCodecError("TelemetryHrChunk payload must be a JSON object.")

    cv = doc.get("cv")
    if cv not in SUPPORTED_CODEC_VERSIONS:
        raise TelemetryChunkCodecError(f"Unsupported TelemetryHrChunk codec version: {cv!r}.")

    expected_sample_count = int(chunk.sample_count)
    n = doc.get("n")
    if not isinstance(n, int) or isinstance(n, bool) or n < 1 or n != expected_sample_count:
        raise TelemetryChunkCodecError(
            f"TelemetryHrChunk sample count mismatch: header={expected_sample_count}, payload={n!r}."
        )

    t0 = doc.get("t0")
    dt_arr = doc.get("dt")
    bpm_arr = doc.get("bpm")
    if (
        not isinstance(t0, int)
        or not isinstance(dt_arr, list)
        or not isinstance(bpm_arr, list)
        or len(dt_arr) != n
        or len(bpm_arr) != n
    ):
        raise TelemetryChunkCodecError("Corrupted columnar arrays in TelemetryHrChunk.")

    for i, bpm in enumerate(bpm_arr):
        if not isinstance(bpm, int) or isinstance(bpm, bool):
            raise TelemetryChunkCodecError(f"Corrupted BPM value at sample {i}.")

    meas_us_list = _decode_delta_int_array(t0, dt_arr)

    shared_source: Optional[str] = None
    var_sources: Optional[List[str]] = None
    if "src" in doc:
        shared_source = str(doc["src"])
    elif isinstance(doc.get("srcs"), list) and len(doc["srcs"]) == n:
        var_sources = [str(x) for x in doc["srcs"]]
    else:
        raise TelemetryChunkCodecError("Missing source column in TelemetryHrChunk.")

    shared_phase: Optional[str] = None
    var_phases: Optional[List[str]] = None
    if "ph" in doc:
        shared_phase = str(doc["ph"])
    elif isinstance(doc.get("phs"), list) and len(doc["phs"]) == n:
        var_phases = [str(x) for x in doc["phs"]]
    else:
        raise TelemetryChunkCodecError("Missing phase column in TelemetryHrChunk.")

    deleted_set = set(doc.get("del") or [])
    meta_none_set = set(doc.get("mn") or [])
    ext_eq_idem = bool(doc.get("eei", False))
    meas_orig_fmt = doc.get("mof")
    shared_meta = doc.get("sm") if isinstance(doc.get("sm"), dict) else {}
    var_meta_raw = doc.get("vm") if isinstance(doc.get("vm"), dict) else {}
    delta_keys = set(doc.get("dk") or [])

    decoded_var_meta: Dict[str, List[Any]] = {}
    for k, raw_col in var_meta_raw.items():
        if k in delta_keys:
            if (
                not isinstance(raw_col, list)
                or len(raw_col) != 2
                or not isinstance(raw_col[0], int)
                or not isinstance(raw_col[1], list)
                or len(raw_col[1]) != n
            ):
                raise TelemetryChunkCodecError(f"Corrupted delta metadata column '{k}'.")
            decoded_var_meta[k] = _decode_delta_int_array(raw_col[0], raw_col[1])
        else:
            if not isinstance(raw_col, list) or len(raw_col) != n:
                raise TelemetryChunkCodecError(f"Corrupted variable metadata column '{k}'.")
            decoded_var_meta[k] = raw_col

    return DecodedHrChunkColumnar(
        chunk_pk=int(chunk.id or 0),
        n=n,
        meas_us=meas_us_list,
        bpms=bpm_arr,
        shared_source=shared_source,
        var_sources=var_sources,
        shared_phase=shared_phase,
        var_phases=var_phases,
        deleted_indices=deleted_set,
        meta_none_indices=meta_none_set,
        shared_meta=shared_meta,
        var_meta=decoded_var_meta,
        ext_eq_idem=ext_eq_idem,
        meas_orig_fmt=meas_orig_fmt,
    )


def decode_telemetry_hr_chunk(
    chunk: TelemetryHrChunk,
    *,
    encryption_service: Optional[EncryptionService] = None,
) -> List[HealthMeasurement]:
    """
    Fail-closed decoder reconstructing 100% lossless transient `HealthMeasurement`
    instances from a persisted `TelemetryHrChunk`.

    Raises:
    - `TelemetryChunkCodecError`: unknown codec_version, corrupt magic/gzip/JSON/schema.
    - `EncryptionConfigurationError`: encrypted chunk encountered without active keys.
    - `EncryptionFormatError`: unencrypted chunk encountered when encryption is active
      and `allow_plaintext_legacy_read` is False.
    - `EncryptionDecryptionError`: tampered ciphertext, wrong key, or AAD mismatch
      (cross-patient / cross-cycle / cross-chunk transplant).
    """
    gz_bytes = _decrypt_chunk_gzip_bytes(chunk, encryption_service=encryption_service)
    return _decode_codec_v1_payload(
        gz_bytes,
        expected_sample_count=int(chunk.sample_count),
        chunk=chunk,
    )
