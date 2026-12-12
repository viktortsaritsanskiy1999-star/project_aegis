"""
AFLC01-PD-01 — Targeted Acceptance & Regression Test Suite:
Cross-Cycle Laboratory Observation Identity Fix.

Covers all 8 required verification scenarios (TEST 01 through TEST 08):
- TEST 01: Cross-cycle identical local observation_id (Cycle 1 LDL 4.6, Cycle 2 LDL 2.9, Cycle 3 LDL 2.7)
- TEST 02: True same-cycle duplicate observation_id deduplication
- TEST 03: Identical values, units, and dates across independent studies preserved
- TEST 04: Legacy compatibility with previously stored observation_id formats (zero DB migration)
- TEST 05: Unknown sample dates and incomplete attribution (no false dedup, no fabricated dates/cycles)
- TEST 06: Lab upload duplicate protection unchanged (same cycle blocked; new cycle preserved with attribution)
- TEST 07: Lab corrections, invalidations, supersedes_observation_id, version history, and active markers intact
- TEST 08: Actual HTTP payload delivery via real GeminiGateway + httpx.MockTransport to P-38, P-39, P-40
           with exact P-39 / P-40 historical JSON semantic parity.

Real Gemini generation calls: strictly 0.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Tuple

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import init_db
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.repositories.report_repository import ModelReportRepository
from app.schemas.consilium import (
    LabEventType,
    LabMarkerMutationItem,
    LabReferenceRange,
    SYSTEM_KEYS,
    SYSTEM_TITLES,
)
from app.schemas.privacy import PrivacyLevel
from app.services.audit_trail_service import AuditTrailService
from app.services.gemini_gateway import GeminiGateway
from app.services.historical_context_service import (
    HistoricalContextService,
    build_lab_observation_fingerprint,
)
from app.services.lab_revision_consilium_service import LabRevisionConsiliumService
from app.services.primary_consilium_service import PrimaryConsiliumService


@pytest.fixture()
def pd01_db(tmp_path) -> Session:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    init_db(engine, backup_dir=tmp_path / "backups")
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _seed_ledger_row(
    repo: ModelReportRepository,
    *,
    cycle_id: str,
    observations: List[Dict[str, Any]],
) -> None:
    active_markers = {o["marker_key"]: o for o in observations}
    repo.create_next_version(
        cycle_id=cycle_id,
        model="aegis-lab-ledger",
        report_type="laboratory_ledger",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "ledger_version": 1,
            "active_markers": active_markers,
            "observations_history": observations,
            "shared_labs_table": active_markers,
        },
    )


# ==============================================================================
# TEST 01 — Cross-Cycle Identical Local observation_id
# ==============================================================================

def test_01_cross_cycle_same_local_observation_id_all_three_survive(pd01_db: Session) -> None:
    """
    Cycle 1 (LDL 4.6), Cycle 2 (LDL 2.9), and Cycle 3 (LDL 2.7) all carry the identical
    local observation_id `obs_ldl_cholesterol_v1_1`.
    All 3 observations must be preserved across current + historical context.
    """
    t0 = datetime(2026, 9, 25, 8, 0, 0, tzinfo=timezone.utc)
    pd01_db.add(Patient(patient_id="pat_t01"))
    pd01_db.add_all(
        [
            MedicalCycle(cycle_id="cyc_t01_1", patient_id="pat_t01", status="completed", started_at=t0, closed_at=t0 + timedelta(days=14)),
            MedicalCycle(cycle_id="cyc_t01_2", patient_id="pat_t01", status="completed", started_at=t0 + timedelta(days=15), closed_at=t0 + timedelta(days=29)),
            MedicalCycle(cycle_id="cyc_t01_3", patient_id="pat_t01", status="pending_reassessment", started_at=t0 + timedelta(days=30)),
        ]
    )
    pd01_db.commit()

    repo = ModelReportRepository(pd01_db)
    _seed_ledger_row(
        repo,
        cycle_id="cyc_t01_1",
        observations=[
            {
                "observation_id": "obs_ldl_cholesterol_v1_1",
                "marker_key": "ldl_cholesterol",
                "display_name": "LDL Cholesterol",
                "value": "4.6",
                "numeric_value": 4.6,
                "unit": "mmol/L",
                "sample_date": "2026-09-25",
                "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"},
            }
        ],
    )
    _seed_ledger_row(
        repo,
        cycle_id="cyc_t01_2",
        observations=[
            {
                "observation_id": "obs_ldl_cholesterol_v1_1",
                "marker_key": "ldl_cholesterol",
                "display_name": "LDL Cholesterol",
                "value": "2.9",
                "numeric_value": 2.9,
                "unit": "mmol/L",
                "sample_date": "2026-10-10",
                "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"},
            }
        ],
    )
    c3_obs = {
        "observation_id": "obs_ldl_cholesterol_v1_1",
        "marker_key": "ldl_cholesterol",
        "display_name": "LDL Cholesterol",
        "value": "2.7",
        "numeric_value": 2.7,
        "unit": "mmol/L",
        "sample_date": "2026-10-25",
        "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"},
    }
    _seed_ledger_row(repo, cycle_id="cyc_t01_3", observations=[c3_obs])

    # Current-cycle fingerprint explicitly scoped to cyc_t01_3
    curr_fps = {build_lab_observation_fingerprint(c3_obs, cycle_id="cyc_t01_3")}
    assert curr_fps == {("obs_id", "cyc_t01_3", "obs_ldl_cholesterol_v1_1")}

    summary = HistoricalContextService(pd01_db).build_historical_context(
        "pat_t01",
        exclude_cycle_id="cyc_t01_3",
        current_cycle_lab_fingerprints=curr_fps,
    )
    hist_labs = summary.shared_structured_history["laboratory_history"]

    # Historical context has BOTH Cycle 1 (4.6) AND Cycle 2 (2.9); combined with Cycle 3 current (2.7) = all 3!
    hist_tuples = {(o["cycle_id"], o["value"], o["sample_date"], o["observation_id"]) for o in hist_labs}
    assert ("cyc_t01_1", "4.6", "2026-09-25", "obs_ldl_cholesterol_v1_1") in hist_tuples
    assert ("cyc_t01_2", "2.9", "2026-10-10", "obs_ldl_cholesterol_v1_1") in hist_tuples
    assert len(hist_labs) == 2

    combined_values = {o["value"] for o in hist_labs} | {c3_obs["value"]}
    assert combined_values == {"4.6", "2.9", "2.7"}


# ==============================================================================
# TEST 02 — True Same-Cycle Duplicate Deduplication
# ==============================================================================

def test_02_true_same_cycle_duplicate_observation_id_deduplicated(pd01_db: Session) -> None:
    """
    A single observation repeated within the SAME cycle with the same authoritative
    observation_id must deduplicate to 1 entry.
    """
    t0 = datetime(2026, 9, 25, 8, 0, 0, tzinfo=timezone.utc)
    pd01_db.add(Patient(patient_id="pat_t02"))
    pd01_db.add_all(
        [
            MedicalCycle(cycle_id="cyc_t02_1", patient_id="pat_t02", status="completed", started_at=t0, closed_at=t0 + timedelta(days=10)),
            MedicalCycle(cycle_id="cyc_t02_2", patient_id="pat_t02", status="pending_reassessment", started_at=t0 + timedelta(days=11)),
        ]
    )
    pd01_db.commit()

    repo = ModelReportRepository(pd01_db)
    dup_obs = {
        "observation_id": "obs_crp_v1_1",
        "marker_key": "crp",
        "display_name": "hs-CRP",
        "value": "1.2",
        "numeric_value": 1.2,
        "unit": "mg/L",
        "sample_date": "2026-09-25",
    }
    # Repeated twice inside observations_history AND also present in active_markers
    _seed_ledger_row(repo, cycle_id="cyc_t02_1", observations=[dict(dup_obs), dict(dup_obs)])

    fp1 = build_lab_observation_fingerprint(dup_obs, cycle_id="cyc_t02_1")
    fp2 = build_lab_observation_fingerprint(dup_obs, cycle_id="cyc_t02_1")
    assert fp1 == fp2 == ("obs_id", "cyc_t02_1", "obs_crp_v1_1")

    summary = HistoricalContextService(pd01_db).build_historical_context(
        "pat_t02", exclude_cycle_id="cyc_t02_2"
    )
    crp_obs = [o for o in summary.shared_structured_history["laboratory_history"] if o["marker_key"] == "crp"]
    assert len(crp_obs) == 1

    # Passing the exact same (cyc_t02_1, obs_crp_v1_1) in current_cycle_lab_fingerprints also deduplicates
    summary_dedup = HistoricalContextService(pd01_db).build_historical_context(
        "pat_t02",
        exclude_cycle_id="cyc_t02_2",
        current_cycle_lab_fingerprints={fp1},
    )
    assert len(summary_dedup.shared_structured_history["laboratory_history"]) == 0


# ==============================================================================
# TEST 03 — Identical Values, Units, and Dates Across Independent Studies
# ==============================================================================

def test_03_identical_values_units_and_dates_without_shared_identity_survive(pd01_db: Session) -> None:
    """
    Distinct observations with identical values, units, and sample dates must NEVER be
    collapsed unless they share proven same-cycle observation_id identity.
    """
    t0 = datetime(2026, 9, 25, 8, 0, 0, tzinfo=timezone.utc)
    pd01_db.add(Patient(patient_id="pat_t03"))
    pd01_db.add_all(
        [
            MedicalCycle(cycle_id="cyc_t03_1", patient_id="pat_t03", status="completed", started_at=t0, closed_at=t0 + timedelta(days=10)),
            MedicalCycle(cycle_id="cyc_t03_2", patient_id="pat_t03", status="completed", started_at=t0 + timedelta(days=11), closed_at=t0 + timedelta(days=20)),
            MedicalCycle(cycle_id="cyc_t03_3", patient_id="pat_t03", status="pending_reassessment", started_at=t0 + timedelta(days=21)),
        ]
    )
    pd01_db.commit()

    repo = ModelReportRepository(pd01_db)
    # Two distinct observations in Cycle 1 with identical value, unit, and date
    _seed_ledger_row(
        repo,
        cycle_id="cyc_t03_1",
        observations=[
            {"observation_id": "obs_tsh_v1_1", "marker_key": "tsh", "display_name": "TSH", "value": "2.1", "numeric_value": 2.1, "unit": "mIU/L", "sample_date": "2026-09-25"},
            {"observation_id": "obs_tsh_v2_1", "marker_key": "tsh", "display_name": "TSH", "value": "2.1", "numeric_value": 2.1, "unit": "mIU/L", "sample_date": "2026-09-25"},
        ],
    )
    # Another identical-value/unit/date observation in Cycle 2 with same local ID as first Cycle 1 entry
    _seed_ledger_row(
        repo,
        cycle_id="cyc_t03_2",
        observations=[
            {"observation_id": "obs_tsh_v1_1", "marker_key": "tsh", "display_name": "TSH", "value": "2.1", "numeric_value": 2.1, "unit": "mIU/L", "sample_date": "2026-09-25"},
        ],
    )

    summary = HistoricalContextService(pd01_db).build_historical_context(
        "pat_t03", exclude_cycle_id="cyc_t03_3"
    )
    tsh_obs = [o for o in summary.shared_structured_history["laboratory_history"] if o["marker_key"] == "tsh"]
    assert len(tsh_obs) == 3


# ==============================================================================
# TEST 04 — Legacy Compatibility Without DB Migration
# ==============================================================================

def test_04_legacy_stored_observation_ids_recovered_without_migration(pd01_db: Session) -> None:
    """
    Pre-existing DB rows written with legacy non-cycle-scoped observation_id format
    (`obs_ldl_cholesterol_v1_1`, `obs_glucose_v1_2`, without embedded `cycle_id` inside JSON)
    are fully recovered across multiple historical cycles without touching DB rows.
    """
    t0 = datetime(2026, 8, 1, 8, 0, 0, tzinfo=timezone.utc)
    pd01_db.add(Patient(patient_id="pat_t04"))
    pd01_db.add_all(
        [
            MedicalCycle(cycle_id="legacy_cyc_1", patient_id="pat_t04", status="completed", started_at=t0, closed_at=t0 + timedelta(days=20)),
            MedicalCycle(cycle_id="legacy_cyc_2", patient_id="pat_t04", status="completed", started_at=t0 + timedelta(days=21), closed_at=t0 + timedelta(days=40)),
            MedicalCycle(cycle_id="legacy_cyc_3", patient_id="pat_t04", status="pending_reassessment", started_at=t0 + timedelta(days=41)),
        ]
    )
    pd01_db.commit()

    repo = ModelReportRepository(pd01_db)
    # Legacy JSON dicts have NO cycle_id key inside the observation dict itself
    _seed_ledger_row(
        repo,
        cycle_id="legacy_cyc_1",
        observations=[
            {"observation_id": "obs_ldl_cholesterol_v1_1", "marker_key": "ldl_cholesterol", "display_name": "LDL", "value": "4.9", "numeric_value": 4.9, "unit": "mmol/L", "sample_date": "2026-08-01"},
            {"observation_id": "obs_glucose_v1_2", "marker_key": "glucose", "display_name": "Glucose", "value": "5.8", "numeric_value": 5.8, "unit": "mmol/L", "sample_date": "2026-08-01"},
        ],
    )
    _seed_ledger_row(
        repo,
        cycle_id="legacy_cyc_2",
        observations=[
            {"observation_id": "obs_ldl_cholesterol_v1_1", "marker_key": "ldl_cholesterol", "display_name": "LDL", "value": "3.4", "numeric_value": 3.4, "unit": "mmol/L", "sample_date": "2026-08-22"},
            {"observation_id": "obs_glucose_v1_2", "marker_key": "glucose", "display_name": "Glucose", "value": "5.3", "numeric_value": 5.3, "unit": "mmol/L", "sample_date": "2026-08-22"},
        ],
    )
    c3_curr = [
        {"observation_id": "obs_ldl_cholesterol_v1_1", "marker_key": "ldl_cholesterol", "display_name": "LDL", "value": "2.8", "numeric_value": 2.8, "unit": "mmol/L", "sample_date": "2026-09-12"},
        {"observation_id": "obs_glucose_v1_2", "marker_key": "glucose", "display_name": "Glucose", "value": "5.0", "numeric_value": 5.0, "unit": "mmol/L", "sample_date": "2026-09-12"},
    ]
    curr_fps = {build_lab_observation_fingerprint(o, cycle_id="legacy_cyc_3") for o in c3_curr}

    summary = HistoricalContextService(pd01_db).build_historical_context(
        "pat_t04", exclude_cycle_id="legacy_cyc_3", current_cycle_lab_fingerprints=curr_fps
    )
    labs = summary.shared_structured_history["laboratory_history"]
    assert len(labs) == 4
    assert {(o["cycle_id"], o["marker_key"], o["value"]) for o in labs} == {
        ("legacy_cyc_1", "ldl_cholesterol", "4.9"),
        ("legacy_cyc_1", "glucose", "5.8"),
        ("legacy_cyc_2", "ldl_cholesterol", "3.4"),
        ("legacy_cyc_2", "glucose", "5.3"),
    }


# ==============================================================================
# TEST 05 — Unknown Dates & Incomplete Attribution (No Fabrication / No False Dedup)
# ==============================================================================

def test_05_unknown_dates_and_incomplete_attribution_never_fabricated_or_collapsed(pd01_db: Session) -> None:
    """
    - Unknown sample_date remains None (never fabricated).
    - Missing cycle_id in an observation dict does NOT fabricate a cycle_id and NEVER
      causes unscoped fingerprints to collapse observations from confirmed cycles.
    - Priority of eff_cycle: explicit cycle_id > obs['_cycle_id'] > obs['cycle_id'].
    """
    # Verify exact eff_cycle precedence
    obs_both = {"observation_id": "obs_x", "_cycle_id": "from_internal", "cycle_id": "from_field"}
    assert build_lab_observation_fingerprint(obs_both, cycle_id="from_arg") == ("obs_id", "from_arg", "obs_x")
    assert build_lab_observation_fingerprint(obs_both) == ("obs_id", "from_internal", "obs_x")
    obs_field_only = {"observation_id": "obs_x", "cycle_id": "from_field"}
    assert build_lab_observation_fingerprint(obs_field_only) == ("obs_id", "from_field", "obs_x")

    # Missing cycle ownership -> unscoped fingerprint (never fabricates a cycle_id!)
    unscoped_fp = build_lab_observation_fingerprint({"observation_id": "obs_vitd_v1_1", "marker_key": "vitamin_d", "value": "24.5"})
    assert unscoped_fp[0] == "unscoped_obs_id"
    assert unscoped_fp[1] is None  # no fabricated report_id
    assert unscoped_fp[3] == "obs_vitd_v1_1"

    # Unscoped fingerprint passed in current_cycle_lab_fingerprints MUST NOT erase a real cycle's observation!
    t0 = datetime(2026, 9, 25, 8, 0, 0, tzinfo=timezone.utc)
    pd01_db.add(Patient(patient_id="pat_t05"))
    pd01_db.add_all(
        [
            MedicalCycle(cycle_id="cyc_t05_1", patient_id="pat_t05", status="completed", started_at=t0, closed_at=t0 + timedelta(days=10)),
            MedicalCycle(cycle_id="cyc_t05_2", patient_id="pat_t05", status="pending_reassessment", started_at=t0 + timedelta(days=11)),
        ]
    )
    pd01_db.commit()

    repo = ModelReportRepository(pd01_db)
    _seed_ledger_row(
        repo,
        cycle_id="cyc_t05_1",
        observations=[
            {
                "observation_id": "obs_vitd_v1_1",
                "marker_key": "vitamin_d",
                "display_name": "25-OH Vitamin D",
                "value": "24.5",
                "numeric_value": 24.5,
                "unit": "ng/mL",
                "sample_date": None,
                "is_uncertain": True,
                "uncertainty_note": "Missing specimen collection date",
            }
        ],
    )

    summary = HistoricalContextService(pd01_db).build_historical_context(
        "pat_t05",
        exclude_cycle_id="cyc_t05_2",
        current_cycle_lab_fingerprints={unscoped_fp},
    )
    labs = summary.shared_structured_history["laboratory_history"]
    assert len(labs) == 1
    assert labs[0]["marker_key"] == "vitamin_d"
    assert labs[0]["sample_date"] is None  # Unknown date preserved, never fabricated!
    assert labs[0]["cycle_id"] == "cyc_t05_1"


# ==============================================================================
# TEST 06 — Lab Upload Duplicate Protection Unchanged (Same Cycle vs New Cycle)
# ==============================================================================

def test_06_lab_upload_dedup_same_cycle_blocked_new_cycle_preserved(pd01_db: Session) -> None:
    """
    Confirms:
    1. Re-uploading the exact same laboratory study inside the SAME cycle is deduplicated
       by LabRevisionConsiliumService.upsert_ledger_mutations / is_reliable_study_duplicate().
    2. Uploading the same historical document in a NEW cycle preserves independent records
       with accurate cycle attribution (no unauthorized cross-cycle suppression).
    """
    t0 = datetime(2026, 9, 25, 8, 0, 0, tzinfo=timezone.utc)
    pd01_db.add(Patient(patient_id="pat_t06"))
    pd01_db.add_all(
        [
            MedicalCycle(cycle_id="cyc_t06_1", patient_id="pat_t06", status="active", started_at=t0),
            MedicalCycle(cycle_id="cyc_t06_2", patient_id="pat_t06", status="pending_reassessment", started_at=t0 + timedelta(days=20)),
        ]
    )
    pd01_db.commit()

    lab_svc = LabRevisionConsiliumService(db=pd01_db, now_provider=lambda: t0)
    study_mutations = [
        LabMarkerMutationItem(
            marker_key="ldl_cholesterol",
            display_name="LDL Cholesterol",
            value="4.6",
            unit="mmol/L",
            sample_date="2026-09-25",
            study_id="HLX-STUDY-01",
            event_type=LabEventType.INITIAL,
            reference_range=LabReferenceRange(low=0.0, high=3.0, text="< 3.0 mmol/L"),
        )
    ]

    # 1. First upload in Cycle 1 -> recorded
    st1 = lab_svc.upsert_laboratory_markers("cyc_t06_1", study_mutations)
    assert len(st1.observations_history) == 1
    assert st1.ledger_version == 1

    # 2. Duplicate re-upload of SAME study in Cycle 1 -> deduplicated by is_reliable_study_duplicate
    assert lab_svc.is_reliable_study_duplicate(
        markers=study_mutations,
        sample_date="2026-09-25",
        study_id="HLX-STUDY-01",
        observations_history=st1.observations_history,
    ) is True
    st1_dup = lab_svc.upsert_laboratory_markers("cyc_t06_1", study_mutations)
    assert len(st1_dup.observations_history) == 1

    # Close Cycle 1 and upload the same historical study in Cycle 2
    cyc1 = pd01_db.get(MedicalCycle, "cyc_t06_1")
    cyc1.status = "completed"
    cyc1.closed_at = t0 + timedelta(days=19)
    pd01_db.commit()

    st2 = lab_svc.upsert_laboratory_markers("cyc_t06_2", study_mutations)
    assert len(st2.observations_history) == 1

    # Both cycles preserve their attributed record without Cycle 2 erasing Cycle 1's historical entry
    c2_fps = {
        build_lab_observation_fingerprint(obs.model_dump(), cycle_id="cyc_t06_2")
        for obs in st2.observations_history
    }
    summary = HistoricalContextService(pd01_db).build_historical_context(
        "pat_t06", exclude_cycle_id="cyc_t06_2", current_cycle_lab_fingerprints=c2_fps
    )
    hist_labs = summary.shared_structured_history["laboratory_history"]
    assert len(hist_labs) == 1
    assert hist_labs[0]["cycle_id"] == "cyc_t06_1"
    assert hist_labs[0]["value"] == "4.6"


# ==============================================================================
# TEST 07 — Lab Corrections & Invalidations Unchanged
# ==============================================================================

def test_07_lab_corrections_invalidations_and_active_markers_unchanged(pd01_db: Session) -> None:
    """
    Verifies corrections, invalidations, supersedes_observation_id, version history,
    and active markers preserve exact production semantics.
    """
    t0 = datetime(2026, 9, 25, 8, 0, 0, tzinfo=timezone.utc)
    pd01_db.add(Patient(patient_id="pat_t07"))
    pd01_db.add(MedicalCycle(cycle_id="cyc_t07_1", patient_id="pat_t07", status="active", started_at=t0))
    pd01_db.commit()

    lab_svc = LabRevisionConsiliumService(db=pd01_db, now_provider=lambda: t0)
    st1 = lab_svc.upsert_laboratory_markers(
        "cyc_t07_1",
        [
            LabMarkerMutationItem(
                marker_key="tsh",
                display_name="TSH",
                value="54.0",  # OCR decimal typo
                unit="mIU/L",
                sample_date="2026-09-25",
                event_type=LabEventType.INITIAL,
            ),
            LabMarkerMutationItem(
                marker_key="crp",
                display_name="CRP",
                value="9.9",
                unit="mg/L",
                sample_date="2026-09-25",
                event_type=LabEventType.INITIAL,
            ),
        ],
    )
    orig_tsh_id = st1.active_markers["tsh"].observation_id
    orig_crp_id = st1.active_markers["crp"].observation_id

    # Apply CORRECTION to TSH and INVALIDATED to CRP
    st2 = lab_svc.upsert_laboratory_markers(
        "cyc_t07_1",
        [
            LabMarkerMutationItem(
                marker_key="tsh",
                value="5.4",
                event_type=LabEventType.CORRECTION,
                supersedes_observation_id=orig_tsh_id,
                correction_reason="Decimal point correction",
            ),
            LabMarkerMutationItem(
                marker_key="crp",
                value="9.9",
                event_type=LabEventType.INVALIDATED,
                supersedes_observation_id=orig_crp_id,
                correction_reason="Wrong patient page uploaded",
            ),
        ],
    )
    assert st2.ledger_version == 2
    assert st2.active_markers["tsh"].value == "5.4"
    assert st2.active_markers["tsh"].supersedes_observation_id == orig_tsh_id
    assert "crp" not in st2.active_markers
    orig_tsh_hist = [h for h in st2.observations_history if h.observation_id == orig_tsh_id][0]
    assert orig_tsh_hist.is_active is False


# ==============================================================================
# TEST 08 — Actual HTTP Payload Delivery to P-38, P-39, P-40 via GeminiGateway
# ==============================================================================

@pytest.mark.anyio
async def test_08_real_http_payload_delivery_p38_p39_p40_with_parity(pd01_db: Session, tmp_path) -> None:
    """
    Executes REAL PrimaryConsiliumService.run_primary_consilium in NEO_REASSESSMENT mode
    for Cycle 3 using real GeminiGateway + httpx.MockTransport (0 real Gemini calls).
    Verifies via actual HTTP request JSON bodies:
    - P-38 specialists receive current Cycle 3 LDL 2.7 + historical Cycle 1 LDL 4.6 & Cycle 2 LDL 2.9;
    - P-39 receives complete laboratory history across Cycle 1 & Cycle 2 (all sharing local obs_id);
    - P-40 receives complete laboratory history across Cycle 1 & Cycle 2;
    - P-39 and P-40 historical JSON blocks are semantically identical.
    """
    t0 = datetime(2026, 9, 25, 8, 0, 0, tzinfo=timezone.utc)
    pd01_db.add(Patient(patient_id="pat_t08"))
    pd01_db.add_all(
        [
            MedicalCycle(cycle_id="cyc_t08_1", patient_id="pat_t08", status="completed", started_at=t0, closed_at=t0 + timedelta(days=14)),
            MedicalCycle(cycle_id="cyc_t08_2", patient_id="pat_t08", status="completed", started_at=t0 + timedelta(days=15), closed_at=t0 + timedelta(days=29)),
            MedicalCycle(cycle_id="cyc_t08_3", patient_id="pat_t08", status="pending_reassessment", started_at=t0 + timedelta(days=30)),
        ]
    )
    pd01_db.commit()

    repo = ModelReportRepository(pd01_db)
    # Seed identical local obs_id `obs_ldl_cholesterol_v1_1` in Cycle 1 (4.6), Cycle 2 (2.9), Cycle 3 (2.7)
    _seed_ledger_row(
        repo,
        cycle_id="cyc_t08_1",
        observations=[
            {"observation_id": "obs_ldl_cholesterol_v1_1", "marker_key": "ldl_cholesterol", "display_name": "LDL Cholesterol", "value": "4.6", "numeric_value": 4.6, "unit": "mmol/L", "sample_date": "2026-09-25", "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"}},
        ],
    )
    _seed_ledger_row(
        repo,
        cycle_id="cyc_t08_2",
        observations=[
            {"observation_id": "obs_ldl_cholesterol_v1_1", "marker_key": "ldl_cholesterol", "display_name": "LDL Cholesterol", "value": "2.9", "numeric_value": 2.9, "unit": "mmol/L", "sample_date": "2026-10-10", "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"}},
            {"observation_id": "obs_tsh_v1_2", "marker_key": "tsh", "display_name": "TSH", "value": "2.6", "numeric_value": 2.6, "unit": "mIU/L", "sample_date": "2026-10-10", "reference_range": {"low": 0.4, "high": 4.0, "text": "0.4 - 4.0 mIU/L"}},
        ],
    )
    _seed_ledger_row(
        repo,
        cycle_id="cyc_t08_3",
        observations=[
            {"observation_id": "obs_ldl_cholesterol_v1_1", "marker_key": "ldl_cholesterol", "display_name": "LDL Cholesterol", "value": "2.7", "numeric_value": 2.7, "unit": "mmol/L", "sample_date": "2026-10-25", "reference_range": {"low": 0.0, "high": 3.0, "text": "< 3.0 mmol/L"}},
            {"observation_id": "obs_tsh_v1_2", "marker_key": "tsh", "display_name": "TSH", "value": "2.3", "numeric_value": 2.3, "unit": "mIU/L", "sample_date": "2026-10-25", "reference_range": {"low": 0.4, "high": 4.0, "text": "0.4 - 4.0 mIU/L"}},
        ],
    )
    # Seed NEO cycle lineage + preparatory M1 anamnesis + vitals for Cycle 3 so real NEO orchestration executes
    repo.create_next_version(
        cycle_id="cyc_t08_3",
        model="aegis-neo-lifecycle",
        report_type="neo_cycle_lineage",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={"previous_cycle_id": "cyc_t08_2", "new_cycle_id": "cyc_t08_3"},
    )
    repo.create_next_version(
        cycle_id="cyc_t08_3",
        model="gemini-4-hydrogen",
        report_type="preparatory_anamnesis_m1",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "agent_role": "anamnesis_m1",
            "user_view": {"summary": "Cycle 3 preventive follow-up profile."},
            "system_logic": {
                k: {"data": f"Cycle 3 {k} baseline.", "internal_comment": "Normal preventive review."}
                for k in SYSTEM_KEYS
            },
            "training_sandbox": {
                "raw_diagnostic_hypothesis": "Preventive lipid trend.",
                "data_gap_analysis": "None.",
                "error_probability": "low",
            },
        },
    )
    from app.models.health_measurement import HealthMeasurement

    pd01_db.add(
        HealthMeasurement(
            cycle_id="cyc_t08_3",
            measured_at=t0 + timedelta(days=30, minutes=5),
            pulse=62,
            systolic=118,
            diastolic=76,
            spo2=98,
            source="watch_sensor",
        )
    )
    pd01_db.commit()

    captured_requests: Dict[str, List[str]] = {"P-38": [], "P-39": [], "P-40": []}

    class _Test08Transport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            sys_txt = "\n".join(
                p.get("text", "") for p in (body.get("systemInstruction") or {}).get("parts") or []
            )
            usr_txt = "\n".join(
                p.get("text", "")
                for t in body.get("contents") or []
                for p in t.get("parts") or []
                if isinstance(p, dict)
            )
            url = str(request.url)
            if "gemini-3.5-flash-lite" in url:
                captured_requests["P-38"].append(usr_txt)
                out = {
                    "system_view": {"isolated_labs": {}},
                    "system_logic": {"system_general_shelf": "Reviewed longitudinal LDL and TSH."},
                    "training_sandbox": {"system_training_shelf": "Longitudinal monitoring."},
                }
            elif "gemini-4-neon" in url:
                captured_requests["P-39"].append(usr_txt)
                out = {
                    "flash_general_shelf": "NEO Deputy synthesis.",
                    "flash_training_shelf": "Deputy notes.",
                    "user_system_reports": {k: f"Overview {SYSTEM_TITLES[k]}" for k in SYSTEM_KEYS},
                }
            else:
                captured_requests["P-40"].append(usr_txt)
                out = {
                    "vitals_thresholds": {
                        "min_pessimum_bpm": 46,
                        "max_pessimum_bpm": 112,
                        "max_spike_delta_bpm": 25,
                        "clinical_rationale": "Calibrated for Cycle 3.",
                    },
                    "pro_general_shelf": "NEO Chief strategy.",
                    "pro_training_shelf": "Chief notes.",
                    "user_overall_report": {
                        "title": "Cycle 3 Summary",
                        "summary": "Stable preventive review.",
                        "highlights": ["LDL trend 4.6 -> 2.9 -> 2.7 mmol/L"],
                    },
                    "flash_quality_review": {
                        "approved_for_publication": True,
                        "rejection_reason": None,
                        "corrected_user_system_reports": {},
                    },
                }
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {"content": {"role": "model", "parts": [{"text": json.dumps(out)}]}, "finishReason": "STOP"}
                    ]
                },
                request=request,
            )

    gateway = GeminiGateway(
        api_key="test-08-mock-only",
        transport=_Test08Transport(),
        audit_service=AuditTrailService(storage_dir=tmp_path / "audit_t08", enabled=True),
    )
    svc = PrimaryConsiliumService(
        db=pd01_db,
        gateway=gateway,
        now_provider=lambda: t0 + timedelta(days=30, minutes=10),
    )
    res = await svc.run_primary_consilium("cyc_t08_3")
    assert res.mode.value == "neo_reassessment"

    # 1. Verify P-38 (8 specialists) received current Cycle 3 (2.7, 2.3) AND historical Cycle 1 (4.6) & Cycle 2 (2.9, 2.6)!
    assert len(captured_requests["P-38"]) == 8
    for payload_p38 in captured_requests["P-38"]:
        assert "4.6" in payload_p38 and "2026-09-25" in payload_p38
        assert "2.9" in payload_p38 and "2026-10-10" in payload_p38
        assert "2.6" in payload_p38
        assert "2.7" in payload_p38 and "2026-10-25" in payload_p38

    # 2. Verify P-39 & P-40 received identical historical JSON containing ALL prior-cycle labs!
    assert len(captured_requests["P-39"]) == 1
    assert len(captured_requests["P-40"]) == 1

    m39 = re.search(
        r"<NEO_DEPUTY_HISTORICAL_CLINICAL_DATA>\s*(\{[\s\S]*\})\s*</NEO_DEPUTY_HISTORICAL_CLINICAL_DATA>",
        captured_requests["P-39"][0],
    )
    m40 = re.search(
        r"<NEO_CHIEF_HISTORICAL_CLINICAL_DATA>\s*(\{[\s\S]*\})\s*</NEO_CHIEF_HISTORICAL_CLINICAL_DATA>",
        captured_requests["P-40"][0],
    )
    assert m39 and m40
    hist39 = json.loads(m39.group(1))
    hist40 = json.loads(m40.group(1))
    assert hist39 == hist40

    lab_hist = hist39["shared_historical_medical_context"]["laboratory_history"]
    delivered = {(o["cycle_id"], o["marker_key"], o["value"], o["sample_date"], o["observation_id"]) for o in lab_hist}
    assert ("cyc_t08_1", "ldl_cholesterol", "4.6", "2026-09-25", "obs_ldl_cholesterol_v1_1") in delivered
    assert ("cyc_t08_2", "ldl_cholesterol", "2.9", "2026-10-10", "obs_ldl_cholesterol_v1_1") in delivered
    assert ("cyc_t08_2", "tsh", "2.6", "2026-10-10", "obs_tsh_v1_2") in delivered
    assert len(lab_hist) == 3
