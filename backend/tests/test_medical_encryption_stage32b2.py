from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Generator, List

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db, init_db
from app.main import app
from app.models.audit_review import ClinicalAIAuditReview
from app.models.beta_whitelist import BetaAccessWhitelist
from app.models.health_measurement import HealthMeasurement
from app.models.patient import Patient
from app.models.patient_google_identity import PatientGoogleIdentity
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import (
    HealthMeasurementRepository,
    IdempotencyKeyConflictError,
)
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.admin_audit import get_audit_trail_service, require_admin_audit_session
from app.schemas.health import HealthDataSource, HealthMeasurementCreate
from app.schemas.privacy import PrivacyLevel
from app.security.auth import ServiceAdminSession, require_service_admin_session
from app.security.encryption import (
    ENVELOPE_ALGORITHM,
    ENVELOPE_MARKER_KEY,
    ENVELOPE_VERSION,
    EncryptionConfigurationError,
    EncryptionDecryptionError,
    EncryptionFormatError,
)
from app.security.orm_encryption import reset_encryption_service_cache
from app.services.audit_trail_service import AuditRecord, AuditTrailService
from app.services.auth_service import AuthService
from app.services.gemini_gateway import GeminiGateway
from app.services.google_auth_service import (
    GoogleAuthService,
    is_patient_beta_revoked,
    override_google_auth_service,
)
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.primary_consilium_service import PrimaryConsiliumService
from app.services.referral_document_service import ReferralDocumentService
from app.services.weekly_consilium_service import WeeklyConsiliumService
from app.services.wellness_daily_service import WellnessDailyService
from tests.test_medical_encryption_integration import _issue_patient_token


def _gen_b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _raw_sqlite_rows(
    db_path: Path, sql: str, params: tuple[Any, ...] = ()
) -> List[tuple[Any, ...]]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


@pytest.fixture
def enc_32b2_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    k1 = _gen_b64_key()
    k2 = _gen_b64_key()
    h1 = _gen_b64_key()
    h2 = _gen_b64_key()
    monkeypatch.setattr(
        settings, "jwt_secret", "test_jwt_signing_secret_encryption_stage_32b2!"
    )
    monkeypatch.setattr(
        settings, "pairing_secret", "test_pairing_secret_encryption_stage_32b2!"
    )
    monkeypatch.setattr(settings, "api_secret", "test_api_secret_stage_32b2_admin!")
    monkeypatch.setattr(settings, "jwt_issuer", "aegis-backend")
    monkeypatch.setattr(settings, "jwt_audience", "aegis-mobile-client")
    monkeypatch.setattr(settings, "google_client_ids", "test-google-client-id")
    monkeypatch.setattr(settings, "beta_registration_open", False)
    monkeypatch.setattr(
        settings, "data_encryption_keys", json.dumps({"k1": k1, "k2": k2})
    )
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    monkeypatch.setattr(
        settings, "blind_index_keys", json.dumps({"h1": h1, "h2": h2})
    )
    monkeypatch.setattr(settings, "active_blind_index_kid", "h1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    reset_encryption_service_cache()

    db_path = tmp_path / "isolated_stage32b2.db"
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_db(eng, backup_dir=tmp_path / "backups")
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    def _override_get_db() -> Generator[Session, None, None]:
        with LocalSession() as s:
            yield s

    app.dependency_overrides[get_db] = _override_get_db
    original_engine = getattr(app.state, "engine", None)
    original_backup = getattr(app.state, "backup_dir", None)
    app.state.engine = eng
    app.state.backup_dir = tmp_path / "backups"

    try:
        yield {
            "db_path": db_path,
            "engine": eng,
            "SessionLocal": LocalSession,
            "tmp_path": tmp_path,
            "k1": k1,
            "k2": k2,
            "h1": h1,
            "h2": h2,
        }
    finally:
        override_google_auth_service(None)
        app.dependency_overrides.clear()
        app.state.engine = original_engine
        if original_backup is not None:
            app.state.backup_dir = original_backup
        elif hasattr(app.state, "backup_dir"):
            delattr(app.state, "backup_dir")
        eng.dispose()
        reset_encryption_service_cache()


# ==============================================================================
# 1. ClinicalAIAuditReview.notes encryption, AAD isolation, and Admin HTTP flow
# ==============================================================================
def test_01_audit_review_notes_encrypted_at_rest_and_aad_isolated(
    enc_32b2_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path: Path = enc_32b2_env["db_path"]
    SessionLocal = enc_32b2_env["SessionLocal"]

    audit_svc = AuditTrailService(storage_dir=tmp_path / "audit_files", enabled=True)
    audit_svc.record_call(
        AuditRecord(
            call_id="call_32b2_a",
            patient_id="pat_rev_A",
            cycle_id="cycle_rev_A",
            stage="primary_pro",
            model_role="pro",
            model_name="gemini-pro",
            raw_response_text='{"ok": true}',
            parsed_json={"ok": True},
            status="SUCCESS",
            created_at_utc="2026-10-18T10:00:00Z",
        )
    )
    audit_svc.record_call(
        AuditRecord(
            call_id="call_32b2_b",
            patient_id="pat_rev_B",
            cycle_id="cycle_rev_B",
            stage="primary_pro",
            model_role="pro",
            model_name="gemini-pro",
            raw_response_text='{"ok": true}',
            parsed_json={"ok": True},
            status="SUCCESS",
            created_at_utc="2026-10-18T10:00:00Z",
        )
    )

    with SessionLocal() as s:
        PatientRepository(s).create(patient_id="pat_rev_A", status="active")
        PatientRepository(s).create(patient_id="pat_rev_B", status="active")
        MedicalCycleRepository(s).create(
            cycle_id="cycle_rev_A", patient_id="pat_rev_A", status="active"
        )
        MedicalCycleRepository(s).create(
            cycle_id="cycle_rev_B", patient_id="pat_rev_B", status="active"
        )
        # Nullable review note stays NULL in SQLite cleanly
        s.add(
            ClinicalAIAuditReview(
                review_id="rev_null_01",
                call_id="call_null_only",
                patient_id="pat_rev_A",
                cycle_id="cycle_rev_A",
                status="NOT_REVIEWED",
                notes=None,
            )
        )
        s.commit()

    app.dependency_overrides[get_audit_trail_service] = lambda: audit_svc
    app.dependency_overrides[require_service_admin_session] = lambda: ServiceAdminSession()
    app.dependency_overrides[require_admin_audit_session] = lambda: ServiceAdminSession()

    canary_note_a = "CANARY_REVIEW_NOTE_A_FERRITIN_FLAG"
    canary_note_a_updated = "CANARY_REVIEW_NOTE_A_UPDATED_VERIFIED"
    canary_note_b = "CANARY_REVIEW_NOTE_B_BRADYCARDIA"

    with TestClient(app) as client:
        r_a = client.post(
            "/api/v1/admin/audit/calls/call_32b2_a/review",
            json={
                "status": "REVIEWED_PASS",
                "reviewer_id": "dr_reviewer_1",
                "notes": canary_note_a,
                "facts_accurate": True,
                "units_correct": True,
            },
        )
        assert r_a.status_code == 200, r_a.text
        assert r_a.json()["notes"] == canary_note_a

        # Update existing review notes -> re-encrypts with new ciphertext
        r_a2 = client.post(
            "/api/v1/admin/audit/calls/call_32b2_a/review",
            json={
                "status": "REVIEWED_PASS",
                "reviewer_id": "dr_reviewer_1",
                "notes": canary_note_a_updated,
            },
        )
        assert r_a2.status_code == 200, r_a2.text
        assert r_a2.json()["notes"] == canary_note_a_updated

        r_b = client.post(
            "/api/v1/admin/audit/calls/call_32b2_b/review",
            json={
                "status": "NEEDS_CLINICAL_REVIEW",
                "reviewer_id": "dr_reviewer_2",
                "notes": canary_note_b,
            },
        )
        assert r_b.status_code == 200, r_b.text

        timeline_a = client.get("/api/v1/admin/audit/patients/pat_rev_A/timeline")
        assert timeline_a.status_code == 200, timeline_a.text
        assert canary_note_a_updated in json.dumps(timeline_a.json())

    # Raw sqlite3 inspection: encrypted JSON envelope strings + zero plaintext leak
    raw_rows = _raw_sqlite_rows(
        db_path,
        "SELECT call_id, notes FROM clinical_ai_audit_reviews ORDER BY call_id ASC",
    )
    by_call = dict(raw_rows)
    assert by_call["call_null_only"] is None

    for cid, forbidden in [
        ("call_32b2_a", canary_note_a_updated),
        ("call_32b2_b", canary_note_b),
    ]:
        stored = by_call[cid]
        assert isinstance(stored, str)
        assert forbidden not in stored
        parsed = json.loads(stored)
        assert parsed[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
        assert parsed["alg"] == ENVELOPE_ALGORITHM
        assert parsed["kid"] == "k1"

    raw_db_bytes = db_path.read_bytes()
    assert canary_note_a.encode("utf-8") not in raw_db_bytes
    assert canary_note_a_updated.encode("utf-8") not in raw_db_bytes
    assert canary_note_b.encode("utf-8") not in raw_db_bytes

    # Cross-patient / cross-record AAD transplantation fails closed
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE clinical_ai_audit_reviews SET notes = ? WHERE call_id = 'call_32b2_b'",
            (by_call["call_32b2_a"],),
        )
        conn.commit()
    finally:
        conn.close()

    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            s.scalar(
                select(ClinicalAIAuditReview).where(
                    ClinicalAIAuditReview.call_id == "call_32b2_b"
                )
            )

    # Wrong key fails closed
    monkeypatch.setattr(
        settings, "data_encryption_keys", json.dumps({"k1": _gen_b64_key()})
    )
    reset_encryption_service_cache()
    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            s.scalar(
                select(ClinicalAIAuditReview).where(
                    ClinicalAIAuditReview.call_id == "call_32b2_a"
                )
            )


# ==============================================================================
# 2. PatientGoogleIdentity.email encryption + Google Sign-In / Beta Whitelist
# ==============================================================================
def test_02_google_identity_email_encrypted_and_auth_whitelist_preserved(
    enc_32b2_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path: Path = enc_32b2_env["db_path"]
    SessionLocal = enc_32b2_env["SessionLocal"]

    email_a = "alice.medical@example.com"
    email_a_new = "alice.updated@example.com"
    email_b = "bob.medical@example.com"

    with SessionLocal() as s:
        bw_a = BetaAccessWhitelist(
            id=f"bw_{uuid.uuid4().hex[:12]}",
            identifier_type="email",
            identifier_value=email_a,
            is_active=True,
            granted_by="admin",
        )
        bw_b = BetaAccessWhitelist(
            id=f"bw_{uuid.uuid4().hex[:12]}",
            identifier_type="google_sub",
            identifier_value="sub_bob_32b2",
            is_active=True,
            granted_by="admin",
        )
        s.add_all([bw_a, bw_b])
        s.commit()

    def _custom_verifier(token: str, _req: Any, _aud: Any) -> Dict[str, Any]:
        if token == "hdr.alice_initial.sig":
            return {
                "iss": "https://accounts.google.com",
                "sub": "sub_alice_32b2",
                "aud": "test-google-client-id",
                "email": email_a,
                "email_verified": True,
                "exp": 9999999999,
                "iat": 1700000000,
            }
        if token == "hdr.alice_updated.sig":
            return {
                "iss": "https://accounts.google.com",
                "sub": "sub_alice_32b2",
                "aud": "test-google-client-id",
                "email": email_a_new,
                "email_verified": True,
                "exp": 9999999999,
                "iat": 1700000001,
            }
        return {
            "iss": "https://accounts.google.com",
            "sub": "sub_bob_32b2",
            "aud": "test-google-client-id",
            "email": email_b,
            "email_verified": True,
            "exp": 9999999999,
            "iat": 1700000000,
        }

    mock_google_svc = GoogleAuthService(
        allowed_client_ids=["test-google-client-id"],
        custom_verifier=_custom_verifier,
    )
    override_google_auth_service(mock_google_svc)

    with TestClient(app) as client:
        res_a = client.post(
            "/api/v1/auth/google",
            json={
                "id_token": "hdr.alice_initial.sig",
                "device_name": "Pixel 9",
                "platform": "android",
            },
        )
        assert res_a.status_code == 200, res_a.text
        pat_a = res_a.json()["patient_id"]

        res_b = client.post(
            "/api/v1/auth/google",
            json={
                "id_token": "hdr.bob.sig",
                "device_name": "Pixel 8",
                "platform": "android",
            },
        )
        assert res_b.status_code == 200, res_b.text
        pat_b = res_b.json()["patient_id"]
        assert pat_a != pat_b

        # Returning login with sub_alice_32b2 maps to exact same patient_id & updates email cleanly
        res_a_ret = client.post(
            "/api/v1/auth/google",
            json={
                "id_token": "hdr.alice_updated.sig",
                "device_name": "Pixel 9",
                "platform": "android",
            },
        )
        assert res_a_ret.status_code == 200, res_a_ret.text
        assert res_a_ret.json()["patient_id"] == pat_a

    # Raw sqlite3 verification: PatientGoogleIdentity.email stores AEAD envelope, zero plaintext email
    raw_identities = _raw_sqlite_rows(
        db_path,
        "SELECT patient_id, google_sub, email FROM patient_google_identities",
    )
    by_pat = {pid: (sub, raw_email) for pid, sub, raw_email in raw_identities}
    for pid, plain_email in [(pat_a, email_a_new), (pat_b, email_b)]:
        _sub, stored_email = by_pat[pid]
        assert isinstance(stored_email, str)
        assert plain_email not in stored_email
        assert email_a not in stored_email
        parsed = json.loads(stored_email)
        assert parsed[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
        assert parsed["alg"] == ENVELOPE_ALGORITHM

    # ORM decrypt restores plaintext email transparently AND preserves beta revocation check
    with SessionLocal() as s:
        ident_a = s.scalar(
            select(PatientGoogleIdentity).where(
                PatientGoogleIdentity.google_sub == "sub_alice_32b2"
            )
        )
        assert ident_a is not None
        assert ident_a.email == email_a_new

        # Add active email whitelist for updated email -> not revoked; then revoke by email -> revoked=True!
        bw_a_new = BetaAccessWhitelist(
            id=f"bw_{uuid.uuid4().hex[:12]}",
            identifier_type="email",
            identifier_value=email_a_new,
            is_active=True,
            granted_by="admin",
        )
        s.add(bw_a_new)
        s.commit()
        assert is_patient_beta_revoked(s, pat_a) is False

        bw_a_new.is_active = False
        bw_a_new.revoked_at = datetime.now(timezone.utc)
        s.commit()
        assert is_patient_beta_revoked(s, pat_a) is True

    # Swapping encrypted email ciphertext between Patient A and Patient B triggers AAD failure
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE patient_google_identities SET email = ? WHERE patient_id = ?",
            (by_pat[pat_a][1], pat_b),
        )
        conn.commit()
    finally:
        conn.close()

    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            s.scalar(
                select(PatientGoogleIdentity).where(
                    PatientGoogleIdentity.patient_id == pat_b
                )
            )

    # Verify BetaAccessWhitelist raw sqlite3 rows contain encrypted email + HMAC blind index (ZERO plaintext email)
    raw_bw = _raw_sqlite_rows(
        db_path,
        "SELECT id, identifier_type, identifier_value, identifier_blind_index FROM beta_access_whitelist WHERE identifier_type = 'email'",
    )
    assert len(raw_bw) == 2
    bw_encrypted_map = {bid: raw_val for bid, _it, raw_val, _bidx in raw_bw}
    for _bid, _it, raw_val, raw_bidx in raw_bw:
        assert email_a not in raw_val
        assert email_a_new not in raw_val
        parsed_bw = json.loads(raw_val)
        assert parsed_bw[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
        assert raw_bidx is not None and raw_bidx.startswith("h1:")

    # Verify Admin whitelist HTTP endpoint + blind index key rotation (h1 -> h2)
    app.dependency_overrides[require_service_admin_session] = lambda: ServiceAdminSession()
    monkeypatch.setattr(settings, "active_blind_index_kid", "h2")
    reset_encryption_service_cache()

    email_rotated = "charlie.rotated@example.com"
    with TestClient(app) as client:
        post_wl = client.post(
            "/api/v1/admin/beta/whitelist",
            json={
                "identifier_type": "email",
                "identifier_value": f"  {email_rotated.upper()}  ",
                "notes": "Cohort h2",
            },
        )
        assert post_wl.status_code == 201, post_wl.text
        assert post_wl.json()["identifier_value"] == email_rotated

        list_wl = client.get("/api/v1/admin/beta/whitelist")
        assert list_wl.status_code == 200, list_wl.text
        returned_vals = {e["identifier_value"] for e in list_wl.json()}
        assert email_a in returned_vals
        assert email_rotated in returned_vals

        # Old h1 whitelist entry (email_a) still matches under active key h2 during Google Sign-In
        def _rot_verifier(token: str, _req: Any, _aud: Any) -> Dict[str, Any]:
            if token == "hdr.rotated.sig":
                return {
                    "iss": "https://accounts.google.com",
                    "sub": "sub_charlie_h2",
                    "aud": "test-google-client-id",
                    "email": email_rotated,
                    "email_verified": True,
                    "exp": 9999999999,
                    "iat": 1700000010,
                }
            return {
                "iss": "https://accounts.google.com",
                "sub": "sub_alice_second_h1",
                "aud": "test-google-client-id",
                "email": email_a,
                "email_verified": True,
                "exp": 9999999999,
                "iat": 1700000010,
            }

        override_google_auth_service(
            GoogleAuthService(
                allowed_client_ids=["test-google-client-id"],
                custom_verifier=_rot_verifier,
            )
        )
        r_old_h1 = client.post(
            "/api/v1/auth/google",
            json={"id_token": "hdr.h1check.sig", "device_name": "DevH1", "platform": "android"},
        )
        assert r_old_h1.status_code == 200, r_old_h1.text

        r_new_h2 = client.post(
            "/api/v1/auth/google",
            json={"id_token": "hdr.rotated.sig", "device_name": "DevH2", "platform": "android"},
        )
        assert r_new_h2.status_code == 200, r_new_h2.text

    charlie_row = _raw_sqlite_rows(
        db_path,
        "SELECT id, identifier_value, identifier_blind_index FROM beta_access_whitelist ORDER BY created_at DESC LIMIT 1",
    )[0]
    assert email_rotated not in charlie_row[1]
    assert charlie_row[2].startswith("h2:")

    # Secret separation check: reusing AES key as blind index key MUST be rejected
    monkeypatch.setattr(
        settings,
        "blind_index_keys",
        json.dumps({"h1": enc_32b2_env["k1"]}),
    )
    monkeypatch.setattr(settings, "active_blind_index_kid", "h1")
    with pytest.raises(EncryptionConfigurationError):
        reset_encryption_service_cache()
        from app.security.encryption import EncryptionService
        EncryptionService.from_settings()
    monkeypatch.setattr(
        settings,
        "blind_index_keys",
        json.dumps({"h1": enc_32b2_env["h1"], "h2": enc_32b2_env["h2"]}),
    )
    reset_encryption_service_cache()

    # Cross-row BetaAccessWhitelist AAD transplant fails closed
    bw_ids = list(bw_encrypted_map.keys())
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE beta_access_whitelist SET identifier_value = ? WHERE id = ?",
            (bw_encrypted_map[bw_ids[0]], bw_ids[1]),
        )
        conn.commit()
    finally:
        conn.close()
    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            s.scalar(select(BetaAccessWhitelist).where(BetaAccessWhitelist.id == bw_ids[1]))


# ==============================================================================
# 3. Migration-window behavior for ClinicalAIAuditReview.notes & Google email
# ==============================================================================
def test_03_text_migration_window_legacy_plaintext_and_fail_closed(
    enc_32b2_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path: Path = enc_32b2_env["db_path"]
    SessionLocal = enc_32b2_env["SessionLocal"]

    with SessionLocal() as s:
        PatientRepository(s).create(patient_id="pat_txt_leg", status="active")
        MedicalCycleRepository(s).create(
            cycle_id="cycle_txt_leg", patient_id="pat_txt_leg", status="active"
        )
        s.commit()

    now_iso = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            INSERT INTO clinical_ai_audit_reviews (
                review_id, call_id, patient_id, cycle_id, sprint_id, stage,
                status, reviewer_id, reviewed_at, notes, created_at, updated_at
            ) VALUES ('rev_leg_1', 'call_leg_1', 'pat_txt_leg', 'cycle_txt_leg', NULL, 'm1',
                      'REVIEWED_PASS', 'doc1', ?, 'LEGACY_AUDIT_NOTE', ?, ?)
            """,
            (now_iso, now_iso, now_iso),
        )
        conn.execute(
            """
            INSERT INTO patient_google_identities (
                id, google_sub, google_issuer, patient_id, email, email_verified,
                created_at, last_authenticated_at
            ) VALUES ('gid_leg_1', 'sub_leg_1', 'https://accounts.google.com',
                      'pat_txt_leg', 'legacy.google@example.com', 1, ?, ?)
            """,
            (now_iso, now_iso),
        )
        conn.commit()
    finally:
        conn.close()

    # Default fail-closed rejects legacy plaintext
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    with SessionLocal() as s:
        with pytest.raises(EncryptionFormatError):
            s.scalar(
                select(ClinicalAIAuditReview).where(
                    ClinicalAIAuditReview.review_id == "rev_leg_1"
                )
            )
        with pytest.raises(EncryptionFormatError):
            s.scalar(
                select(PatientGoogleIdentity).where(
                    PatientGoogleIdentity.id == "gid_leg_1"
                )
            )

    # Controlled migration window reads legacy plaintext & encrypts automatically on metadata update
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", True)
    with SessionLocal() as s:
        rev = s.scalar(
            select(ClinicalAIAuditReview).where(
                ClinicalAIAuditReview.review_id == "rev_leg_1"
            )
        )
        gid = s.scalar(
            select(PatientGoogleIdentity).where(
                PatientGoogleIdentity.id == "gid_leg_1"
            )
        )
        assert rev is not None and rev.notes == "LEGACY_AUDIT_NOTE"
        assert gid is not None and gid.email == "legacy.google@example.com"

        rev.facts_accurate = True
        gid.last_authenticated_at = datetime.now(timezone.utc)
        s.commit()

    raw_note = _raw_sqlite_rows(
        db_path, "SELECT notes FROM clinical_ai_audit_reviews WHERE review_id = 'rev_leg_1'"
    )[0][0]
    raw_email = _raw_sqlite_rows(
        db_path, "SELECT email FROM patient_google_identities WHERE id = 'gid_leg_1'"
    )[0][0]
    assert "LEGACY_AUDIT_NOTE" not in raw_note
    assert json.loads(raw_note)[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
    assert "legacy.google@example.com" not in raw_email
    assert json.loads(raw_email)[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION

    # Keys removed while encrypted text exists -> fails closed cleanly
    monkeypatch.setattr(settings, "data_encryption_keys", "")
    monkeypatch.setattr(settings, "active_encryption_kid", "")
    monkeypatch.setattr(settings, "require_data_encryption", False)
    reset_encryption_service_cache()
    with SessionLocal() as s:
        with pytest.raises(EncryptionConfigurationError):
            s.scalar(
                select(ClinicalAIAuditReview).where(
                    ClinicalAIAuditReview.review_id == "rev_leg_1"
                )
            )
        with pytest.raises(EncryptionConfigurationError):
            s.scalar(
                select(PatientGoogleIdentity).where(
                    PatientGoogleIdentity.id == "gid_leg_1"
                )
            )


# ==============================================================================
# 4. Numeric biometrics, Wellness Daily, Mode 2, historical sorting preserved
# ==============================================================================
@pytest.mark.anyio
async def test_04_vitals_calculations_historical_queries_and_mode2_preserved(
    enc_32b2_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path: Path = enc_32b2_env["db_path"]
    SessionLocal = enc_32b2_env["SessionLocal"]
    monkeypatch.setattr(settings, "enable_mode2_monitoring", False)

    cycle_id = "cycle_vitals_calc_01"
    patient_id = "pat_vitals_calc_01"
    now = datetime.now(timezone.utc).replace(microsecond=0)

    with SessionLocal() as s:
        token = _issue_patient_token(s, patient_id=patient_id, device_id="dev_vitals_1")
        MedicalCycleRepository(s).create(
            cycle_id=cycle_id, patient_id=patient_id, status="active"
        )
        # Seed Pro thresholds so Mode2 evaluates numeric thresholds cleanly
        ModelReportRepository(s).create(
            report_id=f"rep_pro_thr_{cycle_id}",
            cycle_id=cycle_id,
            model="aegis-pro",
            report_type="chief_physician_internal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "vitals_thresholds": {
                    "min_pessimum_bpm": 48,
                    "max_pessimum_bpm": 115,
                    "max_spike_delta_bpm": 25,
                }
            },
            version=1,
            commit=True,
        )

    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        # Ingest live batch + duplicate check + historical item
        t1 = (now - timedelta(hours=3)).isoformat()
        t2 = (now - timedelta(hours=2)).isoformat()
        t3 = (now - timedelta(hours=1)).isoformat()
        hist_t = (now - timedelta(days=5)).isoformat()

        batch_resp = client.post(
            "/api/v1/vitals/batch",
            headers=headers,
            json={
                "cycle_id": cycle_id,
                "measurements": [
                    {
                        "measured_at": t1,
                        "source": "watch_sensor",
                        "pulse": 62,
                        "systolic": 118,
                        "diastolic": 76,
                        "spo2": 98,
                        "raw_metadata": {"sleep_hours": 7.5, "steps": 4500},
                    },
                    {
                        "measured_at": t2,
                        "source": "watch_sensor",
                        "pulse": 84,
                        "systolic": 126,
                        "diastolic": 82,
                        "spo2": 97,
                        "phase": "workout",
                    },
                    # Exact duplicate inside batch -> must deduplicate cleanly
                    {
                        "measured_at": t2,
                        "source": "watch_sensor",
                        "pulse": 84,
                        "systolic": 126,
                        "diastolic": 82,
                        "spo2": 97,
                        "phase": "workout",
                    },
                    {
                        "measured_at": t3,
                        "source": "watch_sensor",
                        "pulse": 70,
                        "systolic": 120,
                        "diastolic": 78,
                        "spo2": 99,
                    },
                    {
                        "measured_at": hist_t,
                        "source": "watch_sensor",
                        "pulse": 140,
                        "is_historical": True,
                    },
                ],
            },
        )
        assert batch_resp.status_code == 201, batch_resp.text
        assert batch_resp.json()["recorded_count"] == 4
        assert batch_resp.json()["deduplicated_count"] == 1

        # Latest live stream excludes historical HR=140 and picks latest live HR=70
        latest = client.get(f"/api/v1/vitals/latest?cycle_id={cycle_id}", headers=headers)
        assert latest.status_code == 200, latest.text
        assert latest.json()["heart_rate"] == "70 bpm"
        assert latest.json()["blood_pressure"] == "120/78 mmHg"
        assert latest.json()["spo2"] == "99%"

    with SessionLocal() as s:
        wellness = WellnessDailyService(db=s)
        live = wellness.gather_genuine_measurements(
            cycle_id=cycle_id,
            start_dt=now - timedelta(hours=6),
            end_dt=now + timedelta(minutes=5),
        )
        assert [m.pulse for m in live] == [62, 84, 70]
        summary = wellness.build_factual_biometrics_summary(live)
        assert summary.heart_rate is not None
        assert summary.heart_rate.min_bpm == 62
        assert summary.heart_rate.max_bpm == 84
        assert summary.blood_pressure is not None
        assert summary.blood_pressure.min_systolic == 118
        assert summary.blood_pressure.max_systolic == 126
        assert summary.sleep is not None and summary.sleep.sleep_hours == 7.5
        assert summary.activity is not None and summary.activity.step_count == 4500

        # Mode 2 threshold trigger persists Mode 2 episode in encrypted ModelReport using deterministic mock gateway
        def _mode2_mock_handler(_req: httpx.Request) -> httpx.Response:
            reply_text = (
                "Зафиксировано учащение пульса до 132 уд/мин. Как вы себя чувствуете?\n\n"
                "[CLINICAL_REPORT]\n"
                '{"status": "ALERT", "symptoms_mentioned": [], "subjective_wellbeing_score": null, '
                '"adherence_to_plan": "UNKNOWN", "red_flags": false, "summary_for_master": "Mode 2 alert"}\n'
                "[/CLINICAL_REPORT]"
            )
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {"parts": [{"text": reply_text}], "role": "model"},
                            "finishReason": "STOP",
                        }
                    ]
                },
            )

        mock_gw = GeminiGateway(
            api_key="test-mode2-mock-key",
            transport=httpx.MockTransport(_mode2_mock_handler),
            max_retries=1,
            sleep_func=lambda _: asyncio.sleep(0),
        )
        from tests.hr03a_test_helpers import seed_athena_two_stage_activation
        seed_athena_two_stage_activation(
            s,
            cycle_id,
            at_time=now - timedelta(minutes=5),
            include_chief_if_missing=True,
            commit=True,
        )
        mode2 = Mode2VitalsMonitoringService(db=s, gateway=mock_gw)
        ev = await mode2.process_measurement(
            cycle_id=cycle_id,
            pulse=132,
            spo2=96,
            source="watch_sensor",
            is_simulated=False,
            measured_at=now,
        )
        assert ev is not None

        # Primary & Weekly services consume exact decrypted vitals seamlessly
        p_svc = PrimaryConsiliumService(db=s, gateway=mock_gw)
        assert "120/78 mmHg" in json.dumps(
            p_svc._load_latest_vitals_stream(cycle_id, ecg_summary="Sinus rhythm")
        )
        w_svc = WeeklyConsiliumService(db=s, gateway=mock_gw)
        weekly_live = w_svc.measurement_repo.list_by_cycle(
            cycle_id=cycle_id, is_historical=False, is_simulated=False, limit=100
        )
        assert [m.pulse for m in weekly_live] == [62, 84, 70]
        r_svc = ReferralDocumentService(db=s, gateway=mock_gw)
        ref_vitals = r_svc.measurement_repo.list_by_cycle(
            cycle_id=cycle_id, is_historical=False, is_simulated=False, limit=50
        )
        assert ref_vitals[-1].systolic == 120 and ref_vitals[-1].diastolic == 78

    # Mode 2 episode & Pro thresholds ModelReports remain AES-GCM encrypted in SQLite
    raw_mode2 = _raw_sqlite_rows(
        db_path,
        "SELECT report_type, content FROM model_reports WHERE cycle_id = ? AND report_type = 'athena_mode2_episode'",
        (cycle_id,),
    )
    assert len(raw_mode2) >= 1
    for _rtype, enc_content in raw_mode2:
        assert json.loads(enc_content)[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION

    # Raw SQLite check on health_measurements: plaintext columns NULL/'', encrypted_payload AEAD envelope
    raw_hm = _raw_sqlite_rows(
        db_path,
        "SELECT pulse, systolic, diastolic, spo2, note, raw_metadata, record_uuid, encrypted_payload FROM health_measurements WHERE cycle_id = ?",
        (cycle_id,),
    )
    assert len(raw_hm) == 4
    for pulse, sys_bp, dia_bp, spo2, note, meta, rec_uuid, enc_json in raw_hm:
        assert pulse is None
        assert sys_bp is None
        assert dia_bp is None
        assert spo2 is None
        assert note == ""
        assert meta in (None, "null")
        assert rec_uuid is not None and len(rec_uuid) >= 32
        parsed_env = json.loads(enc_json)
        assert parsed_env[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
        assert parsed_env["alg"] == ENVELOPE_ALGORITHM


# ==============================================================================
# 5. HealthMeasurement encryption, dedup (w/ & w/o idempotency_key), AAD & legacy
# ==============================================================================
def test_05_health_measurement_encryption_dedup_aad_and_legacy_window(
    enc_32b2_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path: Path = enc_32b2_env["db_path"]
    SessionLocal = enc_32b2_env["SessionLocal"]
    t0 = datetime(2026, 10, 20, 12, 0, tzinfo=timezone.utc)

    with SessionLocal() as s:
        PatientRepository(s).create(patient_id="pat_hm_A", status="active")
        PatientRepository(s).create(patient_id="pat_hm_B", status="active")
        MedicalCycleRepository(s).create(
            cycle_id="cycle_hm_A", patient_id="pat_hm_A", status="active"
        )
        MedicalCycleRepository(s).create(
            cycle_id="cycle_hm_B", patient_id="pat_hm_B", status="active"
        )
        repo = HealthMeasurementRepository(s)

        # 1. Deduplication WITHOUT idempotency_key compares decrypted vitals accurately
        rec_a1, is_new_1 = repo.ingest_single(
            HealthMeasurementCreate(
                cycle_id="cycle_hm_A",
                measured_at=t0,
                source=HealthDataSource.MANUAL_INPUT,
                pulse=71,
                systolic=121,
                diastolic=79,
                spo2=98,
                note="CANARY_HM_NOTE_A",
                raw_metadata={"device": "omron", "extra": "CANARY_HM_META_A"},
            ),
            cycle_id="cycle_hm_A",
        )
        assert is_new_1 is True
        assert rec_a1.pulse == 71 and rec_a1.note == "CANARY_HM_NOTE_A"
        a1_id = rec_a1.id

        rec_a_dup, is_new_dup = repo.ingest_single(
            HealthMeasurementCreate(
                cycle_id="cycle_hm_A",
                measured_at=t0,
                source=HealthDataSource.MANUAL_INPUT,
                pulse=71,
                systolic=121,
                diastolic=79,
                spo2=98,
            ),
            cycle_id="cycle_hm_A",
        )
        assert is_new_dup is False
        assert rec_a_dup.id == rec_a1.id

        # Same timestamp + source, different pulse -> creates a NEW measurement (must not falsely dedup!)
        rec_a_diff, is_new_diff = repo.ingest_single(
            HealthMeasurementCreate(
                cycle_id="cycle_hm_A",
                measured_at=t0,
                source=HealthDataSource.MANUAL_INPUT,
                pulse=79,
                systolic=121,
                diastolic=79,
                spo2=98,
                raw_metadata={"idempotency_key": "idem_hm_1"},
            ),
            cycle_id="cycle_hm_A",
        )
        assert is_new_diff is True and rec_a_diff.id != rec_a1.id

        # Idempotency conflict check reads decrypted raw_metadata + vitals
        with pytest.raises(IdempotencyKeyConflictError):
            repo.ingest_single(
                HealthMeasurementCreate(
                    cycle_id="cycle_hm_A",
                    measured_at=t0,
                    source=HealthDataSource.MANUAL_INPUT,
                    pulse=99,
                    systolic=121,
                    diastolic=79,
                    spo2=98,
                    raw_metadata={"idempotency_key": "idem_hm_1"},
                ),
                cycle_id="cycle_hm_A",
            )

        rec_b1 = repo.create(
            cycle_id="cycle_hm_B",
            measured_at=t0,
            source="watch_sensor",
            pulse=58,
            systolic=112,
            diastolic=70,
            spo2=99,
            note="CANARY_HM_NOTE_B",
        )
        b_id = rec_b1.id

    raw_bytes = db_path.read_bytes()
    assert b"CANARY_HM_NOTE_A" not in raw_bytes
    assert b"CANARY_HM_META_A" not in raw_bytes
    assert b"CANARY_HM_NOTE_B" not in raw_bytes

    # Cross-patient AAD transplant fails closed
    row_a = _raw_sqlite_rows(
        db_path, "SELECT encrypted_payload FROM health_measurements WHERE id = ?", (a1_id,)
    )[0][0]
    row_b_orig = _raw_sqlite_rows(
        db_path, "SELECT encrypted_payload FROM health_measurements WHERE id = ?", (b_id,)
    )[0][0]

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE health_measurements SET encrypted_payload = ? WHERE id = ?",
            (row_a, b_id),
        )
        conn.commit()
    finally:
        conn.close()

    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            s.scalar(select(HealthMeasurement).where(HealthMeasurement.id == b_id))

    # Restore valid payload, then test tampered ciphertext & missing keys & legacy plaintext migration window
    env_tampered = json.loads(row_b_orig)
    ct_arr = bytearray(base64.b64decode(env_tampered["ct"]))
    ct_arr[0] ^= 0xFF
    env_tampered["ct"] = base64.b64encode(bytes(ct_arr)).decode("ascii")

    now_iso = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE health_measurements SET encrypted_payload = ? WHERE id = ?",
            (json.dumps(env_tampered), b_id),
        )
        conn.execute(
            """
            INSERT INTO health_measurements (
                cycle_id, pulse, systolic, diastolic, spo2, source,
                is_simulated, is_historical, measured_at, ingested_at, phase, note, raw_metadata,
                record_uuid, encrypted_payload
            ) VALUES ('cycle_hm_A', 67, 117, 75, 98, 'manual_input', 0, 0, ?, ?, 'standby', 'LEGACY_HM_NOTE', NULL, NULL, NULL)
            """,
            (now_iso, now_iso),
        )
        conn.commit()
    finally:
        conn.close()

    with SessionLocal() as s:
        # Tampered ciphertext always fails even if legacy allowed
        monkeypatch.setattr(settings, "allow_plaintext_legacy_read", True)
        with pytest.raises(EncryptionDecryptionError):
            s.scalar(select(HealthMeasurement).where(HealthMeasurement.id == b_id))

    # Legacy row with encrypted_payload IS NULL rejected when allow_plaintext_legacy_read=False
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    with SessionLocal() as s:
        with pytest.raises(EncryptionFormatError):
            HealthMeasurementRepository(s).list_by_cycle("cycle_hm_A")

    # With allow_plaintext_legacy_read=True, reads legacy plaintext & encrypts on metadata update
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", True)
    # Remove tampered row b_id interference cleanly by listing cycle_hm_A only
    with SessionLocal() as s:
        items_a = HealthMeasurementRepository(s).list_by_cycle("cycle_hm_A")
        leg = [m for m in items_a if m.note == "LEGACY_HM_NOTE"][0]
        assert leg.pulse == 67 and leg.systolic == 117
        leg_id = leg.id
        leg.phase = "migrated_phase"
        s.commit()

    upgraded = _raw_sqlite_rows(
        db_path,
        "SELECT pulse, note, record_uuid, encrypted_payload FROM health_measurements WHERE id = ?",
        (leg_id,),
    )[0]
    assert upgraded[0] is None
    assert upgraded[1] == ""
    assert upgraded[2] is not None
    assert json.loads(upgraded[3])[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION


# ==============================================================================
# 6. NO LIVE AI API guard fails closed on unmocked GeminiGateway attempts
# ==============================================================================
@pytest.mark.anyio
async def test_06_no_live_ai_api_guard_blocks_unmocked_gemini_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "gemini_api_key", "AIzaSyFakeRealLookingKeyForTest")
    unmocked_gateway = GeminiGateway()
    with pytest.raises(RuntimeError, match="Forbidden live external HTTP/AI API request"):
        await unmocked_gateway.generate_raw_text(prompt="Do not hit Google servers")
