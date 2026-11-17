import base64
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db, init_db
from app.main import app
from app.models.anamnesis_draft import AnamnesisDraft
from app.models.base import Base
from app.models.beta_whitelist import BetaAccessWhitelist
from app.models.device import Device
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.pairing_repository import PairingRepository
from app.repositories.patient_repository import PatientRepository
from app.routers.client_cascade import get_gemini_gateway
from app.schemas.consilium import (
    AnamnesisModelOutput,
    AnamnesisOrganFact,
    AnamnesisSystemLogicMap,
    AnamnesisTrainingSandbox,
    AnamnesisUserView,
)
from app.security.encryption import (
    ENVELOPE_ALGORITHM,
    ENVELOPE_MARKER_KEY,
    ENVELOPE_VERSION,
)
from app.security.orm_encryption import reset_encryption_service_cache
from app.security.tokens import (
    SCOPE_CYCLE_READ,
    create_access_token,
    verify_access_token,
)
from app.services.gemini_gateway import GeminiGatewayError
from app.services.google_auth_service import (
    GoogleAuthService,
    override_google_auth_service,
)


class _NoCallGateway:
    flash_model = "gemini-3.8-flash"

    def __init__(self) -> None:
        self.calls = 0

    async def generate_structured(self, **_kwargs):
        self.calls += 1
        fact = AnamnesisOrganFact(data="OK", internal_comment="Internal")
        return AnamnesisModelOutput(
            user_view=AnamnesisUserView(summary="Summary"),
            system_logic=AnamnesisSystemLogicMap(
                cvs=fact,
                gi_tract=fact,
                kidneys=fact,
                endocrine=fact,
                immune=fact,
                nervous=fact,
                respiratory=fact,
                musculoskeletal=fact,
            ),
            training_sandbox=AnamnesisTrainingSandbox(
                raw_diagnostic_hypothesis="Hyp",
                data_gap_analysis="Gap",
                error_probability="Low",
            ),
        )


@pytest.fixture(scope="function")
def draft_env(tmp_path):
    original_jwt_secret = settings.jwt_secret
    original_pairing_secret = settings.pairing_secret
    settings.jwt_secret = "test_jwt_signing_secret_at_least_16_chars_long!"
    settings.pairing_secret = "test_pairing_secret_deterministic_12345!"

    db_file = tmp_path / "test_anamnesis_drafts.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    def _override_get_db():
        with LocalSession() as s:
            yield s

    fake_gw = _NoCallGateway()
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: fake_gw
    original_engine = getattr(app.state, "engine", None)
    original_backup = getattr(app.state, "backup_dir", None)
    app.state.engine = eng
    app.state.backup_dir = tmp_path / "backups"

    db_sess = None
    try:
        with TestClient(app) as tc:
            db_sess = LocalSession()
            yield tc, db_sess, fake_gw
    finally:
        app.dependency_overrides.clear()
        app.state.engine = original_engine
        if original_backup is not None:
            app.state.backup_dir = original_backup
        elif hasattr(app.state, "backup_dir"):
            delattr(app.state, "backup_dir")
        if db_sess is not None:
            db_sess.close()
        eng.dispose()
        settings.jwt_secret = original_jwt_secret
        settings.pairing_secret = original_pairing_secret


def _pair_headers(
    client: TestClient, db: Session, *, patient_id: str, device_id: str, code: str
) -> dict[str, str]:
    PatientRepository(db).create(patient_id=patient_id, status="active")
    PairingRepository(db).create_code(patient_id=patient_id, raw_code_override=code)
    db.commit()
    resp = client.post(
        "/api/v1/auth/pair",
        json={
            "pairing_code": code,
            "device_name": "Draft Test Device",
            "platform": "android",
            "device_id": device_id,
        },
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def _full_valid_m1_answers() -> dict:
    return {
        "age_confirmation": "Confirmed",
        "gender": "Male",
        "age": 34,
        "height": 180,
        "weight": 78,
        "weight_change_status": "Stable",
        "nicotine_status": "Never",
        "alcohol_status": "No",
        "spec_factors": "None",
        "sleep_quality": "Good",
        "diet_types": "Balanced",
        "diet_habits": "Regular",
        "gi_signals": "None",
        "work_type": "Sedentary",
        "sport_level": "Light",
        "chronic_diseases": "No",
        "recent_illness": "No",
        "critical_infections": "No chronic infections (Negative)",
        "heredity_risks": "No",
        "medications": "No",
    }


def test_draft_requires_auth_and_scopes(draft_env) -> None:
    client, db_sess, _gw = draft_env

    unauth = client.get("/api/v1/client/anamnesis/draft")
    assert unauth.status_code == 401

    PatientRepository(db_sess).create(patient_id="pat_scope_only", status="active")
    PairingRepository(db_sess).create_code(
        patient_id="pat_scope_only", raw_code_override="909090"
    )
    db_sess.commit()
    pair_resp = client.post(
        "/api/v1/auth/pair",
        json={
            "pairing_code": "909090",
            "device_name": "Scope Device",
            "platform": "android",
            "device_id": "dev_scope_only",
        },
    )
    assert pair_resp.status_code == 200
    fam_id = verify_access_token(pair_resp.json()["access_token"]).family_id

    issued = create_access_token(
        patient_id="pat_scope_only",
        device_id="dev_scope_only",
        scope=SCOPE_CYCLE_READ,
        family_id=fam_id,
    )
    put_denied = client.put(
        "/api/v1/client/anamnesis/draft",
        headers={"Authorization": f"Bearer {issued.access_token}"},
        json={
            "answers": {"age_confirmation": "Confirmed"},
            "last_completed_card": 0,
            "client_sequence": 1,
        },
    )
    assert put_denied.status_code == 403


def test_draft_progressive_save_isolation_and_no_ai_or_cycle(draft_env, caplog) -> None:
    client, db_sess, fake_gw = draft_env
    caplog.set_level(logging.INFO, logger="aegis.anamnesis_draft")

    headers_a = _pair_headers(
        client, db_sess, patient_id="pat_draft_A", device_id="dev_A", code="111222"
    )
    headers_b = _pair_headers(
        client, db_sess, patient_id="pat_draft_B", device_id="dev_B", code="333444"
    )

    get_empty = client.get("/api/v1/client/anamnesis/draft", headers=headers_a)
    assert get_empty.status_code == 200
    assert get_empty.headers.get("cache-control") == "no-store"
    assert get_empty.json()["exists"] is False

    secret_note = "SecretPersonalSymptomText12345"
    put1 = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "gender": "Female",
                "age": 29,
                "nicotine_status": "Active",
                "nicotine_products": ["E-cigarettes / vape"],
                "nicotine_product_tenure": {"E-cigarettes / vape": "1–3 years"},
                "user_text_alcohol": secret_note,
            },
            "last_completed_card": 3,
            "client_sequence": 1,
        },
    )
    assert put1.status_code == 200
    assert put1.headers.get("cache-control") == "no-store"
    body1 = put1.json()
    assert body1["exists"] is True
    assert body1["draft_version"] == 1
    assert body1["last_completed_card"] == 3
    assert body1["is_finalized"] is False

    # Zero AI calls, zero cycles, zero clinical reports created
    assert fake_gw.calls == 0
    assert db_sess.query(MedicalCycle).count() == 0
    assert db_sess.query(ModelReport).count() == 0

    # Patient B isolation
    get_b = client.get("/api/v1/client/anamnesis/draft", headers=headers_b)
    assert get_b.status_code == 200
    assert get_b.json()["exists"] is False

    # Identical retry is idempotent (preserves draft_version == 1 and single row)
    retry = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": body1["answers"],
            "last_completed_card": 3,
            "client_sequence": 1,
            "payload_hash": body1["payload_hash"],
            "expected_version": 1,
        },
    )
    assert retry.status_code == 200
    assert retry.json()["draft_version"] == 1
    assert db_sess.query(AnamnesisDraft).count() == 1

    # Re-edit Card 3 to Never removes dropped sub-branch fields
    put2 = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "gender": "Female",
                "age": 29,
                "nicotine_status": "Never",
            },
            "last_completed_card": 3,
            "client_sequence": 2,
            "expected_version": 1,
        },
    )
    assert put2.status_code == 200
    body2 = put2.json()
    assert body2["draft_version"] == 2
    assert "nicotine_products" not in body2["answers"]
    assert "nicotine_product_tenure" not in body2["answers"]

    # Stale out-of-order request (client_sequence=1 < 2) must not overwrite draft_version 2
    stale = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "gender": "Female",
                "age": 29,
                "nicotine_status": "Active",
            },
            "last_completed_card": 3,
            "client_sequence": 1,
        },
    )
    assert stale.status_code == 200
    stale_json = stale.json()
    assert stale_json["applied"] is False
    assert stale_json["stale_ignored"] is True
    assert stale_json["draft_version"] == 2
    assert stale_json["answers"]["nicotine_status"] == "Never"

    # Optimistic version conflict returns 409 Conflict with server snapshot
    conflict = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "gender": "Female",
                "age": 31,
            },
            "last_completed_card": 1,
            "client_sequence": 3,
            "expected_version": 1,
        },
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["reason"] == "version_conflict"
    assert conflict.json()["detail"]["server_draft_version"] == 2

    # Logging hygiene
    log_output = "\n".join(r.getMessage() for r in caplog.records)
    assert secret_note not in log_output
    assert "Bearer" not in log_output


def test_draft_rejects_injected_keys_and_oversized_payload(draft_env) -> None:
    client, db_sess, _gw = draft_env
    headers = _pair_headers(
        client, db_sess, patient_id="pat_draft_val", device_id="dev_val", code="555666"
    )

    bad_patient_id = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "patient_id": "other_patient",
            "answers": {"age_confirmation": "Confirmed"},
            "last_completed_card": 0,
            "client_sequence": 1,
        },
    )
    assert bad_patient_id.status_code == 422

    bad_ai_injection = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "pro_general_shelf": "Injected diagnosis",
            },
            "last_completed_card": 0,
            "client_sequence": 1,
        },
    )
    assert bad_ai_injection.status_code == 422

    oversized_map = {f"Condition_{i}": {"diagnosis": "X" * 900} for i in range(90)}
    oversized = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "chronic_condition_details": oversized_map,
            },
            "last_completed_card": 12,
            "client_sequence": 1,
        },
    )
    assert oversized.status_code == 422


def test_late_background_draft_blocked_after_m1_finalized(draft_env) -> None:
    client, db_sess, fake_gw = draft_env
    headers = _pair_headers(
        client, db_sess, patient_id="pat_m1_lock", device_id="dev_m1", code="777888"
    )

    put_draft = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "answers": {"age_confirmation": "Confirmed", "age": 34},
            "last_completed_card": 1,
            "client_sequence": 2,
        },
    )
    assert put_draft.status_code == 200

    m1_resp = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": _full_valid_m1_answers()},
    )
    assert m1_resp.status_code == 200
    assert fake_gw.calls == 1

    late_put = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "answers": {"age_confirmation": "Confirmed", "age": 99},
            "last_completed_card": 1,
            "client_sequence": 99,
        },
    )
    assert late_put.status_code == 409
    assert late_put.json()["detail"]["reason"] == "already_finalized"

    raw_reports = (
        db_sess.query(ModelReport)
        .filter(ModelReport.report_type == "raw_user_anamnesis")
        .all()
    )
    assert len(raw_reports) == 1
    assert raw_reports[0].content["answers"]["age"] == 34


def test_encrypted_google_signin_to_anamnesis_draft_and_m1_idempotency_and_user_isolation(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    End-to-end technical readiness verification under active Stage 3.2B-3.2C encryption:
    - Closed beta Google Sign-In via encrypted BetaAccessWhitelist + HMAC blind index;
    - Progressive draft save & restore (Cards 0..16) with zero AI/cycle side-effects;
    - M1 failure (503) preserves unfinalized draft and creates zero partial reports;
    - M1 success finalizes draft & encrypts raw_user_anamnesis + preparatory_anamnesis_m1;
    - Repeated identical M1 FINISH is idempotent (0 extra AI calls, draft_version unchanged);
    - Second Google User B sees zero drafts / zero cycles from User A;
    - Raw SQLite bytes contain zero plaintext canaries (AEAD envelopes verified).
    """

    class _FailFirstThenSuccessGateway:
        flash_model = "gemini-3.8-flash"

        def __init__(self) -> None:
            self.fail_next = True
            self.calls = 0

        async def generate_structured(self, **_kwargs):
            if self.fail_next:
                self.fail_next = False
                raise GeminiGatewayError("Simulated transient M1 upstream error")
            self.calls += 1
            fact = AnamnesisOrganFact(
                data="CANARY_M1_ORGAN_SYNTHESIS",
                internal_comment="CANARY_M1_INTERNAL_NOTE",
            )
            return AnamnesisModelOutput(
                user_view=AnamnesisUserView(summary="CANARY_M1_SUMMARY_TEXT"),
                system_logic=AnamnesisSystemLogicMap(
                    cvs=fact,
                    gi_tract=fact,
                    kidneys=fact,
                    endocrine=fact,
                    immune=fact,
                    nervous=fact,
                    respiratory=fact,
                    musculoskeletal=fact,
                ),
                training_sandbox=AnamnesisTrainingSandbox(
                    raw_diagnostic_hypothesis="CANARY_M1_HYPOTHESIS",
                    data_gap_analysis="CANARY_M1_DATA_GAP",
                    error_probability="Low",
                ),
            )

    k1 = base64.b64encode(os.urandom(32)).decode("ascii")
    h1 = base64.b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setattr(
        settings, "jwt_secret", "test_jwt_signing_secret_readiness_e2e_123456!"
    )
    monkeypatch.setattr(
        settings, "pairing_secret", "test_pairing_secret_readiness_e2e_123456!"
    )
    monkeypatch.setattr(settings, "google_client_ids", "readiness-google-client-id")
    monkeypatch.setattr(settings, "beta_registration_open", False)
    monkeypatch.setattr(settings, "data_encryption_keys", json.dumps({"k1": k1}))
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    monkeypatch.setattr(settings, "blind_index_keys", json.dumps({"h1": h1}))
    monkeypatch.setattr(settings, "active_blind_index_kid", "h1")
    reset_encryption_service_cache()

    db_file = tmp_path / "encrypted_readiness_e2e.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_db(eng, backup_dir=tmp_path / "backups")
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    def _override_get_db():
        with LocalSession() as s:
            yield s

    canary_email_a = "canary.patient.a@example.com"
    canary_email_b = "canary.patient.b@example.com"
    canary_med_note = "CANARY_SECRET_MED_NOTE_USER_A_12345"

    with LocalSession() as s:
        s.add_all([
            BetaAccessWhitelist(
                id="bw_readiness_a",
                identifier_type="email",
                identifier_value=canary_email_a,
                is_active=True,
                granted_by="admin",
            ),
            BetaAccessWhitelist(
                id="bw_readiness_b",
                identifier_type="google_sub",
                identifier_value="sub_readiness_user_b",
                is_active=True,
                granted_by="admin",
            ),
        ])
        s.commit()

    def _verifier(token: str, _req, _aud):
        if token == "hdr.id_tok_user_a.sig":
            return {
                "iss": "https://accounts.google.com",
                "sub": "sub_readiness_user_a",
                "aud": "readiness-google-client-id",
                "email": canary_email_a,
                "email_verified": True,
                "exp": 9999999999,
                "iat": 1700000000,
            }
        return {
            "iss": "https://accounts.google.com",
            "sub": "sub_readiness_user_b",
            "aud": "readiness-google-client-id",
            "email": canary_email_b,
            "email_verified": True,
            "exp": 9999999999,
            "iat": 1700000000,
        }

    gw = _FailFirstThenSuccessGateway()
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gw
    override_google_auth_service(
        GoogleAuthService(
            allowed_client_ids=["readiness-google-client-id"],
            custom_verifier=_verifier,
        )
    )
    original_engine = getattr(app.state, "engine", None)
    original_backup = getattr(app.state, "backup_dir", None)
    app.state.engine = eng
    app.state.backup_dir = tmp_path / "backups"

    try:
        with TestClient(app) as client:
            # 1. Google User A signs in under closed beta (encrypted whitelist + blind index)
            auth_a = client.post(
                "/api/v1/auth/google",
                json={
                    "id_token": "hdr.id_tok_user_a.sig",
                    "device_name": "Pixel 9 Readiness",
                    "device_id": "dev_readiness_a",
                    "platform": "android",
                },
            )
            assert auth_a.status_code == 200, auth_a.text
            pat_a = auth_a.json()["patient_id"]
            headers_a = {"Authorization": f"Bearer {auth_a.json()['access_token']}"}

            # 2. Progressive draft saves (Card 0 -> Card 1 -> Card 16)
            put_0 = client.put(
                "/api/v1/client/anamnesis/draft",
                headers=headers_a,
                json={
                    "answers": {
                        "age_confirmation": "Confirmed",
                        "anamnesis_last_page": 1,
                    },
                    "last_completed_card": 0,
                    "client_sequence": 1,
                },
            )
            assert put_0.status_code == 200, put_0.text

            put_15 = client.put(
                "/api/v1/client/anamnesis/draft",
                headers=headers_a,
                json={
                    "answers": {
                        "age_confirmation": "Confirmed",
                        "anamnesis_last_page": 16,
                        "gender": "Male",
                        "age": 34,
                        "user_text_medications": canary_med_note,
                    },
                    "last_completed_card": 15,
                    "client_sequence": 2,
                    "expected_version": 1,
                },
            )
            assert put_15.status_code == 200, put_15.text
            assert put_15.json()["draft_version"] == 2
            assert gw.calls == 0

            # GET /draft restores exact card & answers without AI calls
            restored = client.get("/api/v1/client/anamnesis/draft", headers=headers_a)
            assert restored.status_code == 200, restored.text
            assert restored.json()["exists"] is True
            assert restored.json()["last_completed_card"] == 15
            assert restored.json()["answers"]["anamnesis_last_page"] == 16
            assert restored.json()["answers"]["user_text_medications"] == canary_med_note

            # 3. M1 failure (503) leaves draft unfinalized and creates no M1 report
            full_answers = _full_valid_m1_answers()
            full_answers["user_text_medications"] = canary_med_note
            m1_fail = client.post(
                "/api/v1/client/cascade/intake/anamnesis",
                headers=headers_a,
                json={"answers": full_answers},
            )
            assert m1_fail.status_code == 503
            draft_after_fail = client.get("/api/v1/client/anamnesis/draft", headers=headers_a)
            assert draft_after_fail.json()["is_finalized"] is False

            # 4. Retry FINISH -> M1 succeeds, cycle provisioned, draft finalized
            m1_ok = client.post(
                "/api/v1/client/cascade/intake/anamnesis",
                headers=headers_a,
                json={"answers": full_answers},
            )
            assert m1_ok.status_code == 200, m1_ok.text
            cycle_a = m1_ok.json()["cycle_id"]
            assert m1_ok.json()["intake_version"] == 1
            assert gw.calls == 1

            status_a = client.get("/api/v1/client/cascade/status", headers=headers_a)
            assert status_a.status_code == 200
            assert status_a.json()["has_active_cycle"] is True
            assert status_a.json()["has_preparatory_anamnesis"] is True
            assert status_a.json()["has_preparatory_ecg"] is False

            draft_after_ok = client.get("/api/v1/client/anamnesis/draft", headers=headers_a)
            assert draft_after_ok.json()["is_finalized"] is True
            finalized_draft_ver = draft_after_ok.json()["draft_version"]

            # 5. Repeated identical FINISH is idempotent (0 extra AI calls, draft_version stable)
            m1_repeat = client.post(
                "/api/v1/client/cascade/intake/anamnesis",
                headers=headers_a,
                json={"answers": full_answers},
            )
            assert m1_repeat.status_code == 200, m1_repeat.text
            assert m1_repeat.json()["cycle_id"] == cycle_a
            assert m1_repeat.json()["intake_version"] == 1
            assert gw.calls == 1
            draft_after_repeat = client.get("/api/v1/client/anamnesis/draft", headers=headers_a)
            assert draft_after_repeat.json()["draft_version"] == finalized_draft_ver

            # 6. Google User B signs in -> strict isolation (no drafts, no active cycle)
            auth_b = client.post(
                "/api/v1/auth/google",
                json={
                    "id_token": "hdr.id_tok_user_b.sig",
                    "device_name": "Pixel 8 Readiness",
                    "device_id": "dev_readiness_b",
                    "platform": "android",
                },
            )
            assert auth_b.status_code == 200, auth_b.text
            assert auth_b.json()["patient_id"] != pat_a
            headers_b = {"Authorization": f"Bearer {auth_b.json()['access_token']}"}

            draft_b = client.get("/api/v1/client/anamnesis/draft", headers=headers_b)
            assert draft_b.status_code == 200
            assert draft_b.json()["exists"] is False

            status_b = client.get("/api/v1/client/cascade/status", headers=headers_b)
            assert status_b.status_code == 200
            assert status_b.json()["has_active_cycle"] is False
            assert status_b.json()["has_preparatory_anamnesis"] is False

        # 7. Raw SQLite verification: zero plaintext leak & AEAD envelopes present
        raw_bytes = db_file.read_bytes()
        for canary in [
            canary_email_a,
            canary_email_b,
            canary_med_note,
            "CANARY_M1_SUMMARY_TEXT",
            "CANARY_M1_HYPOTHESIS",
        ]:
            assert canary.encode("utf-8") not in raw_bytes

        conn = sqlite3.connect(str(db_file))
        try:
            draft_raw = conn.execute("SELECT draft_data FROM anamnesis_drafts").fetchall()
            assert len(draft_raw) == 1
            parsed_draft = json.loads(draft_raw[0][0])
            assert parsed_draft[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
            assert parsed_draft["alg"] == ENVELOPE_ALGORITHM

            rep_raw = conn.execute("SELECT report_type, content FROM model_reports").fetchall()
            assert len(rep_raw) == 2
            for _rt, raw_content in rep_raw:
                parsed_rep = json.loads(raw_content)
                assert parsed_rep[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
                assert parsed_rep["alg"] == ENVELOPE_ALGORITHM
        finally:
            conn.close()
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
