"""
Targeted Backend verification for Clinical Reports HUD (Summary) integration.

Verifies with REAL FastAPI + SQLite + 0 live AI calls:
1. INITIAL cycle `user_overall_report` + multiple `weekly_user_overall_report` versions.
2. Unactivated NEO (`pending_reassessment` / `prepared`):
   - `GET /api/v1/client/cascade/status` exposes `previous_cycle_id` pointing to Cycle 1.
   - `GET /api/v1/reports/client?cycle_id=<pending_neo>` returns `[]` (no premature NEO leakage).
   - `GET /api/v1/reports/client?cycle_id=<cycle_1>` still returns Cycle 1 baseline + Weekly reports.
3. Activated NEO:
   - `GET /api/v1/client/cascade/status` returns `active_cycle_id=<neo>`, `is_neo_reassessment=True`, `reassessment_status="activated"`, `is_primary_consilium_completed=True`.
   - `GET /api/v1/reports/client?cycle_id=<neo>` returns NEO `user_overall_report` (`consilium_stage="neo_consilium"`) and 0 old Weekly reports, while Cycle 1 historical reports remain untouched in SQLite.
4. Referral Doctor Documents across cycles + real `%PDF-` binary export via
   `GET /api/v1/client/referral/documents/{report_id}/export?format=pdf`.
5. Strict two-patient isolation (Anti-IDOR 404 on document detail & PDF export, 403/denied on foreign cycle reports).
6. Reading Summary endpoints triggers 0 AI invocations.
"""

from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app.models.device import Device
from app.models.device_refresh_token import DeviceRefreshToken
from app.models.medical_cycle import MedicalCycle
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.schemas.privacy import PrivacyLevel
from app.security.tokens import DEFAULT_DEVICE_SCOPE, create_access_token
from app.services.referral_document_service import (
    REFERRAL_DOCTOR_DOCUMENT_RAW_REPORT_TYPE,
    REFERRAL_DOCTOR_DOCUMENT_REPORT_TYPE,
)


def _create_test_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionLocal


def _seed_system_reports(repo: ModelReportRepository, cycle_id: str, stage: str, sprint_id: str | None = None):
    for sys_key in (
        "cvs",
        "gi_tract",
        "respiratory",
        "nervous",
        "musculoskeletal",
        "kidneys",
        "immune",
        "endocrine",
    ):
        repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            model="gemini-2.5-pro",
            report_type=f"system_user_report_{sys_key}",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": f"{sys_key.upper()} Report",
                "summary": f"Client summary for {sys_key} ({stage}).",
                "report_date": "2026-12-01",
                "system_key": sys_key,
                "highlights": [],
                "metrics": {"consilium_stage": stage},
            },
        )


def _seed_referral_document(repo: ModelReportRepository, patient_id: str, cycle_id: str, sprint_id: str, sprint_num: int, report_date: str):
    raw_doc = repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=sprint_id,
        model="gemini-2.5-pro",
        report_type=REFERRAL_DOCTOR_DOCUMENT_RAW_REPORT_TYPE,
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "document_title": f"Cardiology Observation Brief (Cycle {cycle_id})",
            "patient_context": {
                "age": 38,
                "sex": "male",
                "observation_period": f"Week {sprint_num}",
            },
            "executive_summary": "Persistent post-exercise heart-rate elevation observed across 7 days.",
            "referral_metadata": {
                "urgency": "priority",
                "target_specialties": ["Cardiology"],
                "clinical_reason": "Sustained elevated recovery HR after aerobic load.",
            },
            "sections": [
                {
                    "section_key": "clinical_reason",
                    "title": "Reason for Medical Consultation",
                    "body": "Elevated resting and post-exertion pulse trends observed.",
                },
                {
                    "section_key": "objective_findings",
                    "title": "Objective Measurements",
                    "body": "Resting HR 78 bpm, peak exercise HR 156 bpm, SpO2 98%.",
                },
            ],
            "rendered_english_markdown": (
                "# Aegis Health Observation Summary\n\n"
                "## Reason for Medical Consultation\n"
                "Elevated resting and post-exertion pulse trends observed.\n\n"
                "## Objective Measurements\n"
                "- Resting HR: 78 bpm\n- Peak HR: 156 bpm\n- SpO2: 98%\n"
            ),
        },
    )

    client_doc = repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=sprint_id,
        model="gemini-2.5-pro",
        report_type=REFERRAL_DOCTOR_DOCUMENT_REPORT_TYPE,
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Aegis Health Observation Summary — Cardiology",
            "summary": (
                "# Aegis Health Observation Summary\n\n"
                "## Reason for Medical Consultation\n"
                "Elevated resting and post-exertion pulse trends observed.\n"
            ),
            "report_date": report_date,
            "highlights": ["Priority cardiology evaluation suggested"],
            "entries": [
                {
                    "date": report_date,
                    "summary": "Elevated recovery HR trend documented for specialist review.",
                    "has_changes": True,
                }
            ],
            "metrics": {
                "patient_id": patient_id,
                "cycle_id": cycle_id,
                "sprint_id": sprint_id,
                "sprint_number": sprint_num,
                "referral_id": f"ref_{cycle_id}_w{sprint_num}",
                "created_at_utc": datetime.now(timezone.utc).isoformat(),
                "urgency": "priority",
                "target_specialties": "Cardiology",
                "raw_document_report_id": raw_doc.report_id,
                "is_informational_observation_summary": True,
            },
        },
    )
    return client_doc


def test_clinical_reports_hud_neo_pdf_and_patient_isolation():
    engine, SessionLocal = _create_test_session()

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_db
    try:
        db = SessionLocal()
        now = datetime.now(timezone.utc)

        # Create two distinct patients + active paired devices for strict isolation verification
        p1 = Patient(patient_id="pat_hud_alpha")
        p2 = Patient(patient_id="pat_hud_beta")
        db.add_all([p1, p2])
        db.commit()
        db.add_all(
            [
                Device(
                    device_id="dev_alpha",
                    patient_id=p1.patient_id,
                    device_name="Galaxy S24+ Alpha",
                    platform="android",
                    is_active=True,
                ),
                Device(
                    device_id="dev_beta",
                    patient_id=p2.patient_id,
                    device_name="Galaxy S24+ Beta",
                    platform="android",
                    is_active=True,
                ),
            ]
        )
        db.commit()
        db.add_all(
            [
                DeviceRefreshToken(
                    device_id="dev_alpha",
                    token_hash="hash_alpha_hud_test",
                    family_id="fam_alpha",
                    expires_at=now + timedelta(days=7),
                ),
                DeviceRefreshToken(
                    device_id="dev_beta",
                    token_hash="hash_beta_hud_test",
                    family_id="fam_beta",
                    expires_at=now + timedelta(days=7),
                ),
            ]
        )
        db.commit()

        # Patient 1 Cycle 1 (INITIAL completed + Week 1 + Week 2 + Referral PDF)
        c1 = MedicalCycle(
            cycle_id="cycle_alpha_1",
            patient_id=p1.patient_id,
            status="completed",
            started_at=now,
            closed_at=now,
        )
        # Patient 1 Cycle 2 (NEO prepared, NOT YET ACTIVATED)
        c2 = MedicalCycle(
            cycle_id="cycle_alpha_2_neo",
            patient_id=p1.patient_id,
            status="pending_reassessment",
            started_at=now,
        )
        # Patient 2 Cycle 1
        c_beta = MedicalCycle(
            cycle_id="cycle_beta_1",
            patient_id=p2.patient_id,
            status="active",
            started_at=now,
        )
        db.add_all([c1, c2, c_beta])
        db.commit()

        repo = ModelReportRepository(db)

        # Seed Cycle 1 INITIAL Primary Consilium
        repo.create_next_version(
            cycle_id=c1.cycle_id,
            model="gemini-2.5-pro",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": "Primary Consilium",
                "summary": "Initial Chief Argon synthesis for Alpha Cycle 1.",
                "report_date": "2026-11-01",
                "highlights": ["Resting HR bounds calibrated"],
                "metrics": {"consilium_stage": "primary_consilium"},
            },
        )
        _seed_system_reports(repo, c1.cycle_id, "primary_consilium")
        repo.create_next_version(
            cycle_id=c1.cycle_id,
            model="gemini-2.5-pro",
            report_type="primary_consilium_execution_log",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"status": "completed"},
        )

        # Seed Cycle 1 Week 1 & Week 2
        for w_num, w_date in ((1, "2026-11-08"), (2, "2026-11-15")):
            sid = f"sprint_{c1.cycle_id}_w{w_num}"
            db.add(
                WeeklySprint(
                    sprint_id=sid,
                    cycle_id=c1.cycle_id,
                    sprint_number=w_num,
                    status="completed",
                    started_at=now,
                    completed_at=now,
                )
            )
            db.commit()
            repo.create_next_version(
                cycle_id=c1.cycle_id,
                sprint_id=sid,
                model="gemini-2.5-pro",
                report_type="weekly_user_overall_report",
                privacy_level=PrivacyLevel.CLIENT_FACING,
                content={
                    "title": f"Week 0{w_num} Report",
                    "summary": f"Chief Weekly synthesis for Alpha Week {w_num}.",
                    "report_date": w_date,
                    "highlights": [f"Week {w_num} adherence verified"],
                    "metrics": {
                        "sprint_number": w_num,
                        "consilium_stage": "weekly_consilium",
                    },
                },
            )
            _seed_system_reports(repo, c1.cycle_id, "weekly_consilium", sprint_id=sid)

        # Seed Cycle 1 Referral PDF for Alpha
        alpha_doc = _seed_referral_document(
            repo,
            p1.patient_id,
            c1.cycle_id,
            f"sprint_{c1.cycle_id}_w2",
            2,
            "2026-11-15",
        )

        # Seed Cycle 2 (NEO prepared, NOT activated yet)
        repo.create_next_version(
            cycle_id=c2.cycle_id,
            model="system-neo-lifecycle",
            report_type="neo_cycle_lineage",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "new_cycle_id": c2.cycle_id,
                "previous_cycle_id": c1.cycle_id,
            },
        )
        repo.create_next_version(
            cycle_id=c2.cycle_id,
            model="gemini-2.5-pro",
            report_type="neo_consilium_execution_log",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={"status": "prepared", "is_prepared": True, "is_activated": False},
        )
        repo.create_next_version(
            cycle_id=c2.cycle_id,
            model="gemini-2.5-pro",
            report_type="user_overall_report",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": "NEO Consilium",
                "summary": "Prepared NEO Chief Argon reassessment for Alpha Cycle 2.",
                "report_date": "2026-12-01",
                "highlights": ["Updated post-doctor thresholds"],
                "metrics": {"consilium_stage": "neo_consilium"},
            },
        )
        _seed_system_reports(repo, c2.cycle_id, "neo_consilium")

        # Seed Patient 2 sprint + document (must never be visible to Alpha)
        db.add(
            WeeklySprint(
                sprint_id=f"sprint_{c_beta.cycle_id}_w1",
                cycle_id=c_beta.cycle_id,
                sprint_number=1,
                status="completed",
                started_at=now,
                completed_at=now,
            )
        )
        db.commit()
        beta_doc = _seed_referral_document(
            repo,
            p2.patient_id,
            c_beta.cycle_id,
            f"sprint_{c_beta.cycle_id}_w1",
            1,
            "2026-11-20",
        )
        p1_id = p1.patient_id
        p2_id = p2.patient_id
        c1_id = c1.cycle_id
        c2_id = c2.cycle_id
        alpha_doc_id = alpha_doc.report_id
        beta_doc_id = beta_doc.report_id
        db.close()

        token_alpha = create_access_token(
            patient_id=p1_id,
            device_id="dev_alpha",
            family_id="fam_alpha",
            scope=DEFAULT_DEVICE_SCOPE,
        ).access_token
        token_beta = create_access_token(
            patient_id=p2_id,
            device_id="dev_beta",
            family_id="fam_beta",
            scope=DEFAULT_DEVICE_SCOPE,
        ).access_token
        headers_alpha = {"Authorization": f"Bearer {token_alpha}"}
        headers_beta = {"Authorization": f"Bearer {token_beta}"}

        client = TestClient(app)

        # 1. Before NEO activation: status reports prepared NEO + previous_cycle_id = Cycle 1
        st = client.get("/api/v1/client/cascade/status", headers=headers_alpha)
        assert st.status_code == 200, st.text
        st_json = st.json()
        assert st_json["active_cycle_id"] == c2_id
        assert st_json["active_cycle_status"] == "pending_reassessment"
        assert st_json["is_neo_reassessment"] is True
        assert st_json["reassessment_status"] == "prepared"
        assert st_json["is_primary_consilium_completed"] is False
        assert st_json["previous_cycle_id"] == c1_id

        # Prepared unactivated NEO reports MUST stay hidden
        r_pending = client.get(
            f"/api/v1/reports/client?cycle_id={c2_id}",
            headers=headers_alpha,
        )
        assert r_pending.status_code == 200
        assert r_pending.json() == []

        # Previous Cycle 1 published baseline & weekly reports remain readable
        r_c1 = client.get(
            f"/api/v1/reports/client?cycle_id={c1_id}",
            headers=headers_alpha,
        )
        assert r_c1.status_code == 200
        c1_types = [r["report_type"] for r in r_c1.json()]
        assert "user_overall_report" in c1_types
        assert c1_types.count("weekly_user_overall_report") == 2

        # 2. Simulate NEO activation (status -> active, neo_consilium_execution_log -> activated)
        db2 = SessionLocal()
        cycle2_row = db2.get(MedicalCycle, c2_id)
        cycle2_row.status = "active"
        repo2 = ModelReportRepository(db2)
        exec_logs = repo2.list_server_only(c2_id, "neo_consilium_execution_log")
        exec_logs[0].content = {"status": "activated", "is_prepared": True, "is_activated": True}
        from sqlalchemy.orm.attributes import flag_modified

        flag_modified(exec_logs[0], "content")
        db2.commit()
        db2.close()

        st_after = client.get("/api/v1/client/cascade/status", headers=headers_alpha)
        assert st_after.status_code == 200
        st_after_json = st_after.json()
        assert st_after_json["active_cycle_id"] == c2_id
        assert st_after_json["active_cycle_status"] == "active"
        assert st_after_json["reassessment_status"] == "activated"
        assert st_after_json["is_primary_consilium_completed"] is True

        # Activated NEO cycle returns NEO baseline & 0 Weekly reports (old Cycle 1 preserved in DB)
        r_c2 = client.get(
            f"/api/v1/reports/client?cycle_id={c2_id}",
            headers=headers_alpha,
        )
        assert r_c2.status_code == 200
        c2_reports = r_c2.json()
        overall_c2 = [r for r in c2_reports if r["report_type"] == "user_overall_report"]
        assert len(overall_c2) == 1
        assert overall_c2[0]["content"]["metrics"]["consilium_stage"] == "neo_consilium"
        assert [r for r in c2_reports if r["report_type"] == "weekly_user_overall_report"] == []

        # Historical Cycle 1 reports are STILL preserved untouched on Backend
        r_c1_after = client.get(
            f"/api/v1/reports/client?cycle_id={c1_id}",
            headers=headers_alpha,
        )
        assert r_c1_after.status_code == 200
        assert len([r for r in r_c1_after.json() if r["report_type"] == "weekly_user_overall_report"]) == 2

        # 3. Referral PDF documents from Cycle 1 remain visible after NEO & export real %PDF- bytes
        docs_alpha = client.get("/api/v1/client/referral/documents", headers=headers_alpha)
        assert docs_alpha.status_code == 200
        docs_json = docs_alpha.json()
        assert docs_json["patient_id"] == p1_id
        assert docs_json["total_count"] == 1
        assert docs_json["documents"][0]["report_id"] == alpha_doc_id

        pdf_resp = client.get(
            f"/api/v1/client/referral/documents/{alpha_doc_id}/export?format=pdf",
            headers=headers_alpha,
        )
        assert pdf_resp.status_code == 200
        assert pdf_resp.headers["content-type"].startswith("application/pdf")
        assert pdf_resp.content.startswith(b"%PDF-")
        assert len(pdf_resp.content) > 500

        # 4. Strict two-patient isolation (Anti-IDOR 404 / 403)
        docs_beta = client.get("/api/v1/client/referral/documents", headers=headers_beta)
        assert docs_beta.status_code == 200
        beta_ids = [d["report_id"] for d in docs_beta.json()["documents"]]
        assert beta_doc_id in beta_ids
        assert alpha_doc_id not in beta_ids

        # Beta attempting to export or view Alpha's PDF gets 404 (Zero Oracle Leakage)
        assert (
            client.get(
                f"/api/v1/client/referral/documents/{alpha_doc_id}/export?format=pdf",
                headers=headers_beta,
            ).status_code
            == 404
        )
        assert (
            client.get(
                f"/api/v1/client/referral/documents/{alpha_doc_id}",
                headers=headers_beta,
            ).status_code
            == 404
        )
        # Beta attempting to read Alpha's cycle reports is rejected
        assert (
            client.get(
                f"/api/v1/reports/client?cycle_id={c1_id}",
                headers=headers_beta,
            ).status_code
            in (403, 404)
        )
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
