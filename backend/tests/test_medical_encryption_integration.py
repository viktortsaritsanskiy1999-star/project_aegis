from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db, init_db
from app.main import app
from app.models.anamnesis_draft import AnamnesisDraft
from app.models.base import Base
from app.models.device import Device
from app.models.device_refresh_token import DeviceRefreshToken
from app.models.model_report import ModelReport
from app.schemas.privacy import PrivacyLevel
from app.models.patient import Patient
from app.repositories.anamnesis_draft_repository import AnamnesisDraftRepository
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.pairing_repository import PairingRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_cascade import get_gemini_gateway as client_get_gemini_gateway
from app.schemas.consilium import (
    SYSTEM_KEYS,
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
    EncryptionConfigurationError,
    EncryptionDecryptionError,
    EncryptionFormatError,
    is_encrypted_envelope,
)
from app.security.orm_encryption import (
    is_non_medical_operational_report_type,
    reset_encryption_service_cache,
)
from app.security.tokens import (
    SCOPE_CASCADE_INTAKE,
    SCOPE_CASCADE_RUN,
    SCOPE_CYCLE_READ,
    SCOPE_REPORTS_READ,
    SCOPE_VITALS_READ,
    SCOPE_VITALS_WRITE,
    create_access_token,
)
from app.services.athena_chat_service import AthenaChatService
from app.services.athena_daily_journal_service import AthenaDailyJournalService
from app.services.clinical_automation_service import (
    AutomationJobType,
    ClinicalAutomationService,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.historical_context_service import HistoricalContextService
from app.services.lab_revision_consilium_service import LabRevisionConsiliumService
from app.services.lab_scheduling_service import (
    LAB_DOCUMENT_REPORT_TYPE,
    LabSchedulingService,
)
from app.services.primary_consilium_service import (
    CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
    PrimaryConsiliumService,
)
from app.services.weekly_consilium_service import WeeklyConsiliumService
from tests.test_client_lab_intake import (
    _create_dummy_jpeg_bytes,
    _sample_vision_ocr_output,
)
from tests.test_primary_consilium import (
    _build_consilium_mock_gateway,
    _gemini_envelope,
    _sample_anamnesis_output,
    _sample_flash_output,
    _sample_pro_output,
    _sample_system_agent_output,
)


def _gen_b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _full_valid_m1_answers(extra_allergy_note: str = "Peanuts and penicillin allergy") -> Dict[str, Any]:
    return {
        "age_confirmation": "Confirmed",
        "gender": "Male",
        "age": 34,
        "height": 180,
        "weight": 78,
        "weight_change_status": "Stable",
        "nicotine_status": "Never",
        "alcohol_status": "No",
        "spec_factors": extra_allergy_note,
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


class _RecordingM1Gateway:
    flash_model = "gemini-3.8-flash"

    def __init__(self, canary_hypothesis: str = "CANARY_M1_HYPOTHESIS_SECRET") -> None:
        self.calls: List[Dict[str, Any]] = []
        self.canary_hypothesis = canary_hypothesis

    async def generate_structured(self, **kwargs: Any) -> AnamnesisModelOutput:
        self.calls.append(dict(kwargs))
        fact = AnamnesisOrganFact(
            data="CANARY_ORGAN_FACTS_PLAINTEXT",
            internal_comment="CANARY_M1_INTERNAL_NOTE",
        )
        return AnamnesisModelOutput(
            user_view=AnamnesisUserView(summary="Anamnesis completed cleanly."),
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
                raw_diagnostic_hypothesis=self.canary_hypothesis,
                data_gap_analysis="CANARY_DATA_GAP_ANALYSIS",
                error_probability="Low",
            ),
        )


def _raw_sqlite_rows(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> List[tuple[Any, ...]]:
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _issue_patient_token(
    session: Session,
    *,
    patient_id: str,
    device_id: str,
    scope: str = (
        f"{SCOPE_CYCLE_READ} {SCOPE_REPORTS_READ} {SCOPE_CASCADE_INTAKE} "
        f"{SCOPE_CASCADE_RUN} {SCOPE_VITALS_READ} {SCOPE_VITALS_WRITE}"
    ),
) -> str:
    now = datetime.now(timezone.utc)
    if PatientRepository(session).get(patient_id) is None:
        PatientRepository(session).create(patient_id=patient_id, status="active")
    if session.query(Device).filter(Device.device_id == device_id).first() is None:
        session.add(
            Device(
                device_id=device_id,
                patient_id=patient_id,
                device_name="Encryption Test Phone",
                platform="android",
                created_at=now,
            )
        )
    family_id = f"fam_{uuid.uuid4().hex[:10]}"
    session.add(
        DeviceRefreshToken(
            token_id=f"tok_{uuid.uuid4().hex[:12]}",
            device_id=device_id,
            token_hash=hashlib.sha256(uuid.uuid4().bytes).hexdigest(),
            family_id=family_id,
            created_at=now,
            expires_at=now + timedelta(days=30),
        )
    )
    session.commit()
    return create_access_token(
        patient_id=patient_id,
        device_id=device_id,
        family_id=family_id,
        scope=scope,
        secret=settings.jwt_secret,
    ).access_token


@pytest.fixture
def isolated_enc_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    k1 = _gen_b64_key()
    k2 = _gen_b64_key()
    monkeypatch.setattr(
        settings, "jwt_secret", "test_jwt_signing_secret_encryption_stage_32b1!"
    )
    monkeypatch.setattr(
        settings, "pairing_secret", "test_pairing_secret_encryption_stage_32b1!"
    )
    monkeypatch.setattr(settings, "api_secret", "test_api_secret_stage_32b1")
    monkeypatch.setattr(settings, "jwt_issuer", "aegis-backend")
    monkeypatch.setattr(settings, "jwt_audience", "aegis-mobile-client")
    monkeypatch.setattr(
        settings, "data_encryption_keys", json.dumps({"k1": k1, "k2": k2})
    )
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    reset_encryption_service_cache()

    db_path = tmp_path / "isolated_encrypted.db"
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
            "k1": k1,
            "k2": k2,
        }
    finally:
        app.dependency_overrides.clear()
        app.state.engine = original_engine
        if original_backup is not None:
            app.state.backup_dir = original_backup
        elif hasattr(app.state, "backup_dir"):
            delattr(app.state, "backup_dir")
        eng.dispose()
        reset_encryption_service_cache()


# ==============================================================================
# 1. AnamnesisDraft create / GET / PUT / edit / reload round-trip
# ==============================================================================
def test_01_anamnesis_draft_roundtrip_encrypted_at_rest(isolated_enc_env) -> None:
    db_path: Path = isolated_enc_env["db_path"]
    SessionLocal = isolated_enc_env["SessionLocal"]

    with SessionLocal() as s:
        token = _issue_patient_token(
            s, patient_id="pat_draft_enc", device_id="dev_draft_1"
        )
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app) as client:
        put_1 = client.put(
            "/api/v1/client/anamnesis/draft",
            headers=headers,
            json={
                "answers": {
                    "age_confirmation": "Confirmed",
                    "age": 34,
                    "spec_factors": "CANARY_DRAFT_PEANUT_ALLERGY",
                },
                "last_completed_card": 3,
                "client_sequence": 1,
            },
        )
        assert put_1.status_code == 200, put_1.text
        assert put_1.json()["answers"]["spec_factors"] == "CANARY_DRAFT_PEANUT_ALLERGY"

        get_1 = client.get("/api/v1/client/anamnesis/draft", headers=headers)
        assert get_1.status_code == 200
        assert get_1.json()["answers"]["spec_factors"] == "CANARY_DRAFT_PEANUT_ALLERGY"

        # Edit and re-save with updated clinical note
        put_2 = client.put(
            "/api/v1/client/anamnesis/draft",
            headers=headers,
            json={
                "answers": {
                    "age_confirmation": "Confirmed",
                    "age": 35,
                    "spec_factors": "CANARY_DRAFT_PENICILLIN_ALLERGY",
                },
                "last_completed_card": 9,
                "client_sequence": 2,
            },
        )
        assert put_2.status_code == 200
        assert put_2.json()["answers"]["spec_factors"] == "CANARY_DRAFT_PENICILLIN_ALLERGY"
        assert put_2.json()["draft_version"] == 2

    # Fresh ORM session reload checks decrypted content
    with SessionLocal() as fresh:
        reloaded = AnamnesisDraftRepository(fresh).get_by_patient_id("pat_draft_enc")
        assert reloaded is not None
        assert reloaded.draft_data["spec_factors"] == "CANARY_DRAFT_PENICILLIN_ALLERGY"
        assert reloaded.draft_data["age"] == 35

    # Raw sqlite3 inspection proves ciphertext envelope & zero plaintext leak
    rows = _raw_sqlite_rows(
        db_path, "SELECT draft_id, draft_data FROM anamnesis_drafts WHERE patient_id = ?", ("pat_draft_enc",)
    )
    assert len(rows) == 1
    raw_json_text = rows[0][1]
    assert "CANARY_DRAFT_PENICILLIN_ALLERGY" not in raw_json_text
    assert "CANARY_DRAFT_PEANUT_ALLERGY" not in raw_json_text
    envelope = json.loads(raw_json_text)
    assert is_encrypted_envelope(envelope) is True
    assert envelope[ENVELOPE_MARKER_KEY] == ENVELOPE_VERSION
    assert envelope["alg"] == ENVELOPE_ALGORITHM
    assert envelope["kid"] == "k1"


# ==============================================================================
# 2 & 3. FINISH -> M1 intake & existing services reading encrypted M1 records
# ==============================================================================
def test_02_03_m1_intake_encrypts_reports_and_existing_services_read_plaintext(
    isolated_enc_env,
) -> None:
    db_path: Path = isolated_enc_env["db_path"]
    SessionLocal = isolated_enc_env["SessionLocal"]
    m1_gw = _RecordingM1Gateway(canary_hypothesis="CANARY_M1_BLIND_HYPOTHESIS")
    app.dependency_overrides[client_get_gemini_gateway] = lambda: m1_gw

    with SessionLocal() as s:
        token = _issue_patient_token(
            s, patient_id="pat_m1_enc", device_id="dev_m1_enc"
        )
    headers = {"Authorization": f"Bearer {token}"}

    answers = _full_valid_m1_answers(
        extra_allergy_note="CANARY_RAW_ALLERGY_ANAPHYLAXIS"
    )
    with TestClient(app) as client:
        put_draft = client.put(
            "/api/v1/client/anamnesis/draft",
            headers=headers,
            json={
                "answers": answers,
                "last_completed_card": 16,
                "client_sequence": 5,
            },
        )
        assert put_draft.status_code == 200

        m1_resp = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers=headers,
            json={"answers": answers},
        )
        assert m1_resp.status_code == 200, m1_resp.text
        cycle_id = m1_resp.json()["cycle_id"]

    # Mocked M1 gateway must receive plaintext user answers, never ciphertext envelope
    assert len(m1_gw.calls) == 1
    assert ENVELOPE_MARKER_KEY not in str(m1_gw.calls[0])
    assert "CANARY_RAW_ALLERGY_ANAPHYLAXIS" in str(m1_gw.calls[0])

    # Raw sqlite3 confirms BOTH raw_user_anamnesis, preparatory_anamnesis_m1, and draft_data encrypted
    raw_reports = _raw_sqlite_rows(
        db_path,
        "SELECT report_type, content FROM model_reports WHERE cycle_id = ?",
        (cycle_id,),
    )
    by_type = {rt: json.loads(content_str) for rt, content_str in raw_reports}
    assert "raw_user_anamnesis" in by_type
    assert PREPARATORY_ANAMNESIS_REPORT_TYPE in by_type
    assert is_encrypted_envelope(by_type["raw_user_anamnesis"]) is True
    assert is_encrypted_envelope(by_type[PREPARATORY_ANAMNESIS_REPORT_TYPE]) is True
    assert "CANARY_RAW_ALLERGY_ANAPHYLAXIS" not in json.dumps(by_type["raw_user_anamnesis"])
    assert "CANARY_M1_BLIND_HYPOTHESIS" not in json.dumps(
        by_type[PREPARATORY_ANAMNESIS_REPORT_TYPE]
    )

    # Reading M1 results through existing services restores plaintext cleanly
    with SessionLocal() as s:
        report_repo = ModelReportRepository(s)
        m1_row = report_repo.list_versions(cycle_id, PREPARATORY_ANAMNESIS_REPORT_TYPE)[-1]
        assert m1_row is not None
        assert (
            m1_row.content["training_sandbox"]["raw_diagnostic_hypothesis"]
            == "CANARY_M1_BLIND_HYPOTHESIS"
        )

        # PrimaryConsiliumService M1 preparation loader
        loaded_m1 = PrimaryConsiliumService(db=s)._load_preparatory_anamnesis(cycle_id)
        assert loaded_m1.training_sandbox.raw_diagnostic_hypothesis == "CANARY_M1_BLIND_HYPOTHESIS"
        assert ENVELOPE_MARKER_KEY not in loaded_m1.model_dump_json()

        # HistoricalContextService reads encrypted cycle reports via ORM cleanly
        hist = HistoricalContextService(db=s)
        summary = hist.build_historical_context(patient_id="pat_m1_enc")
        assert ENVELOPE_MARKER_KEY not in summary.formatted_markdown

        # LabRevisionConsiliumService reads M1 baseline from ModelReportRepository
        rev_svc = LabRevisionConsiliumService(db=s)
        rev_m1 = rev_svc.report_repo.list_versions(
            cycle_id, PREPARATORY_ANAMNESIS_REPORT_TYPE
        )[-1]
        assert rev_m1 is not None
        assert rev_m1.content["system_logic"]["cvs"]["data"] == "CANARY_ORGAN_FACTS_PLAINTEXT"

        # AthenaChatService accesses encrypted reports cleanly without raw envelope leak
        athena_svc = AthenaChatService(db=s)
        ctx_report = athena_svc.report_repo.list_versions(
            cycle_id, "raw_user_anamnesis"
        )[-1]
        assert ctx_report is not None
        assert (
            ctx_report.content["answers"]["spec_factors"]
            == "CANARY_RAW_ALLERGY_ANAPHYLAXIS"
        )


# ==============================================================================
# 4. Primary Consilium encrypts ALL generated clinical ModelReport rows
# ==============================================================================
@pytest.mark.anyio
async def test_04_primary_consilium_encrypts_all_generated_clinical_reports(
    isolated_enc_env,
) -> None:
    db_path: Path = isolated_enc_env["db_path"]
    SessionLocal = isolated_enc_env["SessionLocal"]
    cycle_id = "cycle_primary_enc_01"

    with SessionLocal() as s:
        PatientRepository(s).create(patient_id="pat_primary_enc", status="active")
        MedicalCycleRepository(s).create(
            cycle_id=cycle_id, patient_id="pat_primary_enc", status="active"
        )
        HealthMeasurementRepository(s).create(
            cycle_id=cycle_id,
            measured_at=datetime(2026, 10, 18, 9, 0, tzinfo=timezone.utc),
            source="watch_sensor",
            pulse=64,
            systolic=122,
            diastolic=78,
            spo2=98,
        )
        prep_svc = PrimaryConsiliumService(db=s)
        prep_svc.save_preparatory_anamnesis_result(
            cycle_id=cycle_id,
            anamnesis_output=_sample_anamnesis_output(),
        )
        prep_svc.save_preparatory_ocr_labs(
            cycle_id=cycle_id,
            shared_labs_table={"hemoglobin": "144 g/L", "ferritin": "42 ng/mL"},
            created_at=datetime(2026, 10, 18, 9, 0, tzinfo=timezone.utc),
        )
        prep_svc.save_preparatory_ecg_summary(
            cycle_id=cycle_id,
            ecg_summary="CANARY_ECG_SINUS_RHYTHM",
        )
        s.commit()

        recorded_calls: List[Dict[str, Any]] = []
        gateway = _build_consilium_mock_gateway(recorded_calls)
        consilium_svc = PrimaryConsiliumService(db=s, gateway=gateway)
        result = await consilium_svc.run_primary_consilium(cycle_id=cycle_id)
        assert result is not None
        assert len(recorded_calls) == 10

    # Every Gemini prompt received plaintext medical context, zero encrypted envelopes
    for call in recorded_calls:
        assert ENVELOPE_MARKER_KEY not in call["prompt"]

    # Every non-lock clinical row in SQLite must be an encrypted envelope
    raw_rows = _raw_sqlite_rows(
        db_path,
        "SELECT report_id, report_type, privacy_level, content FROM model_reports WHERE cycle_id = ?",
        (cycle_id,),
    )
    clinical_count = 0
    for _rid, report_type, _privacy, content_json in raw_rows:
        parsed = json.loads(content_json)
        if is_non_medical_operational_report_type(report_type):
            assert is_encrypted_envelope(parsed) is False
        else:
            clinical_count += 1
            assert is_encrypted_envelope(parsed) is True, (
                f"Clinical ModelReport '{report_type}' was saved unencrypted!"
            )

    # M1 + OCR + ECG + 8 organ reports + Flash shelves + Pro shelves + vitals + user_overall + user_system reports + exec logs
    assert clinical_count >= 15

    # Verify ORM reload decrypts Pro general shelf, vitals thresholds, and client-facing reports
    with SessionLocal() as fresh:
        repo = ModelReportRepository(fresh)
        client_reports = repo.list_client_facing(cycle_id)
        assert len(client_reports) >= 9
        for rep in client_reports:
            assert isinstance(rep.content, dict)
            assert ENVELOPE_MARKER_KEY not in rep.content
        pro_shelf = repo.list_versions(cycle_id, "chief_physician_internal")[-1]
        assert pro_shelf is not None
        assert "SECRET_ATHENA_STRATEGY" in pro_shelf.content["pro_general_shelf"]


# ==============================================================================
# 5. Operational lease/lock and auto_job_* lifecycle under active encryption
# ==============================================================================
def test_05_operational_locks_and_auto_jobs_work_with_encryption_enabled(
    isolated_enc_env,
) -> None:
    db_path: Path = isolated_enc_env["db_path"]
    SessionLocal = isolated_enc_env["SessionLocal"]
    cycle_id = "cycle_locks_enc_01"
    patient_id = "pat_locks_enc"

    with SessionLocal() as s:
        PatientRepository(s).create(patient_id=patient_id, status="active")
        MedicalCycleRepository(s).create(
            cycle_id=cycle_id, patient_id=patient_id, status="active"
        )
        # Seed clinical reports alongside locks to prove mixed table + lab revision context
        PrimaryConsiliumService(db=s).save_preparatory_ecg_summary(
            cycle_id=cycle_id,
            ecg_summary="CANARY_LOCK_TEST_ECG",
        )
        PrimaryConsiliumService(db=s).save_preparatory_ocr_labs(
            cycle_id=cycle_id,
            shared_labs_table={"hemoglobin": "144 g/L"},
        )
        ModelReportRepository(s).create(
            report_id=f"rep_overall_{cycle_id}",
            cycle_id=cycle_id,
            model="aegis-pro",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={"title": "Ready", "summary": "Completed", "highlights": ["OK"]},
            version=1,
            commit=False,
        )
        s.commit()

    # 1. Primary Consilium coordination + in-flight lease lifecycle (SQL JSON-path queries)
    with SessionLocal() as s1:
        p_svc = PrimaryConsiliumService(db=s1)
        lease_owner = p_svc._acquire_cross_process_lease(cycle_id=cycle_id)
        assert lease_owner.startswith("lease_primary_")
        p_svc._renew_cross_process_lease(cycle_id=cycle_id, lease_owner_id=lease_owner)

        held_locks = {
            rt: json.loads(c)
            for rt, c in _raw_sqlite_rows(
                db_path,
                "SELECT report_type, content FROM model_reports WHERE cycle_id = ?",
                (cycle_id,),
            )
            if is_non_medical_operational_report_type(rt)
        }
        assert CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE in held_locks
        assert PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE in held_locks
        assert is_encrypted_envelope(held_locks[CYCLE_CONSILIUM_COORDINATION_LOCK_REPORT_TYPE]) is False
        assert is_encrypted_envelope(held_locks[PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE]) is False

        p_svc._release_cross_process_lease_safe(
            cycle_id=cycle_id, lease_owner_id=lease_owner
        )

    # 2. WeeklyConsilium & LabRevisionConsilium coordination/in-flight locks
    with SessionLocal() as s2:
        w_svc = WeeklyConsiliumService(db=s2)
        w_owner = w_svc._acquire_cross_process_lease(cycle_id=cycle_id)
        w_svc._renew_cross_process_lease(cycle_id=cycle_id, lease_owner_id=w_owner)
        w_svc._release_cross_process_lease_safe(cycle_id=cycle_id, lease_owner_id=w_owner)
        assert w_owner.startswith("lease_weekly_")

        l_svc = LabRevisionConsiliumService(db=s2)
        l_owner = l_svc._acquire_cross_process_lease(cycle_id=cycle_id)
        l_svc._renew_cross_process_lease(cycle_id=cycle_id, lease_owner_id=l_owner)
        l_svc._release_cross_process_lease_safe(cycle_id=cycle_id, lease_owner_id=l_owner)
        assert l_owner.startswith("lease_lab_rev")

    # 3. ClinicalAutomationService durable auto_job_* lifecycle (enqueue -> claim -> heartbeat -> complete)
    with SessionLocal() as s3:
        auto_svc = ClinicalAutomationService(db=s3)
        job = auto_svc.enqueue_or_get_job(
            patient_id=patient_id,
            cycle_id=cycle_id,
            job_type=AutomationJobType.POST_PRIMARY_INIT,
            idempotency_key=f"idem_{cycle_id}",
        )
        claimed = auto_svc.claim_job(job.job_id)
        assert claimed is not None
        assert claimed.job_id == job.job_id
        assert claimed.lease_owner_id is not None
        renewed = auto_svc.renew_job_lease(
            job_id=job.job_id, lease_owner_id=claimed.lease_owner_id
        )
        assert renewed.renewal_count == 1
        completed = auto_svc.complete_job(
            job_id=job.job_id,
            lease_owner_id=claimed.lease_owner_id,
            result_metadata={"ok": True},
        )
        assert completed.status.value == "completed"

    raw_rows = _raw_sqlite_rows(
        db_path,
        "SELECT report_type, content FROM model_reports WHERE cycle_id = ?",
        (cycle_id,),
    )
    row_map = {rt: json.loads(c) for rt, c in raw_rows}
    assert any(
        rt.startswith("auto_job_") and is_encrypted_envelope(val) is False
        for rt, val in row_map.items()
    )
    assert is_encrypted_envelope(row_map["preparatory_vision_ecg"]) is True


# ==============================================================================
# 6. Lab OCR intake encrypts OCR, ledger, and original document raw_data_base64
# ==============================================================================
def test_06_lab_ocr_and_original_document_base64_encrypted(isolated_enc_env) -> None:
    db_path: Path = isolated_enc_env["db_path"]
    SessionLocal = isolated_enc_env["SessionLocal"]

    async def ocr_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_gemini_envelope(
                _sample_vision_ocr_output(lab_name="CANARY_LAB_CLINIC_SECRET")
            ),
        )

    mock_gw = GeminiGateway(
        api_key="test-ocr-key",
        transport=httpx.MockTransport(ocr_handler),
        sleep_func=lambda _: None,
    )
    app.dependency_overrides[client_get_gemini_gateway] = lambda: mock_gw

    with SessionLocal() as s:
        token = _issue_patient_token(
            s, patient_id="pat_lab_enc", device_id="dev_lab_enc"
        )

    jpeg_bytes = _create_dummy_jpeg_bytes(512) + b"CANARY_RAW_DOC_PAYLOAD"
    expected_b64 = base64.b64encode(jpeg_bytes).decode("ascii")

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={"Authorization": f"Bearer {token}"},
            files=[("files", ("secret_blood_panel.jpg", io.BytesIO(jpeg_bytes), "image/jpeg"))],
        )
        assert resp.status_code == 200, resp.text
        cycle_id = resp.json()["cycle_id"]

    # Raw SQLite verification across OCR, laboratory_ledger, and lab_document_record
    raw_rows = _raw_sqlite_rows(
        db_path,
        "SELECT report_type, content FROM model_reports WHERE cycle_id = ?",
        (cycle_id,),
    )
    by_type: Dict[str, List[Dict[str, Any]]] = {}
    for rt, c_text in raw_rows:
        parsed = json.loads(c_text)
        assert is_encrypted_envelope(parsed) is True, f"Unencrypted lab row: {rt}"
        assert expected_b64 not in c_text
        assert "CANARY_LAB_CLINIC_SECRET" not in c_text
        by_type.setdefault(rt, []).append(parsed)

    assert "preparatory_vision_ocr" in by_type
    assert "laboratory_ledger" in by_type
    assert LAB_DOCUMENT_REPORT_TYPE in by_type

    # ORM decryption restores exact base64 document bytes & ledger markers
    with SessionLocal() as fresh:
        repo = ModelReportRepository(fresh)
        doc_rows = repo.list_versions(cycle_id, LAB_DOCUMENT_REPORT_TYPE, PrivacyLevel.SERVER_ONLY)
        assert len(doc_rows) >= 1
        latest_doc = doc_rows[-1]
        assert latest_doc.content["raw_data_base64"] == expected_b64
        assert base64.b64decode(latest_doc.content["raw_data_base64"]) == jpeg_bytes

        ledger_row = repo.list_versions(cycle_id, "laboratory_ledger")[-1]
        assert ledger_row is not None
        assert ENVELOPE_MARKER_KEY not in ledger_row.content
        assert "alt" in str(ledger_row.content)


# ==============================================================================
# 7 & 8. Patient A/B isolation + Wrong key / swapped AAD / corrupted ciphertext
# ==============================================================================
def test_07_08_patient_isolation_wrong_key_swapped_aad_and_tampering_fail_closed(
    isolated_enc_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path: Path = isolated_enc_env["db_path"]
    SessionLocal = isolated_enc_env["SessionLocal"]

    with SessionLocal() as s:
        token_a = _issue_patient_token(s, patient_id="pat_iso_A", device_id="dev_A")
        token_b = _issue_patient_token(s, patient_id="pat_iso_B", device_id="dev_B")
        MedicalCycleRepository(s).create(
            cycle_id="cycle_iso_A", patient_id="pat_iso_A", status="active"
        )
        MedicalCycleRepository(s).create(
            cycle_id="cycle_iso_B", patient_id="pat_iso_B", status="active"
        )
        PrimaryConsiliumService(db=s).save_preparatory_ecg_summary(
            cycle_id="cycle_iso_A", ecg_summary="PATIENT_A_SECRET_ECG"
        )
        PrimaryConsiliumService(db=s).save_preparatory_ecg_summary(
            cycle_id="cycle_iso_B", ecg_summary="PATIENT_B_SECRET_ECG"
        )
        s.commit()

    with TestClient(app) as client:
        res_a = client.put(
            "/api/v1/client/anamnesis/draft",
            headers={"Authorization": f"Bearer {token_a}"},
            json={
                "answers": {"age_confirmation": "Confirmed", "spec_factors": "SECRET_A"},
                "last_completed_card": 1,
                "client_sequence": 1,
            },
        )
        res_b = client.put(
            "/api/v1/client/anamnesis/draft",
            headers={"Authorization": f"Bearer {token_b}"},
            json={
                "answers": {"age_confirmation": "Confirmed", "spec_factors": "SECRET_B"},
                "last_completed_card": 1,
                "client_sequence": 1,
            },
        )
        assert res_a.status_code == 200
        assert res_b.status_code == 200

        # Patient A only receives Patient A draft, never Patient B's
        get_a = client.get(
            "/api/v1/client/anamnesis/draft",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert get_a.status_code == 200
        assert get_a.json()["answers"]["spec_factors"] == "SECRET_A"

    # Cross-patient ciphertext transplantation in AnamnesisDraft fails AAD verification
    row_a = _raw_sqlite_rows(
        db_path, "SELECT draft_data FROM anamnesis_drafts WHERE patient_id = 'pat_iso_A'"
    )[0][0]
    row_b_orig = _raw_sqlite_rows(
        db_path, "SELECT draft_data FROM anamnesis_drafts WHERE patient_id = 'pat_iso_B'"
    )[0][0]

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE anamnesis_drafts SET draft_data = ? WHERE patient_id = 'pat_iso_B'",
            (row_a,),
        )
        conn.commit()
    finally:
        conn.close()

    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            AnamnesisDraftRepository(s).get_by_patient_id("pat_iso_B")

    # Restore valid ciphertext for pat_iso_B before testing ModelReport AAD swap
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE anamnesis_drafts SET draft_data = ? WHERE patient_id = 'pat_iso_B'",
            (row_b_orig,),
        )
        report_a_blob = conn.execute(
            "SELECT content FROM model_reports WHERE cycle_id = 'cycle_iso_A' AND report_type = 'preparatory_vision_ecg'"
        ).fetchone()[0]
        report_b_orig = conn.execute(
            "SELECT content FROM model_reports WHERE cycle_id = 'cycle_iso_B' AND report_type = 'preparatory_vision_ecg'"
        ).fetchone()[0]
        conn.execute(
            "UPDATE model_reports SET content = ? WHERE cycle_id = 'cycle_iso_B' AND report_type = 'preparatory_vision_ecg'",
            (report_a_blob,),
        )
        conn.commit()
    finally:
        conn.close()

    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            ModelReportRepository(s).list_versions(
                "cycle_iso_B", "preparatory_vision_ecg"
            )

    # Corrupt ciphertext tag on pat_iso_A ModelReport -> fails closed even if legacy allowed
    env_dict = json.loads(report_a_blob)
    ct_raw = bytearray(base64.b64decode(env_dict["ct"]))
    ct_raw[-1] ^= 0xFF
    env_dict["ct"] = base64.b64encode(bytes(ct_raw)).decode("ascii")
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "UPDATE model_reports SET content = ? WHERE cycle_id = 'cycle_iso_B' AND report_type = 'preparatory_vision_ecg'",
            (report_b_orig,),
        )
        conn.execute(
            "UPDATE model_reports SET content = ? WHERE cycle_id = 'cycle_iso_A' AND report_type = 'preparatory_vision_ecg'",
            (json.dumps(env_dict),),
        )
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", True)
    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            ModelReportRepository(s).list_versions(
                "cycle_iso_A", "preparatory_vision_ecg"
            )
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)

    # Wrong encryption key -> fails closed
    wrong_k = _gen_b64_key()
    monkeypatch.setattr(settings, "data_encryption_keys", json.dumps({"k1": wrong_k}))
    reset_encryption_service_cache()
    with SessionLocal() as s:
        with pytest.raises(EncryptionDecryptionError):
            AnamnesisDraftRepository(s).get_by_patient_id("pat_iso_A")

    # Keys removed completely while encrypted rows exist -> raises EncryptionConfigurationError (never leaks envelope)
    monkeypatch.setattr(settings, "data_encryption_keys", "")
    monkeypatch.setattr(settings, "active_encryption_kid", "")
    monkeypatch.setattr(settings, "require_data_encryption", False)
    reset_encryption_service_cache()
    with SessionLocal() as s:
        with pytest.raises(EncryptionConfigurationError):
            AnamnesisDraftRepository(s).get_by_patient_id("pat_iso_A")


# ==============================================================================
# 9. Full end-to-end DB byte & SQL audit: ZERO plaintext medical strings in DB
# ==============================================================================
@pytest.mark.anyio
async def test_09_raw_sqlite_audit_zero_plaintext_medical_strings_in_db(
    isolated_enc_env,
) -> None:
    db_path: Path = isolated_enc_env["db_path"]
    SessionLocal = isolated_enc_env["SessionLocal"]
    patient_id = "pat_audit_zero"

    canaries = [
        "CANARY_AUDIT_DRAFT_ALLERGY",
        "CANARY_AUDIT_M1_HYPOTHESIS",
        "CANARY_AUDIT_LAB_CLINIC_99",
        "CANARY_AUDIT_ECG_TEXT_77",
        "CANARY_AUDIT_PRO_STRATEGY_55",
        "CANARY_AUDIT_DAILY_JOURNAL_33",
    ]

    async def lab_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_gemini_envelope(_sample_vision_ocr_output(lab_name="CANARY_AUDIT_LAB_CLINIC_99")),
        )

    with SessionLocal() as s:
        token = _issue_patient_token(s, patient_id=patient_id, device_id="dev_audit_1")

    m1_gw = _RecordingM1Gateway(canary_hypothesis="CANARY_AUDIT_M1_HYPOTHESIS")
    app.dependency_overrides[client_get_gemini_gateway] = lambda: m1_gw
    with TestClient(app) as client:
        answers = _full_valid_m1_answers(extra_allergy_note="CANARY_AUDIT_DRAFT_ALLERGY")
        client.put(
            "/api/v1/client/anamnesis/draft",
            headers={"Authorization": f"Bearer {token}"},
            json={"answers": answers, "last_completed_card": 16, "client_sequence": 1},
        )
        m1_resp = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={"Authorization": f"Bearer {token}"},
            json={"answers": answers},
        )
        assert m1_resp.status_code == 200
        cycle_id = m1_resp.json()["cycle_id"]

        lab_gw = GeminiGateway(
            api_key="test-lab",
            transport=httpx.MockTransport(lab_handler),
            sleep_func=lambda _: None,
        )
        app.dependency_overrides[client_get_gemini_gateway] = lambda: lab_gw
        lab_resp = client.post(
            "/api/v1/client/cascade/intake/labs",
            headers={"Authorization": f"Bearer {token}"},
            files=[
                (
                    "files",
                    (
                        "audit_lab.jpg",
                        io.BytesIO(_create_dummy_jpeg_bytes(256)),
                        "image/jpeg",
                    ),
                )
            ],
        )
        assert lab_resp.status_code == 200

    with SessionLocal() as s:
        PrimaryConsiliumService(db=s).save_preparatory_ecg_summary(
            cycle_id=cycle_id,
            ecg_summary="CANARY_AUDIT_ECG_TEXT_77",
        )
        HealthMeasurementRepository(s).create(
            cycle_id=cycle_id,
            measured_at=datetime(2026, 10, 18, 9, 0, tzinfo=timezone.utc),
            source="watch_sensor",
            pulse=64,
            systolic=122,
            diastolic=78,
            spo2=98,
        )
        s.commit()

        pro_override = _sample_pro_output()
        pro_override["pro_general_shelf"] = "CANARY_AUDIT_PRO_STRATEGY_55"
        consilium_gw = _build_consilium_mock_gateway([], pro_override=pro_override)
        await PrimaryConsiliumService(db=s, gateway=consilium_gw).run_primary_consilium(
            cycle_id=cycle_id
        )

        # Direct ORM write bypass path (matches AthenaDailyJournalService direct ModelReport insert)
        direct_journal_row = ModelReport(
            report_id=f"rep_journal_{uuid.uuid4().hex[:8]}",
            cycle_id=cycle_id,
            sprint_id=None,
            session_id=None,
            model="aegis-athena-journal",
            report_type="athena_daily_journal_w1_d1",
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            version=1,
            content={"summary": "CANARY_AUDIT_DAILY_JOURNAL_33"},
            created_at=datetime.now(timezone.utc),
        )
        s.add(direct_journal_row)
        s.commit()

    # Scan raw SQL columns AND raw SQLite file bytes
    draft_texts = [
        row[0] for row in _raw_sqlite_rows(db_path, "SELECT draft_data FROM anamnesis_drafts")
    ]
    report_texts = [
        (rt, c)
        for rt, c in _raw_sqlite_rows(
            db_path, "SELECT report_type, content FROM model_reports"
        )
        if not is_non_medical_operational_report_type(rt)
    ]
    raw_db_bytes = db_path.read_bytes()

    for canary in canaries:
        for d_txt in draft_texts:
            assert canary not in d_txt
        for _rt, r_txt in report_texts:
            assert canary not in r_txt
        assert canary.encode("utf-8") not in raw_db_bytes, (
            f"Plaintext canary '{canary}' found inside raw SQLite database file!"
        )


# ==============================================================================
# 10. Controlled migration window (allow_plaintext_legacy_read) & no silent fallback
# ==============================================================================
def test_10_controlled_migration_window_legacy_plaintext_and_fail_closed_defaults(
    isolated_enc_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path: Path = isolated_enc_env["db_path"]
    SessionLocal = isolated_enc_env["SessionLocal"]
    cycle_id = "cycle_legacy_01"
    patient_id = "pat_legacy_01"

    with SessionLocal() as s:
        PatientRepository(s).create(patient_id=patient_id, status="active")
        MedicalCycleRepository(s).create(
            cycle_id=cycle_id, patient_id=patient_id, status="active"
        )
        s.commit()

    # Insert pre-existing plaintext rows directly via raw SQLite (pre-Stage-3.2B state)
    conn = sqlite3.connect(str(db_path))
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        conn.execute(
            """
            INSERT INTO anamnesis_drafts (
                draft_id, patient_id, draft_version, client_sequence,
                last_completed_card, payload_hash, draft_data,
                is_finalized, finalized_cycle_id, created_at, updated_at
            ) VALUES (?, ?, 1, 1, 2, 'hash_legacy', ?, 0, NULL, ?, ?)
            """,
            (
                "draft_legacy_01",
                patient_id,
                json.dumps({"age_confirmation": "Confirmed", "note": "LEGACY_PLAINTEXT_DRAFT"}),
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO model_reports (
                report_id, cycle_id, sprint_id, session_id,
                model, report_type, privacy_level, version, content, created_at
            ) VALUES (?, ?, NULL, NULL, 'legacy-m1', 'raw_user_anamnesis', 'server_only', 1, ?, ?)
            """,
            (
                "rep_legacy_01",
                cycle_id,
                json.dumps({"answers": {"note": "LEGACY_PLAINTEXT_REPORT"}}),
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    # 1. Default strict mode (allow_plaintext_legacy_read=False) MUST fail closed on plaintext
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    with SessionLocal() as s:
        with pytest.raises(EncryptionFormatError):
            AnamnesisDraftRepository(s).get_by_patient_id(patient_id)
        with pytest.raises(EncryptionFormatError):
            ModelReportRepository(s).get("rep_legacy_01")

    # 2. Explicit migration window (allow_plaintext_legacy_read=True) reads legacy plaintext,
    #    and writes / metadata updates ONLY produce encrypted envelopes.
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", True)
    with SessionLocal() as s:
        draft = AnamnesisDraftRepository(s).get_by_patient_id(patient_id)
        assert draft is not None
        assert draft.draft_data["note"] == "LEGACY_PLAINTEXT_DRAFT"

        legacy_rep = ModelReportRepository(s).get("rep_legacy_01")
        assert legacy_rep is not None
        assert legacy_rep.content["answers"]["note"] == "LEGACY_PLAINTEXT_REPORT"

        # Metadata-only update on a legacy plaintext draft automatically encrypts it on flush!
        draft.client_sequence = 2
        s.commit()

        # New report version MUST save encrypted even while allow_plaintext_legacy_read=True
        ModelReportRepository(s).create_next_version(
            cycle_id=cycle_id,
            model="new-enc-m1",
            report_type="raw_user_anamnesis",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"answers": {"note": "NEW_ENCRYPTED_V2"}},
            commit=True,
        )

    rows_after_draft = _raw_sqlite_rows(
        db_path, "SELECT draft_data FROM anamnesis_drafts WHERE draft_id = 'draft_legacy_01'"
    )
    assert is_encrypted_envelope(json.loads(rows_after_draft[0][0])) is True
    assert "LEGACY_PLAINTEXT_DRAFT" not in rows_after_draft[0][0]

    v2_row = _raw_sqlite_rows(
        db_path,
        "SELECT content FROM model_reports WHERE cycle_id = ? AND report_type = 'raw_user_anamnesis' AND version = 2",
        (cycle_id,),
    )
    assert is_encrypted_envelope(json.loads(v2_row[0][0])) is True
    assert "NEW_ENCRYPTED_V2" not in v2_row[0][0]
