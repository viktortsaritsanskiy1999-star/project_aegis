from datetime import datetime, timezone
import asyncio
import json
from typing import Any, Dict
import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.base import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.repositories.report_repository import ModelReportRepository
from app.schemas.consilium import (
    BACKEND_TO_DASHBOARD_SYSTEM_ID,
    DASHBOARD_SYSTEM_IDS,
    SYSTEM_KEYS,
    ChiefSystemStatusesMap,
    ConsiliumMode,
    NeoProMasterOutput,
    OrganSystemStatus,
    ProMasterOutput,
)
from app.schemas.privacy import PrivacyLevel
from app.schemas.reports import ClientModelReportResponse, ClientReportContent
from app.services.consilium_prompts import (
    build_neo_pro_master_prompt,
    build_pro_master_prompt,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.neo_activation_service import NeoConsiliumActivationService
from app.services.primary_consilium_service import (
    NEO_CYCLE_LINEAGE_REPORT_TYPE,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PREPARATORY_OCR_REPORT_TYPE,
    PrimaryConsiliumService,
)


def _make_db():
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return SessionLocal()


def _gemini_envelope(payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "candidates": [
            {"content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}}
        ]
    }


def _sample_anamnesis_content() -> Dict[str, Any]:
    return {
        "agent_role": "anamnesis_m1",
        "user_view": {"summary": "Anamnesis summary."},
        "system_logic": {
            k: {"data": f"{k} baseline facts", "internal_comment": f"{k} comment"}
            for k in SYSTEM_KEYS
        },
        "training_sandbox": {
            "raw_diagnostic_hypothesis": "Baseline functional profile.",
            "data_gap_analysis": "Routine follow-up labs recommended.",
            "error_probability": "Low (10%)",
        },
    }


def _seed_ready_cycle(db, *, cycle_id: str, patient_id: str, status: str = "active") -> None:
    report_repo = ModelReportRepository(db)

    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id))
    db.add(MedicalCycle(cycle_id=cycle_id, patient_id=patient_id, status=status))
    db.add(
        HealthMeasurement(
            cycle_id=cycle_id,
            measured_at=datetime.now(timezone.utc),
            source="manual_input",
            systolic=122,
            diastolic=78,
            pulse=66,
            spo2=98,
        )
    )
    db.commit()

    report_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-mock",
        report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content=_sample_anamnesis_content(),
    )
    report_repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-mock",
        report_type=PREPARATORY_OCR_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "agent_role": "vision_ocr",
            "shared_labs_table": {
                "hemoglobin": {"value": 142, "unit": "g/L", "display_name": "Hemoglobin"},
                "glucose": {"value": 5.1, "unit": "mmol/L", "display_name": "Glucose"},
            },
        },
    )


def _build_mock_gateway(
    *,
    statuses_payload: Dict[str, str] | None,
    summary_prefix: str = "Neon conclusion",
    call_counter: Dict[str, int] | None = None,
) -> GeminiGateway:
    def handler(request: httpx.Request) -> httpx.Response:
        if call_counter is not None:
            call_counter["calls"] = call_counter.get("calls", 0) + 1
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = body["contents"][0]["parts"][0]["text"]

        if "Chief Physician" in prompt_text:
            pro_payload: Dict[str, Any] = {
                "vitals_thresholds": {
                    "min_pessimum_bpm": 46,
                    "max_pessimum_bpm": 122,
                    "max_spike_delta_bpm": 30,
                    "clinical_rationale": "Individualized resting HR profile.",
                },
                "pro_general_shelf": "Athena strategy text.",
                "pro_training_shelf": "Chief internal clinical synthesis.",
                "user_overall_report": {
                    "title": f"{summary_prefix} Overall",
                    "summary": f"{summary_prefix} overall patient summary.",
                    "highlights": ["Maintain routine hydration", "Continue sleep consistency"],
                },
                "flash_quality_review": {
                    "approved_for_publication": True,
                    "rejection_reason": None,
                    "corrected_user_system_reports": {},
                },
            }
            if statuses_payload is not None:
                pro_payload["system_statuses"] = statuses_payload
            return httpx.Response(200, json=_gemini_envelope(pro_payload))

        if "user_system_reports" in prompt_text:
            flash_payload = {
                "flash_general_shelf": "Deputy synthesis.",
                "flash_training_shelf": "Deputy internal audit.",
                "user_system_reports": {
                    k: f"{summary_prefix} for {k}: structured continuous clinical synthesis."
                    for k in SYSTEM_KEYS
                },
            }
            return httpx.Response(200, json=_gemini_envelope(flash_payload))

        # 8 Organ Specialists
        spec_payload = {
            "system_view": {"isolated_labs": {"marker": "stable"}},
            "system_logic": {"system_general_shelf": "Specialist academic synthesis."},
            "training_sandbox": {"system_training_shelf": "Specialist gap notes."},
        }
        return httpx.Response(200, json=_gemini_envelope(spec_payload))

    transport = httpx.MockTransport(handler)
    return GeminiGateway(
        api_key="test-key-never-called-live",
        transport=transport,
    )


def test_chief_system_statuses_schema_validation_and_strict_defaults():
    # 1. Valid canonical 8-system map passes validation
    valid = ChiefSystemStatusesMap.model_validate(
        {
            "nervous": "optimal",
            "respiratory": "optimal",
            "gi_tract": "priority",
            "immune_blood": "attention",
            "endocrine": "noData",
            "cardiovascular": "attention",
            "renal": "optimal",
            "musculoskeletal": "no_data",  # normalized to noData
        }
    )
    assert valid.to_canonical_dict() == {
        "nervous": "optimal",
        "respiratory": "optimal",
        "gi_tract": "priority",
        "immune_blood": "attention",
        "endocrine": "noData",
        "cardiovascular": "attention",
        "renal": "optimal",
        "musculoskeletal": "noData",
    }

    # 2. Legacy backend keys normalize cleanly
    aliased = ChiefSystemStatusesMap.model_validate(
        {"cvs": "priority", "kidneys": "attention", "immune": "optimal"}
    )
    assert aliased.cardiovascular == OrganSystemStatus.PRIORITY
    assert aliased.renal == OrganSystemStatus.ATTENTION
    assert aliased.immune_blood == OrganSystemStatus.OPTIMAL
    # Unspecified keys fail closed to noData (NEVER optimal)
    assert aliased.endocrine == OrganSystemStatus.NO_DATA
    assert aliased.nervous == OrganSystemStatus.NO_DATA

    # 3. Invalid status or extra system key rejected
    with pytest.raises(Exception):
        ChiefSystemStatusesMap.model_validate({"cardiovascular": "healthy_guess"})
    with pytest.raises(Exception):
        ChiefSystemStatusesMap.model_validate({"unknown_organ": "optimal"})

    # 4. Missing system_statuses on ProMasterOutput / NeoProMasterOutput defaults all 8 to noData
    pro = ProMasterOutput.model_validate(
        {
            "vitals_thresholds": {
                "min_pessimum_bpm": 48,
                "max_pessimum_bpm": 120,
                "max_spike_delta_bpm": 28,
                "clinical_rationale": "Baseline rationale",
            },
            "pro_general_shelf": "Strategy",
            "pro_training_shelf": "Sandbox",
            "user_overall_report": {
                "title": "Overview",
                "summary": "Summary",
                "highlights": [],
            },
        }
    )
    assert pro.system_statuses is None
    assert pro.resolve_dashboard_system_statuses() == {
        sys_id: "noData" for sys_id in DASHBOARD_SYSTEM_IDS
    }
    assert isinstance(NeoProMasterOutput.model_validate(pro.model_dump()), NeoProMasterOutput)

    # 5. Chief prompts explicitly request system_statuses for both INITIAL and NEO
    assert '"system_statuses"' in build_pro_master_prompt("ctx")
    assert '"system_statuses"' in build_neo_pro_master_prompt("ctx", "hist")


def test_primary_consilium_persists_chief_statuses_and_rereads_with_zero_ai_calls():
    db = _make_db()
    cycle_id = "cycle_c4g3_init_01"
    patient_id = "pat_c4g3_01"
    _seed_ready_cycle(db, cycle_id=cycle_id, patient_id=patient_id)

    expected_statuses = {
        "nervous": "optimal",
        "respiratory": "optimal",
        "gi_tract": "priority",
        "immune_blood": "attention",
        "endocrine": "noData",
        "cardiovascular": "attention",
        "renal": "optimal",
        "musculoskeletal": "optimal",
    }
    calls = {"calls": 0}
    gateway = _build_mock_gateway(
        statuses_payload=expected_statuses,
        summary_prefix="INITIAL Neon",
        call_counter=calls,
    )
    service = PrimaryConsiliumService(db=db, gateway=gateway)

    result = asyncio.run(service.run_primary_consilium(cycle_id=cycle_id))
    assert calls["calls"] == 10  # 8 specialists + 1 deputy + 1 chief

    # Verify response contains Chief status + canonical dashboard ID + Neon conclusion
    for backend_key in SYSTEM_KEYS:
        canonical_id = BACKEND_TO_DASHBOARD_SYSTEM_ID[backend_key]
        rep = result.system_reports[backend_key]
        assert rep.content.dashboard_system_id == canonical_id
        assert rep.content.system_status == expected_statuses[canonical_id]
        assert rep.content.metrics["system_status"] == expected_statuses[canonical_id]
        assert f"INITIAL Neon for {backend_key}" in rep.content.summary

    # Re-read persisted reports after restart (0 AI calls!)
    calls_before_reread = calls["calls"]
    repo = ModelReportRepository(db)
    persisted = repo.list_client_facing(cycle_id=cycle_id)
    validated = [ClientModelReportResponse.model_validate(r) for r in persisted]
    sys_by_id = {
        r.content.dashboard_system_id: r
        for r in validated
        if r.report_type.startswith("system_user_report_")
    }
    assert set(sys_by_id.keys()) == set(DASHBOARD_SYSTEM_IDS)
    for sys_id, exp_status in expected_statuses.items():
        assert sys_by_id[sys_id].content.system_status == exp_status
    assert calls["calls"] == calls_before_reread


def test_initial_and_neo_cycles_remain_strictly_isolated():
    db = _make_db()
    patient_id = "pat_c4g3_neo"
    c1 = "cycle_c4g3_init"
    c2 = "cycle_c4g3_neo"

    _seed_ready_cycle(db, cycle_id=c1, patient_id=patient_id, status="active")
    init_statuses = {
        "nervous": "attention",
        "respiratory": "optimal",
        "gi_tract": "priority",
        "immune_blood": "noData",
        "endocrine": "noData",
        "cardiovascular": "priority",
        "renal": "noData",
        "musculoskeletal": "optimal",
    }
    svc_init = PrimaryConsiliumService(
        db=db,
        gateway=_build_mock_gateway(
            statuses_payload=init_statuses, summary_prefix="INITIAL"
        ),
    )
    asyncio.run(svc_init.run_primary_consilium(cycle_id=c1))

    # Close INITIAL cycle before starting NEO reassessment (real lifecycle)
    c1_row = db.get(MedicalCycle, c1)
    c1_row.status = "completed"
    db.commit()

    # Prepare NEO cycle_2 in pending_reassessment with lineage pointing to c1
    _seed_ready_cycle(
        db, cycle_id=c2, patient_id=patient_id, status="pending_reassessment"
    )
    ModelReportRepository(db).create_next_version(
        cycle_id=c2,
        model="system",
        report_type=NEO_CYCLE_LINEAGE_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "new_cycle_id": c2,
            "previous_cycle_id": c1,
            "patient_id": patient_id,
            "mode": ConsiliumMode.NEO_REASSESSMENT.value,
        },
    )
    neo_statuses = {
        "nervous": "optimal",
        "respiratory": "optimal",
        "gi_tract": "attention",
        "immune_blood": "optimal",
        "endocrine": "attention",
        "cardiovascular": "optimal",
        "renal": "attention",
        "musculoskeletal": "optimal",
    }
    svc_neo = PrimaryConsiliumService(
        db=db,
        gateway=_build_mock_gateway(
            statuses_payload=neo_statuses, summary_prefix="NEO_V2"
        ),
    )
    neo_res = asyncio.run(
        svc_neo.run_primary_consilium(
            cycle_id=c2,
            mode=ConsiliumMode.NEO_REASSESSMENT,
        )
    )
    assert neo_res.system_reports["cvs"].content.system_status == "optimal"
    assert neo_res.system_reports["kidneys"].content.system_status == "attention"

    # Activate NEO (0 LLM calls)
    neo_act_calls = {"calls": 0}
    act_service = NeoConsiliumActivationService(
        db=db,
        gateway=_build_mock_gateway(
            statuses_payload=neo_statuses, call_counter=neo_act_calls
        ),
    )
    act_service.activate_prepared_neo(cycle_id=c2, patient_id=patient_id)
    assert neo_act_calls["calls"] == 0

    repo = ModelReportRepository(db)
    c1_reports = {
        r.content["dashboard_system_id"]: r.content
        for r in repo.list_client_facing(cycle_id=c1)
        if r.report_type.startswith("system_user_report_")
    }
    c2_reports = {
        r.content["dashboard_system_id"]: r.content
        for r in repo.list_client_facing(cycle_id=c2)
        if r.report_type.startswith("system_user_report_")
    }

    assert c1_reports["cardiovascular"]["system_status"] == "priority"
    assert "INITIAL" in c1_reports["cardiovascular"]["summary"]
    assert c2_reports["cardiovascular"]["system_status"] == "optimal"
    assert "NEO_V2" in c2_reports["cardiovascular"]["summary"]
    assert c1_reports["renal"]["system_status"] == "noData"
    assert c2_reports["renal"]["system_status"] == "attention"


def test_historical_reports_without_new_fields_remain_fully_compatible():
    db = _make_db()
    cycle_id = "cycle_legacy_01"
    db.add(Patient(patient_id="pat_legacy"))
    db.add(MedicalCycle(cycle_id=cycle_id, patient_id="pat_legacy", status="active"))
    db.commit()
    repo = ModelReportRepository(db)
    legacy_row = repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-2.5-flash",
        report_type="system_user_report_cvs",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Cardiovascular Overview",
            "summary": "Legacy calm wellness summary before C4-G.3.",
            "report_date": "2026-01-15",
            "system_key": "cvs",
            "has_changes": True,
            "metrics": {"author_model": "gemini-2.5-flash"},
            "entries": [
                {
                    "date": "2026-01-15",
                    "summary": "Legacy calm wellness summary before C4-G.3.",
                    "has_changes": True,
                }
            ],
        },
    )
    validated = ClientModelReportResponse.model_validate(legacy_row)
    assert validated.content.system_status is None
    assert validated.content.dashboard_system_id is None
    assert "Legacy calm wellness summary" in validated.content.summary

    # Verify invalid system_status is strictly rejected by ClientReportContent
    with pytest.raises(Exception):
        ClientReportContent.model_validate(
            {
                "title": "Bad",
                "summary": "Summary",
                "system_status": "green_magic",
            }
        )
