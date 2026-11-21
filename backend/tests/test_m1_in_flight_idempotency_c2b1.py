from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any, Dict, List, Optional
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.base import Base
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.pairing_repository import PairingRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_cascade import get_gemini_gateway, get_server_now_provider
from app.schemas.anamnesis_draft import (
    AnamnesisDraftAnswers,
    compute_canonical_draft_hash,
    compute_canonical_m1_payload_hash,
    normalize_canonical_json_value,
)
from app.schemas.consilium import (
    AegisAgentRole,
    AnamnesisModelOutput,
    AnamnesisOrganFact,
    AnamnesisQuestionnaireAnswers,
    AnamnesisSystemLogicMap,
    AnamnesisTrainingSandbox,
    AnamnesisUserView,
)
from app.schemas.privacy import PrivacyLevel
from app.services.gemini_gateway import GeminiGatewayError
from app.services.neo_cycle_service import NeoCycleService
from app.services.primary_consilium_service import (
    ANAMNESIS_M1_IN_FLIGHT_LOCK_REPORT_TYPE,
    NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    RAW_USER_ANAMNESIS_REPORT_TYPE,
    ConsiliumAnamnesisLockedError,
    ConsiliumConcurrencyConflictError,
    ConsiliumIdempotencyKeyConflictError,
    ConsiliumM1InFlightError,
    PrimaryConsiliumService,
)


def _sample_m1_output(summary: str = "Verified blind M1 output") -> AnamnesisModelOutput:
    fact = AnamnesisOrganFact(data="Structured organ fact", internal_comment="Internal note")
    return AnamnesisModelOutput(
        user_view=AnamnesisUserView(summary=summary),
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
            raw_diagnostic_hypothesis="Hypothesis",
            data_gap_analysis="No missing core cards",
            error_probability="Low",
        ),
    )


def _valid_16_card_answers(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "age_confirmation": "Confirmed",
        "gender": "Male",
        "age": 35,
        "height": 180,
        "weight": 78,
        "weight_change_status": "Stable",
        "nicotine_status": "Never",
        "alcohol_status": "Never",
        "spec_factors": "None",
        "sleep_quality": "Good",
        "sleep_duration": "7-8 hours",
        "sleep_symptoms": ["None of the above"],
        "diet_types": "Balanced",
        "diet_habits": "Regular",
        "drinks_total_volume": "1.5-2 L",
        "gi_signals": "None",
        "work_type": "Sedentary",
        "work_occupation": "Software Engineer",
        "work_schedule": "5/2",
        "work_stress": "Moderate",
        "sport_level": "Moderate",
        "chronic_diseases": "None",
        "recent_illness": "None",
        "critical_infections": "No chronic infections (Negative)",
        "infectious_history_status": "I have not been diagnosed with any of these infections",
        "heredity_risks": "Nothing serious",
        "family_history_status": "No, as far as I know",
        "medications": "No",
        "medications_status": "No",
    }
    payload.update(overrides)
    return payload


class _ControllableM1Gateway:
    flash_model = "gemini-3.8-flash"

    def __init__(
        self,
        *,
        delay_sec: float = 0.0,
        fail: bool = False,
        gate_event: Optional[asyncio.Event] = None,
        entered_event: Optional[asyncio.Event] = None,
    ) -> None:
        self.delay_sec = delay_sec
        self.fail = fail
        self.gate_event = gate_event
        self.entered_event = entered_event
        self.calls = 0
        self.prompts: List[str] = []

    async def generate_structured(self, *, prompt: str, **_kwargs: Any) -> AnamnesisModelOutput:
        self.calls += 1
        self.prompts.append(prompt)
        if self.entered_event is not None:
            self.entered_event.set()
        if self.gate_event is not None:
            await self.gate_event.wait()
        if self.delay_sec > 0:
            await asyncio.sleep(self.delay_sec)
        if self.fail:
            raise GeminiGatewayError("Simulated Gemini Flash M1 failure")
        return _sample_m1_output()


@pytest.fixture(scope="function")
def c2b1_env(tmp_path):
    orig_jwt = settings.jwt_secret
    orig_pair = settings.pairing_secret
    orig_api = settings.api_secret
    settings.jwt_secret = "test_c2b1_jwt_signing_secret_at_least_16_chars!"
    settings.pairing_secret = "test_c2b1_pairing_secret_deterministic_12345!"
    settings.api_secret = "test_c2b1_admin_api_secret_12345!"

    db_file = tmp_path / "test_c2b1_m1_idempotency.db"
    eng = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False, "timeout": 15},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)

    def _override_get_db():
        with SessionLocal() as s:
            yield s

    clock = {"now": datetime(2026, 11, 18, 12, 0, 0, tzinfo=timezone.utc)}
    gateway_holder = {"gw": _ControllableM1Gateway()}

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_gemini_gateway] = lambda: gateway_holder["gw"]
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: clock["now"])

    orig_engine = getattr(app.state, "engine", None)
    orig_backup = getattr(app.state, "backup_dir", None)

    db_sess = SessionLocal()
    try:
        with TestClient(app) as tc:
            app.state.engine = eng
            app.state.backup_dir = tmp_path / "backups"
            yield {
                "client": tc,
                "db": db_sess,
                "engine": eng,
                "SessionLocal": SessionLocal,
                "clock": clock,
                "gateway_holder": gateway_holder,
            }
    finally:
        app.dependency_overrides.clear()
        app.state.engine = orig_engine
        if orig_backup is not None:
            app.state.backup_dir = orig_backup
        elif hasattr(app.state, "backup_dir"):
            delattr(app.state, "backup_dir")
        db_sess.close()
        eng.dispose()
        settings.jwt_secret = orig_jwt
        settings.pairing_secret = orig_pair
        settings.api_secret = orig_api


def _pair_patient(
    client: TestClient,
    db: Session,
    *,
    patient_id: str,
    device_id: str,
    code: str,
) -> Dict[str, str]:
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


def _flutter_compute_canonical_draft_hash_simulation(
    answers: Dict[str, Any], last_completed_card: int
) -> str:
    """
    Exact Python port of Flutter's `VaultService.computeCanonicalDraftHash`:
    - SplayTreeMap (lexicographical key sorting on every map)
    - Drops map entries where value is None
    - Wraps as `{"answers": ..., "last_completed_card": lastCompletedCard}`
    - Compact JSON encoding without spaces + UTF-8 SHA-256 hex digest.
    """
    def _canonicalize(val: Any) -> Any:
        if isinstance(val, dict):
            return {
                str(k): _canonicalize(val[k])
                for k in sorted(val.keys(), key=lambda x: str(x))
                if val[k] is not None
            }
        if isinstance(val, list):
            return [_canonicalize(item) for item in val]
        if isinstance(val, float) and not isinstance(val, bool) and val.is_integer():
            return int(val)
        return val

    canonical_obj = {
        "answers": _canonicalize(answers),
        "last_completed_card": last_completed_card,
    }
    encoded = json.dumps(
        canonical_obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


# ==============================================================================
# SECTION 2: CANONICAL SHA-256 HASH COMPATIBILITY & DIVERGENCE VERIFICATION
# ==============================================================================

def test_c2b1_canonical_sha256_hash_compatibility_and_divergences():
    """
    Verifies exact SHA-256 compatibility between Flutter's `computeCanonicalDraftHash`
    and Backend's `compute_canonical_draft_hash` / `compute_canonical_m1_payload_hash`
    using synthetic multi-card fixtures.
    """
    fixture_answers = _valid_16_card_answers(
        medications_status="Yes",
        medications="Vitamins (Vitamin D3 2000 IU); Prescription medications (Bisoprolol 2.5mg)",
        medication_categories=["Prescription medications", "Vitamins"],
        medication_details={
            "Vitamins": {"names": "Vitamin D3 2000 IU", "course": "Daily in morning"},
            "Prescription medications": {"names": "Bisoprolol 2.5mg"},
        },
        family_history_status="Yes",
        family_history_relatives=["Father"],
        family_history_details={
            "Father": {
                "conditions": ["Heart and vascular conditions"],
                "details": "MI at age 54",
                "relationship_detail": None,
            }
        },
    )

    # 1. Exact congruence between Flutter `computeCanonicalDraftHash` and Backend `compute_canonical_draft_hash`
    draft_model = AnamnesisDraftAnswers.model_validate(fixture_answers)
    compact_draft = draft_model.to_compact_dict()

    flutter_hash = _flutter_compute_canonical_draft_hash_simulation(compact_draft, 16)
    backend_draft_hash = compute_canonical_draft_hash(compact_draft, 16)
    assert flutter_hash == backend_draft_hash
    assert len(flutter_hash) == 64

    # 2. Server-side M1 canonical payload_hash invariance across key order, explicit nulls, and numeric types
    m1_a = AnamnesisQuestionnaireAnswers.model_validate(fixture_answers)
    reordered_raw = dict(reversed(list(fixture_answers.items())))
    reordered_raw["age"] = "35"
    reordered_raw["height"] = 180.0
    reordered_raw["weight"] = "78.0"
    reordered_raw["nicotine_years"] = None
    reordered_raw["user_text_sleep"] = None
    m1_b = AnamnesisQuestionnaireAnswers.model_validate(reordered_raw)

    hash_a = compute_canonical_m1_payload_hash(m1_a)
    hash_b = compute_canonical_m1_payload_hash(m1_b)
    assert hash_a == hash_b
    assert len(hash_a) == 64

    # 3. Documented structural differences between raw Flutter draft map and M1 intake schema:
    # - Draft includes `anamnesis_last_page` or uncoerced string numbers (`"age": "35"`) and wraps `last_completed_card`.
    raw_flutter_draft_with_cursor = dict(compact_draft, anamnesis_last_page=16, age="35")
    hash_with_cursor = compute_canonical_draft_hash(raw_flutter_draft_with_cursor, 16)
    assert hash_with_cursor != backend_draft_hash

    # 4. Changing any clinical value produces a distinct SHA-256 payload_hash
    m1_modified = AnamnesisQuestionnaireAnswers.model_validate(
        _valid_16_card_answers(weight=79)
    )
    assert compute_canonical_m1_payload_hash(m1_modified) != compute_canonical_m1_payload_hash(
        AnamnesisQuestionnaireAnswers.model_validate(_valid_16_card_answers(weight=78))
    )


# ==============================================================================
# SCENARIO A: 10 CONCURRENT FIRST FINISH REQUESTS WITHOUT KNOWN CYCLE_ID
# ==============================================================================

@pytest.mark.anyio
async def test_c2b1_scenario_a_10_concurrent_first_finish_without_known_cycle_id(c2b1_env):
    env = c2b1_env
    headers = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_c2b1_10x",
        device_id="dev_c2b1_10x",
        code="610001",
    )

    gw = _ControllableM1Gateway(delay_sec=0.06)
    env["gateway_holder"]["gw"] = gw
    answers = _valid_16_card_answers()

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        responses = await asyncio.gather(
            *[
                ac.post(
                    "/api/v1/client/cascade/intake/anamnesis",
                    headers=headers,
                    json={"answers": answers},
                )
                for _ in range(10)
            ]
        )

    status_codes = [r.status_code for r in responses]
    assert status_codes.count(200) >= 1
    # Every request that arrived while the winner was in-flight received 409 m1_in_flight;
    # any request that arrived after the winner committed received 200 idempotent replay.
    # Crucially, Gemini Flash M1 was invoked STRICTLY ONCE!
    assert gw.calls == 1
    assert set(status_codes).issubset({200, 409})
    assert 409 in status_codes

    for r in responses:
        if r.status_code == 409:
            body = r.json()
            assert body["detail"]["code"] == "m1_in_flight"
            assert body["detail"]["same_payload"] is True
            assert body["detail"]["in_flight"] is True
            assert r.headers.get("Retry-After") == "3"
            assert r.headers.get("X-Aegis-Error-Code") == "m1_in_flight"

    # Strictly 1 MedicalCycle created for the patient
    env["db"].expire_all()
    cycles = MedicalCycleRepository(env["db"]).list_by_patient("pat_c2b1_10x")
    assert len(cycles) == 1
    cycle_id = cycles[0].cycle_id

    # Strictly 1 raw_user_anamnesis and 1 preparatory_anamnesis_m1 persisted, 0 leftover locks
    rep_repo = ModelReportRepository(env["db"])
    raw_reps = rep_repo.list_server_only(cycle_id=cycle_id, report_type=RAW_USER_ANAMNESIS_REPORT_TYPE)
    m1_reps = rep_repo.list_server_only(cycle_id=cycle_id, report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE)
    lock_reps = rep_repo.list_server_only(
        cycle_id=cycle_id, report_type=ANAMNESIS_M1_IN_FLIGHT_LOCK_REPORT_TYPE
    )
    assert len(raw_reps) == 1
    assert len(m1_reps) == 1
    assert len(lock_reps) == 0


# ==============================================================================
# SCENARIOS B, C, D, F: MULTI-PROCESS WORKERS, IN-FLIGHT 409, TIMEOUT & REPLAY
# ==============================================================================

@pytest.mark.anyio
async def test_c2b1_scenarios_b_c_d_f_multi_process_in_flight_timeout_and_idempotent_replay(c2b1_env):
    env = c2b1_env
    headers = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_c2b1_mp",
        device_id="dev_c2b1_mp",
        code="610002",
    )

    entered = asyncio.Event()
    release_gate = asyncio.Event()
    gw = _ControllableM1Gateway(gate_event=release_gate, entered_event=entered)
    env["gateway_holder"]["gw"] = gw

    answers_dict = _valid_16_card_answers()
    answers_model = AnamnesisQuestionnaireAnswers.model_validate(answers_dict)
    expected_hash = compute_canonical_m1_payload_hash(answers_model)

    # Worker 1 starts M1 in its own SQLAlchemy session and isolated lock_registry (Process 1)
    s1 = env["SessionLocal"]()
    s2 = env["SessionLocal"]()
    s3 = env["SessionLocal"]()
    try:
        cycle, _ = MedicalCycleRepository(s1).get_or_create_active_for_patient("pat_c2b1_mp")
        cycle_id = cycle.cycle_id

        w1 = PrimaryConsiliumService(
            db=s1,
            gateway=gw,
            now_provider=lambda: env["clock"]["now"],
            lock_registry={},
        )
        w2 = PrimaryConsiliumService(
            db=s2,
            gateway=gw,
            now_provider=lambda: env["clock"]["now"],
            lock_registry={},
        )
        w3 = PrimaryConsiliumService(
            db=s3,
            gateway=gw,
            now_provider=lambda: env["clock"]["now"],
            lock_registry={},
        )

        w1_task = asyncio.create_task(
            w1.process_anamnesis_intake(
                cycle_id=cycle_id,
                answers=answers_model,
                idempotency_key="idem_m1_pat_mp_01",
            )
        )
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        # Verify SQLite lock row exists and contains ZERO raw medical answers / PHI
        lock_row = (
            s2.query(ModelReport)
            .filter(ModelReport.report_id == f"lock_m1_{cycle_id}"[:64])
            .populate_existing()
            .first()
        )
        assert lock_row is not None
        assert "answers" not in (lock_row.content or {})
        assert "Software Engineer" not in json.dumps(lock_row.content or {})
        assert lock_row.content["payload_hash"] == expected_hash

        # Scenario F: Client timed out while Worker 1 is still generating; client checks GET /cascade/status
        status_in_flight = env["client"].get("/api/v1/client/cascade/status", headers=headers)
        assert status_in_flight.status_code == 200
        st_data = status_in_flight.json()
        assert st_data["active_cycle_id"] == cycle_id
        assert st_data["has_preparatory_anamnesis"] is False
        assert st_data["is_m1_in_flight"] is True
        assert st_data["in_flight_m1_payload_hash"] == expected_hash
        assert st_data["m1_lease_expires_at_utc"] is not None

        # Scenario B & C: Worker 2 and Worker 3 (and HTTP POST retry) arrive while Worker 1 is in-flight
        with pytest.raises(ConsiliumM1InFlightError) as exc_w2:
            await w2.process_anamnesis_intake(cycle_id=cycle_id, answers=answers_model)
        assert exc_w2.value.code == "m1_in_flight"
        assert exc_w2.value.same_payload is True

        with pytest.raises(ConsiliumM1InFlightError) as exc_w3:
            await w3.process_anamnesis_intake(cycle_id=cycle_id, answers=answers_model)
        assert exc_w3.value.code == "m1_in_flight"

        http_retry_in_flight = env["client"].post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers=headers,
            json={"answers": answers_dict},
        )
        assert http_retry_in_flight.status_code == 409
        assert http_retry_in_flight.json()["detail"]["code"] == "m1_in_flight"
        assert http_retry_in_flight.json()["detail"]["same_payload"] is True
        assert http_retry_in_flight.headers.get("Retry-After") == "3"
        assert gw.calls == 1  # Still strictly 1 Gemini call!

        # Release Worker 1 to complete and commit M1
        release_gate.set()
        w1_res = await w1_task
        assert w1_res.cycle_id == cycle_id
        assert w1_res.intake_version == 1
        assert w1_res.idempotent_replay is False
        assert w1_res.payload_hash == expected_hash

        # Status after completion reflects completed M1 and is_m1_in_flight == False
        status_done = env["client"].get("/api/v1/client/cascade/status", headers=headers)
        assert status_done.status_code == 200
        done_data = status_done.json()
        assert done_data["has_preparatory_anamnesis"] is True
        assert done_data["is_m1_in_flight"] is False
        assert done_data["preparatory_anamnesis_version"] == 1
        assert done_data["preparatory_anamnesis_payload_hash"] == expected_hash
        assert done_data["in_flight_m1_payload_hash"] is None

        # Scenario D: Post-completion retry returns HTTP 200 with X-Aegis-Idempotent-Replay: true and 0 Gemini calls
        http_replay = env["client"].post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": "idem_m1_pat_mp_01"},
            json={"answers": answers_dict},
        )
        assert http_replay.status_code == 200
        assert http_replay.headers.get("X-Aegis-Idempotent-Replay") == "true"
        replay_json = http_replay.json()
        assert replay_json["cycle_id"] == cycle_id
        assert replay_json["intake_version"] == 1
        assert replay_json["idempotent_replay"] is True
        assert replay_json["payload_hash"] == expected_hash
        assert gw.calls == 1
    finally:
        release_gate.set()
        s1.close()
        s2.close()
        s3.close()


# ==============================================================================
# SCENARIOS E, G, H, L: MODIFIED ANSWERS, GEMINI FAILURE, EXPIRED LEASE, BAD KEY
# ==============================================================================

@pytest.mark.anyio
async def test_c2b1_scenarios_e_g_h_l_conflicts_failure_recovery_and_lease_fencing(c2b1_env):
    env = c2b1_env
    headers = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_c2b1_eghl",
        device_id="dev_c2b1_eghl",
        code="610003",
    )

    # Scenario G: Gemini error before saving releases lease and leaves 0 reports
    fail_gw = _ControllableM1Gateway(fail=True)
    env["gateway_holder"]["gw"] = fail_gw
    answers_v1 = _valid_16_card_answers(weight=78)

    r_fail = env["client"].post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": answers_v1},
    )
    assert r_fail.status_code == 503
    assert fail_gw.calls == 1

    st_after_fail = env["client"].get("/api/v1/client/cascade/status", headers=headers).json()
    cycle_id = st_after_fail["active_cycle_id"]
    assert st_after_fail["has_preparatory_anamnesis"] is False
    assert st_after_fail["is_m1_in_flight"] is False

    # Scenario H: Expired lease cleanup & stale owner fencing (stale Worker A cannot overwrite Worker B)
    s_stale = env["SessionLocal"]()
    s_fresh = env["SessionLocal"]()
    ok_gw = _ControllableM1Gateway()
    env["gateway_holder"]["gw"] = ok_gw
    try:
        srv_stale = PrimaryConsiliumService(
            db=s_stale,
            gateway=ok_gw,
            now_provider=lambda: env["clock"]["now"],
            lease_ttl_seconds=5,
            lock_registry={},
        )
        stale_owner = srv_stale._acquire_m1_cross_process_lease(
            cycle_id=cycle_id,
            patient_id="pat_c2b1_eghl",
            payload_hash=compute_canonical_m1_payload_hash(answers_v1),
            target_version=1,
        )

        # Advance virtual clock +10s past the 5s TTL
        env["clock"]["now"] = env["clock"]["now"] + timedelta(seconds=10)

        # Worker B runs after lease expiry, cleans stale lock, and commits v1
        r_recover = env["client"].post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={**headers, "Idempotency-Key": "key_v1_committed"},
            json={"answers": answers_v1},
        )
        assert r_recover.status_code == 200
        assert r_recover.json()["intake_version"] == 1
        assert ok_gw.calls == 1

        # Stale Worker A wakes up and attempts uncommitted fencing delete -> rejected!
        with pytest.raises(ConsiliumConcurrencyConflictError, match="lost or superseded"):
            srv_stale._verify_and_delete_m1_cross_process_lease_uncommitted(
                cycle_id, stale_owner
            )
    finally:
        s_stale.close()
        s_fresh.close()

    # Scenario L: Reused Idempotency-Key with DIFFERENT payload_hash is rejected with 409
    answers_v2 = _valid_16_card_answers(weight=84)
    r_key_mismatch = env["client"].post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers={**headers, "Idempotency-Key": "key_v1_committed"},
        json={"answers": answers_v2},
    )
    assert r_key_mismatch.status_code == 409
    assert r_key_mismatch.json()["detail"]["code"] == "idempotency_key_payload_mismatch"
    assert ok_gw.calls == 1  # 0 Gemini calls on key mismatch!

    # Whitespace-only Idempotency-Key is rejected with 409 invalid_idempotency_key
    r_bad_key = env["client"].post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers={**headers, "Idempotency-Key": "   "},
        json={"answers": answers_v2},
    )
    assert r_bad_key.status_code == 409
    assert r_bad_key.json()["detail"]["code"] == "invalid_idempotency_key"
    assert ok_gw.calls == 1

    # Scenario E: Modified answers with a fresh key (before Primary Consilium) increments version to v2
    r_v2 = env["client"].post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers={**headers, "Idempotency-Key": "key_v2_fresh"},
        json={"answers": answers_v2},
    )
    assert r_v2.status_code == 200
    assert r_v2.json()["intake_version"] == 2
    assert r_v2.json()["idempotent_replay"] is False
    assert ok_gw.calls == 2


# ==============================================================================
# SCENARIOS I, J, K, M, N: PATIENT ISOLATION, INITIAL vs NEO, PRIVACY INVARIANTS
# ==============================================================================

@pytest.mark.anyio
async def test_c2b1_scenarios_i_j_k_m_n_patient_isolation_neo_separation_and_privacy(c2b1_env):
    env = c2b1_env
    headers_a = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_c2b1_iso_A",
        device_id="dev_c2b1_iso_A",
        code="610004",
    )
    headers_b = _pair_patient(
        env["client"],
        env["db"],
        patient_id="pat_c2b1_iso_B",
        device_id="dev_c2b1_iso_B",
        code="610005",
    )

    gw = _ControllableM1Gateway(delay_sec=0.02)
    env["gateway_holder"]["gw"] = gw

    answers_a1 = _valid_16_card_answers(gender="Male", weight=78)
    answers_b1 = _valid_16_card_answers(gender="Female", weight=60)

    # Scenario I: Patient A and Patient B submit concurrently without blocking or mixing
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        res_a, res_b = await asyncio.gather(
            ac.post("/api/v1/client/cascade/intake/anamnesis", headers=headers_a, json={"answers": answers_a1}),
            ac.post("/api/v1/client/cascade/intake/anamnesis", headers=headers_b, json={"answers": answers_b1}),
        )

    assert res_a.status_code == 200
    assert res_b.status_code == 200
    cycle_a1 = res_a.json()["cycle_id"]
    cycle_b1 = res_b.json()["cycle_id"]
    assert cycle_a1 != cycle_b1
    assert gw.calls == 2

    # Simulate Primary Consilium completion for Patient A's Cycle 1 so Patient A can start Neo Reassessment
    rep_repo = ModelReportRepository(env["db"])
    rep_repo.create(
        report_id=f"rep_{cycle_a1}_overall_v1"[:64],
        cycle_id=cycle_a1,
        model="gemini-4-argon",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={"title": "Cycle 1 Roadmap", "summary": "Completed", "metrics": {}},
        version=1,
        commit=True,
    )

    # Start Neo Reassessment for Patient A -> creates Cycle 2 in pending_reassessment
    neo_start = NeoCycleService(env["db"]).start_neo_reassessment("pat_c2b1_iso_A")
    cycle_a2 = neo_start.cycle_id
    assert cycle_a2 != cycle_a1

    # Scenario M: GET /cascade/status for Cycle 2 MUST NOT report Cycle 1's M1 as completed!
    st_neo_before_m1 = env["client"].get("/api/v1/client/cascade/status", headers=headers_a).json()
    assert st_neo_before_m1["active_cycle_id"] == cycle_a2
    assert st_neo_before_m1["active_cycle_status"] == "pending_reassessment"
    assert st_neo_before_m1["is_neo_reassessment"] is True
    assert st_neo_before_m1["has_preparatory_anamnesis"] is False
    assert st_neo_before_m1["preparatory_anamnesis_version"] is None
    assert st_neo_before_m1["preparatory_anamnesis_payload_hash"] is None

    # Scenario J: Submit Neo M1 for Patient A -> stored strictly on cycle_a2, cycle_a1 untouched
    answers_a2 = _valid_16_card_answers(gender="Male", weight=74)
    r_neo_m1 = env["client"].post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers_a,
        json={"answers": answers_a2},
    )
    assert r_neo_m1.status_code == 200
    assert r_neo_m1.json()["cycle_id"] == cycle_a2
    assert r_neo_m1.json()["intake_version"] == 1
    assert gw.calls == 3

    # Scenario K: Repeated FINISH after Neo M1 is already prepared -> HTTP 200 idempotent replay (0 extra AI calls)
    r_neo_replay = env["client"].post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers_a,
        json={"answers": answers_a2},
    )
    assert r_neo_replay.status_code == 200
    assert r_neo_replay.headers.get("X-Aegis-Idempotent-Replay") == "true"
    assert r_neo_replay.json()["idempotent_replay"] is True
    assert r_neo_replay.json()["cycle_id"] == cycle_a2
    assert gw.calls == 3

    # Mark Neo Consilium (10-model cascade) as prepared on cycle_a2 -> identical replay still 200, changed answers 409
    rep_repo.create(
        report_id=f"rep_{cycle_a2}_neo_exec_v1"[:64],
        cycle_id=cycle_a2,
        model="gemini-4-argon",
        report_type=NEO_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={"is_prepared": True, "status": "prepared"},
        version=1,
        commit=True,
    )
    r_neo_prepared_same = env["client"].post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers_a,
        json={"answers": answers_a2},
    )
    assert r_neo_prepared_same.status_code == 200
    assert r_neo_prepared_same.json()["idempotent_replay"] is True
    assert gw.calls == 3

    r_neo_prepared_changed = env["client"].post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers_a,
        json={"answers": _valid_16_card_answers(gender="Male", weight=71)},
    )
    assert r_neo_prepared_changed.status_code == 409
    assert "neo consilium" in r_neo_prepared_changed.json()["detail"].lower()
    assert gw.calls == 3

    # Scenario N: Verify persisted DB records and SERVER_ONLY / CLIENT_FACING rules
    env["db"].expire_all()
    c1_raw = rep_repo.list_server_only(cycle_id=cycle_a1, report_type=RAW_USER_ANAMNESIS_REPORT_TYPE)
    c1_m1 = rep_repo.list_server_only(cycle_id=cycle_a1, report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE)
    c2_raw = rep_repo.list_server_only(cycle_id=cycle_a2, report_type=RAW_USER_ANAMNESIS_REPORT_TYPE)
    c2_m1 = rep_repo.list_server_only(cycle_id=cycle_a2, report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE)

    assert len(c1_raw) == 1 and c1_raw[0].content["answers"]["weight"] == 78
    assert len(c1_m1) == 1 and c1_m1[0].content["agent_role"] == AegisAgentRole.ANAMNESIS_M1.value
    assert len(c2_raw) == 1 and c2_raw[0].content["answers"]["weight"] == 74
    assert len(c2_m1) == 1 and c2_m1[0].content["agent_role"] == AegisAgentRole.ANAMNESIS_M1.value

    for rep in (*c1_raw, *c1_m1, *c2_raw, *c2_m1):
        assert rep.privacy_level == PrivacyLevel.SERVER_ONLY.value
        with pytest.raises(PermissionError):
            rep_repo.get_client_facing(rep.report_id)
