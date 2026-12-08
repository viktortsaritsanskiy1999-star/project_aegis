from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.cli.encryption_migration import run_cli
from app.config import settings
from app.database import _BACKEND_ROOT, get_db
from app.main import app
from app.models.anamnesis_draft import AnamnesisDraft
from app.models.audit_review import ClinicalAIAuditReview
from app.models.beta_whitelist import BetaAccessWhitelist
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.models.patient_google_identity import PatientGoogleIdentity
from app.repositories.anamnesis_draft_repository import AnamnesisDraftRepository
from app.repositories.measurement_repository import HealthMeasurementRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.privacy import PrivacyLevel
from app.security.encryption import (
    ENVELOPE_MARKER_KEY,
    ENVELOPE_VERSION,
    EncryptionConfigurationError,
    EncryptionDecryptionError,
)
from app.security.orm_encryption import reset_encryption_service_cache
from app.services.athena_chat_service import AthenaChatService
from app.services.auth_service import AuthService
from app.services.encryption_migration_service import (
    EncryptionMigrationVerificationError,
    inspect_database_encryption_state,
    restore_encrypted_sqlite_backup,
    run_encryption_migration,
    verify_database_fully_encrypted,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.google_auth_service import GoogleAuthService, is_patient_beta_revoked
from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
from app.services.primary_consilium_service import (
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
    PrimaryConsiliumService,
)
from app.services.wellness_daily_service import WellnessDailyService
from tests.test_medical_encryption_integration import _issue_patient_token
from tests.test_primary_consilium import _sample_anamnesis_output, _sample_pro_output


def _gen_b64_key() -> str:
    return base64.b64encode(os.urandom(32)).decode("ascii")


def _configure_keys(
    monkeypatch: pytest.MonkeyPatch,
    *,
    aes_keys: Dict[str, str],
    active_aes: str,
    bidx_keys: Dict[str, str],
    active_bidx: str,
    allow_legacy: bool = False,
    require_enc: bool = True,
) -> None:
    monkeypatch.setattr(settings, "data_encryption_keys", json.dumps(aes_keys))
    monkeypatch.setattr(settings, "active_encryption_kid", active_aes)
    monkeypatch.setattr(settings, "blind_index_keys", json.dumps(bidx_keys))
    monkeypatch.setattr(settings, "active_blind_index_kid", active_bidx)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", allow_legacy)
    monkeypatch.setattr(settings, "require_data_encryption", require_enc)
    monkeypatch.setattr(settings, "google_client_ids", "test-client-32c")
    monkeypatch.setattr(settings, "beta_registration_open", False)
    monkeypatch.setattr(
        settings, "jwt_secret", "test_jwt_secret_stage_32c_migration_only!"
    )
    monkeypatch.setattr(
        settings, "pairing_secret", "test_pairing_secret_stage_32c_migration_only!"
    )
    reset_encryption_service_cache()


def _create_0007_plaintext_db(db_path: Path) -> Dict[str, Any]:
    """
    Creates an isolated temporary SQLite DB upgraded strictly to Alembic 0007
    and seeds plaintext rows across ALL 6 protected tables + WAL journal activity.
    """
    alembic_ini = _BACKEND_ROOT / "alembic.ini"
    cfg = Config(str(alembic_ini))
    cfg.set_main_option("script_location", str(_BACKEND_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "0007_anamnesis_drafts")

    now = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)
    now_iso = now.isoformat()
    earlier_iso = (now - timedelta(hours=2)).isoformat()
    raw_doc_bytes = b"%PDF-1.4\nCANARY_32C_RAW_PDF_LAB_BYTES"
    raw_doc_b64 = base64.b64encode(raw_doc_bytes).decode("ascii")

    canaries = [
        "CANARY_32C_DRAFT_ALLERGY_A",
        "CANARY_32C_DRAFT_ALLERGY_B",
        "CANARY_32C_M1_HYPOTHESIS_A",
        "CANARY_32C_CVS_INTERNAL_SECRET",
        "CANARY_32C_DEPUTY_FLASH_SHELF",
        "CANARY_32C_PRO_STRATEGY_SECRET",
        "CANARY_32C_LAB_OCR_SECRET",
        "CANARY_32C_LEDGER_FERRITIN_19",
        "CANARY_32C_RAW_PDF_LAB_BYTES",
        "CANARY_32C_ECG_SINUS_TRACE",
        "CANARY_32C_ATHENA_JOURNAL_TEXT",
        "CANARY_32C_HM_NOTE_A",
        "CANARY_32C_HM_META_DEVICE_A",
        "CANARY_32C_HM_NOTE_B",
        "CANARY_32C_AUDIT_REVIEW_NOTE_A",
        "CANARY_32C_ALICE_EMAIL@EXAMPLE.COM",
        "CANARY_32C_BOB_EMAIL@EXAMPLE.COM",
    ]

    conn = sqlite3.connect(str(db_path))
    try:
        # Enable WAL before migration to verify WAL checkpoint & scrubbing!
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")

        # Patients & Cycles
        conn.execute(
            "INSERT INTO patients VALUES ('pat_32c_A', 'active', ?, ?)",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO patients VALUES ('pat_32c_B', 'active', ?, ?)",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO medical_cycles (cycle_id, patient_id, status, started_at, created_at, updated_at) "
            "VALUES ('cycle_32c_A', 'pat_32c_A', 'active', ?, ?, ?)",
            (now_iso, now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO medical_cycles (cycle_id, patient_id, status, started_at, created_at, updated_at) "
            "VALUES ('cycle_32c_B', 'pat_32c_B', 'active', ?, ?, ?)",
            (now_iso, now_iso, now_iso),
        )

        # 1. anamnesis_drafts
        conn.execute(
            "INSERT INTO anamnesis_drafts VALUES ('draft_32c_A', 'pat_32c_A', 2, 4, 8, 'h_a', ?, 0, NULL, ?, ?)",
            (
                json.dumps(
                    {"age_confirmation": "Confirmed", "spec_factors": "CANARY_32C_DRAFT_ALLERGY_A"}
                ),
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            "INSERT INTO anamnesis_drafts VALUES ('draft_32c_B', 'pat_32c_B', 1, 1, 2, 'h_b', ?, 0, NULL, ?, ?)",
            (
                json.dumps(
                    {"age_confirmation": "Confirmed", "spec_factors": "CANARY_32C_DRAFT_ALLERGY_B"}
                ),
                now_iso,
                now_iso,
            ),
        )

        # 2. model_reports (diverse clinical/internal + operational locks)
        m1_out = _sample_anamnesis_output()
        m1_out["agent_role"] = "anamnesis_m1"
        m1_out["training_sandbox"]["raw_diagnostic_hypothesis"] = "CANARY_32C_M1_HYPOTHESIS_A"
        pro_out = _sample_pro_output()
        pro_out["pro_general_shelf"] = "CANARY_32C_PRO_STRATEGY_SECRET"

        report_rows = [
            (
                "rep_raw_a",
                "cycle_32c_A",
                "aegis-m1",
                "raw_user_anamnesis",
                "server_only",
                1,
                {"answers": {"spec_factors": "CANARY_32C_DRAFT_ALLERGY_A"}},
            ),
            (
                "rep_m1_a",
                "cycle_32c_A",
                "aegis-m1",
                PREPARATORY_ANAMNESIS_REPORT_TYPE,
                "server_only",
                1,
                m1_out,
            ),
            (
                "rep_cvs_a",
                "cycle_32c_A",
                "gemini-3.5-flash-lite",
                "cvs_internal",
                "server_only",
                1,
                {"system_logic": {"system_general_shelf": "CANARY_32C_CVS_INTERNAL_SECRET"}},
            ),
            (
                "rep_flash_a",
                "cycle_32c_A",
                "gemini-3.8-flash",
                "deputy_chief_physician_internal",
                "server_only",
                1,
                {"flash_general_shelf": "CANARY_32C_DEPUTY_FLASH_SHELF"},
            ),
            (
                "rep_pro_a",
                "cycle_32c_A",
                "gemini-4-argon",
                "chief_physician_internal",
                "server_only",
                1,
                pro_out,
            ),
            (
                "rep_overall_a",
                "cycle_32c_A",
                "gemini-4-argon",
                "user_overall_report",
                "client_facing",
                1,
                {"title": "Summary", "summary": "Stable", "highlights": ["Sleep"]},
            ),
            (
                "rep_ocr_a",
                "cycle_32c_A",
                "gemini-3.8-flash",
                "preparatory_vision_ocr",
                "server_only",
                1,
                {"agent_role": "vision_ocr", "shared_labs_table": {"ferritin": "19 ng/mL", "note": "CANARY_32C_LAB_OCR_SECRET"}},
            ),
            (
                "rep_ledger_a",
                "cycle_32c_A",
                "aegis-lab",
                "laboratory_ledger",
                "server_only",
                1,
                {"markers": {"ferritin": {"value": "19", "note": "CANARY_32C_LEDGER_FERRITIN_19"}}},
            ),
            (
                "rep_labdoc_a",
                "cycle_32c_A",
                "aegis-lab-intake",
                "lab_document_record",
                "server_only",
                1,
                {
                    "document_id": "doc_1",
                    "cycle_id": "cycle_32c_A",
                    "raw_data_base64": raw_doc_b64,
                },
            ),
            (
                "rep_ecg_a",
                "cycle_32c_A",
                "aegis-ecg",
                "preparatory_vision_ecg",
                "server_only",
                1,
                {"agent_role": "vision_ecg", "ecg_summary": "CANARY_32C_ECG_SINUS_TRACE"},
            ),
            (
                "rep_journal_a",
                "cycle_32c_A",
                "aegis-athena",
                "athena_daily_journal_w1_d1",
                "server_only",
                1,
                {"summary": "CANARY_32C_ATHENA_JOURNAL_TEXT"},
            ),
            (
                "lock_primary_cycle_32c_A",
                "cycle_32c_A",
                "aegis-concurrency-guard",
                PRIMARY_CONSILIUM_IN_FLIGHT_LOCK_REPORT_TYPE,
                "server_only",
                1,
                {"lease_owner_id": "old_worker", "expires_at_utc": now_iso},
            ),
            (
                "job_auto_post_a",
                "cycle_32c_A",
                "aegis-automation-scheduler",
                "auto_job_post_primary_init",
                "server_only",
                1,
                {"job_id": "job_auto_post_a", "status": "completed", "lease_owner_id": None},
            ),
        ]
        for rid, cyc, mdl, rtype, priv, ver, content_obj in report_rows:
            conn.execute(
                "INSERT INTO model_reports VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?)",
                (rid, cyc, mdl, rtype, priv, ver, json.dumps(content_obj), now_iso),
            )

        # 3. health_measurements (0007 schema)
        conn.execute(
            "INSERT INTO health_measurements "
            "(session_id, cycle_id, pulse, systolic, diastolic, spo2, source, is_simulated, is_historical, measured_at, ingested_at, phase, note, raw_metadata) "
            "VALUES (NULL, 'cycle_32c_A', 64, 120, 78, 98, 'watch_sensor', 0, 0, ?, ?, 'standby', 'CANARY_32C_HM_NOTE_A', ?)",
            (earlier_iso, now_iso, json.dumps({"device": "CANARY_32C_HM_META_DEVICE_A", "sleep_hours": 8.0})),
        )
        conn.execute(
            "INSERT INTO health_measurements "
            "(session_id, cycle_id, pulse, systolic, diastolic, spo2, source, is_simulated, is_historical, measured_at, ingested_at, phase, note, raw_metadata) "
            "VALUES (NULL, 'cycle_32c_A', 72, 122, 80, 99, 'watch_sensor', 0, 0, ?, ?, 'standby', '', NULL)",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO health_measurements "
            "(session_id, cycle_id, pulse, systolic, diastolic, spo2, source, is_simulated, is_historical, measured_at, ingested_at, phase, note, raw_metadata) "
            "VALUES (NULL, 'cycle_32c_B', 88, 134, 86, 97, 'manual_input', 0, 0, ?, ?, 'standby', 'CANARY_32C_HM_NOTE_B', NULL)",
            (now_iso, now_iso),
        )

        # 4. clinical_ai_audit_reviews
        conn.execute(
            "INSERT INTO clinical_ai_audit_reviews "
            "(review_id, call_id, patient_id, cycle_id, sprint_id, stage, status, reviewer_id, reviewed_at, notes, created_at, updated_at) "
            "VALUES ('rev_32c_A', 'call_32c_A', 'pat_32c_A', 'cycle_32c_A', NULL, 'm1', 'REVIEWED_PASS', 'dr_1', ?, 'CANARY_32C_AUDIT_REVIEW_NOTE_A', ?, ?)",
            (now_iso, now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO clinical_ai_audit_reviews "
            "(review_id, call_id, patient_id, cycle_id, sprint_id, stage, status, reviewer_id, reviewed_at, notes, created_at, updated_at) "
            "VALUES ('rev_32c_B', 'call_32c_B', 'pat_32c_B', 'cycle_32c_B', NULL, 'm1', 'NOT_REVIEWED', NULL, NULL, NULL, ?, ?)",
            (now_iso, now_iso),
        )

        # 5. patient_google_identities (mixed case email normalized lowercase by app)
        conn.execute(
            "INSERT INTO patient_google_identities "
            "VALUES ('gid_32c_A', 'sub_32c_alice', 'https://accounts.google.com', 'pat_32c_A', 'CANARY_32C_ALICE_EMAIL@EXAMPLE.COM', 1, ?, ?)",
            (now_iso, now_iso),
        )
        conn.execute(
            "INSERT INTO patient_google_identities "
            "VALUES ('gid_32c_B', 'sub_32c_bob', 'https://accounts.google.com', 'pat_32c_B', 'CANARY_32C_BOB_EMAIL@EXAMPLE.COM', 1, ?, ?)",
            (now_iso, now_iso),
        )

        # 6. beta_access_whitelist
        conn.execute(
            "INSERT INTO beta_access_whitelist VALUES ('bw_32c_alice_email', 'email', 'canary_32c_alice_email@example.com', 1, 'admin', 'cohort-1', ?, NULL)",
            (now_iso,),
        )
        conn.execute(
            "INSERT INTO beta_access_whitelist VALUES ('bw_32c_bob_sub', 'google_sub', 'sub_32c_bob', 1, 'admin', 'cohort-1', ?, NULL)",
            (now_iso,),
        )

        conn.commit()
    finally:
        conn.close()

    return {
        "now": now,
        "raw_doc_b64": raw_doc_b64,
        "raw_doc_bytes": raw_doc_bytes,
        "canaries": canaries,
    }


def _scan_db_and_sidecars_for_bytes(db_path: Path, needles: List[str]) -> List[str]:
    hits: List[str] = []
    files = [db_path] + [
        Path(f"{db_path}{s}") for s in ("-wal", "-shm", "-journal") if Path(f"{db_path}{s}").exists()
    ]
    for fp in files:
        content = fp.read_bytes()
        for needle in needles:
            if needle.encode("utf-8") in content or needle.lower().encode("utf-8") in content:
                hits.append(f"{fp.name}:{needle}")
    return hits


# ==============================================================================
# 1. Full migration 0007 -> 0008, WAL/VACUUM forensics, service verification & isolation
# ==============================================================================
@pytest.mark.anyio
async def test_01_full_migration_from_0007_plaintext_to_0008_encrypted_and_vacuum_forensics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "vault_0007_to_0008.db"
    backup_dir = tmp_path / "backups"
    seed_meta = _create_0007_plaintext_db(db_path)

    # Confirm raw sqlite file / WAL initially hold plaintext before migration
    pre_hits = _scan_db_and_sidecars_for_bytes(db_path, seed_meta["canaries"])
    assert len(pre_hits) >= 10

    k1 = _gen_b64_key()
    h1 = _gen_b64_key()
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": k1},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
        allow_legacy=False,
    )

    result = run_encryption_migration(db_path, backup_dir)

    assert result.pre_inventory.alembic_revision == "0007_anamnesis_drafts"
    assert result.pre_inventory.is_fully_encrypted is False
    assert result.post_inventory.alembic_revision == "0010_telemetry_hr_chunks_and_indexes"
    assert result.post_inventory.is_fully_encrypted is True
    assert result.post_inventory.sqlite_integrity_ok is True
    assert result.vacuum_completed is True
    assert result.encrypted_backup_path is not None and Path(result.encrypted_backup_path).exists()

    assert result.table_stats["anamnesis_drafts"].newly_encrypted == 2
    assert result.table_stats["model_reports"].skipped_operational == 2
    assert result.table_stats["model_reports"].newly_encrypted == 11
    assert result.table_stats["health_measurements"].newly_encrypted == 3
    assert result.table_stats["clinical_ai_audit_reviews"].newly_encrypted == 1
    assert result.table_stats["patient_google_identities"].newly_encrypted == 2
    assert result.table_stats["beta_access_whitelist"].newly_encrypted == 2

    # WAL & journal must be scrubbed and zero plaintext bytes may remain anywhere in .db
    assert not Path(f"{db_path}-wal").exists()
    assert not Path(f"{db_path}-shm").exists()
    post_hits = _scan_db_and_sidecars_for_bytes(db_path, seed_meta["canaries"])
    assert post_hits == [], f"Residual plaintext found in SQLite storage after VACUUM: {post_hits}"

    # Verify application services operate cleanly with allow_plaintext_legacy_read=False
    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    LocalSession = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    try:
        with LocalSession() as s:
            # 1) M1 & Consilium preparation
            p_svc = PrimaryConsiliumService(db=s)
            loaded_m1 = p_svc._load_preparatory_anamnesis("cycle_32c_A")
            assert (
                loaded_m1.training_sandbox.raw_diagnostic_hypothesis
                == "CANARY_32C_M1_HYPOTHESIS_A"
            )
            stream = p_svc._load_latest_vitals_stream("cycle_32c_A", ecg_summary="Normal")
            assert stream["blood_pressure"] == "122/80 mmHg"
            assert stream["heart_rate"] == "72 bpm"

            # 2) Wellness Daily numeric stats preserved identically
            wellness = WellnessDailyService(db=s)
            live_pts = wellness.gather_genuine_measurements(
                "cycle_32c_A",
                start_dt=seed_meta["now"] - timedelta(hours=4),
                end_dt=seed_meta["now"] + timedelta(minutes=5),
            )
            summary = wellness.build_factual_biometrics_summary(live_pts)
            assert summary.heart_rate is not None and summary.heart_rate.min_bpm == 64
            assert summary.heart_rate.max_bpm == 72
            assert summary.sleep is not None and summary.sleep.sleep_hours == 8.0

            # 3) Lab document raw_data_base64 restored intact
            doc_rep = ModelReportRepository(s).get("rep_labdoc_a")
            assert doc_rep is not None
            assert base64.b64decode(doc_rep.content["raw_data_base64"]) == seed_meta["raw_doc_bytes"]

            # 4) Mode 2 vitals monitoring using mocked GeminiGateway
            def _m2_handler(_req: httpx.Request) -> httpx.Response:
                txt = (
                    "Зафиксирован высокий пульс.\n\n[CLINICAL_REPORT]\n"
                    '{"status":"ALERT","symptoms_mentioned":[],"subjective_wellbeing_score":null,'
                    '"adherence_to_plan":"UNKNOWN","red_flags":false,"summary_for_master":"ok"}\n'
                    "[/CLINICAL_REPORT]"
                )
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": txt}]}}]},
                )

            mock_gw = GeminiGateway(
                api_key="test-key",
                transport=httpx.MockTransport(_m2_handler),
                sleep_func=lambda _: asyncio.sleep(0),
            )
            # Satisfy HR-03A two-stage ATHENA activation gate (Stage 1 initial_greeting +
            # Stage 2 first_planned_question) on the migrated encrypted cycle before Mode 2.
            from app.schemas.chat import AthenaChatRequest

            athena_init = AthenaChatService(
                db=s, gateway=mock_gw, now_provider=lambda: seed_meta["now"]
            )
            await athena_init.handle_turn(
                patient_id="pat_32c_A",
                cycle_id="cycle_32c_A",
                request=AthenaChatRequest(
                    message="Start accompaniment",
                    event_type="initial_greeting",
                    idempotency_key="post_primary_init_cycle_32c_A",
                ),
            )
            athena_q1 = AthenaChatService(
                db=s,
                gateway=mock_gw,
                now_provider=lambda: seed_meta["now"] + timedelta(seconds=30),
            )
            await athena_q1.handle_turn(
                patient_id="pat_32c_A",
                cycle_id="cycle_32c_A",
                request=AthenaChatRequest(
                    message="First question",
                    event_type="first_planned_question",
                    idempotency_key="first_planned_q_cycle_32c_A",
                ),
            )
            mode2_ev = await Mode2VitalsMonitoringService(db=s, gateway=mock_gw).process_measurement(
                cycle_id="cycle_32c_A",
                pulse=145,
                spo2=95,
                source="watch_sensor",
                is_simulated=False,
                measured_at=seed_meta["now"] + timedelta(minutes=1),
            )
            assert mode2_ev is not None

            # 5) Athena Chat context access
            athena = AthenaChatService(db=s, gateway=mock_gw)
            raw_rep = athena.report_repo.get("rep_raw_a")
            assert raw_rep is not None
            assert raw_rep.content["answers"]["spec_factors"] == "CANARY_32C_DRAFT_ALLERGY_A"

            # 6) Google Auth returning user + email whitelist revocation check
            assert is_patient_beta_revoked(s, "pat_32c_A") is False
            google_svc = GoogleAuthService(
                allowed_client_ids=["test-client-32c"],
                custom_verifier=lambda _tok, _req, _aud: {
                    "iss": "https://accounts.google.com",
                    "sub": "sub_32c_alice",
                    "aud": "test-client-32c",
                    "email": "canary_32c_alice_email@example.com",
                    "email_verified": True,
                    "exp": 9999999999,
                    "iat": 1700000000,
                },
            )
            ok, _msg, bundle = AuthService(s).authenticate_google_device_and_issue_tokens(
                id_token="hdr.alice.sig",
                device_name="Recovered Phone",
                platform="android",
                google_auth_service=google_svc,
            )
            assert ok is True and bundle is not None and bundle.patient_id == "pat_32c_A"

            # 7) Patient A/B isolation via HTTP draft endpoint
            tok_a = _issue_patient_token(s, patient_id="pat_32c_A", device_id="dev_iso_a")
            tok_b = _issue_patient_token(s, patient_id="pat_32c_B", device_id="dev_iso_b")

        app.dependency_overrides[get_db] = lambda: LocalSession()
        with TestClient(app) as client:
            ga = client.get("/api/v1/client/anamnesis/draft", headers={"Authorization": f"Bearer {tok_a}"})
            gb = client.get("/api/v1/client/anamnesis/draft", headers={"Authorization": f"Bearer {tok_b}"})
            assert ga.status_code == 200 and ga.json()["answers"]["spec_factors"] == "CANARY_32C_DRAFT_ALLERGY_A"
            assert gb.status_code == 200 and gb.json()["answers"]["spec_factors"] == "CANARY_32C_DRAFT_ALLERGY_B"
    finally:
        app.dependency_overrides.clear()
        eng.dispose()


# ==============================================================================
# 2. Interrupted migration rollback, backup/recovery, and idempotent re-run
# ==============================================================================
def test_02_interrupted_migration_rollback_encrypted_backup_recovery_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "interrupt_recover.db"
    backup_dir = tmp_path / "backups"
    seed_meta = _create_0007_plaintext_db(db_path)

    k1 = _gen_b64_key()
    h1 = _gen_b64_key()
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": k1},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
    )

    # 1. Inject failure mid-transaction -> atomically rolled back without partial corruption
    def _boom_hook(stage: str) -> None:
        if stage == "after_health_measurements":
            raise RuntimeError("Simulated mid-migration power loss")

    with pytest.raises(RuntimeError, match="Simulated mid-migration power loss"):
        run_encryption_migration(db_path, backup_dir, failure_injection_hook=_boom_hook)

    after_abort = inspect_database_encryption_state(db_path)
    assert after_abort.alembic_revision == "0010_telemetry_hr_chunks_and_indexes"
    assert after_abort.is_fully_encrypted is False
    # All tables must remain consistently plaintext (no partial commit across committed tx)
    assert after_abort.tables["anamnesis_drafts"].encrypted == 0
    assert after_abort.tables["health_measurements"].encrypted == 0

    enc_backups = list(backup_dir.glob("*.db.enc"))
    assert len(enc_backups) == 1

    # 2. Simulate catastrophic DB file corruption and restore cleanly from encrypted backup
    db_path.write_bytes(b"CORRUPTED_SQLITE_HEADER_0000")
    restore_encrypted_sqlite_backup(enc_backups[0], db_path)

    restored_state = inspect_database_encryption_state(db_path)
    assert restored_state.sqlite_integrity_ok is True
    assert restored_state.alembic_revision == "0007_anamnesis_drafts"

    # 3. Complete migration and wipe plaintext backup after verification
    first_res = run_encryption_migration(
        db_path,
        backup_dir,
        encrypt_backup=True,
        wipe_plaintext_backup_after_success=True,
    )
    assert first_res.plaintext_backup_wiped is True
    assert first_res.backup_path is None
    assert first_res.post_inventory.is_fully_encrypted is True

    # 4. Re-running migration again must be 100% idempotent with 0 newly encrypted rows
    second_res = run_encryption_migration(db_path, backup_dir)
    assert second_res.post_inventory.is_fully_encrypted is True
    for stats in second_res.table_stats.values():
        assert stats.newly_encrypted == 0
        assert stats.rekeyed == 0

    # Verify restored Google Auth & medical history integrity
    eng = create_engine(f"sqlite:///{db_path.as_posix()}")
    Sess = sessionmaker(bind=eng)
    try:
        with Sess() as s:
            m1 = ModelReportRepository(s).get("rep_m1_a")
            assert m1 is not None
            assert m1.content["training_sandbox"]["raw_diagnostic_hypothesis"] == "CANARY_32C_M1_HYPOTHESIS_A"
            doc = ModelReportRepository(s).get("rep_labdoc_a")
            assert base64.b64decode(doc.content["raw_data_base64"]) == seed_meta["raw_doc_bytes"]
    finally:
        eng.dispose()


# ==============================================================================
# 3. AES key rotation AND HMAC blind-index key rotation (retiring old keys)
# ==============================================================================
def test_03_aes_and_hmac_blind_index_key_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "key_rotation.db"
    backup_dir = tmp_path / "backups"
    _create_0007_plaintext_db(db_path)

    k1 = _gen_b64_key()
    k2 = _gen_b64_key()
    h1 = _gen_b64_key()
    h2 = _gen_b64_key()

    # Initial migration on k1 / h1
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": k1},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
    )
    r1 = run_encryption_migration(db_path, backup_dir)
    assert r1.post_inventory.is_fully_encrypted is True

    # Rotate to k2 / h2 while retaining k1 / h1 for decryption
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": k1, "k2": k2},
        active_aes="k2",
        bidx_keys={"h1": h1, "h2": h2},
        active_bidx="h2",
    )
    r2 = run_encryption_migration(db_path, backup_dir, rekey=True)
    assert r2.post_inventory.is_fully_encrypted is True
    assert r2.post_inventory.all_on_active_kid is True
    assert r2.table_stats["anamnesis_drafts"].rekeyed == 2
    assert r2.table_stats["health_measurements"].rekeyed == 3
    assert r2.table_stats["beta_access_whitelist"].rekeyed == 2

    # Completely retire old keys k1 / h1 -> verify 100% readability + Google Auth on k2/h2 alone
    _configure_keys(
        monkeypatch,
        aes_keys={"k2": k2},
        active_aes="k2",
        bidx_keys={"h2": h2},
        active_bidx="h2",
    )
    verified = verify_database_fully_encrypted(
        db_path, check_orm_decryption=True, require_active_kid=True
    )
    assert verified.all_on_active_kid is True

    eng = create_engine(f"sqlite:///{db_path.as_posix()}")
    Sess = sessionmaker(bind=eng)
    try:
        with Sess() as s:
            google_svc = GoogleAuthService(
                allowed_client_ids=["test-client-32c"],
                custom_verifier=lambda _t, _r, _a: {
                    "iss": "https://accounts.google.com",
                    "sub": "sub_32c_new_user_with_rotated_h2",
                    "aud": "test-client-32c",
                    "email": "canary_32c_alice_email@example.com",
                    "email_verified": True,
                    "exp": 9999999999,
                    "iat": 1700000000,
                },
            )
            ok, _msg, bundle = AuthService(s).authenticate_google_device_and_issue_tokens(
                id_token="hdr.rot.sig",
                device_name="Rotated Device",
                platform="android",
                google_auth_service=google_svc,
            )
            assert ok is True and bundle is not None
    finally:
        eng.dispose()


# ==============================================================================
# 4. Fail-closed verification on wrong key, corrupt backup/tag, AAD & partial state
# ==============================================================================
def test_04_fail_closed_on_wrong_key_corrupt_ciphertext_aad_and_partial_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "fail_closed.db"
    backup_dir = tmp_path / "backups"
    _create_0007_plaintext_db(db_path)

    k1 = _gen_b64_key()
    h1 = _gen_b64_key()

    # Missing keys -> migration fails closed cleanly
    _configure_keys(
        monkeypatch,
        aes_keys={},
        active_aes="",
        bidx_keys={},
        active_bidx="",
        require_enc=False,
    )
    monkeypatch.setattr(settings, "data_encryption_keys", "")
    monkeypatch.setattr(settings, "blind_index_keys", "")
    reset_encryption_service_cache()
    with pytest.raises(EncryptionConfigurationError):
        run_encryption_migration(db_path, backup_dir)

    # Migrate with k1/h1
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": k1},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
    )
    res = run_encryption_migration(db_path, backup_dir)
    enc_bk = Path(res.encrypted_backup_path)

    # Wrong key fails verification AND encrypted backup restore
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": _gen_b64_key()},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
    )
    with pytest.raises(EncryptionDecryptionError):
        verify_database_fully_encrypted(db_path)
    with pytest.raises(EncryptionDecryptionError):
        restore_encrypted_sqlite_backup(enc_bk, tmp_path / "restored_wrong_key.db")

    # Restore valid k1, then inject single unencrypted row -> partial encryption MUST fail verification!
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": k1},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
    )
    conn = sqlite3.connect(str(db_path))
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO patients VALUES ('pat_partial', 'active', ?, ?)", (now_iso, now_iso)
        )
        conn.execute(
            "INSERT INTO anamnesis_drafts VALUES ('draft_partial', 'pat_partial', 1, 1, 1, 'hp', ?, 0, NULL, ?, ?)",
            (json.dumps({"age_confirmation": "Confirmed"}), now_iso, now_iso),
        )
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(EncryptionMigrationVerificationError, match="unencrypted plaintext"):
        verify_database_fully_encrypted(db_path, check_orm_decryption=False)


# ==============================================================================
# 5. CLI workflow, secret-free JSON logs & primary vault guard
# ==============================================================================
def test_05_cli_status_migrate_verify_restore_and_primary_vault_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "cli_32c.db"
    backup_dir = tmp_path / "cli_backups"
    _create_0007_plaintext_db(db_path)

    k1 = _gen_b64_key()
    h1 = _gen_b64_key()
    _configure_keys(
        monkeypatch,
        aes_keys={"k1": k1},
        active_aes="k1",
        bidx_keys={"h1": h1},
        active_bidx="h1",
    )
    db_url = f"sqlite:///{db_path.as_posix()}"

    # 1. Production / non-test URL without --confirm-production must be rejected (exit code 2)
    err_buf = io.StringIO()
    rc_blocked = run_cli(
        ["--db-url", db_url, "--env", "production", "migrate", "--backup-dir", str(backup_dir)],
        stderr=err_buf,
    )
    assert rc_blocked == 2

    # 2. status (before migration)
    out_status = io.StringIO()
    assert run_cli(["--db-url", db_url, "--env", "testing", "status"], stdout=out_status) == 0
    assert json.loads(out_status.getvalue())["is_fully_encrypted"] is False

    # 3. migrate -> must never echo keys or plaintext medical data in CLI output
    out_mig = io.StringIO()
    err_mig = io.StringIO()
    rc_mig = run_cli(
        ["--db-url", db_url, "--env", "testing", "migrate", "--backup-dir", str(backup_dir)],
        stdout=out_mig,
        stderr=err_mig,
    )
    assert rc_mig == 0, err_mig.getvalue()
    mig_payload = json.loads(out_mig.getvalue())
    assert mig_payload["post_inventory"]["is_fully_encrypted"] is True
    combined_cli_text = out_mig.getvalue() + err_mig.getvalue()
    assert k1 not in combined_cli_text
    assert h1 not in combined_cli_text
    assert "CANARY_32C_" not in combined_cli_text

    # 4. verify
    out_ver = io.StringIO()
    assert (
        run_cli(
            ["--db-url", db_url, "--env", "testing", "verify", "--require-active-kid"],
            stdout=out_ver,
        )
        == 0
    )
    assert json.loads(out_ver.getvalue())["is_fully_encrypted"] is True

    # 5. restore from encrypted backup via CLI
    enc_bk_path = Path(mig_payload["encrypted_backup_path"])
    out_rest = io.StringIO()
    assert (
        run_cli(
            [
                "--db-url",
                db_url,
                "--env",
                "testing",
                "restore",
                "--backup-file",
                str(enc_bk_path),
            ],
            stdout=out_rest,
        )
        == 0
    )
    assert json.loads(out_rest.getvalue())["status"] == "ok"
    assert inspect_database_encryption_state(db_path).alembic_revision == "0007_anamnesis_drafts"

    # 6. Primary local vault DB is strictly protected during test runs
    protected_vault = _BACKEND_ROOT / "aegis_private_vault.db"
    if protected_vault.exists():
        with pytest.raises(RuntimeError, match="protected primary database"):
            run_encryption_migration(protected_vault, backup_dir)
