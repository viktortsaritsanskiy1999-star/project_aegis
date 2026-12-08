"""
HR-05 Phase 5 — Alembic `fileConfig(disable_existing_loggers=False)` & Encrypted AI Audit Integrity Tests.

Verifies on strictly isolated temporary SQLite databases (never touching protected DBs):
1. Pre-existing application, clinical audit (`aegis.audit_trail`), automation, and security loggers
   remain enabled (`disabled is False`) and emit log records AFTER real `init_db()` / Alembic
   `upgrade head` execution.
2. Encrypted Clinical AI Audit records persisted before and after Alembic migration remain 100%
   intact, AES-256-GCM encrypted on disk (`__aegis_enc__`, zero plaintext PHI), and decryptable.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine

from app.config import settings
from app.database import init_db
from app.schemas.audit import AuditRecord
from app.security.orm_encryption import (
    get_active_encryption_service,
    reset_encryption_service_cache,
)
from app.services.audit_trail_service import AuditTrailService


def test_alembic_migration_preserves_existing_loggers_and_encrypted_ai_audit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    aes_b64 = base64.b64encode(os.urandom(32)).decode("ascii")
    bidx_b64 = base64.b64encode(os.urandom(32)).decode("ascii")
    monkeypatch.setattr(settings, "data_encryption_keys", json.dumps({"p5_k1": aes_b64}))
    monkeypatch.setattr(settings, "active_encryption_kid", "p5_k1")
    monkeypatch.setattr(settings, "blind_index_keys", json.dumps({"p5_h1": bidx_b64}))
    monkeypatch.setattr(settings, "active_blind_index_kid", "p5_h1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    reset_encryption_service_cache()

    enc_svc = get_active_encryption_service()
    assert enc_svc is not None

    audit_dir = tmp_path / "audit_alembic_test"
    audit_svc = AuditTrailService(
        storage_dir=audit_dir,
        enabled=True,
        strict_test_mode=True,
        encryption_service=enc_svc,
    )

    # 1. Pre-create application, clinical audit, automation, and security loggers BEFORE Alembic runs
    audit_logger = logging.getLogger("aegis.audit_trail")
    auto_logger = logging.getLogger("aegis.clinical_automation")
    sec_logger = logging.getLogger("aegis.security")
    for lg in (audit_logger, auto_logger, sec_logger):
        lg.disabled = False

    now_iso = datetime.now(timezone.utc).isoformat()
    pre_record = AuditRecord(
        call_id="call_pre_alembic_01",
        patient_id="pat_p5_alembic",
        cycle_id="cyc_p5_alembic",
        stage="athena_archivist",
        model_role="flash",
        model_name="gemini-4-hydrogen",
        clinical_task="athena_archivist",
        thinking_level="MEDIUM",
        prompt="PRE_MIGRATION_CANARY_PROMPT",
        raw_response_text='{"ok": true}',
        status="SUCCESS",
        created_at_utc=now_iso,
        completed_at_utc=now_iso,
    )
    pre_path = audit_svc.record_call(pre_record)
    assert pre_path.exists()
    pre_raw = pre_path.read_text(encoding="utf-8")
    assert "__aegis_enc__" in pre_raw
    assert "PRE_MIGRATION_CANARY_PROMPT" not in pre_raw

    # 2. Run real Alembic migration (`init_db`) on an isolated temporary SQLite file
    iso_db = tmp_path / "isolated_alembic_p5.db"
    backup_dir = tmp_path / "backups"
    eng = create_engine(f"sqlite:///{iso_db.as_posix()}", connect_args={"check_same_thread": False})
    try:
        init_db(eng, backup_dir=backup_dir)

        # 3. Verify NONE of the pre-existing loggers were disabled by Alembic fileConfig!
        assert audit_logger.disabled is False
        assert auto_logger.disabled is False
        assert sec_logger.disabled is False

        with caplog.at_level(logging.WARNING):
            audit_logger.warning("POST_ALEMBIC_AUDIT_LOGGER_ALIVE")
            sec_logger.warning("POST_ALEMBIC_SECURITY_LOGGER_ALIVE")

        assert "POST_ALEMBIC_AUDIT_LOGGER_ALIVE" in caplog.text
        assert "POST_ALEMBIC_SECURITY_LOGGER_ALIVE" in caplog.text

        # 4. Verify pre-migration encrypted AI Audit record is still decryptable & intact,
        #    and post-migration encrypted AI Audit writes succeed cleanly!
        loaded_pre = audit_svc.get_call(
            "call_pre_alembic_01", patient_id="pat_p5_alembic", cycle_id="cyc_p5_alembic"
        )
        assert loaded_pre is not None
        assert loaded_pre.prompt == "PRE_MIGRATION_CANARY_PROMPT"

        post_record = AuditRecord(
            call_id="call_post_alembic_02",
            patient_id="pat_p5_alembic",
            cycle_id="cyc_p5_alembic",
            stage="athena_cycle_archivist",
            model_role="flash",
            model_name="gemini-4-hydrogen",
            clinical_task="athena_cycle_archivist",
            thinking_level="MEDIUM",
            prompt="POST_MIGRATION_CANARY_PROMPT",
            raw_response_text='{"ok": true}',
            status="SUCCESS",
            created_at_utc=now_iso,
            completed_at_utc=now_iso,
        )
        post_path = audit_svc.record_call(post_record)
        assert post_path.exists()
        post_raw = post_path.read_text(encoding="utf-8")
        assert "__aegis_enc__" in post_raw
        assert "POST_MIGRATION_CANARY_PROMPT" not in post_raw

        loaded_post = audit_svc.get_call(
            "call_post_alembic_02", patient_id="pat_p5_alembic", cycle_id="cyc_p5_alembic"
        )
        assert loaded_post is not None
        assert loaded_post.prompt == "POST_MIGRATION_CANARY_PROMPT"
    finally:
        eng.dispose()
        monkeypatch.undo()
        reset_encryption_service_cache()


def test_lab_revision_loads_preparatory_anamnesis_with_hr05_audit_call_id(tmp_path: Path):
    """
    HR-05 Phase 5 P0 regression guard:
    HR-05 Phase 3 stores `audit_call_id` inside `preparatory_anamnesis_m1` ModelReport.content.
    LabRevisionConsiliumService._load_preparatory_anamnesis() MUST strip `audit_call_id`
    before validating `AnamnesisModelOutput` (extra="forbid"), preventing terminal_failure
    when AEGIS_ENABLE_CLINICAL_AUDIT=true.
    """
    from sqlalchemy.orm import sessionmaker

    from app.models.base import Base
    from app.models.medical_cycle import MedicalCycle
    from app.models.patient import Patient
    from app.repositories.report_repository import ModelReportRepository
    from app.schemas.consilium import AegisAgentRole
    from app.schemas.privacy import PrivacyLevel
    from app.services.lab_revision_consilium_service import LabRevisionConsiliumService
    from app.services.primary_consilium_service import PREPARATORY_ANAMNESIS_REPORT_TYPE

    db_path = tmp_path / "phase5_lab_rev_audit_call_id.db"
    eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    try:
        Base.metadata.create_all(bind=eng)
        SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=eng)
        with SessionLocal() as db:
            db.add(Patient(patient_id="pat_p5_labrev"))
            db.add(
                MedicalCycle(
                    cycle_id="cyc_p5_labrev",
                    patient_id="pat_p5_labrev",
                    status="active",
                )
            )
            db.commit()

            organ_fact = {"data": "No abnormal findings", "internal_comment": "Baseline stable"}
            m1_content = {
                "agent_role": AegisAgentRole.ANAMNESIS_M1.value,
                "audit_call_id": "call_m1_hr05_phase3_0001",
                "user_view": {
                    "summary": "Structured anamnesis summary with HR-05 Phase 3 audit lineage.",
                },
                "system_logic": {
                    "cvs": organ_fact,
                    "gi_tract": organ_fact,
                    "kidneys": organ_fact,
                    "endocrine": organ_fact,
                    "immune": organ_fact,
                    "nervous": organ_fact,
                    "respiratory": organ_fact,
                    "musculoskeletal": organ_fact,
                },
                "training_sandbox": {
                    "raw_diagnostic_hypothesis": "Baseline healthy profile.",
                    "data_gap_analysis": "Pending follow-up labs.",
                    "error_probability": "low",
                },
            }
            ModelReportRepository(db).create_next_version(
                cycle_id="cyc_p5_labrev",
                model="gemini-4-hydrogen",
                report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=m1_content,
                commit=True,
            )

            svc = LabRevisionConsiliumService(db=db)
            loaded = svc._load_preparatory_anamnesis("cyc_p5_labrev")
            assert loaded.user_view.summary == "Structured anamnesis summary with HR-05 Phase 3 audit lineage."
    finally:
        eng.dispose()

