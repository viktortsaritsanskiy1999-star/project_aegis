from __future__ import annotations

import base64
import copy
import io
import logging
import os
import pytest

from app.config import settings
from app.security.encryption import (
    ENVELOPE_ALGORITHM,
    ENVELOPE_MARKER_KEY,
    ENVELOPE_VERSION,
    EncryptionConfigurationError,
    EncryptionContext,
    EncryptionContextError,
    EncryptionDecryptionError,
    EncryptionFormatError,
    EncryptionService,
    EnvEncryptionKeyProvider,
    decode_encryption_key_material,
    is_encrypted_envelope,
)


def _rand_key() -> bytes:
    return os.urandom(32)


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def test_01_encrypt_decrypt_json_and_utf8_text_fidelity() -> None:
    provider = EnvEncryptionKeyProvider(keys={"k1": _rand_key()}, active_kid="k1")
    svc = EncryptionService(provider)
    ctx = EncryptionContext(
        table="anamnesis_drafts",
        record_id="draft_001",
        patient_id="pat_alpha",
    )

    payload = {
        "age_confirmation": "Confirmed",
        "age": 34,
        "bmi": 24.5,
        "int_flag": 1,
        "bool_flag": True,
        "nullable": None,
        "cyrillic_note": "Аллергия на пенициллин — строго без самолечения",
        "nested": [{"k": [1, 2.0, False]}],
    }
    original_snapshot = copy.deepcopy(payload)

    envelope = svc.encrypt_json(payload, context=ctx)
    assert is_encrypted_envelope(envelope) is True
    assert envelope[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
    assert envelope["alg"] == ENVELOPE_ALGORITHM
    assert envelope["kid"] == "k1"

    decrypted = svc.decrypt_json(envelope, context=ctx)
    assert decrypted == original_snapshot
    assert isinstance(decrypted["age"], int) and decrypted["age"] == 34
    assert isinstance(decrypted["bmi"], float) and decrypted["bmi"] == 24.5
    assert decrypted["bool_flag"] is True
    assert decrypted["nullable"] is None

    # UTF-8 text encrypt/decrypt
    text_in = "Пациент отметил утреннюю тахикардию ❤️"
    text_env = svc.encrypt_text(text_in, context=ctx)
    assert text_in not in text_env
    assert svc.decrypt_text(text_env, context=ctx) == text_in


def test_02_distinct_random_nonces_produce_different_ciphertexts() -> None:
    provider = EnvEncryptionKeyProvider(keys={"k1": _rand_key()}, active_kid="k1")
    svc = EncryptionService(provider)
    ctx = EncryptionContext(
        table="model_reports",
        record_id="rep_01",
        cycle_id="cyc_01",
        report_type="preparatory_anamnesis_m1",
        privacy_level="server_only",
        version=1,
    )
    payload = {"summary": "Identical medical summary"}

    e1 = svc.encrypt_json(payload, context=ctx)
    e2 = svc.encrypt_json(payload, context=ctx)
    assert e1["nonce"] != e2["nonce"]
    assert e1["ct"] != e2["ct"]
    assert svc.decrypt_json(e1, context=ctx) == payload
    assert svc.decrypt_json(e2, context=ctx) == payload


def test_03_wrong_key_rejected() -> None:
    key_a = _rand_key()
    key_b = _rand_key()
    svc_a = EncryptionService(EnvEncryptionKeyProvider(keys={"k1": key_a}, active_kid="k1"))
    svc_wrong = EncryptionService(EnvEncryptionKeyProvider(keys={"k1": key_b}, active_kid="k1"))

    ctx = EncryptionContext(table="anamnesis_drafts", record_id="d1", patient_id="p1")
    env = svc_a.encrypt_json({"secret_diagnosis": "hypertension"}, context=ctx)

    with pytest.raises(EncryptionDecryptionError):
        svc_wrong.decrypt_json(env, context=ctx)


def test_04_05_06_aad_context_and_patient_cycle_record_transplantation_rejected() -> None:
    svc = EncryptionService(EnvEncryptionKeyProvider(keys={"k1": _rand_key()}, active_kid="k1"))

    # Patient A vs Patient B isolation on anamnesis_drafts
    ctx_a = EncryptionContext(table="anamnesis_drafts", record_id="draft_1", patient_id="pat_A")
    ctx_b = EncryptionContext(table="anamnesis_drafts", record_id="draft_1", patient_id="pat_B")
    env_a = svc.encrypt_json({"gender": "Female"}, context=ctx_a)
    with pytest.raises(EncryptionDecryptionError):
        svc.decrypt_json(env_a, context=ctx_b)

    # ModelReport cross-cycle, cross-record, cross-report-type, cross-privacy, cross-version isolation
    ctx_rep = EncryptionContext(
        table="model_reports",
        record_id="rep_c1_v1",
        cycle_id="cycle_1",
        report_type="raw_user_anamnesis",
        privacy_level="server_only",
        version=1,
    )
    env_rep = svc.encrypt_json({"answers": {"age": 42}}, context=ctx_rep)

    for bad_ctx in (
        EncryptionContext(
            table="model_reports",
            record_id="rep_c1_v1",
            cycle_id="cycle_2",  # swapped cycle_id
            report_type="raw_user_anamnesis",
            privacy_level="server_only",
            version=1,
        ),
        EncryptionContext(
            table="model_reports",
            record_id="rep_other_id",  # swapped record_id
            cycle_id="cycle_1",
            report_type="raw_user_anamnesis",
            privacy_level="server_only",
            version=1,
        ),
        EncryptionContext(
            table="model_reports",
            record_id="rep_c1_v1",
            cycle_id="cycle_1",
            report_type="preparatory_anamnesis_m1",  # swapped report_type
            privacy_level="server_only",
            version=1,
        ),
        EncryptionContext(
            table="model_reports",
            record_id="rep_c1_v1",
            cycle_id="cycle_1",
            report_type="raw_user_anamnesis",
            privacy_level="client_facing",  # swapped privacy_level
            version=1,
        ),
        EncryptionContext(
            table="model_reports",
            record_id="rep_c1_v1",
            cycle_id="cycle_1",
            report_type="raw_user_anamnesis",
            privacy_level="server_only",
            version=2,  # swapped version
        ),
        EncryptionContext(
            table="anamnesis_drafts",  # swapped table
            record_id="rep_c1_v1",
            cycle_id="cycle_1",
        ),
    ):
        with pytest.raises(EncryptionDecryptionError):
            svc.decrypt_json(env_rep, context=bad_ctx)


def test_07_tampered_ciphertext_nonce_or_tag_rejected() -> None:
    svc = EncryptionService(EnvEncryptionKeyProvider(keys={"k1": _rand_key()}, active_kid="k1"))
    ctx = EncryptionContext(table="anamnesis_drafts", record_id="d_tamper", patient_id="pat_t")
    env = svc.encrypt_json({"hb": "140"}, context=ctx)

    # Flip 1 bit in nonce
    bad_nonce = bytearray(base64.b64decode(env["nonce"]))
    bad_nonce[0] ^= 0x01
    env_bad_nonce = {**env, "nonce": _b64(bytes(bad_nonce))}
    with pytest.raises(EncryptionDecryptionError):
        svc.decrypt_json(env_bad_nonce, context=ctx)

    # Flip 1 bit in ciphertext body
    raw_ct = bytearray(base64.b64decode(env["ct"]))
    raw_ct[0] ^= 0x80
    env_bad_ct = {**env, "ct": _b64(bytes(raw_ct))}
    with pytest.raises(EncryptionDecryptionError):
        svc.decrypt_json(env_bad_ct, context=ctx)

    # Flip 1 bit in GCM tag (last byte)
    raw_tag = bytearray(base64.b64decode(env["ct"]))
    raw_tag[-1] ^= 0x01
    env_bad_tag = {**env, "ct": _b64(bytes(raw_tag))}
    with pytest.raises(EncryptionDecryptionError):
        svc.decrypt_json(env_bad_tag, context=ctx)


def test_08_unknown_kid_and_malformed_or_unsupported_envelopes_rejected() -> None:
    svc = EncryptionService(EnvEncryptionKeyProvider(keys={"k1": _rand_key()}, active_kid="k1"))
    ctx = EncryptionContext(table="anamnesis_drafts", record_id="d_kid", patient_id="pat_kid")
    env = svc.encrypt_json({"ok": True}, context=ctx)

    # Unknown kid
    with pytest.raises(EncryptionDecryptionError):
        svc.decrypt_json({**env, "kid": "k_missing"}, context=ctx)

    # Unsupported version
    with pytest.raises(EncryptionFormatError):
        svc.decrypt_json({**env, ENVELOPE_MARKER_KEY: 99}, context=ctx)

    # Plaintext dict MUST NOT decrypt by default
    with pytest.raises(EncryptionFormatError):
        svc.decrypt_json({"answers": {"age": 30}}, context=ctx)

    # Plaintext text MUST NOT decrypt
    with pytest.raises(EncryptionFormatError):
        svc.decrypt_text("plain text medical record", context=ctx)

    # Explicit migration helper rejects plaintext unless allow_plaintext_legacy=True
    with pytest.raises(EncryptionFormatError):
        svc.decrypt_json_for_migration({"legacy": 1}, context=ctx, allow_plaintext_legacy=False)

    legacy_val, was_enc = svc.decrypt_json_for_migration(
        {"legacy": 1}, context=ctx, allow_plaintext_legacy=True
    )
    assert legacy_val == {"legacy": 1} and was_enc is False

    # Partial/corrupt envelope still rejected even under migration helper
    with pytest.raises(EncryptionFormatError):
        svc.decrypt_json_for_migration({ENVELOPE_MARKER_KEY: 1}, context=ctx, allow_plaintext_legacy=True)


def test_09_10_multi_key_and_active_kid_rotation() -> None:
    k1 = _rand_key()
    k2 = _rand_key()

    # Initial keyring with k1 active
    svc_v1 = EncryptionService(
        EnvEncryptionKeyProvider(keys={"k1": k1}, active_kid="k1")
    )
    ctx = EncryptionContext(
        table="model_reports",
        record_id="rep_rot_1",
        cycle_id="cyc_rot",
        report_type="laboratory_ledger",
        privacy_level="server_only",
        version=1,
    )
    old_payload = {"observations": [{"marker": "ferritin", "value": "45"}]}
    old_envelope = svc_v1.encrypt_json(old_payload, context=ctx)
    assert old_envelope["kid"] == "k1"

    # Rotate active_kid -> k2 while keeping k1 in keyring
    svc_v2 = EncryptionService(
        EnvEncryptionKeyProvider(keys={"k1": k1, "k2": k2}, active_kid="k2")
    )
    assert svc_v2.decrypt_json(old_envelope, context=ctx) == old_payload

    new_envelope = svc_v2.encrypt_json({"observations": [{"marker": "tsh", "value": "1.9"}]}, context=ctx)
    assert new_envelope["kid"] == "k2"

    # Explicit re-encryption updates envelope to k2 cleanly and preserves payload
    reencrypted = svc_v2.reencrypt_json(old_envelope, context=ctx)
    assert reencrypted["kid"] == "k2"
    assert reencrypted["nonce"] != old_envelope["nonce"]
    assert svc_v2.decrypt_json(reencrypted, context=ctx) == old_payload

    # Retire k1 completely -> new re-encrypted record still readable
    svc_v2_only = EncryptionService(EnvEncryptionKeyProvider(keys={"k2": k2}, active_kid="k2"))
    assert svc_v2_only.decrypt_json(reencrypted, context=ctx) == old_payload
    with pytest.raises(EncryptionDecryptionError):
        svc_v2_only.decrypt_json(old_envelope, context=ctx)


def test_11_no_plaintext_or_secrets_in_logs_and_exceptions() -> None:
    k1 = _rand_key()
    k1_b64 = _b64(k1)
    log_buf = io.StringIO()
    handler = logging.StreamHandler(log_buf)
    enc_logger = logging.getLogger("aegis.encryption")
    old_level = enc_logger.level
    enc_logger.setLevel(logging.DEBUG)
    enc_logger.addHandler(handler)
    try:
        provider = EnvEncryptionKeyProvider(
            raw_keys=f'{{"k1":"{k1_b64}"}}',
            active_kid="k1",
            enforce_secret_separation=True,
            forbidden_secrets={"AEGIS_JWT_SECRET": "jwt-only-secret"},
        )
        svc = EncryptionService(provider)
        ctx = EncryptionContext(table="anamnesis_drafts", record_id="d_log", patient_id="pat_log")
        sentinel = "SENSITIVE_ANAMNESIS_PENICILLIN_ALLERGY"
        env = svc.encrypt_json({"note": sentinel}, context=ctx)
        assert svc.decrypt_json(env, context=ctx)["note"] == sentinel

        # Trigger decryption failure and ensure exception/logs leak nothing sensitive
        with pytest.raises(EncryptionDecryptionError) as exc_info:
            svc.decrypt_json(
                env,
                context=EncryptionContext(table="anamnesis_drafts", record_id="d_log", patient_id="pat_other"),
            )
        assert sentinel not in str(exc_info.value)
        assert k1_b64 not in str(exc_info.value)
        assert k1_b64 not in repr(provider)

        captured_logs = log_buf.getvalue()
        assert sentinel not in captured_logs
        assert k1_b64 not in captured_logs
    finally:
        enc_logger.removeHandler(handler)
        enc_logger.setLevel(old_level)


def test_12_large_json_payload_with_synthetic_lab_document_base64() -> None:
    svc = EncryptionService(EnvEncryptionKeyProvider(keys={"k_lab": _rand_key()}, active_kid="k_lab"))
    ctx = EncryptionContext(
        table="model_reports",
        record_id="rep_lab_doc_big",
        cycle_id="cyc_big",
        report_type="lab_document_record",
        privacy_level="server_only",
        version=1,
    )
    # 3 MB synthetic binary document encoded as base64 inside JSON (mimics lab_document_record)
    synthetic_raw = os.urandom(3 * 1024 * 1024)
    large_doc_payload = {
        "document_id": "doc_123",
        "mime_type": "application/pdf",
        "raw_data_base64": _b64(synthetic_raw),
        "markers_count": 48,
    }
    env = svc.encrypt_json(large_doc_payload, context=ctx)
    restored = svc.decrypt_json(env, context=ctx)
    assert restored == large_doc_payload


def test_config_validation_secret_separation_and_optional_stage32a_startup(monkeypatch) -> None:
    # Unconfigured encryption keys do NOT break Stage 3.2A default startup when require_data_encryption=False
    monkeypatch.setattr(settings, "data_encryption_keys", "")
    monkeypatch.setattr(settings, "active_encryption_kid", "")
    monkeypatch.setattr(settings, "require_data_encryption", False)
    assert EncryptionService.from_settings() is None

    # Fail-closed when require_data_encryption=True without keys
    monkeypatch.setattr(settings, "require_data_encryption", True)
    with pytest.raises(EncryptionConfigurationError):
        EncryptionService.from_settings()

    # Reject wrong key lengths (e.g. 16 bytes AES-128 instead of 32 bytes AES-256)
    with pytest.raises(EncryptionConfigurationError):
        decode_encryption_key_material(_b64(os.urandom(16)))

    # Reject duplicate key material across two kids
    same_key = _rand_key()
    with pytest.raises(EncryptionConfigurationError):
        EnvEncryptionKeyProvider(keys={"k1": same_key, "k2": same_key}, active_kid="k1")

    # Reject encryption key matching JWT/pairing/API secret
    reused_key = _rand_key()
    with pytest.raises(EncryptionConfigurationError):
        EnvEncryptionKeyProvider(
            keys={"k1": reused_key},
            active_kid="k1",
            enforce_secret_separation=True,
            forbidden_secrets={"AEGIS_JWT_SECRET": _b64(reused_key)},
        )

    # Reject EncryptionContext missing patient_id & cycle_id
    with pytest.raises(EncryptionContextError):
        EncryptionContext(table="anamnesis_drafts", record_id="d1")
