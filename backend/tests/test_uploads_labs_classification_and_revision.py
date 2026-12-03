"""
Comprehensive tests for AEGIS Uploads & Labs:
- Canonical 10-category LabCategoryId enum & specimen-first EN/RU/translit classification
- Vision OCR Stage 1 -> Stage 2 Reconciler recovery -> LabLedger (v0 seeding + v>0 upsert)
- Manual Edit, Add Missing Biomarker, and date-aware is_user_corrected overwrite protection
- Read-time legacy category backfill & crash-free deserialization (zero AI, zero data loss)
- Patient & Cycle isolation across client lab endpoints
- Automatic Background Lab Revision via ClinicalAutomationService (15m debounce + 72h cooldown + Weekly context, 0 live AI)
- Audit Trail fail-closed encryption guard
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.pairing_code import PairingCode
from app.models.patient import Patient
from app.repositories.report_repository import ModelReportRepository
from app.routers import client_cascade as client_cascade_router
from app.security.auth import DeviceSession, require_device_session
from app.services.primary_consilium_service import PREPARATORY_ANAMNESIS_REPORT_TYPE
from tests.test_primary_consilium import _sample_anamnesis_output
from app.schemas.consilium import (
    LabEventType,
    LabMarkerMutationItem,
    LabObservationEntry,
    LabReferenceRange,
    VisionOcrMarkerItem,
    VisionOcrPageExtraction,
    VisionOcrReconciliationOutput,
)
from app.schemas.lab_categories import (
    LAB_CATEGORY_ORDER,
    LabCategoryId,
    classify_lab_marker_category,
)
from app.schemas.privacy import PrivacyLevel
from app.security.encryption import EncryptionError
from app.services.audit_trail_service import AuditRecord, AuditTrailService
from app.services.clinical_automation_service import (
    AutomationJobType,
    ClinicalAutomationService,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.lab_context_service import assemble_consilium_laboratory_context
from app.services.lab_revision_consilium_service import (
    LABORATORY_LEDGER_REPORT_TYPE,
    PREPARATORY_OCR_REPORT_TYPE,
    LabRevisionConsiliumService,
)
from app.services.lab_scheduling_service import LabChangeType, LabSchedulingService
from app.services.lab_vision_ocr_service import LabVisionOcrService
from tests.stage1_mock_gemini_transport import Stage1DeterministicMockTransport


class ControlledClock:
    def __init__(self, start: datetime) -> None:
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: Any) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now

    def iso(self) -> str:
        return self._now.isoformat().replace("+00:00", "Z")


@pytest.fixture()
def isolated_db(tmp_path: Path):
    db_file = tmp_path / "test_uploads_labs.db"
    engine = create_engine(
        f"sqlite:///{db_file}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        yield session, SessionLocal
    finally:
        session.close()
        engine.dispose()


def _seed_patient_cycle(
    db: Session,
    patient_id: str,
    cycle_id: str,
    now_dt: datetime,
    *,
    primary_completed: bool = True,
) -> MedicalCycle:
    if db.query(Patient).filter(Patient.patient_id == patient_id).first() is None:
        db.add(Patient(patient_id=patient_id))
    cycle = MedicalCycle(
        cycle_id=cycle_id,
        patient_id=patient_id,
        status="active",
        started_at=now_dt,
        created_at=now_dt,
    )
    db.add(cycle)
    db.flush()

    if primary_completed:
        repo = ModelReportRepository(db)
        m1_content = dict(_sample_anamnesis_output())
        m1_content["agent_role"] = "anamnesis_m1"
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-mock-flash",
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=m1_content,
            created_at=now_dt,
            commit=False,
        )
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-mock-pro",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": "Primary Baseline Report",
                "summary": "Initial clinical baseline completed.",
                "report_date": now_dt.date().isoformat(),
            },
            created_at=now_dt,
            commit=False,
        )
    db.commit()
    return cycle


async def _no_sleep(_seconds: float) -> None:
    return None


def _make_mock_gateway(clock: ControlledClock):
    transport = Stage1DeterministicMockTransport(clock=clock)  # type: ignore[arg-type]
    gateway = GeminiGateway(
        api_key="mock-uploads-test-key",
        base_url="http://mock-gemini.invalid/v1beta",
        transport=transport,
        sleep_func=_no_sleep,
        max_retries=1,
        initial_backoff_seconds=0.01,
    )
    return gateway, transport


# ==============================================================================
# 1. CANONICAL 10-CATEGORY DICTIONARY & SPECIMEN-FIRST RULES
# ==============================================================================


def test_01_canonical_10_categories_and_specimen_first_boundaries():
    assert len(LAB_CATEGORY_ORDER) == 10
    assert [c.value for c in LAB_CATEGORY_ORDER] == [
        "cbc",
        "biochemistry",
        "lipids",
        "electrolytes_vitamins",
        "hormones",
        "inflammation_immune",
        "coagulation",
        "infections",
        "urinalysis_stool",
        "other",
    ]

    # Specimen-first urine & stool must NEVER go into serum biochemistry
    assert (
        classify_lab_marker_category(
            marker_key="urine_glucose",
            display_name="Глюкоза в моче",
            legacy_category="biochemistry",
        )
        == LabCategoryId.URINALYSIS_STOOL
    )
    assert (
        classify_lab_marker_category(
            marker_key="creatinine",
            display_name="Креатинин (моча)",
            legacy_category="biochemistry",
        )
        == LabCategoryId.URINALYSIS_STOOL
    )
    assert (
        classify_lab_marker_category(
            marker_key="fecal_calprotectin",
            display_name="Кальпротектин в кале",
        )
        == LabCategoryId.URINALYSIS_STOOL
    )

    # Serum Russian names containing 'моч' or 'кал' MUST NOT false-match urinalysis_stool
    assert (
        classify_lab_marker_category(marker_key="urea", display_name="Мочевина")
        == LabCategoryId.BIOCHEMISTRY
    )
    assert (
        classify_lab_marker_category(
            marker_key="uric_acid", display_name="Мочевая кислота"
        )
        == LabCategoryId.BIOCHEMISTRY
    )
    assert (
        classify_lab_marker_category(marker_key="potassium", display_name="Калий (K+)")
        == LabCategoryId.ELECTROLYTES_VITAMINS
    )
    assert (
        classify_lab_marker_category(marker_key="calcium", display_name="Кальций общий")
        == LabCategoryId.ELECTROLYTES_VITAMINS
    )

    # CBC includes ESR (СОЭ) & color index
    assert (
        classify_lab_marker_category(marker_key="esr", display_name="СОЭ (по Вестергрену)")
        == LabCategoryId.CBC
    )
    assert (
        classify_lab_marker_category(
            marker_key="color_index", display_name="Цветовой показатель"
        )
        == LabCategoryId.CBC
    )

    # Dictionary beats broad legacy "biochemistry" for lipids & iron/vitamins
    assert (
        classify_lab_marker_category(
            marker_key="ldl_cholesterol",
            display_name="LDL Cholesterol",
            legacy_category="biochemistry",
        )
        == LabCategoryId.LIPIDS
    )
    assert (
        classify_lab_marker_category(
            marker_key="ferritin",
            display_name="Ферритин",
            legacy_category="biochemistry",
        )
        == LabCategoryId.ELECTROLYTES_VITAMINS
    )
    assert (
        classify_lab_marker_category(
            marker_key="hba1c",
            display_name="Гликированный гемоглобин (HbA1c)",
        )
        == LabCategoryId.BIOCHEMISTRY
    )

    # Legacy Mock aliases map cleanly; unknown markers safely fall back to 'other'
    assert (
        classify_lab_marker_category(
            marker_key="unknown_lip", display_name="Custom Lipid", legacy_category="Lipids"
        )
        == LabCategoryId.LIPIDS
    )
    assert (
        classify_lab_marker_category(
            marker_key="ca_125", display_name="CA-125 Tumor Marker"
        )
        == LabCategoryId.OTHER
    )
    # Carbon Finding #5 regression: no substring false matches ('вич' in 'первичный', 'esr' in 'ESR1'),
    # and instrumental case 'мочой' must route to urinalysis_stool.
    assert (
        classify_lab_marker_category(
            marker_key="primary_screen", display_name="Первичный скрининг"
        )
        == LabCategoryId.OTHER
    )
    assert (
        classify_lab_marker_category(
            marker_key="esr1_gene", display_name="ESR1 Estrogen Receptor 1"
        )
        == LabCategoryId.OTHER
    )
    assert (
        classify_lab_marker_category(
            marker_key="albumin_excretion", display_name="Белок с мочой"
        )
        == LabCategoryId.URINALYSIS_STOOL
    )


# ==============================================================================
# 2. RECONCILER RECOVERY & BASELINE SEEDING (v0 + v>0) PRESERVE CATEGORY_ID
# ==============================================================================


def test_02_reconciler_recovers_stage1_category_and_v0_seeding_sorts_dates(isolated_db):
    db, _ = isolated_db
    t0 = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    gateway, _ = _make_mock_gateway(clock)

    cycle_id = "cyc_rec_v0"
    _seed_patient_cycle(db, "pat_rec_v0", cycle_id, t0)

    ocr_svc = LabVisionOcrService(db=db, gateway=gateway, now_provider=clock.now)
    # Stage 1 extracted ferritin as electrolytes_vitamins and urine glucose inside urinalysis section
    s1 = [
        VisionOcrPageExtraction(
            page_number=1,
            source_filename="panel.jpg",
            section_name="Общий анализ мочи",
            markers=[
                VisionOcrMarkerItem(
                    row_id="p1_r1",
                    original_name="Ferritin",
                    marker_key="ferritin",
                    raw_value="55",
                    numeric_value=55.0,
                    unit="ng/mL",
                    category_id=LabCategoryId.ELECTROLYTES_VITAMINS,
                ),
                VisionOcrMarkerItem(
                    row_id="p1_r2",
                    original_name="Glucose",
                    marker_key="glucose",
                    raw_value="negative",
                    category_id=LabCategoryId.BIOCHEMISTRY,  # wrong Stage 1 cat despite urine section
                ),
            ],
        )
    ]
    # Reconciler accidentally drops ferritin category_id to 'other'
    flash_out = VisionOcrReconciliationOutput(
        total_pages_reconciled=1,
        reconciled_markers=[
            VisionOcrMarkerItem(
                row_id="p1_r1",
                source_row_ids=["p1_r1"],
                original_name="Ferritin",
                marker_key="ferritin",
                raw_value="55",
                numeric_value=55.0,
                unit="ng/mL",
                category_id=LabCategoryId.OTHER,
            ),
            VisionOcrMarkerItem(
                row_id="p1_r2",
                source_row_ids=["p1_r2"],
                original_name="Glucose",
                marker_key="glucose",
                raw_value="negative",
                category_id=LabCategoryId.BIOCHEMISTRY,
            ),
        ],
    )
    recovered = ocr_svc.validate_and_recover_reconciliation(s1, flash_out)
    by_key = {m.marker_key: m for m in recovered.reconciled_markers}
    assert by_key["ferritin"].category_id == LabCategoryId.ELECTROLYTES_VITAMINS
    assert by_key["glucose"].category_id == LabCategoryId.URINALYSIS_STOOL

    # Verify v0 baseline seeding preserves category_id AND sorts chronologically by sample_date
    repo = ModelReportRepository(db)
    repo.create_next_version(
        cycle_id=cycle_id,
        model="mock-ocr",
        report_type=PREPARATORY_OCR_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "confirmed_observations": [
                # Deliberately put newer date FIRST and older date SECOND
                {
                    "marker_key": "ldl_cholesterol",
                    "display_name": "LDL Cholesterol",
                    "value": "3.1",
                    "numeric_value": 3.1,
                    "unit": "mmol/L",
                    "sample_date": "2026-12-01",
                    "category_id": "lipids",
                },
                {
                    "marker_key": "ldl_cholesterol",
                    "display_name": "LDL Cholesterol",
                    "value": "4.2",
                    "numeric_value": 4.2,
                    "unit": "mmol/L",
                    "sample_date": "2026-10-15",
                    "category_id": "lipids",
                },
                # Carbon Finding #4 regression: undated entry must NOT overwrite a dated active marker in v0 seeding
                {
                    "marker_key": "ldl_cholesterol",
                    "display_name": "LDL Cholesterol",
                    "value": "9.9",
                    "numeric_value": 9.9,
                    "unit": "mmol/L",
                    "sample_date": None,
                    "category_id": "lipids",
                },
            ]
        },
        created_at=t0,
        commit=True,
    )

    rev_svc = LabRevisionConsiliumService(db=db, gateway=gateway, now_provider=clock.now)
    state = rev_svc.get_lab_ledger_state(cycle_id)
    assert state.ledger_version == 1
    assert state.active_markers["ldl_cholesterol"].category_id == LabCategoryId.LIPIDS
    # Newer date (2026-12-01 -> 3.1) MUST be active even though older date appeared later in list!
    assert state.active_markers["ldl_cholesterol"].sample_date == "2026-12-01"
    assert state.active_markers["ldl_cholesterol"].numeric_value == 3.1


# ==============================================================================
# 3. MANUAL EDIT, ADD MARKER, & DATE-AWARE is_user_corrected PROTECTION
# ==============================================================================


def test_03_manual_edit_add_marker_and_user_correction_date_protection(isolated_db):
    db, _ = isolated_db
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    gateway, _ = _make_mock_gateway(clock)

    patient_id = "pat_edit_prot"
    cycle_id = "cyc_edit_prot"
    _seed_patient_cycle(db, patient_id, cycle_id, t0)

    rev_svc = LabRevisionConsiliumService(db=db, gateway=gateway, now_provider=clock.now)
    sched_svc = LabSchedulingService(db=db, gateway=gateway, now_provider=clock.now)

    # 1. Baseline OCR marker on 2026-12-01
    rev_svc.upsert_laboratory_markers(
        cycle_id=cycle_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="hs_crp",
                display_name="hs-CRP",
                value=2.4,
                unit="mg/L",
                sample_date="2026-12-01",
                reference_range=LabReferenceRange(low=0.0, high=1.0, text="< 1.0"),
                study_id="ORD-100",
                category_id=LabCategoryId.INFLAMMATION_IMMUNE,
            )
        ],
    )

    # 2. No-op manual edit (same value 2.4 -> 2.4, omitting reference_range) must be NO_CHANGE
    noop_resp = sched_svc.process_manual_edit(
        cycle_id=cycle_id,
        patient_id=patient_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="hs_crp",
                display_name="hs-CRP",
                value=2.4,
                unit="mg/L",
                sample_date="2026-12-01",
            )
        ],
    )
    assert noop_resp.change_type == LabChangeType.NO_CHANGE

    # 3. Meaningful manual correction (2.4 -> 1.8) preserves category_id, study_id, reference_range
    edit_resp = sched_svc.process_manual_edit(
        cycle_id=cycle_id,
        patient_id=patient_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="hs_crp",
                display_name="hs-CRP",
                value=1.8,
                unit="mg/L",
                sample_date="2026-12-01",
            )
        ],
    )
    assert edit_resp.change_type == LabChangeType.MEANINGFUL_CHANGE
    after_edit = rev_svc.get_lab_ledger_state(cycle_id)
    active_crp = after_edit.active_markers["hs_crp"]
    assert active_crp.numeric_value == 1.8
    assert active_crp.is_user_corrected is True
    assert active_crp.category_id == LabCategoryId.INFLAMMATION_IMMUNE
    assert active_crp.study_id == "ORD-100"
    assert active_crp.reference_range is not None
    assert active_crp.reference_range.text == "< 1.0"

    # 4. Re-upload of SAME-DATE (2026-12-01) and OLDER-DATE (2026-11-15) and UNDATED OCR
    #    MUST NOT overwrite user's active correction (1.8), while preserving history!
    rev_svc.upsert_laboratory_markers(
        cycle_id=cycle_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="hs_crp",
                display_name="hs-CRP",
                event_type=LabEventType.NEW_STUDY,
                value=2.4,
                unit="mg/L",
                sample_date="2026-12-01",
                is_user_corrected=False,
                study_id="ORD-100-REUPLOAD",
            ),
            LabMarkerMutationItem(
                marker_key="hs_crp",
                display_name="hs-CRP",
                event_type=LabEventType.NEW_STUDY,
                value=3.0,
                unit="mg/L",
                sample_date="2026-11-15",
                is_user_corrected=False,
                study_id="ORD-099",
            ),
            LabMarkerMutationItem(
                marker_key="hs_crp",
                display_name="hs-CRP",
                event_type=LabEventType.NEW_STUDY,
                value=2.9,
                unit="mg/L",
                sample_date=None,
                is_user_corrected=False,
            ),
        ],
    )
    after_old_ocr = rev_svc.get_lab_ledger_state(cycle_id)
    assert after_old_ocr.active_markers["hs_crp"].numeric_value == 1.8
    assert after_old_ocr.active_markers["hs_crp"].is_user_corrected is True

    # 5. Genuine NEW real study with strictly LATER date (2026-12-10) MUST become active!
    rev_svc.upsert_laboratory_markers(
        cycle_id=cycle_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="hs_crp",
                display_name="hs-CRP",
                event_type=LabEventType.NEW_STUDY,
                value=0.7,
                unit="mg/L",
                sample_date="2026-12-10",
                is_user_corrected=False,
                study_id="ORD-200",
                category_id=LabCategoryId.INFLAMMATION_IMMUNE,
            )
        ],
    )
    after_newer_study = rev_svc.get_lab_ledger_state(cycle_id)
    assert after_newer_study.active_markers["hs_crp"].numeric_value == 0.7
    assert after_newer_study.active_markers["hs_crp"].sample_date == "2026-12-10"
    # Previous user correction (1.8) is preserved in observations_history
    assert any(
        obs.numeric_value == 1.8 and obs.is_user_corrected
        for obs in after_newer_study.observations_history
    )

    # 6. Manually adding a missing omitted biomarker (qualitative + explicit category)
    add_resp = sched_svc.process_manual_edit(
        cycle_id=cycle_id,
        patient_id=patient_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="hbsag",
                display_name="HBsAg",
                event_type=LabEventType.NEW_STUDY,
                value="negative",
                sample_date="2026-12-02",
                category_id=LabCategoryId.INFECTIONS,
                is_user_corrected=True,
                correction_reason="Manually added by patient",
            )
        ],
    )
    assert add_resp.change_type == LabChangeType.MEANINGFUL_CHANGE
    final_state = rev_svc.get_lab_ledger_state(cycle_id)
    assert "hbsag" in final_state.active_markers
    assert final_state.active_markers["hbsag"].value == "negative"
    assert final_state.active_markers["hbsag"].category_id == LabCategoryId.INFECTIONS
    assert final_state.active_markers["hbsag"].is_user_corrected is True


# ==============================================================================
# 4. LEGACY READ-TIME BACKFILL, DESERIALIZATION SAFETY, & REF-RANGE DIFF FIX
# ==============================================================================


def test_04_legacy_records_backfill_without_loss_and_ref_range_diff(isolated_db):
    db, _ = isolated_db
    t0 = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    gateway, _ = _make_mock_gateway(clock)

    cycle_id = "cyc_legacy_bf"
    _seed_patient_cycle(db, "pat_legacy_bf", cycle_id, t0)

    repo = ModelReportRepository(db)
    # Seed legacy OCR report with old Mock categories ("Lipids", "Renal", "Hematology")
    repo.create_next_version(
        cycle_id=cycle_id,
        model="legacy-ocr",
        report_type=PREPARATORY_OCR_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "markers": [
                {"marker_key": "ldl_cholesterol", "original_name": "LDL Cholesterol", "category": "Lipids"},
                {"marker_key": "creatinine", "original_name": "Creatinine", "category": "Renal"},
                {"marker_key": "hemoglobin", "original_name": "Hemoglobin", "category": "Hematology"},
                {"marker_key": "mysterious_panel", "original_name": "Mysterious Marker", "category": "Inflammation"},
            ]
        },
        created_at=t0,
        commit=False,
    )
    # Seed legacy ledger v1 WITHOUT category_id AND WITH an unexpected extra key
    repo.create_next_version(
        cycle_id=cycle_id,
        model="aegis-lab-ledger",
        report_type=LABORATORY_LEDGER_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "ledger_version": 1,
            "recorded_at": t0.isoformat(),
            "active_markers": {
                "ldl_cholesterol": {
                    "observation_id": "obs_ldl_1",
                    "marker_key": "ldl_cholesterol",
                    "display_name": "LDL Cholesterol",
                    "value": 3.4,
                    "numeric_value": 3.4,
                    "unit": "mmol/L",
                    "sample_date": "2026-12-01",
                    "recorded_at": t0.isoformat(),
                    "legacy_extra_field": "must_not_cause_silent_drop",
                },
                "creatinine": {
                    "observation_id": "obs_cr_1",
                    "marker_key": "creatinine",
                    "display_name": "Creatinine",
                    "value": 82,
                    "numeric_value": 82.0,
                    "unit": "umol/L",
                    "sample_date": "2026-12-01",
                    "recorded_at": t0.isoformat(),
                },
                "mysterious_panel": {
                    "observation_id": "obs_mys_1",
                    "marker_key": "mysterious_panel",
                    "display_name": "Mysterious Marker",
                    "value": "4.2",
                    "numeric_value": 4.2,
                    "unit": "U/mL",
                    "sample_date": "2026-12-01",
                    "recorded_at": t0.isoformat(),
                },
            },
            "observations_history": [
                {
                    "observation_id": "obs_ldl_1",
                    "marker_key": "ldl_cholesterol",
                    "display_name": "LDL Cholesterol",
                    "value": 3.4,
                    "numeric_value": 3.4,
                    "unit": "mmol/L",
                    "sample_date": "2026-12-01",
                    "recorded_at": t0.isoformat(),
                    "legacy_extra_field": "must_not_crash_diff",
                }
            ],
        },
        created_at=t0,
        commit=True,
    )

    rev_svc = LabRevisionConsiliumService(db=db, gateway=gateway, now_provider=clock.now)
    state = rev_svc.get_lab_ledger_state(cycle_id)
    assert set(state.active_markers.keys()) == {
        "ldl_cholesterol",
        "creatinine",
        "mysterious_panel",
    }
    assert state.active_markers["ldl_cholesterol"].category_id == LabCategoryId.LIPIDS
    assert state.active_markers["creatinine"].category_id == LabCategoryId.BIOCHEMISTRY
    assert (
        state.active_markers["mysterious_panel"].category_id
        == LabCategoryId.INFLAMMATION_IMMUNE
    )
    assert len(state.category_catalog) == 10

    # _get_ledger_active_markers_by_version & compute_laboratory_diff must not crash on legacy extra keys
    diff = rev_svc.compute_laboratory_diff(cycle_id, baseline_version=0, target_version=1)
    assert len(diff.added_markers) == 3

    # Verify _reference_ranges_differ text bug fix
    assert (
        LabRevisionConsiliumService._reference_ranges_differ(
            LabReferenceRange(low=0.0, high=1.0, text="< 1.0"),
            LabReferenceRange(low=0.0, high=1.0, text="< 1.5"),
        )
        is True
    )
    assert (
        LabRevisionConsiliumService._reference_ranges_differ(
            LabReferenceRange(low=0.0, high=1.0, text="< 1.0"),
            LabReferenceRange(low=0.0, high=1.0, text="< 1.0"),
        )
        is False
    )


# ==============================================================================
# 5. AUTOMATIC LAB REVISION WORKER (15m DEBOUNCE + 72h COOLDOWN + WEEKLY + 0 LIVE AI)
# ==============================================================================


@pytest.mark.anyio
async def test_05_automatic_lab_revision_debounce_cooldown_and_weekly_context(isolated_db):
    db, _ = isolated_db
    t0 = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)
    clock = ControlledClock(t0)
    gateway, transport = _make_mock_gateway(clock)

    patient_id = "pat_auto_rev"
    cycle_id = "cyc_auto_rev"
    _seed_patient_cycle(db, patient_id, cycle_id, t0, primary_completed=True)

    sched_svc = LabSchedulingService(db=db, gateway=gateway, now_provider=clock.now)
    auto_svc = ClinicalAutomationService(
        db=db,
        gateway=gateway,
        now_provider=clock.now,
        enable_daily_journal=False,
        enable_weekly_plan=False,
        enable_server_daily_questions=False,
        enable_wellness_daily=False,
        enable_automatic_weekly=False,
        enable_lab_revision=True,
    )

    # 1. Patient adds a meaningful lab update at t0
    resp = sched_svc.process_manual_edit(
        cycle_id=cycle_id,
        patient_id=patient_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="hs_crp",
                display_name="hs-CRP",
                value=2.4,
                unit="mg/L",
                sample_date="2026-12-01",
                category_id=LabCategoryId.INFLAMMATION_IMMUNE,
            )
        ],
    )
    assert resp.change_type == LabChangeType.MEANINGFUL_CHANGE

    # Updated labs are IMMEDIATELY visible to Weekly context even while debounced!
    weekly_ctx = assemble_consilium_laboratory_context(db, cycle_id)
    assert "hs_crp" in weekly_ctx.shared_labs_table

    # 2. At t0 + 10 min (inside 15-minute debounce): worker must NOT execute Lab Revision yet
    clock.advance(minutes=10)
    jobs_early = await auto_svc.process_due_jobs(discover=True, limit=10)
    assert [j for j in jobs_early if j.job_type == AutomationJobType.LAB_REVISION] == []

    # 3. At t0 + 16 min (past 15-minute debounce): worker discovers, enqueues & executes Lab Revision!
    clock.advance(minutes=6)
    jobs_ready = await auto_svc.process_due_jobs(discover=True, limit=10)
    lab_rev_jobs = [j for j in jobs_ready if j.job_type == AutomationJobType.LAB_REVISION]
    assert len(lab_rev_jobs) == 1
    assert lab_rev_jobs[0].status.value == "completed", f"Lab revision failed: {lab_rev_jobs[0].last_error}"
    # Mock transport handled all AI calls (zero live calls)
    assert len(transport.invocations) > 0

    # Verify cooldown is active (72h) and last_evaluated_ledger_version updated
    status_after = sched_svc.get_scheduling_status(cycle_id)
    assert status_after.cooldown_until_utc is not None

    # 4. Second meaningful edit during 72-hour cooldown (at t0 + 30 min):
    clock.advance(minutes=14)
    resp2 = sched_svc.process_manual_edit(
        cycle_id=cycle_id,
        patient_id=patient_id,
        mutations=[
            LabMarkerMutationItem(
                marker_key="ldl_cholesterol",
                display_name="LDL Cholesterol",
                value=3.6,
                unit="mmol/L",
                sample_date="2026-12-01",
                category_id=LabCategoryId.LIPIDS,
            )
        ],
    )
    assert resp2.change_type == LabChangeType.MEANINGFUL_CHANGE

    # Even 1 hour later (past 15m debounce, still inside 72h cooldown), worker must NOT run a second revision
    clock.advance(hours=1)
    jobs_cooldown = await auto_svc.process_due_jobs(discover=True, limit=10)
    assert [j for j in jobs_cooldown if j.job_type == AutomationJobType.LAB_REVISION] == []

    # Weekly context already sees the new LDL even during cooldown!
    weekly_ctx2 = assemble_consilium_laboratory_context(db, cycle_id)
    assert "ldl_cholesterol" in weekly_ctx2.shared_labs_table

    # 5. Advance past 72-hour cooldown: worker executes second Lab Revision cleanly!
    clock.advance(hours=72)
    jobs_post_cd = await auto_svc.process_due_jobs(discover=True, limit=10)
    lab_rev_jobs_2 = [
        j for j in jobs_post_cd if j.job_type == AutomationJobType.LAB_REVISION
    ]
    assert len(lab_rev_jobs_2) == 1
    assert lab_rev_jobs_2[0].status.value == "completed"


# ==============================================================================
# 6. PATIENT & CYCLE ISOLATION OVER CLIENT HTTP ENDPOINTS
# ==============================================================================


def test_06_patient_isolation_across_client_labs_endpoints(isolated_db, monkeypatch):
    db, SessionLocal = isolated_db
    t0 = datetime.now(timezone.utc)
    clock = ControlledClock(t0)
    gateway, _ = _make_mock_gateway(clock)

    monkeypatch.setattr(settings, "pairing_secret", "test-uploads-isolation-secret-001")

    _seed_patient_cycle(db, "pat_iso_A", "cyc_iso_A", t0)
    _seed_patient_cycle(db, "pat_iso_B", "cyc_iso_B", t0)
    db.add(
        PairingCode(
            code_hash=PairingCode.hash_code("111222"),
            patient_id="pat_iso_A",
            expires_at=t0 + timedelta(hours=2),
        )
    )
    db.add(
        PairingCode(
            code_hash=PairingCode.hash_code("333444"),
            patient_id="pat_iso_B",
            expires_at=t0 + timedelta(hours=2),
        )
    )
    db.commit()

    def override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    prev_overrides = dict(app.dependency_overrides)
    try:
        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[client_cascade_router.get_gemini_gateway] = lambda: gateway
        app.dependency_overrides[client_cascade_router.get_server_now_provider] = lambda: clock.now

        client = TestClient(app)

        pair_a = client.post(
            "/api/v1/auth/pair",
            json={"pairing_code": "111222", "device_name": "TestPhoneA", "platform": "android"},
        )
        assert pair_a.status_code == 200, pair_a.text
        token_a = pair_a.json()["access_token"]

        pair_b = client.post(
            "/api/v1/auth/pair",
            json={"pairing_code": "333444", "device_name": "TestPhoneB", "platform": "android"},
        )
        assert pair_b.status_code == 200, pair_b.text
        token_b = pair_b.json()["access_token"]

        headers_a = {"Authorization": f"Bearer {token_a}"}
        headers_b = {"Authorization": f"Bearer {token_b}"}

        # Patient A adds Ferritin
        r_add_a = client.post(
            "/api/v1/client/cascade/labs/manual-edit",
            headers=headers_a,
            json={
                "mutations": [
                    {
                        "marker_key": "ferritin",
                        "display_name": "Ferritin",
                        "event_type": "new_study",
                        "value": 85.0,
                        "unit": "ng/mL",
                        "sample_date": "2026-12-01",
                        "category_id": "electrolytes_vitamins",
                    }
                ]
            },
        )
        assert r_add_a.status_code == 200, r_add_a.text

        # Patient B queries /api/v1/client/labs/state -> MUST NOT see Patient A's ferritin!
        r_state_b = client.get("/api/v1/client/labs/state", headers=headers_b)
        assert r_state_b.status_code == 200
        body_b = r_state_b.json()
        assert body_b["cycle_id"] == "cyc_iso_B"
        assert "ferritin" not in body_b["active_markers"]

        # Patient A sees strictly Patient A's ferritin with category_id='electrolytes_vitamins'
        r_state_a = client.get("/api/v1/client/labs/state", headers=headers_a)
        assert r_state_a.status_code == 200
        body_a = r_state_a.json()
        assert body_a["cycle_id"] == "cyc_iso_A"
        assert body_a["active_markers"]["ferritin"]["category_id"] == "electrolytes_vitamins"
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(prev_overrides)


# ==============================================================================
# 7. AUDIT TRAIL FAIL-CLOSED ENCRYPTION GUARD
# ==============================================================================


def test_07_audit_trail_fail_closed_when_encryption_required(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "data_encryption_keys", "")
    monkeypatch.setattr(settings, "active_encryption_kid", "")

    svc = AuditTrailService(storage_dir=tmp_path / "audit", enabled=True)
    record = AuditRecord(
        call_id="call_fail_closed_01",
        patient_id="pat_sec_01",
        cycle_id="cyc_sec_01",
        stage="lab_ocr",
        model_role="flash_lite",
        model_name="mock",
        status="success",
        created_at_utc=datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).isoformat(),
        prompt="test",
        raw_response_text="{}",
    )
    with pytest.raises(EncryptionError):
        svc.record_call(record)
