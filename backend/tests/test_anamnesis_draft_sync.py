import logging
from datetime import datetime, timezone
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.anamnesis_draft import AnamnesisDraft
from app.models.base import Base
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
from app.security.tokens import (
    SCOPE_CYCLE_READ,
    create_access_token,
    verify_access_token,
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
