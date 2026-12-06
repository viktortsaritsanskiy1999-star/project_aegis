"""
HR-01: Authoritative Clinical Baseline — Comprehensive Isolated Backend Tests.

Strictly uses an isolated temporary SQLite DB and httpx.MockTransport:
- Gemini API calls = 0
- Live network attempts = 0
- Protected production DB is never touched.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base, get_db
from app.main import app
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.pairing_repository import PairingRepository
from app.routers.client_cascade import (
    get_gemini_gateway as get_cascade_gemini_gateway,
)
from app.routers.vitals import (
    get_gemini_gateway as get_vitals_gemini_gateway,
    get_server_now_provider,
)
from app.schemas.consilium import (
    AegisAgentRole,
    AnamnesisModelOutput,
    AnamnesisOrganFact,
    AnamnesisSystemLogicMap,
    AnamnesisTrainingSandbox,
    AnamnesisUserView,
    ConsiliumMode,
)
from app.schemas.privacy import PrivacyLevel
from app.services.clinical_baseline_service import (
    AUTHORITATIVE_CLINICAL_BASELINE_REPORT_TYPE,
    ClinicalBaselineService,
    compute_mathematical_median,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.mode2_vitals_service import (
    ATHENA_MODE2_EPISODE_REPORT_TYPE,
)
from app.services.primary_consilium_service import PrimaryConsiliumService


def _build_mock_anamnesis_content() -> Dict[str, Any]:
    fact = AnamnesisOrganFact(data="No acute findings.", internal_comment="Baseline nominal.")
    out = AnamnesisModelOutput(
        user_view=AnamnesisUserView(
            summary="Stable 35yo male baseline anamnesis.",
        ),
        system_logic=AnamnesisSystemLogicMap(
            cvs=fact,
            respiratory=fact,
            gi_tract=fact,
            kidneys=fact,
            endocrine=fact,
            nervous=fact,
            musculoskeletal=fact,
            immune=fact,
        ),
        training_sandbox=AnamnesisTrainingSandbox(
            raw_diagnostic_hypothesis="Baseline cardiovascular screening.",
            data_gap_analysis="No critical data gaps.",
            error_probability="Low",
        ),
    )
    return out.model_dump(mode="json")


def _build_mock_consilium_transport(captured_prompts: List[Dict[str, Any]]):
    """
    Deterministic zero-network Gemini mock returning valid structured outputs
    for 8 organ specialists, Deputy Flash, and Chief Physician Argon (Primary & NEO).
    """
    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        prompt_text = ""
        try:
            prompt_text = body["contents"][0]["parts"][0]["text"]
        except Exception:
            prompt_text = str(body)

        captured_prompts.append({
            "url": str(request.url),
            "prompt": prompt_text,
        })

        # Distinguish Organ Specialist vs Deputy Flash vs Chief Physician Pro
        if "=== DRAFT 8 USER SYSTEM REPORTS FROM DEPUTY FLASH" in prompt_text:
            is_neo = "HISTORICAL CLINICAL CONTEXT" in prompt_text or "NEO" in prompt_text.upper()
            payload: Dict[str, Any] = {
                "pro_general_shelf": "Chief Physician holistic synthesis.",
                "pro_training_shelf": "Chief Physician internal training analysis.",
                "athena_handoff": "Monitor resting HR and BP.",
                "vitals_thresholds": {
                    "min_pessimum_bpm": 46,
                    "max_pessimum_bpm": 116,
                    "max_spike_delta_bpm": 26,
                    "clinical_rationale": "Personalized from authoritative HR baseline.",
                },
                "user_system_reports": {
                    k: {
                        "status_color": "green",
                        "summary": f"{k} nominal",
                        "key_markers": [],
                        "recommendations": [],
                    }
                    for k in (
                        "cvs", "respiratory", "neuro", "endo",
                        "gi", "renal", "musculoskeletal", "immune",
                    )
                },
            }
            if is_neo:
                payload["longitudinal_delta_summary"] = "Stable compared to prior cycle."
        elif "=== CONCLUSIONS OF 8 ORGAN SYSTEM AGENTS ===" in prompt_text:
            is_neo = "HISTORICAL CLINICAL CONTEXT" in prompt_text or "NEO" in prompt_text.upper()
            payload = {
                "flash_general_shelf": "Deputy Flash synthesis.",
                "flash_training_shelf": "Deputy Flash internal notes.",
                "user_system_reports": {
                    k: {
                        "status_color": "green",
                        "summary": f"{k} nominal draft",
                        "key_markers": [],
                        "recommendations": [],
                    }
                    for k in (
                        "cvs", "respiratory", "neuro", "endo",
                        "gi", "renal", "musculoskeletal", "immune",
                    )
                },
            }
            if is_neo:
                payload["longitudinal_comparison"] = "Stable delta."
        else:
            payload = {
                "system_logic": {
                    "system_general_shelf": "Organ specialist general finding.",
                    "status_color": "green",
                },
                "training_sandbox": {
                    "system_training_shelf": "Organ specialist internal log.",
                },
            }

        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"content": {"parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}}
                ],
                "usageMetadata": {
                    "promptTokenCount": 40,
                    "candidatesTokenCount": 25,
                    "totalTokenCount": 65,
                },
            },
        )

    return httpx.MockTransport(_handler)


@pytest.fixture()
def hr01_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "hr01_isolated_test.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autocommit=False, autoflush=False)

    fixed_now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=2)
    captured_prompts: List[Dict[str, Any]] = []
    mock_transport = _build_mock_consilium_transport(captured_prompts)

    def _override_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    def _override_gateway():
        return GeminiGateway(
            api_key="mock-hr01-zero-live",
            base_url="http://mock-gemini.invalid/v1beta",
            transport=mock_transport,
        )

    monkeypatch.setattr(settings, "enable_mode2_monitoring", True)

    db = TestingSession()
    try:
        t_seed = fixed_now - timedelta(hours=36)
        # Patient A with Cycle A1 (active) and Cycle A2 (pending_reassessment for NEO)
        db.add(Patient(patient_id="pat_hr01_a", status="active", created_at=t_seed))
        db.add(
            MedicalCycle(
                cycle_id="cyc_hr01_a1",
                patient_id="pat_hr01_a",
                status="active",
                created_at=t_seed,
            )
        )
        db.add(
            MedicalCycle(
                cycle_id="cyc_hr01_a2_neo",
                patient_id="pat_hr01_a",
                status="pending_reassessment",
                created_at=fixed_now - timedelta(hours=1),
            )
        )
        # Patient B with Cycle B1 (for strict patient isolation test)
        db.add(Patient(patient_id="pat_hr01_b", status="active", created_at=t_seed))
        db.add(
            MedicalCycle(
                cycle_id="cyc_hr01_b1",
                patient_id="pat_hr01_b",
                status="active",
                created_at=t_seed,
            )
        )
        db.commit()

        pairing = PairingRepository(db, secret=settings.pairing_secret)
        pairing.create_code(patient_id="pat_hr01_a", ttl_minutes=60, raw_code_override="111222")
        pairing.create_code(patient_id="pat_hr01_b", ttl_minutes=60, raw_code_override="333444")
    finally:
        db.close()

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_vitals_gemini_gateway] = _override_gateway
    app.dependency_overrides[get_cascade_gemini_gateway] = _override_gateway
    app.dependency_overrides[get_server_now_provider] = lambda: (lambda: fixed_now)

    client_a = TestClient(app)
    pair_a = client_a.post(
        "/api/v1/auth/pair",
        json={"pairing_code": "111222", "device_name": "HR01 Phone A", "platform": "mobile"},
    )
    assert pair_a.status_code == 200, pair_a.text
    token_a = pair_a.json()["access_token"]
    client_a.headers.update({"Authorization": f"Bearer {token_a}"})

    client_b = TestClient(app)
    pair_b = client_b.post(
        "/api/v1/auth/pair",
        json={"pairing_code": "333444", "device_name": "HR01 Phone B", "platform": "mobile"},
    )
    assert pair_b.status_code == 200, pair_b.text
    token_b = pair_b.json()["access_token"]
    client_b.headers.update({"Authorization": f"Bearer {token_b}"})

    try:
        yield {
            "client_a": client_a,
            "client_b": client_b,
            "Session": TestingSession,
            "now": fixed_now,
            "captured_prompts": captured_prompts,
            "gateway_factory": _override_gateway,
        }
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_mathematical_median_even_and_odd():
    # Odd
    assert compute_mathematical_median([62, 70, 74, 80, 95]) == (74, 74.0)
    assert compute_mathematical_median([68]) == (68, 68.0)
    # Even (exact midpoint & ROUND_HALF_UP; contrasts with old lower-median (n-1)//2 = 70!)
    assert compute_mathematical_median([60, 70, 75, 80]) == (73, 72.5)
    assert compute_mathematical_median([68, 72]) == (70, 70.0)
    assert compute_mathematical_median([71, 72]) == (72, 71.5)
    # Empty -> never fabricates
    assert compute_mathematical_median([]) == (None, None)


def test_24h_watch_baseline_even_median_samsung_avg_no_mode2_and_no_overwrite(hr01_env):
    client_a: TestClient = hr01_env["client_a"]
    now: datetime = hr01_env["now"]
    Session = hr01_env["Session"]

    # 24 valid samples spanning 23 hours + invalid + duplicate + extreme 155 bpm (MUST NOT trigger Mode 2!)
    # Sorted valid BPMs (24 even count): 11x 68, 1x 70, 1x 75, 10x 78, 1x 155 -> mid pair (70, 75) -> exact 72.5, rounded 73!
    # Note: legacy lower-median (n-1)//2 would have returned 70 instead of 73!
    valid_bpms = [68] * 11 + [70, 75] + [78] * 10 + [155]
    samples = []
    for i, bpm in enumerate(valid_bpms):
        ts = now - timedelta(hours=23 - i, minutes=5)
        samples.append({
            "bpm": bpm,
            "measured_at": ts.isoformat(),
            "sample_id": f"hc:hr:rec_{i}:{int(ts.timestamp() * 1000)}",
            "data_origin": "com.sec.android.app.shealth",
            "recording_method": "automatically_recorded",
            "source_device": "samsung SM-L500",
            "is_reliable_quality": True,
            "is_simulated": False,
        })
    # Add duplicate sample, manual_entry, out-of-bounds, and simulated sample -> must be excluded!
    samples.append(dict(samples[0]))  # duplicate sample_id
    samples.append({
        "bpm": 99,
        "measured_at": (now - timedelta(hours=2)).isoformat(),
        "sample_id": "hc:hr:manual_1",
        "recording_method": "manual_entry",
        "is_reliable_quality": True,
    })
    samples.append({
        "bpm": 12,  # out of bounds < 20
        "measured_at": (now - timedelta(hours=3)).isoformat(),
        "sample_id": "hc:hr:bad_low",
    })
    samples.append({
        "bpm": 88,
        "measured_at": (now - timedelta(hours=4)).isoformat(),
        "sample_id": "hc:hr:sim_1",
        "is_simulated": True,
    })

    resp = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "watch_24h_history",
            "samples": samples,
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
            "samsung_average_hr_bpm": 74.0,
            "samsung_average_source": "health_connect_aggregate_bpm_avg:com.sec.android.app.shealth",
        },
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["status"] == "ready"
    assert data["patient_id"] == "pat_hr01_a"
    assert data["cycle_id"] == "cyc_hr01_a1"
    assert data["origin"] == "watch_24h_history"
    assert data["median_hr_bpm"] == 73
    assert data["median_hr_bpm_exact"] == 72.5
    assert data["samsung_average_hr_bpm"] == 74.0
    assert data["samsung_average_source"] == "health_connect_aggregate_bpm_avg:com.sec.android.app.shealth"
    assert data["valid_measurement_count"] == 24
    assert data["excluded_invalid_count"] == 3
    assert data["excluded_duplicate_count"] == 1
    assert data["completeness_status"] == "full"
    assert data["covered_hour_buckets"] >= 23
    assert data["temporal_coverage_hours"] == 23.0
    assert data["provenance"]["raw_samples_persisted_count"] == 24

    # Verify raw 24h samples were stored verbatim as historical AND zero Mode 2 episodes triggered!
    db = Session()
    try:
        hist_rows = (
            db.query(HealthMeasurement)
            .filter(HealthMeasurement.cycle_id == "cyc_hr01_a1")
            .all()
        )
        assert len(hist_rows) == 24
        assert all(r.is_historical is True for r in hist_rows)
        assert any(r.pulse == 155 for r in hist_rows)  # raw extreme preserved, not averaged!

        mode2_eps = (
            db.query(ModelReport)
            .filter(
                ModelReport.cycle_id == "cyc_hr01_a1",
                ModelReport.report_type == ATHENA_MODE2_EPISODE_REPORT_TYPE,
            )
            .all()
        )
        assert len(mode2_eps) == 0, "24h historical baseline import must NEVER trigger Mode 2!"
    finally:
        db.close()

    # Now ingest subsequent live operational telemetry (pulse=98, bp=120/80, spo2=98)
    # and verify clinical baseline is NEVER overwritten!
    live_resp = client_a.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_hr01_a1",
            "measurements": [
                {
                    "measured_at": (now - timedelta(seconds=10)).isoformat(),
                    "source": "watch_sensor",
                    "pulse": 98,
                    "systolic": 120,
                    "diastolic": 80,
                    "spo2": 98,
                    "is_historical": False,
                    "ingestion_mode": "live",
                    "phase": "standard",
                }
            ],
        },
    )
    assert live_resp.status_code in (200, 201), live_resp.text

    # GET clinical-baseline still returns authoritative 73 (NOT overwritten by 98!)
    get_resp = client_a.get("/api/v1/vitals/clinical-baseline", params={"cycle_id": "cyc_hr01_a1"})
    assert get_resp.status_code == 200, get_resp.text
    assert get_resp.json()["median_hr_bpm"] == 73
    assert get_resp.json()["median_hr_bpm_exact"] == 72.5

    # PrimaryConsiliumService resolves the EXACT SAME 73 bpm and passes full factual metadata (no recalculation to 70 or 98!)
    db = Session()
    try:
        consilium_svc = PrimaryConsiliumService(
            db=db,
            gateway=hr01_env["gateway_factory"](),
            now_provider=lambda: now,
        )
        resolved = consilium_svc._resolve_cycle_baseline_vitals_metrics("cyc_hr01_a1")
        assert resolved["pulse"] == 73  # exact backend authoritative baseline, NOT 98 (live) and NOT 70 (old lower-median)!
        assert resolved["systolic"] == 120
        assert resolved["diastolic"] == 80
        assert resolved["spo2"] == 98

        vitals_stream = consilium_svc._load_latest_vitals_stream("cyc_hr01_a1", "Not conducted")
        assert vitals_stream["heart_rate"] == "73 bpm"
        cb_hr = vitals_stream["clinical_baseline_hr"]
        assert cb_hr["median_hr_bpm"] == 73
        assert cb_hr["median_hr_bpm_exact"] == 72.5
        assert cb_hr["samsung_average_hr_bpm"] == 74.0
        assert cb_hr["valid_measurement_count"] == 24
        assert cb_hr["completeness_status"] == "full"
    finally:
        db.close()


def test_without_samsung_average_incomplete_and_empty_never_fabricates(hr01_env):
    client_a: TestClient = hr01_env["client_a"]
    now: datetime = hr01_env["now"]

    # 1. Empty / all-invalid samples -> insufficient_data, median_hr_bpm=None, never fabricates
    empty_resp = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "watch_24h_history",
            "samples": [
                {
                    "bpm": 5,  # invalid
                    "measured_at": (now - timedelta(hours=1)).isoformat(),
                }
            ],
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
        },
    )
    assert empty_resp.status_code == 200, empty_resp.text
    ed = empty_resp.json()
    assert ed["status"] == "insufficient_data"
    assert ed["median_hr_bpm"] is None
    assert ed["completeness_status"] == "empty"
    assert ed["samsung_average_hr_bpm"] is None

    # 2. Incomplete (minimal) 3-sample 30-min coverage WITHOUT Samsung average -> works cleanly & reports minimal honestly
    minimal_resp = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "watch_24h_history",
            "samples": [
                {"bpm": 66, "measured_at": (now - timedelta(minutes=30)).isoformat(), "sample_id": "m1"},
                {"bpm": 70, "measured_at": (now - timedelta(minutes=15)).isoformat(), "sample_id": "m2"},
                {"bpm": 74, "measured_at": (now - timedelta(minutes=5)).isoformat(), "sample_id": "m3"},
            ],
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
        },
    )
    assert minimal_resp.status_code == 201, minimal_resp.text
    md = minimal_resp.json()
    assert md["status"] == "ready"
    assert md["median_hr_bpm"] == 70
    assert md["samsung_average_hr_bpm"] is None
    assert md["samsung_average_source"] is None
    assert md["valid_measurement_count"] == 3
    assert md["completeness_status"] == "minimal"
    assert md["temporal_coverage_hours"] < 1.0

    # 3. Subsequent empty request MUST NOT overwrite previously stored valid baseline (70 bpm)!
    empty_again = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "watch_24h_history",
            "samples": [],
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
        },
    )
    assert empty_again.status_code == 200
    assert empty_again.json()["status"] == "insufficient_data"

    stored = client_a.get("/api/v1/vitals/clinical-baseline", params={"cycle_id": "cyc_hr01_a1"}).json()
    assert stored["status"] == "ready"
    assert stored["median_hr_bpm"] == 70


def test_manual_input_distinct_provenance_and_patient_cycle_isolation(hr01_env):
    client_a: TestClient = hr01_env["client_a"]
    client_b: TestClient = hr01_env["client_b"]
    now: datetime = hr01_env["now"]

    # Manual entry on Patient A cycle A1
    man_resp = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "manual_input",
            "manual_pulse_bpm": 64,
            "measured_at": now.isoformat(),
        },
    )
    assert man_resp.status_code == 201, man_resp.text
    md = man_resp.json()
    assert md["origin"] == "manual_input"
    assert md["median_hr_bpm"] == 64
    assert md["samsung_average_hr_bpm"] is None
    assert md["completeness_status"] == "manual_single_reading"
    assert "not a 24-hour smartwatch median" in md["completeness_note"].lower()

    # Patient B CANNOT read or write Patient A's cycle!
    b_get_a = client_b.get("/api/v1/vitals/clinical-baseline", params={"cycle_id": "cyc_hr01_a1"})
    assert b_get_a.status_code in (403, 404)
    b_post_a = client_b.post(
        "/api/v1/vitals/clinical-baseline",
        json={"cycle_id": "cyc_hr01_a1", "mode": "manual_input", "manual_pulse_bpm": 88},
    )
    assert b_post_a.status_code in (403, 404)

    # Patient A's NEO cycle (cyc_hr01_a2_neo) MUST NOT inherit cycle A1's baseline (64)!
    neo_get = client_a.get("/api/v1/vitals/clinical-baseline", params={"cycle_id": "cyc_hr01_a2_neo"})
    assert neo_get.status_code == 200
    assert neo_get.json()["status"] == "not_found"
    assert neo_get.json()["median_hr_bpm"] is None


def test_primary_and_neo_consilium_receive_exact_authoritative_context_via_mock_gateway(hr01_env):
    client_a: TestClient = hr01_env["client_a"]
    now: datetime = hr01_env["now"]
    Session = hr01_env["Session"]
    captured_prompts: List[Dict[str, Any]] = hr01_env["captured_prompts"]

    from app.services.primary_consilium_service import PREPARATORY_ANAMNESIS_REPORT_TYPE

    # Seed preparatory M1 anamnesis + BP/SpO2 for both Primary (cyc_hr01_a1) and NEO (cyc_hr01_a2_neo)
    db = Session()
    try:
        for cid in ("cyc_hr01_a1", "cyc_hr01_a2_neo"):
            db.add(
                ModelReport(
                    report_id=f"rep_m1_{cid}",
                    cycle_id=cid,
                    model="mock-m1",
                    version=1,
                    report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    content={
                        "agent_role": AegisAgentRole.ANAMNESIS_M1.value,
                        **_build_mock_anamnesis_content(),
                    },
                    created_at=now - timedelta(minutes=30),
                )
            )
        db.commit()
    finally:
        db.close()

    # Primary cycle A1: 8-hour partial watch baseline (even 8 samples -> median 71.5 -> 72 bpm) + Samsung avg 73.0 + BP/SpO2
    primary_samples = [
        {
            "bpm": bpm,
            "measured_at": (now - timedelta(hours=8 - idx)).isoformat(),
            "sample_id": f"hc:hr:p_{idx}",
            "data_origin": "com.sec.android.app.shealth",
            "recording_method": "automatically_recorded",
        }
        for idx, bpm in enumerate([66, 68, 70, 71, 72, 74, 76, 78])
    ]
    r1 = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "watch_24h_history",
            "samples": primary_samples,
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
            "samsung_average_hr_bpm": 73.0,
            "samsung_average_source": "health_connect_aggregate_bpm_avg:com.sec.android.app.shealth",
        },
    )
    assert r1.status_code == 201
    assert r1.json()["median_hr_bpm"] == 72
    assert r1.json()["median_hr_bpm_exact"] == 71.5
    assert r1.json()["completeness_status"] == "partial"

    # Submit BP + SpO2 (and even a different operational pulse=99!) to verify readiness PASS & baseline immutability
    client_a.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_hr01_a1",
            "measurements": [
                {
                    "measured_at": (now - timedelta(seconds=20)).isoformat(),
                    "source": "manual_input",
                    "systolic": 118,
                    "diastolic": 76,
                    "spo2": 99,
                    "pulse": 99,
                    "is_historical": False,
                    "ingestion_mode": "live",
                }
            ],
        },
    )

    # Readiness must be ready using authoritative baseline!
    db = Session()
    try:
        svc = PrimaryConsiliumService(
            db=db,
            gateway=hr01_env["gateway_factory"](),
            now_provider=lambda: now,
        )
        readiness = svc.evaluate_consilium_clinical_readiness("cyc_hr01_a1")
        assert readiness.has_preparatory_vitals is True
        assert readiness.missing_vitals_fields == []
        assert readiness.invalid_vitals_fields == []

        # Assemble exact Primary Consilium Flash/Pro context (zero Gemini live calls!)
        vitals_stream_primary = svc._load_latest_vitals_stream("cyc_hr01_a1", "Not conducted")
        assert vitals_stream_primary["heart_rate"] == "72 bpm"
        dummy_sys = {
            k: type("SysOut", (), {
                "system_logic": type("SL", (), {"system_general_shelf": "Nominal"})(),
                "training_sandbox": type("TS", (), {"system_training_shelf": "Nominal"})(),
            })()
            for k in ("cvs", "respiratory", "gi_tract", "kidneys", "endocrine", "nervous", "musculoskeletal", "immune")
        }
        flash_ctx_primary = svc._assemble_context_for_flash(
            anamnesis=AnamnesisModelOutput.model_validate(_build_mock_anamnesis_content()),
            shared_labs_table={},
            vitals_stream=vitals_stream_primary,
            system_outputs=dummy_sys,
        )
        assert "Heart rate (Pulse): 72 bpm" in flash_ctx_primary
        assert "Authoritative HR baseline: 72 bpm (exact median: 71.5 bpm, origin: watch_24h_history)" in flash_ctx_primary
        assert "Samsung Health / Health Connect average HR: 73.0 bpm (source: health_connect_aggregate_bpm_avg:com.sec.android.app.shealth)" in flash_ctx_primary
        assert "HR baseline valid measurements: 8 (coverage: 8/24h buckets, 7.0h span, completeness: partial)" in flash_ctx_primary
    finally:
        db.close()

    # NEO cycle A2 (pending_reassessment): distinct baseline (odd 5 samples -> 65 bpm, NO Samsung avg)
    neo_samples = [
        {
            "bpm": bpm,
            "measured_at": (now - timedelta(hours=5 - idx)).isoformat(),
            "sample_id": f"hc:hr:neo_{idx}",
            "data_origin": "com.sec.android.app.shealth",
            "recording_method": "automatically_recorded",
        }
        for idx, bpm in enumerate([61, 63, 65, 67, 69])
    ]
    r_neo = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a2_neo",
            "mode": "watch_24h_history",
            "samples": neo_samples,
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
        },
    )
    assert r_neo.status_code == 201
    assert r_neo.json()["median_hr_bpm"] == 65
    assert r_neo.json()["samsung_average_hr_bpm"] is None

    db = Session()
    try:
        svc = PrimaryConsiliumService(
            db=db,
            gateway=hr01_env["gateway_factory"](),
            now_provider=lambda: now,
        )
        vs_neo = svc._load_latest_vitals_stream("cyc_hr01_a2_neo", "Not conducted")
        assert vs_neo["heart_rate"] == "65 bpm"
        flash_ctx_neo = svc._assemble_context_for_flash(
            anamnesis=AnamnesisModelOutput.model_validate(_build_mock_anamnesis_content()),
            shared_labs_table={},
            vitals_stream=vs_neo,
            system_outputs=dummy_sys,
        )
        assert "Heart rate (Pulse): 65 bpm" in flash_ctx_neo
        assert "Authoritative HR baseline: 65 bpm (exact median: 65.0 bpm, origin: watch_24h_history)" in flash_ctx_neo
        assert "Samsung Health / Health Connect average HR: unavailable" in flash_ctx_neo
        assert "HR baseline valid measurements: 5" in flash_ctx_neo
    finally:
        db.close()

    # Verify ZERO real Gemini calls were ever made
    assert len(captured_prompts) == 0


def test_full_e2e_primary_and_neo_consilium_execution_via_mock_gateway(hr01_env):
    """
    Executes the FULL async PrimaryConsiliumService.run_primary_consilium pipeline
    for BOTH Primary Consilium (INITIAL) and NEO Consilium (NEO_REASSESSMENT)
    using deterministic httpx.AsyncBaseTransport mocking (Gemini API calls = 0).

    Verifies that every Organ Specialist, Deputy Flash, and Chief Physician Argon Pro
    receives the exact server-computed authoritative HR baseline + factual coverage metadata,
    with strict cycle isolation between Primary and NEO cycles.
    """
    from tests.stage1_mock_gemini_transport import (
        Stage1DeterministicMockTransport,
        VirtualClock,
        _extract_full_prompt_text,
    )

    client_a: TestClient = hr01_env["client_a"]
    now: datetime = hr01_env["now"]
    Session = hr01_env["Session"]

    captured_calls: List[Dict[str, Any]] = []

    class _CapturingMockTransport(Stage1DeterministicMockTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            full_prompt = _extract_full_prompt_text(body)
            resp = await super().handle_async_request(request)
            inv = self.invocations[-1]
            captured_calls.append({
                "seq": inv.seq,
                "cycle_id": inv.cycle_id,
                "stage": inv.stage,
                "inferred_role": inv.inferred_role,
                "resolved_model": inv.resolved_model,
                "full_prompt": full_prompt,
            })
            return resp

    mock_transport = _CapturingMockTransport(VirtualClock(now))
    gateway = GeminiGateway(
        api_key="mock-hr01-e2e-zero-live",
        base_url="http://mock-gemini.invalid/v1beta",
        transport=mock_transport,
    )

    # Seed preparatory M1 anamnesis + verified labs + link parent_cycle_id for NEO cycle
    from app.services.primary_consilium_service import PREPARATORY_ANAMNESIS_REPORT_TYPE
    from tests.readiness_fixtures import seed_verified_labs

    db = Session()
    try:
        for cid in ("cyc_hr01_a1", "cyc_hr01_a2_neo"):
            db.add(
                ModelReport(
                    report_id=f"rep_m1_e2e_{cid}",
                    cycle_id=cid,
                    model="mock-m1",
                    version=1,
                    report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    content={
                        "agent_role": AegisAgentRole.ANAMNESIS_M1.value,
                        **_build_mock_anamnesis_content(),
                    },
                    created_at=now - timedelta(minutes=30),
                )
            )
        db.commit()
        for cid in ("cyc_hr01_a1", "cyc_hr01_a2_neo"):
            seed_verified_labs(db, cid, created_at=now - timedelta(minutes=25))
    finally:
        db.close()

    # 1. Primary cycle A1: 8-hour partial watch baseline (even 8 samples -> median 71.5 -> 72 bpm) + Samsung avg 73.0
    primary_samples = [
        {
            "bpm": bpm,
            "measured_at": (now - timedelta(hours=8 - idx)).isoformat(),
            "sample_id": f"hc:hr:e2e_p_{idx}",
            "data_origin": "com.sec.android.app.shealth",
            "recording_method": "automatically_recorded",
        }
        for idx, bpm in enumerate([66, 68, 70, 71, 72, 74, 76, 78])
    ]
    r1 = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "watch_24h_history",
            "samples": primary_samples,
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
            "samsung_average_hr_bpm": 73.0,
            "samsung_average_source": "health_connect_aggregate_bpm_avg:com.sec.android.app.shealth",
        },
    )
    assert r1.status_code == 201, r1.text
    assert r1.json()["median_hr_bpm"] == 72

    # Submit BP/SpO2 + an operational live pulse=104 (must NOT overwrite 72 bpm!)
    r1_b = client_a.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_hr01_a1",
            "measurements": [
                {
                    "measured_at": (now - timedelta(seconds=15)).isoformat(),
                    "source": "manual_input",
                    "systolic": 118,
                    "diastolic": 76,
                    "spo2": 99,
                    "pulse": 104,
                    "is_historical": False,
                    "ingestion_mode": "live",
                }
            ],
        },
    )
    assert r1_b.status_code in (200, 201), r1_b.text

    # Execute FULL Primary Consilium (INITIAL) via mock gateway
    db = Session()
    try:
        svc = PrimaryConsiliumService(db=db, gateway=gateway, now_provider=lambda: now)
        primary_result = asyncio.run(
            svc.run_primary_consilium(
                cycle_id="cyc_hr01_a1",
                mode=ConsiliumMode.INITIAL,
            )
        )
        assert primary_result.cycle_id == "cyc_hr01_a1"
    finally:
        db.close()

    primary_calls = [c for c in captured_calls if c["cycle_id"] == "cyc_hr01_a1"]
    assert len(primary_calls) == 10  # 8 Organ Specialists + Deputy Flash + Chief Argon Pro
    primary_deputy = [c for c in primary_calls if "deputy" in c["inferred_role"].lower() or "flash_master" in c["inferred_role"].lower()]
    primary_chief = [c for c in primary_calls if "chief" in c["inferred_role"].lower() or "pro_master" in c["inferred_role"].lower()]
    primary_organs = [c for c in primary_calls if c not in primary_deputy and c not in primary_chief]
    assert len(primary_organs) == 8
    assert len(primary_deputy) == 1
    assert len(primary_chief) == 1

    # Every Organ Specialist received authoritative 72 bpm + clinical_baseline_hr (and NOT live 104 bpm)
    for oc in primary_organs:
        assert '"heart_rate": "72 bpm"' in oc["full_prompt"]
        assert '"median_hr_bpm": 72' in oc["full_prompt"]
        assert '"median_hr_bpm_exact": 71.5' in oc["full_prompt"]
        assert '"samsung_average_hr_bpm": 73.0' in oc["full_prompt"]
        assert '"valid_measurement_count": 8' in oc["full_prompt"]
        assert '"heart_rate": "104 bpm"' not in oc["full_prompt"]

    # Both Deputy Flash and Chief Physician Argon Pro received exact formatted VITAL MARKERS context
    for master_call in (primary_deputy[0], primary_chief[0]):
        prompt = master_call["full_prompt"]
        assert "Heart rate (Pulse): 72 bpm" in prompt
        assert "Authoritative HR baseline: 72 bpm (exact median: 71.5 bpm, origin: watch_24h_history)" in prompt
        assert "Samsung Health / Health Connect average HR: 73.0 bpm (source: health_connect_aggregate_bpm_avg:com.sec.android.app.shealth)" in prompt
        assert "HR baseline valid measurements: 8 (coverage: 8/24h buckets, 7.0h span, completeness: partial)" in prompt
        assert "Heart rate (Pulse): 104 bpm" not in prompt

    # 2. NEO cycle A2 (pending_reassessment): distinct baseline (odd 5 samples -> 65 bpm, NO Samsung avg) + BP/SpO2
    neo_samples = [
        {
            "bpm": bpm,
            "measured_at": (now - timedelta(hours=5 - idx)).isoformat(),
            "sample_id": f"hc:hr:e2e_neo_{idx}",
            "data_origin": "com.sec.android.app.shealth",
            "recording_method": "automatically_recorded",
        }
        for idx, bpm in enumerate([61, 63, 65, 67, 69])
    ]
    r_neo = client_a.post(
        "/api/v1/vitals/clinical-baseline",
        json={
            "cycle_id": "cyc_hr01_a2_neo",
            "mode": "watch_24h_history",
            "samples": neo_samples,
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
        },
    )
    assert r_neo.status_code == 201, r_neo.text
    assert r_neo.json()["median_hr_bpm"] == 65
    assert r_neo.json()["samsung_average_hr_bpm"] is None

    r_neo_b = client_a.post(
        "/api/v1/vitals/batch",
        json={
            "cycle_id": "cyc_hr01_a2_neo",
            "measurements": [
                {
                    "measured_at": (now - timedelta(seconds=10)).isoformat(),
                    "source": "manual_input",
                    "systolic": 116,
                    "diastolic": 74,
                    "spo2": 99,
                    "is_historical": False,
                    "ingestion_mode": "live",
                }
            ],
        },
    )
    assert r_neo_b.status_code in (200, 201), r_neo_b.text

    # Execute FULL NEO Consilium (NEO_REASSESSMENT) via mock gateway
    db = Session()
    try:
        svc = PrimaryConsiliumService(db=db, gateway=gateway, now_provider=lambda: now)
        neo_result = asyncio.run(
            svc.run_primary_consilium(
                cycle_id="cyc_hr01_a2_neo",
                mode=ConsiliumMode.NEO_REASSESSMENT,
            )
        )
        assert neo_result.cycle_id == "cyc_hr01_a2_neo"
    finally:
        db.close()

    neo_calls = [c for c in captured_calls if c["cycle_id"] == "cyc_hr01_a2_neo"]
    assert len(neo_calls) == 10  # 8 Organ Specialists + NEO Deputy Flash + NEO Chief Argon Pro
    neo_deputy = [c for c in neo_calls if "deputy" in c["inferred_role"].lower() or "flash_master" in c["inferred_role"].lower()]
    neo_chief = [c for c in neo_calls if "chief" in c["inferred_role"].lower() or "pro_master" in c["inferred_role"].lower()]
    neo_organs = [c for c in neo_calls if c not in neo_deputy and c not in neo_chief]
    assert len(neo_organs) == 8
    assert len(neo_deputy) == 1
    assert len(neo_chief) == 1

    # Every NEO Organ Specialist received NEO cycle's isolated 65 bpm (and NOT Cycle A1's 72 bpm)
    for oc in neo_organs:
        assert '"heart_rate": "65 bpm"' in oc["full_prompt"]
        assert '"median_hr_bpm": 65' in oc["full_prompt"]
        assert '"samsung_average_hr_bpm": null' in oc["full_prompt"]
        assert '"valid_measurement_count": 5' in oc["full_prompt"]

    # Both NEO Deputy Flash and NEO Chief Physician Argon Pro received exact NEO VITAL MARKERS context
    for master_call in (neo_deputy[0], neo_chief[0]):
        prompt = master_call["full_prompt"]
        assert "Heart rate (Pulse): 65 bpm" in prompt
        assert "Authoritative HR baseline: 65 bpm (exact median: 65.0 bpm, origin: watch_24h_history)" in prompt
        assert "Samsung Health / Health Connect average HR: unavailable" in prompt
        assert "HR baseline valid measurements: 5" in prompt


def test_service_admin_session_and_24h_window_guardrails(hr01_env, monkeypatch: pytest.MonkeyPatch):
    """
    Regression test for Carbon High review findings B-1 & #3:
    1. ServiceAdminSession (X-Aegis-API-Secret) works cleanly on both GET and POST
       /api/v1/vitals/clinical-baseline without AttributeError (no patient_id on admin session).
    2. Multi-day (>25h) windows are rejected by schema validation (HTTP 422).
    """
    now: datetime = hr01_env["now"]
    monkeypatch.setattr(settings, "api_secret", "hr01-admin-test-secret")
    admin_client = TestClient(app)
    admin_headers = {"Authorization": "Bearer hr01-admin-test-secret"}

    # GET before creation -> 200 not_found with cycle's real patient_id
    r_get_empty = admin_client.get(
        "/api/v1/vitals/clinical-baseline",
        params={"cycle_id": "cyc_hr01_a1"},
        headers=admin_headers,
    )
    assert r_get_empty.status_code == 200, r_get_empty.text
    assert r_get_empty.json()["status"] == "not_found"
    assert r_get_empty.json()["patient_id"] == "pat_hr01_a"

    # Multi-day window (>25h) MUST be rejected with 422
    r_bad_window = admin_client.post(
        "/api/v1/vitals/clinical-baseline",
        headers=admin_headers,
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "watch_24h_history",
            "samples": [
                {
                    "bpm": 70,
                    "measured_at": (now - timedelta(hours=1)).isoformat(),
                    "sample_id": "hc:hr:badwin_1",
                }
            ],
            "window_start_utc": (now - timedelta(days=7)).isoformat(),
            "window_end_utc": now.isoformat(),
        },
    )
    assert r_bad_window.status_code == 422, r_bad_window.text

    # Valid POST via ServiceAdminSession -> 201 ready, followed by GET -> 200 ready
    r_post = admin_client.post(
        "/api/v1/vitals/clinical-baseline",
        headers=admin_headers,
        json={
            "cycle_id": "cyc_hr01_a1",
            "mode": "watch_24h_history",
            "samples": [
                {
                    "bpm": 68,
                    "measured_at": (now - timedelta(hours=4)).isoformat(),
                    "sample_id": "hc:hr:adm_1",
                },
                {
                    "bpm": 72,
                    "measured_at": (now - timedelta(hours=1)).isoformat(),
                    "sample_id": "hc:hr:adm_2",
                },
            ],
            "window_start_utc": (now - timedelta(hours=24)).isoformat(),
            "window_end_utc": now.isoformat(),
        },
    )
    assert r_post.status_code == 201, r_post.text
    assert r_post.json()["patient_id"] == "pat_hr01_a"
    assert r_post.json()["median_hr_bpm"] == 70
    assert r_post.json()["version"] == 1

    r_get = admin_client.get(
        "/api/v1/vitals/clinical-baseline",
        params={"cycle_id": "cyc_hr01_a1"},
        headers=admin_headers,
    )
    assert r_get.status_code == 200, r_get.text
    assert r_get.json()["median_hr_bpm"] == 70
    assert r_get.json()["patient_id"] == "pat_hr01_a"
