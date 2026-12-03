"""
NEO-03 Backend Verification Suite:
Returning Cycle Anamnesis Prefill, Lineage Isolation, Schema Evolution,
Banner Decision Persistence, New M1 Execution & Multi-Cycle Inheritance.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.anamnesis_draft import AnamnesisDraft
from app.models.base import Base
from app.repositories.anamnesis_draft_repository import AnamnesisDraftRepository
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.client_cascade import get_gemini_gateway as client_cascade_get_gateway
from app.schemas.anamnesis_draft import sanitize_prefill_answers_for_neo
from app.schemas.privacy import PrivacyLevel
from app.services.neo_cycle_service import (
    NEO_CYCLE_LINEAGE_REPORT_TYPE,
    NeoCycleService,
)
from app.services.primary_consilium_service import (
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    RAW_USER_ANAMNESIS_REPORT_TYPE,
)
from tests.readiness_fixtures import seed_clinical_readiness
from tests.test_neo_reassessment_lifecycle_c1c1 import (
    MockLifecycleGateway,
    _pair_patient_device,
)


def _rich_16_card_answers(*, weight: int = 74, age: int = 34, occupation: str = "Cardiologist") -> Dict[str, Any]:
    """Comprehensive realistic 16-card payload covering scalar, list, nested dict, optional, and text fields."""
    return {
        "age_confirmation": "Confirmed",
        # Card 1
        "gender": "Female",
        "age": age,
        "pregnancy_status": "No",
        "breastfeeding_status": "No",
        # Card 2
        "height": 168.5,
        "weight": weight,
        "weight_change_status": "Lost weight",
        "weight_change_amount": 3.5,
        "weight_change_intentional": "Yes, intentional",
        # Card 3
        "nicotine_status": "Former",
        "nicotine_products": ["Conventional cigarettes", "E-cigarettes / vape"],
        "nicotine_product_tenure": {
            "Conventional cigarettes": "3–5 years",
            "E-cigarettes / vape": "1–2 years",
        },
        "nicotine_quantities": {"vape_nicotine_type": "Nicotine-free"},
        "nicotine_quit_when": "More than 1 year ago",
        # Card 4
        "alcohol_status": "Occasionally",
        "alcohol_types": ["Dry wine"],
        "alcohol_volumes": {"Dry wine": "1–2 glasses"},
        "alcohol_comment": "Weekends only",
        # Card 5
        "spec_factors": "None of the above",
        "substance_types": ["None of the above"],
        # Card 6
        "sleep_duration": "7–8 hours",
        "sleep_quality": "Good",
        "sleep_symptoms": ["None of the above"],
        "sleep_schedule": "Consistent",
        "sleep_schedule_notes": "Bedtime 23:00",
        # Card 7
        "diet_types": "Mediterranean",
        "diet_meals_per_day": "3 meals",
        "diet_snacks_per_day": "1 snack",
        "diet_staples": ["Vegetables", "Fish"],
        "diet_occasional_foods": ["Sweets"],
        "diet_food_frequencies": {"Sweets": "1–2 times a week"},
        "diet_excluded_foods_text": "Shellfish",
        "diet_day_description": "Oats, grilled fish, salad",
        "diet_habits": "Balanced regular meals",
        # Card 8
        "drinks_total_volume": "2–2.5 L",
        "drinks_types": ["Still water", "Coffee"],
        "drinks_coffee_types": ["Espresso"],
        "drinks_coffee_frequency": "1 cup per day",
        "drinks_day_description": "Morning espresso and water",
        # Card 9
        "gi_signals": "Mild bloating",
        "gi_symptoms": ["Bloating"],
        "gi_symptom_details": {
            "Bloating": {"frequency": "Occasionally", "duration": "Less than 6 months"}
        },
        # Card 10
        "work_type": "Mostly seated",
        "work_occupation": occupation,
        "work_schedule": "Standard daytime",
        "work_stress": "Moderate",
        "user_text_work": "Hospital rounds twice weekly",
        # Card 11
        "sport_level": "Regular",
        "activity_days_per_week": "3–4 days",
        "activity_duration_minutes": "45–60 min",
        "activity_types": ["Running", "Swimming"],
        "user_text_sport": "Zone 2 aerobic focus",
        # Card 12
        "chronic_diseases": "Endocrine (Subclinical hypothyroidism)",
        "chronic_categories": ["Endocrine"],
        "chronic_condition_details": {
            "Endocrine": {
                "diagnosis": "Subclinical hypothyroidism",
                "diagnosed_when": "2023",
                "current_status": "Controlled or stable",
                "currently_bothers": "Yes, I occasionally experience symptoms",
                "current_symptoms_text": "Mild fatigue in winter",
            }
        },
        # Card 13
        "recent_illness": "Viral respiratory infection",
        "recent_events": ["Acute infection"],
        "recent_event_details": {
            "Acute infection": {
                "timeframe_code": "31_90_days",
                "recovery_status": "Fully recovered",
                "details": "Mild cold 2 months ago",
            }
        },
        # Card 14
        "critical_infections": "No",
        "infectious_history_status": "I have had negative test results",
        "infectious_tested_negative": ["HIV", "Hepatitis B", "Hepatitis C"],
        "infectious_last_tested": "2026-09",
        # Card 15
        "heredity_risks": "Mother (Heart and vascular conditions)",
        "family_history_status": "Yes",
        "family_history_relatives": ["Mother"],
        "family_history_details": {
            "Mother": {
                "conditions": ["Heart and vascular conditions"],
                "details": "Onset age 58",
            }
        },
        # Card 16
        "medications": "Vitamins (Vitamin D3 2000 IU)",
        "medications_status": "Yes",
        "medication_categories": ["Vitamins"],
        "medication_details": {
            "Vitamins": {
                "names": "Vitamin D3 2000 IU",
                "course": "Daily with breakfast",
            }
        },
    }


@pytest.fixture
def neo03_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "test_neo03.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    monkeypatch.setattr(settings, "jwt_secret", "neo03-jwt-secret-key-at-least-32-chars!!")
    monkeypatch.setattr(settings, "pairing_secret", "neo03-pairing-secret-32-bytes!!")
    monkeypatch.setattr(settings, "api_secret", "neo03-api-secret-32-bytes!!")

    gw = MockLifecycleGateway()

    def _override_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[client_cascade_get_gateway] = lambda: gw

    client = TestClient(app)
    db = SessionLocal()
    try:
        yield client, db, gw
    finally:
        db.close()
        app.dependency_overrides.clear()
        engine.dispose()


def _complete_initial_cycle(
    client: TestClient,
    db: Session,
    headers: Dict[str, str],
    answers: Dict[str, Any],
) -> str:
    m1_resp = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": answers},
    )
    assert m1_resp.status_code == 200, m1_resp.text
    cycle_id = m1_resp.json()["cycle_id"]
    seed_clinical_readiness(db, cycle_id)
    prim_resp = client.post("/api/v1/client/cascade/run-primary", headers=headers)
    assert prim_resp.status_code == 200, prim_resp.text
    return cycle_id


def test_01_neo03_prefills_all_16_cards_and_keeps_archive_immutable(neo03_env):
    """
    Verifies exact 16-card allowlisted copy (including nested maps & lists),
    Returning Cycle metadata, banner decision persistence on Edit/NEXT,
    idempotency without overwriting edits, and 100% immutability of Cycle 1 archive.
    """
    client, db, gw = neo03_env
    headers = _pair_patient_device(
        client, db, patient_id="pat_neo03_full", device_id="dev_neo03_1", code="510001"
    )
    c1_answers = _rich_16_card_answers(weight=74, age=34, occupation="Cardiologist")
    cycle_1_id = _complete_initial_cycle(client, db, headers, c1_answers)

    # Snapshot Cycle 1 raw_user_anamnesis before NEO start
    rep_repo = ModelReportRepository(db)
    c1_raw_before = rep_repo.list_server_only(cycle_1_id, RAW_USER_ANAMNESIS_REPORT_TYPE)
    assert len(c1_raw_before) == 1
    c1_snapshot_answers = dict(c1_raw_before[0].content["answers"])

    # Start NEO -> atomically prefills new draft from Cycle 1 raw_user_anamnesis
    neo_resp = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers)
    assert neo_resp.status_code == 200, neo_resp.text
    neo_data = neo_resp.json()
    cycle_2_id = neo_data["cycle_id"]
    assert neo_data["previous_cycle_id"] == cycle_1_id
    assert neo_data["prefill_status"] == "prefilled"
    assert neo_data["prefill_source_cycle_id"] == cycle_1_id
    assert neo_data["has_prefilled_answers"] is True
    assert neo_data["returning_banner_dismissed"] is False
    assert neo_data["draft_version"] == 0

    # Verify nested structures and all key cards preserved verbatim
    prefilled = neo_data["prefilled_answers"]
    assert prefilled["gender"] == "Female"
    assert prefilled["age"] == 34
    assert prefilled["height"] == 168.5
    assert prefilled["weight"] == 74
    assert prefilled["nicotine_product_tenure"] == c1_answers["nicotine_product_tenure"]
    assert prefilled["gi_symptom_details"] == c1_answers["gi_symptom_details"]
    assert prefilled["chronic_condition_details"] == c1_answers["chronic_condition_details"]
    assert prefilled["family_history_details"] == c1_snapshot_answers["family_history_details"]
    assert prefilled["family_history_details"]["Mother"]["conditions"] == [
        "Heart and vascular conditions"
    ]
    assert prefilled["family_history_details"]["Mother"]["details"] == "Onset age 58"
    assert prefilled["medication_details"] == c1_answers["medication_details"]
    assert prefilled["anamnesis_last_page"] == 1

    # GET /anamnesis/draft reflects returning cycle + prefilled draft before decision
    draft_get = client.get("/api/v1/client/anamnesis/draft", headers=headers)
    assert draft_get.status_code == 200
    dg = draft_get.json()
    assert dg["is_returning_cycle"] is True
    assert dg["cycle_id"] == cycle_2_id
    assert dg["prefilled_from_cycle_id"] == cycle_1_id
    assert dg["returning_banner_dismissed"] is False
    assert dg["has_prefilled_answers"] is True
    assert dg["answers"]["medication_details"] == c1_answers["medication_details"]

    # User taps Edit (PUT last_completed_card=0, client_sequence=1) -> banner dismissed on server
    edited = dict(prefilled)
    edited["weight"] = 70
    edited["work_occupation"] = "Clinical Researcher"
    put_edit = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "answers": edited,
            "last_completed_card": 0,
            "client_sequence": 1,
            "expected_version": 0,
        },
    )
    assert put_edit.status_code == 200, put_edit.text
    pe = put_edit.json()
    assert pe["draft_version"] == 1
    assert pe["returning_banner_dismissed"] is True
    assert pe["answers"]["weight"] == 70

    # Optimistic draft version conflict 409 check on stale expected_version=0
    conflict_put = client.put(
        "/api/v1/client/anamnesis/draft",
        headers=headers,
        json={
            "answers": {**edited, "weight": 68},
            "last_completed_card": 2,
            "client_sequence": 2,
            "expected_version": 0,
        },
    )
    assert conflict_put.status_code == 409
    assert conflict_put.json()["detail"]["reason"] == "version_conflict"

    # Idempotent retry of start-neo-reassessment MUST NOT overwrite edited weight=70 or re-show banner!
    neo_retry = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers)
    assert neo_retry.status_code == 200
    nr = neo_retry.json()
    assert nr["cycle_id"] == cycle_2_id
    assert nr["draft_version"] == 1
    assert nr["prefill_status"] == "existing_draft"
    assert nr["returning_banner_dismissed"] is True
    assert nr["prefilled_answers"]["weight"] == 70
    assert nr["prefilled_answers"]["work_occupation"] == "Clinical Researcher"

    # Submit NEW M1 on Cycle 2 -> creates distinct M1 & raw_user_anamnesis; Cycle 1 stays 100% immutable
    m1_calls_before = gw.m1_calls
    m1_c2 = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers={**headers, "Idempotency-Key": "idem_neo03_c2_m1"},
        json={"answers": {k: v for k, v in edited.items() if k != "anamnesis_last_page"}},
    )
    assert m1_c2.status_code == 200, m1_c2.text
    assert m1_c2.json()["cycle_id"] == cycle_2_id
    assert gw.m1_calls == m1_calls_before + 1

    # Duplicate retry with same Idempotency-Key -> 0 extra M1 calls
    m1_c2_dup = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers={**headers, "Idempotency-Key": "idem_neo03_c2_m1"},
        json={"answers": {k: v for k, v in edited.items() if k != "anamnesis_last_page"}},
    )
    assert m1_c2_dup.status_code == 200
    assert gw.m1_calls == m1_calls_before + 1

    # Verify Cycle 1 archived raw_user_anamnesis is byte-for-byte unchanged
    db.expire_all()
    c1_raw_after = rep_repo.list_server_only(cycle_1_id, RAW_USER_ANAMNESIS_REPORT_TYPE)
    assert len(c1_raw_after) == 1
    assert c1_raw_after[0].content["answers"] == c1_snapshot_answers
    assert c1_raw_after[0].content["answers"]["weight"] == 74

    # Verify C4-E.4 Clinical Readiness Gate STILL blocks Neo Consilium without Baseline Vitals & Verified Labs
    premature_neo_cons = client.post("/api/v1/client/cascade/run-primary", headers=headers)
    assert premature_neo_cons.status_code == 409
    assert "missing_vitals" in premature_neo_cons.json()["detail"]["missing_requirements"]
    assert "missing_verified_labs" in premature_neo_cons.json()["detail"]["missing_requirements"]


def test_02_neo03_keep_flow_and_cycle3_inherits_from_cycle2_not_cycle1(neo03_env):
    """
    Verifies:
    - Keep flow submits prefilled answers directly into a NEW M1 on Cycle 2 (never reuses Cycle 1 M1).
    - Cycle 3 (NEO-2) inherits directly from Cycle 2's UPDATED answers, NOT Cycle 1's original answers.
    """
    client, db, gw = neo03_env
    headers = _pair_patient_device(
        client, db, patient_id="pat_neo03_c3", device_id="dev_neo03_c3", code="510002"
    )
    c1_answers = _rich_16_card_answers(weight=80, age=35, occupation="Designer")
    cycle_1_id = _complete_initial_cycle(client, db, headers, c1_answers)

    # NEO-1 (Cycle 2): user updates weight 80 -> 72, occupation -> "Product Lead"
    neo1 = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers).json()
    cycle_2_id = neo1["cycle_id"]
    c2_answers = {
        k: v
        for k, v in neo1["prefilled_answers"].items()
        if k != "anamnesis_last_page"
    }
    c2_answers["weight"] = 72
    c2_answers["work_occupation"] = "Product Lead"

    m1_c2 = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": c2_answers},
    )
    assert m1_c2.status_code == 200, m1_c2.text
    seed_clinical_readiness(db, cycle_2_id)
    assert client.post("/api/v1/client/cascade/run-primary", headers=headers).status_code == 200
    assert (
        client.post(
            "/api/v1/client/cascade/activate-neo",
            headers=headers,
            json={"cycle_id": cycle_2_id},
        ).status_code
        == 200
    )

    # NEO-2 (Cycle 3): MUST inherit from Cycle 2 (weight=72, "Product Lead"), NOT Cycle 1 (weight=80, "Designer")
    neo2 = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers)
    assert neo2.status_code == 200, neo2.text
    n2 = neo2.json()
    cycle_3_id = n2["cycle_id"]
    assert n2["previous_cycle_id"] == cycle_2_id
    assert n2["prefill_source_cycle_id"] == cycle_2_id
    assert n2["prefilled_answers"]["weight"] == 72
    assert n2["prefilled_answers"]["work_occupation"] == "Product Lead"
    assert n2["returning_banner_dismissed"] is False

    # Keep flow on Cycle 3: submit prefilled answers straight to M1 -> brand-new M1 created for Cycle 3
    calls_before = gw.m1_calls
    keep_payload = {
        k: v
        for k, v in n2["prefilled_answers"].items()
        if k != "anamnesis_last_page"
    }
    m1_c3 = client.post(
        "/api/v1/client/cascade/intake/anamnesis",
        headers=headers,
        json={"answers": keep_payload},
    )
    assert m1_c3.status_code == 200, m1_c3.text
    assert m1_c3.json()["cycle_id"] == cycle_3_id
    assert gw.m1_calls == calls_before + 1

    rep_repo = ModelReportRepository(db)
    c3_m1 = rep_repo.list_server_only(cycle_3_id, PREPARATORY_ANAMNESIS_REPORT_TYPE)
    assert len(c3_m1) == 1
    assert c3_m1[0].cycle_id == cycle_3_id


def test_03_anti_idor_cross_patient_isolation_and_no_server_only_leakage(neo03_env):
    """
    Verifies:
    - Cross-patient lineage tampering NEVER copies Patient B's answers into Patient A.
    - Non-allowlisted / SERVER_ONLY keys in historical raw_user_anamnesis are stripped.
    - Missing raw_user_anamnesis returns empty_source / has_prefilled_answers=False (no fabricated defaults).
    - Schema evolution: single invalid field is dropped while valid fields survive.
    """
    client, db, _ = neo03_env
    headers_a = _pair_patient_device(
        client, db, patient_id="pat_neo03_a", device_id="dev_neo03_a", code="510003"
    )
    headers_b = _pair_patient_device(
        client, db, patient_id="pat_neo03_b", device_id="dev_neo03_b", code="510004"
    )

    cycle_b_id = _complete_initial_cycle(
        client, db, headers_b, _rich_16_card_answers(weight=99, age=49, occupation="SECRET_PAT_B")
    )

    # Direct service check: Patient A requesting prefill from Patient B's cycle MUST return empty!
    neo_svc = NeoCycleService(db=db)
    leaked_ans, leaked_src, leaked_status = neo_svc.extract_previous_cycle_prefill_answers(
        patient_id="pat_neo03_a",
        previous_cycle_id=cycle_b_id,
    )
    assert leaked_ans == {}
    assert leaked_src is None
    assert leaked_status == "empty_source"

    # Schema evolution & SERVER_ONLY stripping unit verification
    dirty_raw = {
        "gender": "Male",
        "age": 41,
        "height": 182,
        "weight": 82,
        "anamnesis_last_page": 16,
        # Incompatible / oversized scalar value (schema evolution test)
        "pregnancy_weeks": "X" * 80,
        # Hostile SERVER_ONLY / AI keys that MUST be stripped
        "pro_general_shelf": "SECRET_PRO_STRATEGY",
        "training_sandbox": {"raw_diagnostic_hypothesis": "SECRET_HYPOTHESIS"},
        "payload_hash": "deadbeef",
        "patient_id": "pat_other",
    }
    sanitized = sanitize_prefill_answers_for_neo(dirty_raw)
    assert sanitized["gender"] == "Male"
    assert sanitized["age"] == 41
    assert sanitized["height"] == 182
    assert sanitized["weight"] == 82
    assert sanitized["anamnesis_last_page"] == 1
    assert sanitized["age_confirmation"] == "Confirmed"
    assert "pregnancy_weeks" not in sanitized
    assert "pro_general_shelf" not in sanitized
    assert "training_sandbox" not in sanitized
    assert "payload_hash" not in sanitized
    assert "patient_id" not in sanitized

    # Missing / empty source MUST NOT fabricate defaults
    assert sanitize_prefill_answers_for_neo({}) == {}
    assert sanitize_prefill_answers_for_neo({"age_confirmation": "Confirmed"}) == {}

    # Patient A completes Cycle 1, then simulate missing raw_user_anamnesis before NEO start
    cycle_a1_id = _complete_initial_cycle(
        client, db, headers_a, _rich_16_card_answers(weight=65, age=29, occupation="Engineer")
    )
    rep_repo = ModelReportRepository(db)
    for r in rep_repo.list_server_only(cycle_a1_id, RAW_USER_ANAMNESIS_REPORT_TYPE):
        db.delete(r)
    draft_a = AnamnesisDraftRepository(db).get_by_patient_id("pat_neo03_a")
    if draft_a is not None:
        draft_a.draft_data = {}
    db.commit()

    neo_empty = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers_a)
    assert neo_empty.status_code == 200
    ne = neo_empty.json()
    assert ne["prefill_status"] == "empty_source"
    assert ne["has_prefilled_answers"] is False
    assert ne["prefilled_answers"] == {}
    assert ne["prefill_source_cycle_id"] is None
    # Tamper lineage to point to Patient B -> GET /anamnesis/draft must still NEVER leak Patient B
    cycle_a2_id = ne["cycle_id"]
    lineage_a2 = rep_repo.list_server_only(cycle_a2_id, NEO_CYCLE_LINEAGE_REPORT_TYPE)
    assert lineage_a2
    lineage_a2[0].content = {**lineage_a2[0].content, "previous_cycle_id": cycle_b_id}
    db.commit()

    draft_check = client.get("/api/v1/client/anamnesis/draft", headers=headers_a)
    assert draft_check.status_code == 200
    assert draft_check.json()["answers"] == {}
    assert draft_check.json()["prefilled_from_cycle_id"] is None
    assert "SECRET_PAT_B" not in draft_check.text


def test_04_initial_cycle_not_returning_and_draft_self_healing_recovery(neo03_env):
    """
    Verifies:
    - Initial onboarding cycle has is_returning_cycle=False, returning_banner_dismissed=False,
      prefilled_from_cycle_id=None.
    - If a NEO draft row is deleted/missing on server (simulating partial write or fresh device),
      GET /api/v1/client/anamnesis/draft self-heals from the immediately preceding completed cycle's
      raw_user_anamnesis without losing prefill or leaking SERVER_ONLY data.
    - Network-drop retry of POST /api/v1/cycles/start-neo-reassessment returns the exact same
      active NEO cycle idempotently with intact prefilled answers.
    """
    client, db, _ = neo03_env
    headers = _pair_patient_device(
        client, db, patient_id="pat_neo03_heal", device_id="dev_neo03_heal", code="510005"
    )

    # 1. Initial onboarding draft MUST NOT look like a returning cycle
    init_draft = client.get("/api/v1/client/anamnesis/draft", headers=headers)
    assert init_draft.status_code == 200
    id_body = init_draft.json()
    assert id_body["is_returning_cycle"] is False
    assert id_body["returning_banner_dismissed"] is False
    assert id_body["prefilled_from_cycle_id"] is None
    assert id_body["has_prefilled_answers"] is False

    # 2. Complete Cycle 1 and start NEO
    c1_answers = _rich_16_card_answers(weight=69, age=31, occupation="Biochemist")
    cycle_1_id = _complete_initial_cycle(client, db, headers, c1_answers)

    neo_resp = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers)
    assert neo_resp.status_code == 200, neo_resp.text
    neo_body = neo_resp.json()
    cycle_2_id = neo_body["cycle_id"]

    # 3. Network-drop retry of start-neo-reassessment is 100% idempotent
    retry_resp = client.post("/api/v1/cycles/start-neo-reassessment", headers=headers)
    assert retry_resp.status_code == 200
    retry_body = retry_resp.json()
    assert retry_body["cycle_id"] == cycle_2_id
    assert retry_body["prefill_source_cycle_id"] == cycle_1_id
    assert retry_body["prefilled_answers"]["weight"] == 69
    assert retry_body["prefilled_answers"]["work_occupation"] == "Biochemist"
    assert retry_body["returning_banner_dismissed"] is False

    # 4. Delete draft row to simulate fresh-client / self-healing recovery via GET /anamnesis/draft
    draft_row = AnamnesisDraftRepository(db).get_by_patient_id("pat_neo03_heal")
    assert draft_row is not None
    db.delete(draft_row)
    db.commit()

    healed = client.get("/api/v1/client/anamnesis/draft", headers=headers)
    assert healed.status_code == 200, healed.text
    hb = healed.json()
    assert hb["exists"] is True
    assert hb["is_finalized"] is False
    assert hb["cycle_id"] == cycle_2_id
    assert hb["is_returning_cycle"] is True
    assert hb["prefilled_from_cycle_id"] == cycle_1_id
    assert hb["has_prefilled_answers"] is True
    assert hb["returning_banner_dismissed"] is False
    assert hb["answers"]["weight"] == 69
    assert hb["answers"]["work_occupation"] == "Biochemist"
    assert hb["answers"]["chronic_condition_details"]["Endocrine"]["diagnosis"] == (
        "Subclinical hypothyroidism"
    )


def test_05_legacy_ru_values_survive_neo_prefill_sanitization():
    """
    Verifies legacy Russian / older-schema answer values survive NEO-03 prefill sanitization
    intact so Flutter hydration can map them cleanly without crash or silent wipe.
    """
    legacy_raw = {
        "gender": "Мужской",
        "age": 42,
        "height": 179,
        "weight": 84,
        "weight_change_status": "Стабильный",
        "nicotine_status": "Никогда",
        "alcohol_status": "Редко",
        "sleep_quality": "Хорошее",
        "work_occupation": "Инженер-конструктор",
        "anamnesis_last_page": 16,
    }
    sanitized = sanitize_prefill_answers_for_neo(legacy_raw)
    assert sanitized["gender"] == "Мужской"
    assert sanitized["age"] == 42
    assert sanitized["height"] == 179
    assert sanitized["weight"] == 84
    assert sanitized["work_occupation"] == "Инженер-конструктор"
    assert sanitized["anamnesis_last_page"] == 1
    assert sanitized["age_confirmation"] == "Confirmed"
