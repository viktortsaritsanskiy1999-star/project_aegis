from datetime import datetime, timedelta, timezone
import json
from typing import Any, Dict, List
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.health_measurement import HealthMeasurement
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.cascade import get_gemini_gateway as get_cascade_gemini_gateway
from app.routers.client_cascade import (
    _ACTIVE_PRIMARY_CONSILIUM_TASKS,
    get_gemini_gateway,
)
from app.schemas.consilium import AegisAgentRole
from app.schemas.privacy import PrivacyLevel
from app.security.auth import DeviceSession, require_device_session
from app.services.lab_vision_ocr_service import LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE
from app.services.primary_consilium_service import (
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PREPARATORY_OCR_REPORT_TYPE,
    PrimaryConsiliumService,
)
from tests.test_client_cascade_isolation import (
    TEST_API_SECRET,
    TEST_JWT_SECRET,
    TEST_PAIRING_SECRET,
    _get_device_jwt_with_scopes as _issue_paired_jwt,
)
from tests.test_primary_consilium import (
    _build_consilium_mock_gateway,
    _sample_anamnesis_output,
)
from tests.test_stage_8b2b_neo_orchestration import (
    MockGeminiGateway,
    _seed_neo_cycle_setup,
)


def _create_test_db_engine(tmp_path, name: str):
    db_file = tmp_path / name
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    return eng, sessionmaker(autocommit=False, autoflush=False, bind=eng)


def _seed_cycle_with_configurable_context(
    db: Session,
    *,
    cycle_id: str,
    patient_id: str = "patient_c4e4_A",
    seed_m1: bool = True,
    systolic: int | None = 122,
    diastolic: int | None = 78,
    pulse: int | None = 64,
    spo2: int | None = 98,
    seed_labs: bool = True,
    seed_ecg: bool = False,
    seed_lab_ocr_in_flight_lock: bool = False,
) -> None:
    cycle_repo = MedicalCycleRepository(db)
    report_repo = ModelReportRepository(db)

    if db.query(Patient).filter(Patient.patient_id == patient_id).first() is None:
        db.add(Patient(patient_id=patient_id, status="active"))
        db.commit()

    if not cycle_repo.get(cycle_id):
        cycle_repo.create(cycle_id=cycle_id, status="active", patient_id=patient_id)

    if seed_m1:
        m1_content = dict(_sample_anamnesis_output())
        m1_content["agent_role"] = AegisAgentRole.ANAMNESIS_M1.value
        report_repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-4-hydrogen",
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=m1_content,
            created_at=datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc),
        )

    if any(v is not None for v in (systolic, diastolic, pulse, spo2)):
        row = HealthMeasurement(
            cycle_id=cycle_id,
            measured_at=datetime(2026, 11, 30, 8, 30, tzinfo=timezone.utc),
            systolic=systolic,
            diastolic=diastolic,
            pulse=pulse,
            spo2=spo2,
            source="manual_input",
            is_simulated=False,
            is_historical=False,
            phase="standby",
            note="baseline_vitals",
        )
        db.add(row)
        db.commit()

    if seed_labs:
        service = PrimaryConsiliumService(db=db)
        service.save_preparatory_ocr_labs(
            cycle_id=cycle_id,
            shared_labs_table={
                "hemoglobin": "146 g/L",
                "ferritin": "54 ng/mL",
                "glucose": "4.9 mmol/L",
            },
            created_at=datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc),
        )

    if seed_ecg:
        service = PrimaryConsiliumService(db=db)
        service.save_preparatory_ecg_summary(
            cycle_id=cycle_id,
            ecg_summary="Sinus rhythm, HR 64 bpm, normal electrical axis.",
        )

    if seed_lab_ocr_in_flight_lock:
        now_utc = datetime.now(timezone.utc)
        expires_utc = now_utc + timedelta(minutes=5)
        lock_row = ModelReport(
            report_id=f"l_ocr_{cycle_id}_op1"[:64],
            cycle_id=cycle_id,
            model="system_lock",
            report_type=LAB_OCR_IN_FLIGHT_LOCK_REPORT_TYPE,
            version=1,
            privacy_level=PrivacyLevel.SERVER_ONLY.value,
            content={
                "operation_id": "op_in_flight_1",
                "lease_owner_id": "owner_ocr_1",
                "patient_id": patient_id,
                "cycle_id": cycle_id,
                "status": "in_flight",
                "acquired_at_utc": now_utc.isoformat(),
                "expires_at_utc": expires_utc.isoformat(),
            },
            created_at=now_utc,
        )
        db.add(lock_row)
        db.commit()


_CURRENT_SESSION_LOCAL = None
_PAIRING_COUNTER = 700000


@pytest.fixture(autouse=True)
def _configure_auth_secrets(monkeypatch):
    monkeypatch.setattr(settings, "api_secret", TEST_API_SECRET)
    monkeypatch.setattr(settings, "pairing_secret", TEST_PAIRING_SECRET)
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET)
    monkeypatch.setattr(settings, "jwt_issuer", "aegis-backend")
    monkeypatch.setattr(settings, "jwt_audience", "aegis-mobile-client")
    yield
    app.dependency_overrides.clear()
    _ACTIVE_PRIMARY_CONSILIUM_TASKS.clear()


def _get_device_jwt_with_scopes(
    client: TestClient,
    *,
    device_id: str,
    patient_id: str,
    scopes: List[str],
) -> str:
    global _PAIRING_COUNTER
    _PAIRING_COUNTER += 1
    full_scopes = list(set(scopes) | {"cycle:read", "cascade:read", "cascade:run"})
    with _CURRENT_SESSION_LOCAL() as session:
        _, token = _issue_paired_jwt(
            client,
            session,
            patient_id=patient_id,
            device_id=device_id,
            raw_code=str(_PAIRING_COUNTER),
            scope=" ".join(full_scopes),
        )
        return token


def _attach_test_overrides(SessionLocal, gateway):
    global _CURRENT_SESSION_LOCAL
    _CURRENT_SESSION_LOCAL = SessionLocal
    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gateway
    app.dependency_overrides[get_cascade_gemini_gateway] = lambda: gateway


# ==============================================================================
# 1. INITIAL CONSILIUM WITHOUT VITALS -> REJECTED (409 missing_vitals)
# ==============================================================================


def test_01_initial_consilium_without_vitals_rejected_409_missing_vitals(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_01.db")
    patient_id = "pat_c4e4_01"
    cycle_id = "cycle_c4e4_01"

    # Seed M1 + Labs, and only 3 of 4 Vitals (missing spo2)
    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=True,
            systolic=124,
            diastolic=78,
            pulse=66,
            spo2=None,
            seed_labs=True,
            seed_ecg=False,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_01",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_id}",
        }

        status_resp = client.get("/api/v1/client/cascade/status", headers=headers)
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["has_preparatory_anamnesis"] is True
        assert status_data["has_preparatory_vitals"] is False
        assert status_data["has_preparatory_labs"] is True
        assert status_data["is_consilium_ready"] is False
        assert status_data["consilium_missing_requirements"] == ["missing_vitals"]

        run_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp.status_code == 409
        detail = run_resp.json()["detail"]
        assert detail["code"] == "missing_vitals"
        assert detail["missing_requirements"] == ["missing_vitals"]
        assert detail["missing_vitals_fields"] == ["spo2"]
        assert detail["is_consilium_ready"] is False
        assert len(recorded_calls) == 0


# ==============================================================================
# 2. INITIAL CONSILIUM WITHOUT LABS -> REJECTED (409 missing_verified_labs)
# ==============================================================================


def test_02_initial_consilium_without_labs_rejected_409_missing_verified_labs(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_02.db")
    patient_id = "pat_c4e4_02"
    cycle_id = "cycle_c4e4_02"

    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=True,
            systolic=120,
            diastolic=76,
            pulse=62,
            spo2=99,
            seed_labs=False,
            seed_ecg=True,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_02",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_id}",
        }

        status_resp = client.get("/api/v1/client/cascade/status", headers=headers)
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["has_preparatory_vitals"] is True
        assert status_data["has_preparatory_labs"] is False
        assert status_data["is_consilium_ready"] is False
        assert status_data["consilium_missing_requirements"] == ["missing_verified_labs"]

        run_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp.status_code == 409
        detail = run_resp.json()["detail"]
        assert detail["code"] == "missing_verified_labs"
        assert detail["missing_requirements"] == ["missing_verified_labs"]
        assert len(recorded_calls) == 0


# ==============================================================================
# 3. INITIAL CONSILIUM WITH INVALID VITALS -> REJECTED (409 invalid_vitals)
# ==============================================================================


def test_03_initial_consilium_with_invalid_vitals_rejected_409_invalid_vitals(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_03.db")
    patient_id = "pat_c4e4_03"
    cycle_id = "cycle_c4e4_03"

    # Seed SYS <= DIA (110 <= 115) and out-of-bounds SpO2 (42 < 50)
    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=True,
            systolic=110,
            diastolic=115,
            pulse=70,
            spo2=42,
            seed_labs=True,
            seed_ecg=False,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_03",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_id}",
        }

        status_resp = client.get("/api/v1/client/cascade/status", headers=headers)
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["has_preparatory_vitals"] is False
        assert status_data["is_consilium_ready"] is False
        assert status_data["consilium_missing_requirements"] == ["invalid_vitals"]

        run_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp.status_code == 409
        detail = run_resp.json()["detail"]
        assert detail["code"] == "invalid_vitals"
        assert detail["missing_requirements"] == ["invalid_vitals"]
        assert "blood_pressure_relation" in detail["invalid_vitals_fields"]
        assert "spo2" in detail["invalid_vitals_fields"]
        assert len(recorded_calls) == 0


# ==============================================================================
# 4. INITIAL CONSILIUM WITH IN-FLIGHT LAB OCR -> REJECTED (409 labs_processing)
# ==============================================================================


def test_04_initial_consilium_with_in_flight_lab_ocr_rejected_409_labs_processing(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_04.db")
    patient_id = "pat_c4e4_04"
    cycle_id = "cycle_c4e4_04"

    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=True,
            systolic=122,
            diastolic=78,
            pulse=64,
            spo2=98,
            seed_labs=True,
            seed_ecg=False,
            seed_lab_ocr_in_flight_lock=True,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_04",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_id}",
        }

        status_resp = client.get("/api/v1/client/cascade/status", headers=headers)
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["is_lab_ocr_in_flight"] is True
        assert status_data["is_consilium_ready"] is False
        assert "labs_processing" in status_data["consilium_missing_requirements"]

        run_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp.status_code == 409
        detail = run_resp.json()["detail"]
        assert detail["code"] == "labs_processing"
        assert "labs_processing" in detail["missing_requirements"]
        assert len(recorded_calls) == 0


# ==============================================================================
# 5. INITIAL CONSILIUM WITH M1 + 4 VITALS + LABS AND WITHOUT ECG -> ALLOWED (0 ECG CALLS)
# ==============================================================================


def test_05_initial_consilium_without_ecg_allowed_and_zero_ecg_model_calls(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_05.db")
    patient_id = "pat_c4e4_05"
    cycle_id = "cycle_c4e4_05"

    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=True,
            systolic=125,
            diastolic=79,
            pulse=63,
            spo2=98,
            seed_labs=True,
            seed_ecg=False,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_05",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_id}",
        }

        status_resp = client.get("/api/v1/client/cascade/status", headers=headers)
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["has_preparatory_ecg"] is False
        assert status_data["has_preparatory_vitals"] is True
        assert status_data["has_preparatory_labs"] is True
        assert status_data["is_consilium_ready"] is True
        assert status_data["consilium_missing_requirements"] == []

        run_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp.status_code == 200
        body = run_resp.json()
        assert body["cycle_id"] == cycle_id
        assert len(body["system_reports"]) == 8

        # Strictly 10 Consilium calls (8 Flash-Lite + 1 Flash + 1 Pro), 0 ECG Vision calls
        assert len(recorded_calls) == 10
        assert "Not conducted" in recorded_calls[0]["prompt"]


# ==============================================================================
# 6. INITIAL CONSILIUM WITH M1 + 4 VITALS + LABS + VERIFIED ECG -> ALLOWED
# ==============================================================================


def test_06_initial_consilium_with_verified_ecg_allowed_and_includes_ecg_context(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_06.db")
    patient_id = "pat_c4e4_06"
    cycle_id = "cycle_c4e4_06"

    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=True,
            systolic=122,
            diastolic=78,
            pulse=64,
            spo2=98,
            seed_labs=True,
            seed_ecg=True,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_06",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_id}",
        }

        status_resp = client.get("/api/v1/client/cascade/status", headers=headers)
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["has_preparatory_ecg"] is True
        assert status_data["is_consilium_ready"] is True

        run_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp.status_code == 200
        assert len(recorded_calls) == 10
        assert "Sinus rhythm, HR 64 bpm" in recorded_calls[0]["prompt"]


# ==============================================================================
# 7. NEO REASSESSMENT WITHOUT CYCLE 2 VITALS OR CYCLE 2 LABS -> REJECTED (409)
#    EVEN WHEN CYCLE 1 HAS FULL VITALS AND FULL LABS
# ==============================================================================


def test_07_neo_reassessment_without_cycle2_vitals_or_labs_rejected_409_despite_cycle1_data(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_07.db")
    patient_id = "pat_c4e4_neo_07"
    cycle_1 = "cycle_c4e4_neo_c1"

    # Seed Cycle 1 (completed with full Vitals and full Labs) and Cycle 2 (M1 only, NO Cycle 2 Vitals, NO Cycle 2 Labs)
    with SessionLocal() as db:
        _, cycle_2 = _seed_neo_cycle_setup(
            db,
            patient_id=patient_id,
            cycle_1_id=cycle_1,
            seed_labs=False,
        )
        # Remove Cycle 2 vitals seeded by helper so Cycle 2 has NO vitals and NO labs
        db.query(HealthMeasurement).filter(HealthMeasurement.cycle_id == cycle_2).delete()
        # Ensure Cycle 1 explicitly has full Vitals and full Labs in DB
        row_c1 = HealthMeasurement(
            cycle_id=cycle_1,
            measured_at=datetime(2026, 10, 1, 9, 0, tzinfo=timezone.utc),
            systolic=120,
            diastolic=78,
            pulse=62,
            spo2=99,
            source="manual_input",
            is_simulated=False,
            is_historical=False,
            phase="standby",
        )
        db.add(row_c1)
        db.commit()
        PrimaryConsiliumService(db=db).save_preparatory_ocr_labs(
            cycle_id=cycle_1,
            shared_labs_table={"hemoglobin": "145 g/L"},
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = MockGeminiGateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_07",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_2}",
        }

        # Case A: Cycle 2 missing both Vitals and Labs -> 409 with both requirements
        status_resp = client.get("/api/v1/client/cascade/status", headers=headers)
        assert status_resp.status_code == 200
        status_data = status_resp.json()
        assert status_data["active_cycle_id"] == cycle_2
        assert status_data["is_neo_reassessment"] is True
        assert status_data["has_preparatory_vitals"] is False
        assert status_data["has_preparatory_labs"] is False
        assert status_data["is_consilium_ready"] is False
        assert "missing_vitals" in status_data["consilium_missing_requirements"]
        assert "missing_verified_labs" in status_data["consilium_missing_requirements"]

        run_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp.status_code == 409
        detail = run_resp.json()["detail"]
        assert detail["consilium_mode"] == "neo_reassessment"
        assert "missing_vitals" in detail["missing_requirements"]
        assert "missing_verified_labs" in detail["missing_requirements"]
        assert len(recorded_calls) == 0

        # Case B: Seed Cycle 2 Vitals, but still NO Cycle 2 Labs -> 409 missing_verified_labs
        with SessionLocal() as db:
            db.add(
                HealthMeasurement(
                    cycle_id=cycle_2,
                    measured_at=datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc),
                    systolic=126,
                    diastolic=80,
                    pulse=65,
                    spo2=98,
                    source="manual_input",
                    is_simulated=False,
                    is_historical=False,
                    phase="standby",
                )
            )
            db.commit()

        run_resp_b = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp_b.status_code == 409
        detail_b = run_resp_b.json()["detail"]
        assert detail_b["missing_requirements"] == ["missing_verified_labs"]
        assert len(recorded_calls) == 0


# ==============================================================================
# 8. NEO REASSESSMENT WITH VALID CYCLE 2 DATA (WITHOUT ECG) -> PREPARED -> ACTIVATED
# ==============================================================================


def test_08_neo_reassessment_with_valid_cycle2_data_without_ecg_succeeds_prepared_to_activated(
    tmp_path,
):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_08.db")
    patient_id = "pat_c4e4_neo_08"
    cycle_1 = "cycle_c4e4_neo8_c1"

    with SessionLocal() as db:
        _, cycle_2 = _seed_neo_cycle_setup(
            db,
            patient_id=patient_id,
            cycle_1_id=cycle_1,
            seed_labs=True,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = MockGeminiGateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_08",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_2}",
        }

        status_before = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert status_before["is_neo_reassessment"] is True
        assert status_before["has_preparatory_ecg"] is False
        assert status_before["is_consilium_ready"] is True
        assert status_before["consilium_missing_requirements"] == []

        run_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert run_resp.status_code == 200
        run_data = run_resp.json()
        assert run_data["cycle_id"] == cycle_2
        assert len(run_data["system_reports"]) == 8
        assert len(recorded_calls) == 10

        status_prepared = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert status_prepared["is_neo_reassessment"] is True
        assert status_prepared["reassessment_status"] == "prepared"

        act_resp = client.post(
            "/api/v1/client/cascade/activate-neo",
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": f"neo_act_{cycle_2}",
            },
            json={"cycle_id": cycle_2},
        )
        assert act_resp.status_code == 200
        act_data = act_resp.json()
        assert act_data["cycle_id"] == cycle_2
        assert len(recorded_calls) == 10

        status_activated = client.get("/api/v1/client/cascade/status", headers=headers).json()
        assert status_activated["reassessment_status"] == "activated"
        assert status_activated["is_primary_consilium_completed"] is True


# ==============================================================================
# 9. DIRECT HTTP CALLS TO ALL ENDPOINTS CANNOT BYPASS READINESS
# ==============================================================================


def test_09_direct_http_calls_cannot_bypass_readiness_on_any_endpoint(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_09.db")
    patient_id = "pat_c4e4_09"
    cycle_id = "cycle_c4e4_09"

    # Seed cycle with M1 only (no Vitals, no Labs)
    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=True,
            systolic=None,
            diastolic=None,
            pulse=None,
            spo2=None,
            seed_labs=False,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_09",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )

        # 1. Direct POST /api/v1/client/cascade/run-primary
        resp_client = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp_client.status_code == 409
        assert set(resp_client.json()["detail"]["missing_requirements"]) == {
            "missing_vitals",
            "missing_verified_labs",
        }

        # 2. Direct internal POST /api/v1/cascade/run-primary
        resp_internal = client.post(
            "/api/v1/cascade/run-primary",
            headers={"Authorization": f"Bearer {TEST_API_SECRET}"},
            json={"cycle_id": cycle_id},
        )
        assert resp_internal.status_code == 409
        assert set(resp_internal.json()["detail"]["missing_requirements"]) == {
            "missing_vitals",
            "missing_verified_labs",
        }

        # 3. Direct POST /api/v1/client/cascade/activate-neo
        resp_neo_act = client.post(
            "/api/v1/client/cascade/activate-neo",
            headers={"Authorization": f"Bearer {token}"},
            json={"cycle_id": cycle_id},
        )
        assert resp_neo_act.status_code == 409
        assert len(recorded_calls) == 0


# ==============================================================================
# 10. ZERO GEMINI CALLS, NO IN-FLIGHT LOCKS, NO LEDGER CORRUPTION ON REFUSAL
# ==============================================================================


def test_10_zero_gemini_calls_and_no_in_flight_locks_or_ledger_corruption_on_refusal(
    tmp_path,
):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_10.db")
    patient_id = "pat_c4e4_10"
    cycle_id = "cycle_c4e4_10"

    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=False,
            systolic=122,
            diastolic=78,
            pulse=None,
            spo2=98,
            seed_labs=True,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_10",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        resp = client.post(
            "/api/v1/client/cascade/run-primary",
            headers={
                "Authorization": f"Bearer {token}",
                "Idempotency-Key": f"run_primary_{cycle_id}",
            },
        )
        assert resp.status_code == 409
        detail = resp.json()["detail"]
        assert set(detail["missing_requirements"]) == {
            "missing_anamnesis",
            "missing_vitals",
        }
        assert len(recorded_calls) == 0
        assert cycle_id not in _ACTIVE_PRIMARY_CONSILIUM_TASKS

    with SessionLocal() as check_db:
        svc = PrimaryConsiliumService(db=check_db)
        rt_status = svc.get_primary_consilium_runtime_status(cycle_id)
        assert rt_status["is_primary_consilium_in_flight"] is False
        assert rt_status["primary_consilium_status"] == "idle"
        assert rt_status["primary_consilium_stage"] == "idle"
        assert rt_status["primary_consilium_completed_specialists"] == []
        ocr_reports = ModelReportRepository(check_db).list_server_only(
            cycle_id=cycle_id,
            report_type=PREPARATORY_OCR_REPORT_TYPE,
        )
        assert len(ocr_reports) == 1
        assert ocr_reports[0].content["shared_labs_table"]["hemoglobin"] == "146 g/L"


# ==============================================================================
# 11. IDEMPOTENCY AND IN-FLIGHT RECOVERY PRESERVED
# ==============================================================================


def test_11_idempotent_replay_of_completed_cycle_returns_cached_without_reexecuting(
    tmp_path,
):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_11.db")
    patient_id = "pat_c4e4_11"
    cycle_id = "cycle_c4e4_11"

    with SessionLocal() as db:
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_id,
            patient_id=patient_id,
            seed_m1=True,
            systolic=122,
            diastolic=78,
            pulse=64,
            spo2=98,
            seed_labs=True,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_11",
            patient_id=patient_id,
            scopes=["cascade:read", "cascade:run"],
        )
        headers = {
            "Authorization": f"Bearer {token}",
            "Idempotency-Key": f"run_primary_{cycle_id}",
        }

        first_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert first_resp.status_code == 200
        assert len(recorded_calls) == 10

        # Second call with same Idempotency-Key returns cached completed reports with 0 new Gemini calls
        second_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
        assert second_resp.status_code == 200
        assert second_resp.json()["cycle_id"] == cycle_id
        assert len(recorded_calls) == 10


# ==============================================================================
# 12. CROSS-PATIENT AND CROSS-CYCLE VITALS & LABS ISOLATION
# ==============================================================================


def test_12_cross_patient_and_cross_cycle_vitals_and_labs_isolation(tmp_path):
    _, SessionLocal = _create_test_db_engine(tmp_path, "c4e4_12.db")
    patient_a = "pat_c4e4_12_A"
    patient_b = "pat_c4e4_12_B"
    cycle_a_old = "cycle_c4e4_12_A_old"
    cycle_a_active = "cycle_c4e4_12_A_active"
    cycle_b_active = "cycle_c4e4_12_B_active"

    with SessionLocal() as db:
        # Patient B has full M1, 4 Vitals, and Labs
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_b_active,
            patient_id=patient_b,
            seed_m1=True,
            systolic=118,
            diastolic=75,
            pulse=60,
            spo2=99,
            seed_labs=True,
        )
        # Patient A's archived old cycle has full M1, 4 Vitals, and Labs
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_a_old,
            patient_id=patient_a,
            seed_m1=True,
            systolic=120,
            diastolic=76,
            pulse=62,
            spo2=98,
            seed_labs=True,
        )
        MedicalCycleRepository(db).update_status(cycle_a_old, "completed")

        # Patient A's current active cycle has ONLY M1 (no Vitals, no Labs)
        _seed_cycle_with_configurable_context(
            db,
            cycle_id=cycle_a_active,
            patient_id=patient_a,
            seed_m1=True,
            systolic=None,
            diastolic=None,
            pulse=None,
            spo2=None,
            seed_labs=False,
        )

    recorded_calls: List[Dict[str, Any]] = []
    gateway = _build_consilium_mock_gateway(recorded_calls)
    _attach_test_overrides(SessionLocal, gateway)

    with TestClient(app) as client:
        token_a = _get_device_jwt_with_scopes(
            client,
            device_id="dev_c4e4_12_A",
            patient_id=patient_a,
            scopes=["cascade:read", "cascade:run"],
        )
        headers_a = {
            "Authorization": f"Bearer {token_a}",
            "Idempotency-Key": f"run_primary_{cycle_a_active}",
        }

        status_a = client.get("/api/v1/client/cascade/status", headers=headers_a).json()
        assert status_a["active_cycle_id"] == cycle_a_active
        assert status_a["has_preparatory_vitals"] is False
        assert status_a["has_preparatory_labs"] is False
        assert status_a["is_consilium_ready"] is False
        assert set(status_a["consilium_missing_requirements"]) == {
            "missing_vitals",
            "missing_verified_labs",
        }

        run_a = client.post("/api/v1/client/cascade/run-primary", headers=headers_a)
        assert run_a.status_code == 409
        assert set(run_a.json()["detail"]["missing_requirements"]) == {
            "missing_vitals",
            "missing_verified_labs",
        }
        assert len(recorded_calls) == 0
