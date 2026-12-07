from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
import re
from typing import Any, Dict, Mapping, Optional, Protocol, Tuple
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import settings

logger = logging.getLogger("aegis.encryption")

ENVELOPE_MARKER_KEY = "__aegis_enc__"
ENVELOPE_VERSION = 1
SUPPORTED_ENVELOPE_VERSIONS = frozenset({1})
ENVELOPE_ALGORITHM = "AES-256-GCM"
AES_256_KEY_BYTES = 32
GCM_NONCE_BYTES = 12
GCM_TAG_MIN_BYTES = 16
DEFAULT_MAX_PLAINTEXT_BYTES = 32 * 1024 * 1024  # 32 MiB (supports multi-MB lab base64 payloads)

_KID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HEX_64_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")
_ALLOWED_AAD_TABLES = frozenset(
    {
        "anamnesis_drafts",
        "model_reports",
        "health_measurements",
        "telemetry_hr_chunks",
        "clinical_ai_audit_reviews",
        "clinical_ai_audit_trail",
        "patient_google_identities",
        "beta_access_whitelist",
    }
)
_ENVELOPE_KEYS = frozenset({ENVELOPE_MARKER_KEY, "alg", "kid", "nonce", "ct"})
BINARY_AEAD_MAGIC_V1 = b"AHRC1\x00"


class EncryptionError(Exception):
    """Base error for Project Aegis AEAD data encryption operations."""


class EncryptionConfigurationError(EncryptionError):
    """Raised when encryption keys or active kid configuration are missing or invalid."""


class EncryptionContextError(EncryptionError):
    """Raised when explicit AAD context binding metadata is incomplete or invalid."""


class EncryptionFormatError(EncryptionError):
    """Raised when a ciphertext envelope is malformed, oversized, plaintext, or unsupported."""


class EncryptionDecryptionError(EncryptionError):
    """Raised when AEAD authentication fails (wrong key, wrong AAD, unknown kid, tampered data)."""


def _require_non_empty_str(value: Optional[str], field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise EncryptionContextError(f"EncryptionContext field '{field_name}' must be a non-empty string.")
    clean = value.strip()
    if len(clean) > 256:
        raise EncryptionContextError(f"EncryptionContext field '{field_name}' exceeds maximum length (256).")
    return clean


@dataclass(frozen=True)
class EncryptionContext:
    """
    Immutable, explicitly constructed Associated Authenticated Data (AAD) context
    for row- and scope-bound AEAD encryption.

    Prevents ciphertext transplantation across tables, patients, medical cycles,
    report types, privacy partitions, versions, or record primary keys.
    """

    table: str
    record_id: str
    patient_id: Optional[str] = None
    cycle_id: Optional[str] = None
    report_type: Optional[str] = None
    privacy_level: Optional[str] = None
    version: Optional[int] = None

    def __post_init__(self) -> None:
        clean_table = _require_non_empty_str(self.table, "table")
        if clean_table not in _ALLOWED_AAD_TABLES:
            raise EncryptionContextError(
                f"Unsupported EncryptionContext table '{clean_table}'."
            )
        clean_record_id = _require_non_empty_str(self.record_id, "record_id")

        clean_patient = (
            _require_non_empty_str(self.patient_id, "patient_id")
            if self.patient_id is not None
            else None
        )
        clean_cycle = (
            _require_non_empty_str(self.cycle_id, "cycle_id")
            if self.cycle_id is not None
            else None
        )
        if clean_patient is None and clean_cycle is None:
            raise EncryptionContextError(
                "EncryptionContext requires at least one isolation anchor: 'patient_id' or 'cycle_id'."
            )

        clean_report_type = (
            _require_non_empty_str(self.report_type, "report_type")
            if self.report_type is not None
            else None
        )
        clean_privacy = (
            _require_non_empty_str(self.privacy_level, "privacy_level")
            if self.privacy_level is not None
            else None
        )
        if clean_table == "model_reports" and (
            clean_report_type is None or self.version is None
        ):
            raise EncryptionContextError(
                "EncryptionContext for 'model_reports' requires 'report_type' and 'version'."
            )
        if self.version is not None and (not isinstance(self.version, int) or isinstance(self.version, bool) or self.version < 1):
            raise EncryptionContextError("EncryptionContext field 'version' must be a positive integer.")

        object.__setattr__(self, "table", clean_table)
        object.__setattr__(self, "record_id", clean_record_id)
        object.__setattr__(self, "patient_id", clean_patient)
        object.__setattr__(self, "cycle_id", clean_cycle)
        object.__setattr__(self, "report_type", clean_report_type)
        object.__setattr__(self, "privacy_level", clean_privacy)

    def to_aad_bytes(self) -> bytes:
        """
        Produces deterministic, injection-proof canonical UTF-8 AAD bytes.
        """
        canonical: Dict[str, Any] = {
            "v": ENVELOPE_VERSION,
            "table": self.table,
            "record_id": self.record_id,
        }
        if self.patient_id is not None:
            canonical["patient_id"] = self.patient_id
        if self.cycle_id is not None:
            canonical["cycle_id"] = self.cycle_id
        if self.report_type is not None:
            canonical["report_type"] = self.report_type
        if self.privacy_level is not None:
            canonical["privacy_level"] = self.privacy_level
        if self.version is not None:
            canonical["version"] = self.version
        encoded = json.dumps(
            canonical,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return b"aegis-aad-v1:" + encoded


class EncryptionKeyProvider(Protocol):
    """Abstract provider interface enabling future integration with KMS or OS Secret Manager."""

    def get_active_kid(self) -> str: ...

    def get_key(self, kid: str) -> bytes: ...

    def list_kids(self) -> Tuple[str, ...]: ...


def decode_encryption_key_material(raw_value: str) -> bytes:
    """
    Decodes an encoded 256-bit key from strict standard/urlsafe base64 or 64-char hex.
    Rejects wrong lengths or malformed encodings without echoing key material.
    """
    if not isinstance(raw_value, str):
        raise EncryptionConfigurationError("Encryption key value must be a string.")
    clean = raw_value.strip()
    if not clean:
        raise EncryptionConfigurationError("Encryption key value must not be empty.")

    if _HEX_64_PATTERN.fullmatch(clean):
        key_bytes = bytes.fromhex(clean)
        if len(key_bytes) != AES_256_KEY_BYTES:
            raise EncryptionConfigurationError("Hex encryption key must decode to exactly 32 bytes.")
        return key_bytes

    try:
        padded = clean + ("=" * ((4 - len(clean) % 4) % 4))
        if "-" in clean or "_" in clean:
            key_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        else:
            key_bytes = base64.b64decode(padded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise EncryptionConfigurationError(
            "Invalid encryption key encoding (expected 32-byte base64 or 64-char hex)."
        ) from exc

    if len(key_bytes) != AES_256_KEY_BYTES:
        raise EncryptionConfigurationError(
            f"Encryption key must be exactly {AES_256_KEY_BYTES} bytes (256 bits); got {len(key_bytes)} bytes."
        )
    return key_bytes


def parse_encryption_keyring(raw_keys: str) -> Dict[str, bytes]:
    """
    Parses `AEGIS_DATA_ENCRYPTION_KEYS` from either:
    - JSON object: `{"k1": "<base64-or-hex-32B>", "k2": "..."}`
    - Comma-separated entries: `k1:<base64-or-hex-32B>,k2:<base64-or-hex-32B>`
    """
    if not isinstance(raw_keys, str) or not raw_keys.strip():
        raise EncryptionConfigurationError("Data encryption keyring is not configured.")

    clean = raw_keys.strip()
    parsed_entries: Dict[str, str] = {}

    if clean.startswith("{"):
        try:
            obj = json.loads(clean)
        except json.JSONDecodeError as exc:
            raise EncryptionConfigurationError("Malformed JSON in AEGIS_DATA_ENCRYPTION_KEYS.") from exc
        if not isinstance(obj, dict) or not obj:
            raise EncryptionConfigurationError("AEGIS_DATA_ENCRYPTION_KEYS JSON must be a non-empty object.")
        for k, v in obj.items():
            if not isinstance(k, str) or not isinstance(v, str):
                raise EncryptionConfigurationError("Encryption keyring keys and values must be strings.")
            parsed_entries[k] = v
    else:
        for part in clean.split(","):
            item = part.strip()
            if not item:
                continue
            if ":" not in item:
                raise EncryptionConfigurationError(
                    "Invalid AEGIS_DATA_ENCRYPTION_KEYS entry format (expected 'kid:key')."
                )
            kid, raw_val = item.split(":", 1)
            kid_clean = kid.strip()
            if kid_clean in parsed_entries:
                raise EncryptionConfigurationError(f"Duplicate encryption kid '{kid_clean}' in keyring.")
            parsed_entries[kid_clean] = raw_val

    if not parsed_entries:
        raise EncryptionConfigurationError("Data encryption keyring contains no keys.")

    keyring: Dict[str, bytes] = {}
    seen_digests: Dict[str, str] = {}
    for raw_kid, raw_val in parsed_entries.items():
        kid = raw_kid.strip()
        if not _KID_PATTERN.fullmatch(kid):
            raise EncryptionConfigurationError(
                "Invalid encryption kid format (allowed: [A-Za-z0-9._-]{1,64})."
            )
        if kid in keyring:
            raise EncryptionConfigurationError(f"Duplicate encryption kid '{kid}' in keyring.")
        key_bytes = decode_encryption_key_material(raw_val)
        digest = hashlib.sha256(key_bytes).hexdigest()
        if digest in seen_digests:
            raise EncryptionConfigurationError(
                f"Encryption key material for kid '{kid}' duplicates kid '{seen_digests[digest]}'."
            )
        seen_digests[digest] = kid
        keyring[kid] = key_bytes

    return keyring


def validate_secret_separation(
    keyring: Mapping[str, bytes],
    *,
    forbidden_secrets: Optional[Mapping[str, str]] = None,
) -> None:
    """
    Ensures data encryption keys are strictly distinct from authentication/signing secrets
    (AEGIS_JWT_SECRET, AEGIS_PAIRING_SECRET, AEGIS_API_SECRET).
    """
    secrets_map = (
        forbidden_secrets
        if forbidden_secrets is not None
        else {
            "AEGIS_JWT_SECRET": settings.jwt_secret,
            "AEGIS_PAIRING_SECRET": settings.pairing_secret,
            "AEGIS_API_SECRET": settings.api_secret,
        }
    )
    forbidden_digests: Dict[str, str] = {}
    for name, sec in secrets_map.items():
        if sec and sec.strip():
            sec_bytes = sec.strip().encode("utf-8")
            forbidden_digests[hashlib.sha256(sec_bytes).hexdigest()] = name
            try:
                decoded = decode_encryption_key_material(sec)
                forbidden_digests[hashlib.sha256(decoded).hexdigest()] = name
            except EncryptionConfigurationError:
                pass

    for kid, key_bytes in keyring.items():
        key_digest = hashlib.sha256(key_bytes).hexdigest()
        if key_digest in forbidden_digests:
            raise EncryptionConfigurationError(
                f"Encryption key for kid '{kid}' must NOT match {forbidden_digests[key_digest]}."
            )


class EnvEncryptionKeyProvider:
    """
    In-memory key provider backed by explicit configuration or environment settings.
    Validates key lengths (strictly 256-bit), kid uniqueness, active_kid membership,
    and separation from auth secrets without ever exposing key bytes in logs or repr().
    """

    def __init__(
        self,
        *,
        keys: Optional[Mapping[str, bytes]] = None,
        raw_keys: Optional[str] = None,
        active_kid: Optional[str] = None,
        enforce_secret_separation: bool = True,
        forbidden_secrets: Optional[Mapping[str, str]] = None,
    ) -> None:
        if keys is not None:
            resolved: Dict[str, bytes] = {}
            seen_digests: Dict[str, str] = {}
            for k, v in keys.items():
                kid = k.strip()
                if not _KID_PATTERN.fullmatch(kid):
                    raise EncryptionConfigurationError("Invalid encryption kid format.")
                if not isinstance(v, (bytes, bytearray)) or len(v) != AES_256_KEY_BYTES:
                    raise EncryptionConfigurationError(
                        f"Encryption key for kid '{kid}' must be exactly {AES_256_KEY_BYTES} bytes."
                    )
                key_bytes = bytes(v)
                digest = hashlib.sha256(key_bytes).hexdigest()
                if digest in seen_digests:
                    raise EncryptionConfigurationError(
                        f"Duplicate key material between kids '{seen_digests[digest]}' and '{kid}'."
                    )
                seen_digests[digest] = kid
                resolved[kid] = key_bytes
            if not resolved:
                raise EncryptionConfigurationError("Data encryption keyring must contain at least one key.")
        else:
            raw = raw_keys if raw_keys is not None else settings.data_encryption_keys
            resolved = parse_encryption_keyring(raw)

        selected_kid = (
            active_kid if active_kid is not None else settings.active_encryption_kid
        ).strip()
        if not selected_kid:
            raise EncryptionConfigurationError(
                "AEGIS_ACTIVE_ENCRYPTION_KID must be explicitly set when encryption keys are configured."
            )
        if selected_kid not in resolved:
            raise EncryptionConfigurationError(
                f"Active encryption kid '{selected_kid}' does not exist in configured keyring."
            )

        if enforce_secret_separation:
            validate_secret_separation(resolved, forbidden_secrets=forbidden_secrets)

        self._keys: Dict[str, bytes] = resolved
        self._active_kid: str = selected_kid

    def get_active_kid(self) -> str:
        return self._active_kid

    def get_key(self, kid: str) -> bytes:
        if not isinstance(kid, str) or kid not in self._keys:
            raise EncryptionDecryptionError(f"Unknown encryption key identifier (kid='{kid}').")
        return self._keys[kid]

    def list_kids(self) -> Tuple[str, ...]:
        return tuple(self._keys.keys())

    def __repr__(self) -> str:
        return f"EnvEncryptionKeyProvider(active_kid={self._active_kid!r}, kids={self.list_kids()!r})"


def is_encrypted_envelope(value: Any) -> bool:
    """
    Non-throwing structural check identifying whether a value is a v1 AEAD envelope dict.
    """
    return (
        isinstance(value, Mapping)
        and value.get(ENVELOPE_MARKER_KEY) is not None
        and set(value.keys()) == _ENVELOPE_KEYS
    )


class EncryptionService:
    """
    Unified application-level AEAD AES-256-GCM encryption service for Project Aegis.

    Guarantees:
    - 256-bit keys resolved exclusively by explicit `kid` via [EncryptionKeyProvider].
    - Fresh 96-bit CSPRNG nonce (`os.urandom(12)`) per encryption call.
    - Strict canonical AAD binding via [EncryptionContext].
    - Fail-closed rejection of unknown `kid`, wrong key, wrong AAD, tampered tag/nonce/ct,
      unsupported envelope versions, oversized payloads, and unencrypted plaintext inputs.
    - Zero leakage of plaintext medical content or key material in logs and exceptions.
    """

    def __init__(
        self,
        key_provider: EncryptionKeyProvider,
        *,
        blind_index_provider: Optional[EncryptionKeyProvider] = None,
        max_plaintext_bytes: int = DEFAULT_MAX_PLAINTEXT_BYTES,
    ) -> None:
        if max_plaintext_bytes < 1024:
            raise ValueError("max_plaintext_bytes must be at least 1024 bytes.")
        self._key_provider = key_provider
        self._blind_index_provider = blind_index_provider
        self._max_plaintext_bytes = max_plaintext_bytes

    @classmethod
    def from_settings(
        cls,
        *,
        max_plaintext_bytes: int = DEFAULT_MAX_PLAINTEXT_BYTES,
    ) -> Optional["EncryptionService"]:
        """
        Constructs an [EncryptionService] from global `settings`.
        - If `settings.require_data_encryption` is True: fails closed if keys are missing/invalid.
        - If `settings.require_data_encryption` is False and keys are empty (Stage 3.2A default):
          returns None without breaking existing database startup.
        - If keys are partially/badly configured: always raises [EncryptionConfigurationError].
        """
        has_keys = bool(settings.data_encryption_keys.strip())
        has_kid = bool(settings.active_encryption_kid.strip())
        if not has_keys and not has_kid:
            if settings.require_data_encryption:
                raise EncryptionConfigurationError(
                    "AEGIS_REQUIRE_DATA_ENCRYPTION=true requires AEGIS_DATA_ENCRYPTION_KEYS "
                    "and AEGIS_ACTIVE_ENCRYPTION_KID."
                )
            return None
        provider = EnvEncryptionKeyProvider()

        blind_provider: Optional[EncryptionKeyProvider] = None
        has_bidx_keys = bool(settings.blind_index_keys.strip())
        has_bidx_kid = bool(settings.active_blind_index_kid.strip())
        if has_bidx_keys or has_bidx_kid:
            if not has_bidx_keys:
                raise EncryptionConfigurationError(
                    "AEGIS_BLIND_INDEX_KEYS must be set when AEGIS_ACTIVE_BLIND_INDEX_KID is configured."
                )
            blind_provider = EnvEncryptionKeyProvider(
                raw_keys=settings.blind_index_keys,
                active_kid=settings.active_blind_index_kid,
                enforce_secret_separation=True,
            )
            aes_digests = {
                hashlib.sha256(provider.get_key(kid)).hexdigest(): kid
                for kid in provider.list_kids()
            }
            for bkid in blind_provider.list_kids():
                b_digest = hashlib.sha256(blind_provider.get_key(bkid)).hexdigest()
                if b_digest in aes_digests:
                    raise EncryptionConfigurationError(
                        f"Blind index key '{bkid}' must NOT match AES encryption key '{aes_digests[b_digest]}'."
                    )

        return cls(
            provider,
            blind_index_provider=blind_provider,
            max_plaintext_bytes=max_plaintext_bytes,
        )

    def _get_blind_index_key(self, kid: str) -> bytes:
        if self._blind_index_provider is not None:
            return self._blind_index_provider.get_key(kid)
        aes_key = self._key_provider.get_key(kid)
        return hmac.new(
            aes_key,
            f"aegis-blind-index-subkey-v1:{kid}".encode("utf-8"),
            hashlib.sha256,
        ).digest()

    def _get_active_blind_index_kid(self) -> str:
        if self._blind_index_provider is not None:
            return self._blind_index_provider.get_active_kid()
        return self._key_provider.get_active_kid()

    def _list_blind_index_kids(self) -> Tuple[str, ...]:
        if self._blind_index_provider is not None:
            return self._blind_index_provider.list_kids()
        return self._key_provider.list_kids()

    @staticmethod
    def _build_blind_index_message(
        *, table: str, field_type: str, normalized_value: str
    ) -> bytes:
        clean_table = _require_non_empty_str(table, "table")
        if clean_table not in _ALLOWED_AAD_TABLES:
            raise EncryptionContextError(
                f"Unsupported blind index table '{clean_table}'."
            )
        clean_field = _require_non_empty_str(field_type, "field_type").lower()
        clean_val = normalized_value.strip()
        if not clean_val:
            raise EncryptionContextError("Blind index value must not be empty.")
        return f"aegis-bidx-v1:{clean_table}:{clean_field}:{clean_val}".encode("utf-8")

    def compute_blind_index(
        self,
        *,
        table: str,
        field_type: str,
        normalized_value: str,
    ) -> str:
        """
        Computes a rotatable keyed HMAC-SHA256 blind index (`{kid}:{hex_digest}`)
        using the active blind index key.
        """
        kid = self._get_active_blind_index_kid()
        key = self._get_blind_index_key(kid)
        msg = self._build_blind_index_message(
            table=table, field_type=field_type, normalized_value=normalized_value
        )
        digest_hex = hmac.new(key, msg, hashlib.sha256).hexdigest()
        return f"{kid}:{digest_hex}"

    def compute_blind_index_candidates(
        self,
        *,
        table: str,
        field_type: str,
        normalized_value: str,
    ) -> list[str]:
        """
        Computes candidate `{kid}:{hex_digest}` tokens across all configured blind
        index keys (active key first) so equality lookups remain valid across rotation.
        """
        msg = self._build_blind_index_message(
            table=table, field_type=field_type, normalized_value=normalized_value
        )
        active_kid = self._get_active_blind_index_kid()
        all_kids = self._list_blind_index_kids()
        ordered_kids = [active_kid] + [k for k in all_kids if k != active_kid]
        candidates: list[str] = []
        for kid in ordered_kids:
            key = self._get_blind_index_key(kid)
            digest_hex = hmac.new(key, msg, hashlib.sha256).hexdigest()
            candidates.append(f"{kid}:{digest_hex}")
        return candidates

    def encrypt_json(
        self,
        payload: Any,
        *,
        context: EncryptionContext,
    ) -> Dict[str, Any]:
        """
        Serializes a JSON value cleanly (preserving int/float/bool/null/unicode types and
        forbidding NaN/Infinity) and encrypts it under the active AES-256-GCM key + AAD.
        """
        try:
            serialized = json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise EncryptionFormatError("Payload is not valid strict JSON.") from exc

        plaintext_bytes = serialized.encode("utf-8")
        return self._encrypt_bytes(plaintext_bytes, context=context)

    def decrypt_json(
        self,
        envelope: Any,
        *,
        context: EncryptionContext,
    ) -> Any:
        """
        Strictly verifies envelope version/structure, decrypts and authenticates ciphertext
        against [context], and restores the exact JSON structure.
        Never silently accepts unencrypted plaintext JSON.
        """
        plaintext_bytes = self._decrypt_envelope_dict(envelope, context=context)
        try:
            return json.loads(plaintext_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EncryptionFormatError("Decrypted payload is not valid UTF-8 JSON.") from exc

    def decrypt_json_for_migration(
        self,
        value: Any,
        *,
        context: EncryptionContext,
        allow_plaintext_legacy: bool = False,
    ) -> Tuple[Any, bool]:
        """
        Explicit migration-only helper returning `(decoded_value, was_encrypted)`.
        Only when `allow_plaintext_legacy=True` will non-envelope dicts/lists/primitives be
        returned as legacy plaintext (`was_encrypted=False`). Malformed or partially corrupt
        envelopes are still rejected cleanly.
        """
        if is_encrypted_envelope(value):
            return self.decrypt_json(value, context=context), True
        if isinstance(value, Mapping) and ENVELOPE_MARKER_KEY in value:
            # Looks like an attempted or corrupted envelope -> never treat as legacy plaintext
            raise EncryptionFormatError("Malformed or unsupported encrypted envelope.")
        if not allow_plaintext_legacy:
            raise EncryptionFormatError(
                "Expected encrypted AEAD envelope; plaintext fallback is disabled."
            )
        return value, False

    def encrypt_text(
        self,
        plaintext: str,
        *,
        context: EncryptionContext,
    ) -> str:
        """
        Encrypts a UTF-8 string and returns its canonical JSON envelope representation.
        """
        if not isinstance(plaintext, str):
            raise EncryptionFormatError("encrypt_text expects a str payload.")
        envelope = self._encrypt_bytes(plaintext.encode("utf-8"), context=context)
        return json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))

    def decrypt_text(
        self,
        envelope_text: Any,
        *,
        context: EncryptionContext,
    ) -> str:
        """
        Strictly parses a JSON envelope string, decrypts with AAD verification, and returns UTF-8 str.
        Plaintext strings are always rejected.
        """
        if not isinstance(envelope_text, str):
            raise EncryptionFormatError("Expected encrypted envelope string.")
        try:
            parsed = json.loads(envelope_text)
        except json.JSONDecodeError as exc:
            raise EncryptionFormatError("Encrypted text value is not a valid envelope JSON.") from exc
        plaintext_bytes = self._decrypt_envelope_dict(parsed, context=context)
        try:
            return plaintext_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EncryptionFormatError("Decrypted bytes are not valid UTF-8 text.") from exc

    def reencrypt_json(
        self,
        envelope: Any,
        *,
        context: EncryptionContext,
        force: bool = False,
    ) -> Dict[str, Any]:
        """
        Re-wraps an existing encrypted JSON envelope under the current active `kid`
        (using a fresh nonce) while authenticating the exact same [context] AAD.
        """
        validated_env = self._validate_envelope_structure(envelope)
        active_kid = self._key_provider.get_active_kid()
        if not force and validated_env["kid"] == active_kid:
            return dict(validated_env)
        decoded = self.decrypt_json(validated_env, context=context)
        return self.encrypt_json(decoded, context=context)

    def encrypt_binary_blob(
        self,
        plaintext_bytes: bytes,
        *,
        context: EncryptionContext,
    ) -> Tuple[bytes, str]:
        """
        Encrypts raw bytes (e.g. GZIP-compressed telemetry chunk) into a compact binary
        AES-256-GCM AEAD container without Base64 overhead:
          MAGIC(6B: b"AHRC1\\x00") || KID_LEN(1B) || KID_UTF8 || NONCE(12B) || CIPHERTEXT+TAG
        Returns (blob_bytes, active_kid).
        """
        if not isinstance(plaintext_bytes, (bytes, bytearray)):
            raise EncryptionFormatError("encrypt_binary_blob expects bytes payload.")
        raw = bytes(plaintext_bytes)
        if len(raw) > self._max_plaintext_bytes:
            raise EncryptionFormatError(
                f"Plaintext payload size ({len(raw)} bytes) exceeds limit "
                f"({self._max_plaintext_bytes} bytes)."
            )

        kid = self._key_provider.get_active_kid()
        kid_bytes = kid.encode("utf-8")
        if not (1 <= len(kid_bytes) <= 64):
            raise EncryptionFormatError("Invalid active encryption kid length for binary blob.")

        key = self._key_provider.get_key(kid)
        nonce = os.urandom(GCM_NONCE_BYTES)
        aad = context.to_aad_bytes()
        ciphertext_and_tag = AESGCM(key).encrypt(nonce, raw, aad)

        blob = (
            BINARY_AEAD_MAGIC_V1
            + bytes([len(kid_bytes)])
            + kid_bytes
            + nonce
            + ciphertext_and_tag
        )
        return blob, kid

    def decrypt_binary_blob(
        self,
        blob: Any,
        *,
        context: EncryptionContext,
    ) -> Tuple[bytes, str]:
        """
        Strictly authenticates and decrypts a binary AEAD container produced by
        `encrypt_binary_blob()`. Fails closed on truncated headers, unknown magic,
        unknown kid, tampered tag/ciphertext, or AAD mismatch.
        Returns (plaintext_bytes, kid).
        """
        if not isinstance(blob, (bytes, bytearray, memoryview)):
            raise EncryptionFormatError("Expected binary AEAD blob.")
        data = bytes(blob)
        min_header = len(BINARY_AEAD_MAGIC_V1) + 1 + 1 + GCM_NONCE_BYTES + GCM_TAG_MIN_BYTES
        if len(data) < min_header:
            raise EncryptionFormatError("Binary AEAD blob is truncated or malformed.")
        if not data.startswith(BINARY_AEAD_MAGIC_V1):
            raise EncryptionFormatError("Unsupported or invalid binary AEAD magic header.")

        pos = len(BINARY_AEAD_MAGIC_V1)
        kid_len = data[pos]
        pos += 1
        if kid_len < 1 or kid_len > 64 or pos + kid_len + GCM_NONCE_BYTES + GCM_TAG_MIN_BYTES > len(data):
            raise EncryptionFormatError("Malformed binary AEAD kid header.")
        try:
            kid = data[pos : pos + kid_len].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise EncryptionFormatError("Binary AEAD kid is not valid UTF-8.") from exc
        if not _KID_PATTERN.fullmatch(kid):
            raise EncryptionFormatError("Malformed binary AEAD key identifier.")
        pos += kid_len

        nonce = data[pos : pos + GCM_NONCE_BYTES]
        ct = data[pos + GCM_NONCE_BYTES :]
        if len(ct) < GCM_TAG_MIN_BYTES:
            raise EncryptionFormatError("Binary AEAD ciphertext missing authentication tag.")
        if len(ct) > self._max_plaintext_bytes + GCM_TAG_MIN_BYTES:
            raise EncryptionFormatError("Binary AEAD ciphertext exceeds maximum allowed size.")

        key = self._key_provider.get_key(kid)
        aad = context.to_aad_bytes()
        try:
            plaintext = AESGCM(key).decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            logger.warning(
                "Binary AEAD authentication failure table=%s kid=%s record_id=%s",
                context.table,
                kid,
                context.record_id,
            )
            raise EncryptionDecryptionError(
                "Binary AEAD decryption failed: invalid key, AAD context, nonce, or authentication tag."
            ) from exc
        return plaintext, kid

    def _encrypt_bytes(
        self,
        plaintext_bytes: bytes,
        *,
        context: EncryptionContext,
    ) -> Dict[str, Any]:
        if len(plaintext_bytes) > self._max_plaintext_bytes:
            raise EncryptionFormatError(
                f"Plaintext payload size ({len(plaintext_bytes)} bytes) exceeds limit "
                f"({self._max_plaintext_bytes} bytes)."
            )

        kid = self._key_provider.get_active_kid()
        key = self._key_provider.get_key(kid)
        nonce = os.urandom(GCM_NONCE_BYTES)
        aad = context.to_aad_bytes()

        ciphertext_and_tag = AESGCM(key).encrypt(nonce, plaintext_bytes, aad)
        logger.debug(
            "Encrypted AEAD payload table=%s kid=%s bytes_in=%d bytes_out=%d",
            context.table,
            kid,
            len(plaintext_bytes),
            len(ciphertext_and_tag),
        )
        return {
            ENVELOPE_MARKER_KEY: ENVELOPE_VERSION,
            "alg": ENVELOPE_ALGORITHM,
            "kid": kid,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ct": base64.b64encode(ciphertext_and_tag).decode("ascii"),
        }

    def _validate_envelope_structure(self, envelope: Any) -> Mapping[str, Any]:
        if not isinstance(envelope, Mapping):
            raise EncryptionFormatError("Expected AEAD envelope mapping; plaintext values are rejected.")
        if ENVELOPE_MARKER_KEY not in envelope:
            raise EncryptionFormatError(
                "Missing encrypted envelope marker (__aegis_enc__); plaintext fallback is disabled."
            )
        version = envelope.get(ENVELOPE_MARKER_KEY)
        if not isinstance(version, int) or isinstance(version, bool) or version not in SUPPORTED_ENVELOPE_VERSIONS:
            raise EncryptionFormatError(f"Unsupported encrypted envelope version: {version!r}.")
        if set(envelope.keys()) != _ENVELOPE_KEYS:
            raise EncryptionFormatError("Malformed AEAD envelope: unexpected or missing fields.")
        if envelope.get("alg") != ENVELOPE_ALGORITHM:
            raise EncryptionFormatError("Unsupported AEAD envelope algorithm.")
        kid = envelope.get("kid")
        if not isinstance(kid, str) or not _KID_PATTERN.fullmatch(kid):
            raise EncryptionFormatError("Malformed AEAD envelope key identifier.")
        return envelope

    def _decrypt_envelope_dict(
        self,
        envelope: Any,
        *,
        context: EncryptionContext,
    ) -> bytes:
        valid = self._validate_envelope_structure(envelope)
        kid = str(valid["kid"])
        raw_nonce_b64 = valid["nonce"]
        raw_ct_b64 = valid["ct"]

        if not isinstance(raw_nonce_b64, str) or not isinstance(raw_ct_b64, str):
            raise EncryptionFormatError("Envelope nonce and ct must be base64 strings.")

        try:
            nonce = base64.b64decode(raw_nonce_b64.encode("ascii"), validate=True)
            ct = base64.b64decode(raw_ct_b64.encode("ascii"), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise EncryptionFormatError("Envelope contains invalid base64 nonce or ciphertext.") from exc

        if len(nonce) != GCM_NONCE_BYTES:
            raise EncryptionFormatError(
                f"Invalid AEAD nonce length ({len(nonce)} bytes; expected {GCM_NONCE_BYTES})."
            )
        if len(ct) < GCM_TAG_MIN_BYTES:
            raise EncryptionFormatError("Invalid AEAD ciphertext length (missing authentication tag).")

        max_ct_len = self._max_plaintext_bytes + GCM_TAG_MIN_BYTES
        if len(ct) > max_ct_len:
            raise EncryptionFormatError("Encrypted payload exceeds maximum allowed size.")

        key = self._key_provider.get_key(kid)
        aad = context.to_aad_bytes()
        try:
            plaintext = AESGCM(key).decrypt(nonce, ct, aad)
        except InvalidTag as exc:
            logger.warning(
                "AEAD authentication failure table=%s kid=%s record_id=%s",
                context.table,
                kid,
                context.record_id,
            )
            raise EncryptionDecryptionError(
                "AEAD decryption failed: invalid key, AAD context, nonce, or authentication tag."
            ) from exc

        logger.debug(
            "Decrypted AEAD payload table=%s kid=%s bytes_out=%d",
            context.table,
            kid,
            len(plaintext),
        )
        return plaintext
