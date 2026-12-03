from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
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
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.pairing_repository import PairingRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_cascade import get_gemini_gateway
from app.schemas.consilium import (
    AnamnesisModelOutput,
    AnamnesisOrganFact,
    AnamnesisSystemLogicMap,
    AnamnesisTrainingSandbox,
    AnamnesisUserView,
    FlashMasterOutput,
    NeoFlashMasterOutput,
    NeoProMasterOutput,
    NeoSystemAgentOutput,
    ProMasterOutput,
    SYSTEM_KEYS,
    SYSTEM_TITLES,
    SystemAgentOutput,
)
from app.schemas.privacy import PrivacyLevel
from app.services.gemini_gateway import GeminiGateway, GeminiGatewayError, GeminiModelRole
from app.services.primary_consilium_service import (
    NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    RAW_USER_ANAMNESIS_REPORT_TYPE,
)


def _build_m1_output(tag: str = "CYCLE_1") -> AnamnesisModelOutput:
    fact = AnamnesisOrganFact(
        data=f"Structured organ fact [{tag}]",
        internal_comment=f"Internal M1 comment [{tag}]",
    )
    return AnamnesisModelOutput(
        user_view=AnamnesisUserView(summary=f"M1 User Summary [{tag}]"),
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
            raw_diagnostic_hypothesis=f"Hypothesis [{tag}]",
            data_gap_analysis=f"Gap analysis [{tag}]",
            error_probability="Low",
        ),
    )


def _build_initial_specialist_output(tag: str = "CYCLE_1") -> SystemAgentOutput:
    return SystemAgentOutput.model_validate({
        "system_view": {"isolated_labs": {"marker": f"normal_{tag}"}},
        "system_logic": {"system_general_shelf": f"Initial system general shelf [{tag}]"},
        "training_sandbox": {"system_training_shelf": f"Initial system training shelf [{tag}]"},
    })


def _build_initial_flash_output(tag: str = "CYCLE_1") -> FlashMasterOutput:
    return FlashMasterOutput.model_validate({
        "flash_general_shelf": f"Initial Deputy Flash general shelf [{tag}]",
        "flash_training_shelf": f"Initial Deputy Flash training shelf [{tag}]",
        "user_system_reports": {
            k: f"Initial user report for {SYSTEM_TITLES[k]} [{tag}]. Normal baseline parameters."
            for k in SYSTEM_KEYS
        },
    })


def _build_initial_pro_output(tag: str = "CYCLE_1", approved: bool = True) -> ProMasterOutput:
    return ProMasterOutput.model_validate({
        "vitals_thresholds": {
            "min_pessimum_bpm": 48,
            "max_pessimum_bpm": 115,
            "max_spike_delta_bpm": 25,
            "clinical_rationale": f"Initial Pro thresholds [{tag}]",
        },
        "pro_general_shelf": f"Initial Pro general strategy [{tag}]",
        "pro_training_shelf": f"Initial Pro training sandbox [{tag}]",
        "user_overall_report": {
            "title": f"Initial Health Strategy [{tag}]",
            "summary": f"Overall baseline health assessment completed [{tag}].",
            "highlights": [f"Baseline highlight 1 [{tag}]", f"Baseline highlight 2 [{tag}]"],
        },
        "flash_quality_review": {
            "approved_for_publication": approved,
            "rejection_reason": None if approved else "Rejected by Chief Pro in test",
            "corrected_user_system_reports": {},
        },
    })


def _build_neo_specialist_output(tag: str = "NEO_CYCLE_2") -> NeoSystemAgentOutput:
    return NeoSystemAgentOutput.model_validate({
        "system_view": {"isolated_labs": {"marker": f"neo_normal_{tag}"}},
        "system_logic": {"system_general_shelf": f"Neo reassessment general shelf [{tag}]"},
        "training_sandbox": {"system_training_shelf": f"Neo reassessment training shelf [{tag}]"},
    })


def _build_neo_flash_output(tag: str = "NEO_CYCLE_2") -> NeoFlashMasterOutput:
    return NeoFlashMasterOutput.model_validate({
        "flash_general_shelf": f"Neo Deputy Flash general synthesis [{tag}]",
        "flash_training_shelf": f"Neo Deputy Flash training sandbox [{tag}]",
        "user_system_reports": {
            k: f"Neo reassessment user report for {SYSTEM_TITLES[k]} [{tag}]. Positive longitudinal dynamics."
            for k in SYSTEM_KEYS
        },
    })


def _build_neo_pro_output(tag: str = "NEO_CYCLE_2", approved: bool = True) -> NeoProMasterOutput:
    return NeoProMasterOutput.model_validate({
        "vitals_thresholds": {
            "min_pessimum_bpm": 46,
            "max_pessimum_bpm": 118,
            "max_spike_delta_bpm": 26,
            "clinical_rationale": f"Neo Pro updated thresholds [{tag}]",
        },
        "pro_general_shelf": f"Neo Pro updated Athena strategy [{tag}]",
        "pro_training_shelf": f"Neo Pro updated training sandbox [{tag}]",
        "user_overall_report": {
            "title": f"Comprehensive Neo Reassessment [{tag}]",
            "summary": f"Longitudinal reassessment completed with updated recommendations [{tag}].",
            "highlights": [f"Neo highlight 1 [{tag}]", f"Neo highlight 2 [{tag}]"],
        },
        "flash_quality_review": {
            "approved_for_publication": approved,
            "rejection_reason": None if approved else "Neo Chief Pro rejected publication",
            "corrected_user_system_reports": {},
        },
    })


class MockLifecycleGateway(GeminiGateway):
    """Deterministic mock GeminiGateway tracking M1, Initial Consilium, and Neo Consilium calls."""

    def __init__(self) -> None:
        super().__init__(api_key="test-mock-key-c1c1")
        self.calls: List[Dict[str, Any]] = []
        self.m1_calls = 0
        self.initial_consilium_calls = 0
        self.neo_consilium_calls = 0
        self.fail_next_m1 = False
        self.pro_approved = True

    async def generate_structured(
        self,
        prompt: str,
        response_schema: Any,
        model: GeminiModelRole = GeminiModelRole.FLASH,
        temperature: float = 0.0,
    ) -> Any:
        schema_name = getattr(response_schema, "__name__", str(response_schema))
        self.calls.append({"schema": schema_name, "model": model, "prompt": prompt})

        if schema_name == "AnamnesisModelOutput":
            if self.fail_next_m1:
                self.fail_next_m1 = False
                raise GeminiGatewayError("Simulated transient M1 error")
            self.m1_calls += 1
            return _build_m1_output(tag=f"M1_CALL_{self.m1_calls}")

        if schema_name == "SystemAgentOutput":
            self.initial_consilium_calls += 1
            return _build_initial_specialist_output()
        if schema_name == "FlashMasterOutput":
            self.initial_consilium_calls += 1
            return _build_initial_flash_output()
        if schema_name == "ProMasterOutput":
            self.initial_consilium_calls += 1
            return _build_initial_pro_output(approved=self.pro_approved)

        if schema_name == "NeoSystemAgentOutput":
            self.neo_consilium_calls += 1
            return _build_neo_specialist_output()
        if schema_name == "NeoFlashMasterOutput":
            self.neo_consilium_calls += 1
            return _build_neo_flash_output()
        if schema_name == "NeoProMasterOutput":
            self.neo_consilium_calls += 1
            return _build_neo_pro_output(approved=self.pro_approved)

        raise AssertionError(f"Unexpected schema requested in MockLifecycleGateway: {schema_name}")


def _cycle_1_full_answers() -> Dict[str, Any]:
    return {
        "age_confirmation": "Confirmed",
        "gender": "Male",
        "age": 34,
        "height": 180,
        "weight": 82,
        "weight_change_status": "Stable",
        "nicotine_status": "Never",
        "alcohol_status": "No",
        "spec_factors": "None",
        "sleep_quality": "Good",
        "sleep_duration": "7–8 hours",
        "diet_types": "Balanced",
        "diet_habits": "Regular",
        "drinks_total_volume": "1.5–2 liters",
        "gi_signals": "None",
        "work_type": "Sedentary",
        "work_occupation": "Software Architect",
        "work_stress": "Moderate",
        "sport_level": "Light",
        "chronic_diseases": "No",
        "recent_illness": "No",
        "critical_infections": "No chronic infections (Negative)",
        "heredity_risks": "No",
        "medications": "No",
    }


def _cycle_2_neo_full_answers() -> Dict[str, Any]:
    return {
        "age_confirmation": "Confirmed",
        "gender": "Male",
        "age": 35,
        "height": 180,
        "weight": 76,
        "weight_change_status": "Lost",
        "weight_change_amount": 6,
        "weight_change_intentional": "Yes, intentional",
        "nicotine_status": "Never",
        "alcohol_status": "No",
        "spec_factors": "None",
        "sleep_quality": "Good",
        "sleep_duration": "8+ hours",
        "sleep_symptoms": ["None of the above"],
        "diet_types": "Mediterranean",
        "diet_habits": "Regular 3 meals",
        "diet_meals_per_day": "3",
        "drinks_total_volume": "2–2.5 liters",
        "gi_signals": "None",
        "work_type": "Mixed",
        "work_occupation": "Principal Systems Architect",
        "work_stress": "Low",
        "sport_level": "Active",
        "activity_days_per_week": "3–4 days",
        "activity_duration_minutes": "45–60 min",
        "activity_types": ["Running / jogging", "Strength training"],
        "chronic_diseases": "No",
        "recent_illness": "No",
        "critical_infections": "No chronic infections (Negative)",
        "heredity_risks": "No",
        "medications": "Yes",
        "medications_status": "Yes",
        "medication_categories": ["Vitamins"],
        "medication_details": {
            "Vitamins": {
                "names": "Vitamin D3 2000 IU, Magnesium Citrate",
                "course": "Daily morning maintenance",
            }
        },
    }


@pytest.fixture(scope="function")
def c1c1_env(tmp_path):
    orig_jwt = settings.jwt_secret
    orig_pair = settings.pairing_secret
    settings.jwt_secret = "test_jwt_secret_c1c1_neo_lifecycle_12345!"
    settings.pairing_secret = "test_pairing_secret_c1c1_neo_lifecycle_12345!"

    db_file = tmp_path / "test_c1c1_neo_lifecycle.db"
    eng = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    def _override_get_db():
        with LocalSession() as s:
            yield s

    mock_gw = MockLifecycleGateway()
    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: mock_gw
    orig_engine = getattr(app.state, "engine", None)
    orig_backup = getattr(app.state, "backup_dir", None)
    app.state.engine = eng
    app.state.backup_dir = tmp_path / "backups"

    db_sess = None
    try:
        with TestClient(app) as client:
            db_sess = LocalSession()
            yield client, db_sess, mock_gw
    finally:
        app.dependency_overrides.clear()
        app.state.engine = orig_engine
        if orig_backup is not None:
            app.state.backup_dir = orig_backup
        elif hasattr(app.state, "backup_dir"):
            delattr(app.state, "backup_dir")
        if db_sess is not None:
            db_sess.close()
        eng.dispose()
        settings.jwt_secret = orig_jwt
        settings.pairing_secret = orig_pair


def _pair_patient_device(
    client: TestClient,
    db: Session,
    *,
    patient_id: str,
    device_id: str,
    code: str,
) -> Dict[str, str]:
    if not PatientRepository(db).get(patient_id):
        PatientRepository(db).create(patient_id=patient_id, status="active")
    PairingRepository(db).create_code(patient_id=patient_id, raw_code_override=code)
    db.commit()
    resp = client.post(
        "/api/v1/auth/pair",
        json={
            "pairing_code": code,
            "device_name": f"Device {device_id}",
            "platform": "android",
            "device_id": device_id,
        },
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


# ==============================================================================
# 1. FULL SERVER LIFECYCLE: INITIAL -> M1 -> PRIMARY -> NEO START -> 16 CARDS ->
#    NEO M1 -> NEO CONSILIUM -> NEO ACTIVATION (SCENARIOS A, B, D, E, F, H, J)
# ==============================================================================

def test_c1c1_full_initial_to_neo_reassessment_server_lifecycle(c1c1_env) -> None:
    client, db_sess, gw = c1c1_env
    headers = _pair_patient_device(
        client, db_sess, patient_id="pat_c1c1_full", device_id="dev_c1c1_1", code="101010"
    )

    # --- STEP 1: Save 16 cards in Initial Cycle 1 ---
    c1_answers = _cycle_1_full_answers()
    expected_ver: Optional[int] = None
    for card_idx in range(1, 17):
        put_resp = client.put(
            "/api/v1/client/anamnesis/draft",
            headers=headers,
            json={
                "answers": {**c1_answers, "anamnesis_last_page": card_idx},
                "last_completed_card": card_idx,
                "client_sequence": card_idx,
                "expected_version": expected_ver,
            },
        )
        assert put_resp.status_code == 200, put_resp.text
        expected_ver = put_resp.json()["draft_version"]
        assert expected_ver == card_idx

    # --- STEP 2: FINISH Cycle 1 -> M1 ---
    m1_c1 = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": c1_answers},
    )
    assert m1_c1.status_code == 200, m1_c1.text
    cycle_1_id = m1_c1.json()["cycle_id"]
    assert gw.m1_calls == 1

    draft_after_c1_m1 = client.get("/api/v1/client/anamnesis/draft", headers=headers)
    assert draft_after_c1_m1.status_code == 200
    assert draft_after_c1_m1.json()["is_finalized"] is True

    from tests.readiness_fixtures import seed_clinical_readiness

    seed_clinical_readiness(db_sess, cycle_1_id)

    # --- STEP 3: Run Primary Consilium for Cycle 1 ---
    prim_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
    assert prim_resp.status_code == 200, prim_resp.text
    assert prim_resp.json()["mode"] == "initial"
    assert prim_resp.json()["cycle_id"] == cycle_1_id
    assert gw.initial_consilium_calls == 10  # 8 Flash-Lite + 1 Flash + 1 Pro

    # --- STEP 4: Start Neo Reassessment (Scenario A & D) ---
    neo_start = client.post("/api/v1/cycle/start-neo-reassessment", headers=headers)
    assert neo_start.status_code == 200, neo_start.text
    neo_start_data = neo_start.json()
    cycle_2_id = neo_start_data["cycle_id"]
    assert cycle_2_id != cycle_1_id
    assert neo_start_data["previous_cycle_id"] == cycle_1_id
    assert neo_start_data["status"] == "pending_reassessment"
    assert neo_start_data["is_pending_reassessment"] is True
    assert neo_start_data["draft_version"] == 0

    # Scenario D: Repeated start-neo-reassessment is idempotent (0 extra cycles)
    neo_start_repeat = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers)
    assert neo_start_repeat.status_code == 200
    assert neo_start_repeat.json()["cycle_id"] == cycle_2_id
    db_sess.expire_all()
    all_cycles = MedicalCycleRepository(db_sess).list_by_patient("pat_c1c1_full")
    assert len(all_cycles) == 2

    # Scenario H (pre-card): GET /anamnesis/draft right after Neo start returns unfinalized
    # editable draft prefilled from Cycle 1's raw_user_anamnesis (NEO-03)
    draft_neo_init = client.get("/api/v1/client/anamnesis/draft", headers=headers)
    assert draft_neo_init.status_code == 200
    assert draft_neo_init.json()["exists"] is True
    assert draft_neo_init.json()["is_finalized"] is False
    assert draft_neo_init.json()["draft_version"] == 0
    assert draft_neo_init.json()["last_completed_card"] == 0
    assert draft_neo_init.json()["is_returning_cycle"] is True
    assert draft_neo_init.json()["returning_banner_dismissed"] is False
    assert draft_neo_init.json()["has_prefilled_answers"] is True
    assert draft_neo_init.json()["prefilled_from_cycle_id"] == cycle_1_id
    assert draft_neo_init.json()["answers"]["gender"] == c1_answers["gender"]
    assert draft_neo_init.json()["answers"]["age"] == c1_answers["age"]
    assert draft_neo_init.json()["answers"]["medications"] == c1_answers["medications"]

    # --- STEP 5: Save Card 1..16 of Neo without HTTP 409 (Scenario A & B) ---
    # Notice: even if client sends stale expected_version=16 from Cycle 1 or client_sequence=1 on Card 1,
    # Card 1 succeeds cleanly with 200 OK and draft_version=1!
    c2_answers = _cycle_2_neo_full_answers()
    put_neo_card_1 = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "gender": "Male",
                "age": 35,
                "anamnesis_last_page": 1,
            },
            "last_completed_card": 1,
            "client_sequence": 1,
            "expected_version": 16,  # Simulating client that still held Cycle 1's pre-M1 version
        },
    )
    assert put_neo_card_1.status_code == 200, put_neo_card_1.text
    assert put_neo_card_1.json()["draft_version"] == 1
    assert put_neo_card_1.json()["is_finalized"] is False

    # Repeated start-neo-reassessment after Card 1 is saved MUST NOT wipe out Card 1!
    neo_start_after_c1 = client.post("/api/v1/cycle/start-neo-reassessment", headers=headers)
    assert neo_start_after_c1.status_code == 200
    assert neo_start_after_c1.json()["draft_version"] == 1

    # Save Cards 2..16 progressively (Scenario B)
    neo_expected_ver = 1
    for card_idx in range(2, 17):
        put_neo = client.put(
            "/api/v1/client/anamnesis/draft",
            headers=headers,
            json={
                "answers": {**c2_answers, "anamnesis_last_page": card_idx},
                "last_completed_card": card_idx,
                "client_sequence": card_idx,
                "expected_version": neo_expected_ver,
            },
        )
        assert put_neo.status_code == 200, put_neo.text
        neo_expected_ver = put_neo.json()["draft_version"]
        assert neo_expected_ver == card_idx

    # Scenario H (mid/completed draft recovery): Re-fetch draft and status as upon re-auth / restart
    recovered_draft = client.get("/api/v1/client/anamnesis/draft", headers=headers)
    assert recovered_draft.status_code == 200
    assert recovered_draft.json()["draft_version"] == 16
    assert recovered_draft.json()["last_completed_card"] == 16
    assert recovered_draft.json()["is_finalized"] is False
    assert recovered_draft.json()["answers"]["weight"] == 76
    assert recovered_draft.json()["answers"]["work_occupation"] == "Principal Systems Architect"

    # --- STEP 6: FINISH Neo Cycle 2 -> Neo M1 & Idempotency (Scenario E) ---
    m1_c2 = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": c2_answers},
    )
    assert m1_c2.status_code == 200, m1_c2.text
    assert m1_c2.json()["cycle_id"] == cycle_2_id
    assert m1_c2.json()["intake_version"] == 1
    assert gw.m1_calls == 2  # 1 for Cycle 1 + 1 for Cycle 2

    # Scenario E: Repeated FINISH in Neo is idempotent (0 extra M1 calls)
    m1_c2_repeat = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": c2_answers},
    )
    assert m1_c2_repeat.status_code == 200
    assert m1_c2_repeat.json()["cycle_id"] == cycle_2_id
    assert m1_c2_repeat.json()["intake_version"] == 1
    assert gw.m1_calls == 2

    # Guard check: calling activate-neo BEFORE Neo Consilium is prepared MUST fail with 409
    premature_act = client.post("/api/v1/client/cascade/activate-neo", headers=headers)
    assert premature_act.status_code == 409

    # Before Neo Consilium runs, reassessment_status is "pending_reassessment"
    status_before_cons = client.get("/api/v1/client/cascade/status", headers=headers)
    assert status_before_cons.status_code == 200
    assert status_before_cons.json()["is_neo_reassessment"] is True
    assert status_before_cons.json()["reassessment_status"] == "pending_reassessment"

    seed_clinical_readiness(db_sess, cycle_2_id)

    # --- STEP 7: Run Neo Consilium ---
    neo_cons_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
    assert neo_cons_resp.status_code == 200, neo_cons_resp.text
    assert neo_cons_resp.json()["mode"] == "neo_reassessment"
    assert neo_cons_resp.json()["cycle_id"] == cycle_2_id
    assert gw.neo_consilium_calls == 10  # 8 Neo Flash-Lite + 1 Neo Flash + 1 Neo Pro

    # After Neo Consilium runs (before activate-neo), reassessment_status is "prepared"
    status_before_act = client.get("/api/v1/client/cascade/status", headers=headers)
    assert status_before_act.status_code == 200
    assert status_before_act.json()["is_neo_reassessment"] is True
    assert status_before_act.json()["reassessment_status"] == "prepared"
    assert status_before_act.json()["is_primary_consilium_completed"] is False

    # --- STEP 8: Activate Neo Consilium & Idempotent Replay (Scenario J) ---
    calls_before_act = len(gw.calls)
    act_resp = client.post(
        "/api/v1/client/cascade/activate-neo",
        headers={**headers, "Idempotency-Key": "idem_act_neo_c1c1"},
        json={"cycle_id": cycle_2_id},
    )
    assert act_resp.status_code == 200, act_resp.text
    act_data = act_resp.json()
    assert act_data["success"] is True
    assert act_data["cycle_id"] == cycle_2_id
    assert act_data["status"] == "active"
    assert act_data["is_idempotent_replay"] is False
    assert len(gw.calls) == calls_before_act  # 0 LLM calls during activation!

    # Scenario J: Repeated activate-neo returns 200 with X-Aegis-Idempotent-Replay: true and 0 new reports/LLM calls
    db_sess.expire_all()
    report_count_after_first_act = (
        db_sess.query(ModelReport).filter(ModelReport.cycle_id == cycle_2_id).count()
    )
    act_repeat = client.post(
        "/api/v1/client/cascade/activate-neo",
        headers={**headers, "Idempotency-Key": "idem_act_neo_c1c1"},
        json={"cycle_id": cycle_2_id},
    )
    assert act_repeat.status_code == 200, act_repeat.text
    assert act_repeat.headers.get("x-aegis-idempotent-replay") == "true"
    assert act_repeat.json()["is_idempotent_replay"] is True
    assert len(gw.calls) == calls_before_act
    db_sess.expire_all()
    assert (
        db_sess.query(ModelReport).filter(ModelReport.cycle_id == cycle_2_id).count()
        == report_count_after_first_act
    )

    # Verify post-activation status
    status_after_act = client.get("/api/v1/client/cascade/status", headers=headers)
    assert status_after_act.status_code == 200
    assert status_after_act.json()["active_cycle_id"] == cycle_2_id
    assert status_after_act.json()["is_primary_consilium_completed"] is True

    # --- STEP 9: Verify Historical Preservation of Cycle 1 vs Cycle 2 (Scenario F) ---
    db_sess.expire_all()
    report_repo = ModelReportRepository(db_sess)
    c1_raw = report_repo.list_server_only(cycle_1_id, report_type=RAW_USER_ANAMNESIS_REPORT_TYPE)
    c2_raw = report_repo.list_server_only(cycle_2_id, report_type=RAW_USER_ANAMNESIS_REPORT_TYPE)
    assert len(c1_raw) == 1
    assert len(c2_raw) == 1
    assert c1_raw[0].content["answers"]["weight"] == 82
    assert c1_raw[0].content["answers"]["work_occupation"] == "Software Architect"
    assert c2_raw[0].content["answers"]["weight"] == 76
    assert c2_raw[0].content["answers"]["work_occupation"] == "Principal Systems Architect"

    c1_m1 = report_repo.list_server_only(cycle_1_id, report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE)
    c2_m1 = report_repo.list_server_only(cycle_2_id, report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE)
    assert len(c1_m1) == 1
    assert len(c2_m1) == 1
    assert "M1_CALL_1" in c1_m1[0].content["user_view"]["summary"]
    assert "M1_CALL_2" in c2_m1[0].content["user_view"]["summary"]

    # Verify SERVER_ONLY vs CLIENT_FACING isolation on Cycle 2
    c2_client_reports = report_repo.list_client_facing(cycle_2_id)
    assert len(c2_client_reports) == 9  # 1 user_overall_report + 8 system_user_report_*
    for cr in c2_client_reports:
        assert cr.privacy_level == PrivacyLevel.CLIENT_FACING.value
        assert cr.report_type not in (
            RAW_USER_ANAMNESIS_REPORT_TYPE,
            PREPARATORY_ANAMNESIS_REPORT_TYPE,
            NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
            "chief_physician_internal",
            "deputy_chief_physician_internal",
        )


# ==============================================================================
# 2. SCENARIO C, G, I: VERSION CONFLICT DETECTION IN NEO, PATIENT ISOLATION,
#    AND MID-NEO FAILURE / RESTART RESILIENCE
# ==============================================================================

def test_c1c1_scenarios_c_g_i_version_conflict_patient_isolation_and_mid_neo_resilience(
    c1c1_env,
) -> None:
    client, db_sess, gw = c1c1_env

    headers_a = _pair_patient_device(
        client, db_sess, patient_id="pat_c1c1_iso_a", device_id="dev_iso_a", code="202020"
    )
    headers_b = _pair_patient_device(
        client, db_sess, patient_id="pat_c1c1_iso_b", device_id="dev_iso_b", code="303030"
    )

    # Complete Cycle 1 (M1 + Primary Consilium) for Patient A
    c1_a = _cycle_1_full_answers()
    m1_a = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers_a,
        json={"answers": c1_a},
    )
    assert m1_a.status_code == 200
    from tests.readiness_fixtures import seed_clinical_readiness

    seed_clinical_readiness(db_sess, m1_a.json()["cycle_id"])
    prim_a = client.post("/api/v1/client/cascade/run-primary", headers=headers_a)
    assert prim_a.status_code == 200

    # Patient B saves an initial draft on Card 3 (never starts Neo)
    put_b = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_b,
        json={
            "answers": {"age_confirmation": "Confirmed", "gender": "Female", "age": 28},
            "last_completed_card": 3,
            "client_sequence": 1,
        },
    )
    assert put_b.status_code == 200
    assert put_b.json()["draft_version"] == 1

    # Patient A starts Neo Reassessment
    neo_a = client.post("/api/v1/cycle/start-neo-reassessment", headers=headers_a)
    assert neo_a.status_code == 200
    neo_cycle_a = neo_a.json()["cycle_id"]

    # --- Scenario G: Verify Patient B is 100% isolated from Patient A's Neo transition ---
    draft_b_check = client.get("/api/v1/client/anamnesis/draft", headers=headers_b)
    assert draft_b_check.status_code == 200
    assert draft_b_check.json()["draft_version"] == 1
    assert draft_b_check.json()["last_completed_card"] == 3
    assert draft_b_check.json()["answers"]["gender"] == "Female"

    # --- Scenario C: Genuine optimistic version conflict detection inside Neo ---
    # Save Card 1 (version -> 1) and Card 2 (version -> 2) for Patient A in Neo
    r1 = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {"age_confirmation": "Confirmed", "gender": "Male", "age": 35},
            "last_completed_card": 1,
            "client_sequence": 1,
        },
    )
    assert r1.status_code == 200
    assert r1.json()["draft_version"] == 1

    r2 = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "gender": "Male",
                "age": 35,
                "height": 180,
                "weight": 77,
            },
            "last_completed_card": 2,
            "client_sequence": 2,
            "expected_version": 1,
        },
    )
    assert r2.status_code == 200
    assert r2.json()["draft_version"] == 2

    # Stale expected_version=1 when server is at draft_version=2 MUST return HTTP 409 version_conflict
    stale_conflict = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {
                "age_confirmation": "Confirmed",
                "gender": "Male",
                "age": 35,
                "height": 180,
                "weight": 90,
            },
            "last_completed_card": 2,
            "client_sequence": 3,
            "expected_version": 1,
        },
    )
    assert stale_conflict.status_code == 409
    assert stale_conflict.json()["detail"]["reason"] == "version_conflict"
    assert stale_conflict.json()["detail"]["server_draft_version"] == 2

    # Saving with current expected_version=2 succeeds (draft_version -> 3)
    r3_ok = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {
                **_cycle_2_neo_full_answers(),
                "anamnesis_last_page": 8,
            },
            "last_completed_card": 8,
            "client_sequence": 3,
            "expected_version": 2,
        },
    )
    assert r3_ok.status_code == 200
    assert r3_ok.json()["draft_version"] == 3

    # --- Scenario I: Failure in the middle of Neo / M1 transient failure does NOT destroy saved Neo draft ---
    gw.fail_next_m1 = True
    m1_fail = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers_a,
        json={"answers": _cycle_2_neo_full_answers()},
    )
    assert m1_fail.status_code == 503

    # Saved Neo draft (Card 8, version 3) is completely intact and unfinalized!
    draft_after_fail = client.get("/api/v1/client/anamnesis/draft", headers=headers_a)
    assert draft_after_fail.status_code == 200
    assert draft_after_fail.json()["exists"] is True
    assert draft_after_fail.json()["is_finalized"] is False
    assert draft_after_fail.json()["draft_version"] == 3
    assert draft_after_fail.json()["last_completed_card"] == 8
    assert draft_after_fail.json()["answers"]["weight"] == 76

    # Continue from Card 8 -> Card 16 and finish Neo M1 cleanly
    r16_ok = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers_a,
        json={
            "answers": {
                **_cycle_2_neo_full_answers(),
                "anamnesis_last_page": 16,
            },
            "last_completed_card": 16,
            "client_sequence": 4,
            "expected_version": 3,
        },
    )
    assert r16_ok.status_code == 200
    assert r16_ok.json()["draft_version"] == 4

    m1_recovered = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers_a,
        json={"answers": _cycle_2_neo_full_answers()},
    )
    assert m1_recovered.status_code == 200
    assert m1_recovered.json()["cycle_id"] == neo_cycle_a


# ==============================================================================
# 3. NEO QUALITY GATE REJECTION GUARD & SELF-HEALING DRAFT TRANSITION
# ==============================================================================

def test_c1c1_neo_quality_rejection_blocks_activation_and_self_healing_draft(
    c1c1_env,
) -> None:
    client, db_sess, gw = c1c1_env
    headers = _pair_patient_device(
        client, db_sess, patient_id="pat_c1c1_qgate", device_id="dev_qgate", code="404040"
    )

    # 1. Cycle 1 M1 + Primary Consilium
    m1_qgate_c1 = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": _cycle_1_full_answers()},
    )
    assert m1_qgate_c1.status_code == 200
    from tests.readiness_fixtures import seed_clinical_readiness

    seed_clinical_readiness(db_sess, m1_qgate_c1.json()["cycle_id"])
    assert client.post("/api/v1/client/cascade/run-primary", headers=headers).status_code == 200

    # 2. Start Neo Reassessment -> Cycle 2
    neo_start = client.post("/api/v1/cycle/start-neo-reassessment", headers=headers)
    assert neo_start.status_code == 200
    cycle_2_id = neo_start.json()["cycle_id"]

    # Simulate a legacy state where AnamnesisDraft row still had is_finalized=True from Cycle 1
    draft_row = db_sess.query(AnamnesisDraft).filter_by(patient_id="pat_c1c1_qgate").first()
    assert draft_row is not None
    draft_row.is_finalized = True
    draft_row.finalized_cycle_id = neo_start.json()["previous_cycle_id"]
    draft_row.draft_version = 17
    draft_row.client_sequence = 16
    db_sess.commit()

    # PUT /anamnesis/draft self-heals when active cycle is pending_reassessment without M1
    put_healed = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "answers": {**_cycle_2_neo_full_answers(), "anamnesis_last_page": 1},
            "last_completed_card": 1,
            "client_sequence": 1,
        },
    )
    assert put_healed.status_code == 200, put_healed.text
    assert put_healed.json()["is_finalized"] is False
    assert put_healed.json()["draft_version"] == 1

    # 3. Complete Neo M1
    assert client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": _cycle_2_neo_full_answers()},
    ).status_code == 200
    seed_clinical_readiness(db_sess, cycle_2_id)

    # 4. Chief Pro rejects Neo Consilium publication -> 422 Unprocessable Entity
    gw.pro_approved = False
    rejected_cons = client.post("/api/v1/client/cascade/run-primary", headers=headers)
    assert rejected_cons.status_code == 422

    # activate-neo MUST reject activation of failed/unprepared Neo Consilium with 409
    rejected_act = client.post(
        "/api/v1/client/cascade/activate-neo",
        headers=headers,
        json={"cycle_id": cycle_2_id},
    )
    assert rejected_act.status_code == 409

    # Zero client-facing reports published for Cycle 2 after rejection
    db_sess.expire_all()
    assert len(ModelReportRepository(db_sess).list_client_facing(cycle_2_id)) == 0

    # 5. Chief Pro approves on retry -> Neo Consilium prepared -> activate-neo succeeds
    gw.pro_approved = True
    ok_cons = client.post("/api/v1/client/cascade/run-primary", headers=headers)
    assert ok_cons.status_code == 200

    ok_act = client.post(
        "/api/v1/client/cascade/activate-neo",
        headers=headers,
        json={"cycle_id": cycle_2_id},
    )
    assert ok_act.status_code == 200
    assert ok_act.json()["status"] == "active"
