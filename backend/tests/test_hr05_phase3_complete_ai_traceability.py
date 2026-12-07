"""
HR-05 Phase 3 — Complete AI Traceability Acceptance Test Suite.

Verifies all 12 Owner Acceptance Criteria on isolated temporary SQLite databases
and mocked Gemini HTTP transport (ZERO real Gemini API calls, ZERO protected DB access):
  1. Existing AuditTrailService reused; enabled by default; mandatory AES-256-GCM encryption
     with zero plaintext fallback in target server / require_data_encryption config; startup check.
  2. Complete AuditContext coverage across ALL active AI scenarios (eliminating all 5 Phase 1
     gaps and ensuring zero calls land in unassigned_patient / unassigned_cycle).
  3. Enriched AI invocation record: unique call_id, patient/cycle/sprint/thread/episode IDs,
     clinical_task, model_role, exact model_name, request_params, thinking_level,
     max_output_tokens, response_mime_type, started/completed/latency_ms, provider token_usage
     (NEVER fabricated when absent), finish_reason, status.
  4. Prompt & multimodal traceability: git_revision, prompt_builder, deterministic prompt_sha256,
     exact system_instruction, exact structured multi-turn structured_contents (NEVER str(contents)),
     and multimodal_attachments (raw bytes SHA-256, MIME, size, order, immutable source_reference,
     original_recoverable / explicit recovery_limitation, zero base64 binary duplication).
  5. Verbatim AI response traceability (raw_response_text, cleaned_json_text, parsed_json,
     validation_error, linked server_only + client_facing reports; zero hidden CoT extraction).
  6. Full physical retry history (503 -> 429 -> 200; timeout -> exhausted; logical retry
     503 -> invalid JSON -> SUCCESS linked under ONE logical call_id without changing retry policy).
  7. Complete report lineage (one-to-many linked_reports, AthenaDailyJournalService link_report
     bypass eliminated, M1/Vision -> 8 Specialists -> Deputy -> Chief -> Athena chain via
     source_report_ids & source_call_ids, prior version lineage for Weekly / Lab Revision / NEO).
  8. Removal of hardcoded plaintext backend/data/synthetic_patient_001_gemini_usage.jsonl dependency
     and recursive secret redaction (x-goog-api-key, Bearer, JWT, AIza...).
  9. Concurrent AI calls & parallel 8-specialist isolation (zero cross-task contamination).
 10. Durability & failure resilience: process restart persistence, partial / DB-rollback persistence
     retains AI audit record, Mode 2 / Emergency non-blocking degradation when audit storage fails
     (never writes plaintext, never claims success, emergency medical flow succeeds).
 11. Backup/restore & AES-256-GCM key rotation (k1 -> k2 + k1 retirement).
 12. Admin audit API enriched detail, localhost + ServiceAdmin access control, patient isolation,
     behavioral equivalence (audit ON vs OFF produces identical medical output & zero extra Gemini calls).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, settings
from app.database import Base, get_db
from app.main import app
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.schemas.audit import AuditRecord
from app.schemas.chat import AthenaChatRequest
from app.schemas.privacy import PrivacyLevel
from app.security.encryption import (
    ENVELOPE_MARKER_KEY,
    EncryptionError,
    EncryptionService,
    EnvEncryptionKeyProvider,
)
from app.services.athena_chat_service import AthenaChatService
from app.services.athena_daily_journal_service import AthenaDailyJournalService
from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
from app.services.audit_trail_service import (
    AuditContext,
    AuditTrailService,
    audit_scope,
    create_audit_trail_backup,
    inspect_audit_trail_encryption_state,
    rekey_audit_trail_directory,
    restore_audit_trail_backup,
)
from app.services.ecg_vision_service import EcgVisionService
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiGatewayError,
    GeminiModelRole,
    GeminiValidationError,
)
from app.services.lab_revision_consilium_service import LabRevisionConsiliumService
from app.services.lab_scheduling_service import LabSchedulingService
from app.services.lab_vision_ocr_service import LabVisionOcrService
from app.services.primary_consilium_service import (
    ConsiliumMode,
    PrimaryConsiliumService,
)
from app.services.referral_document_service import ReferralDocumentService
from app.services.weekly_consilium_service import WeeklyConsiliumService
from app.services.wellness_daily_service import WellnessDailyService


# ==============================================================================
# SHARED ISOLATED FIXTURES & HELPERS
# ==============================================================================


def _make_enc_service(kid: str = "k1", key_bytes: Optional[bytes] = None) -> EncryptionService:
    raw = key_bytes if key_bytes is not None else os.urandom(32)
    return EncryptionService(EnvEncryptionKeyProvider(keys={kid: raw}, active_kid=kid))


def _make_audit_service(tmp_path: Path, enc: Optional[EncryptionService] = None) -> AuditTrailService:
    return AuditTrailService(
        storage_dir=tmp_path / "audit_trail",
        enabled=True,
        strict_test_mode=True,
        encryption_service=enc or _make_enc_service(),
    )


def _create_isolated_db(tmp_path: Path, name: str = "hr05_p3.db"):
    db_file = tmp_path / name
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _gemini_ok(
    payload: Any,
    *,
    usage: Optional[Dict[str, int]] = None,
    finish_reason: Optional[str] = "STOP",
) -> httpx.Response:
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    cand: Dict[str, Any] = {"content": {"parts": [{"text": text}]}}
    if finish_reason is not None:
        cand["finishReason"] = finish_reason
    body: Dict[str, Any] = {"candidates": [cand]}
    if usage is not None:
        body["usageMetadata"] = usage
    return httpx.Response(200, json=body)


async def _noop_sleep(_: float) -> None:
    return None


class _SimpleOutput(BaseModel):
    summary: str
    score: int


def _seed_patient_and_cycle(db: Session, patient_id: str, cycle_id: str) -> None:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active"))
    if db.get(MedicalCycle, cycle_id) is None:
        db.add(MedicalCycle(cycle_id=cycle_id, patient_id=patient_id, status="active"))
    db.commit()


# ==============================================================================
# 1. DEFAULT AUDIT ENABLED, MANDATORY ENCRYPTION, ZERO PLAINTEXT FALLBACK & STARTUP
# ==============================================================================


def test_01_default_audit_enabled_mandatory_encryption_no_plaintext_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Default config MUST enable clinical audit (ignoring local developer .env override)
    monkeypatch.delenv("AEGIS_ENABLE_CLINICAL_AUDIT", raising=False)
    fresh_settings = Settings(_env_file=None)
    assert fresh_settings.enable_clinical_audit is True

    # Startup check MUST fail closed when require_data_encryption=True and no encryption key exists
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr("app.security.orm_encryption.get_active_encryption_service", lambda: None)
    svc_no_key = AuditTrailService(storage_dir=tmp_path / "no_key_audit", enabled=True, encryption_service=None)
    with pytest.raises(EncryptionError) as exc_info:
        svc_no_key.validate_startup_configuration()
    assert "AEGIS_ACTIVE_ENCRYPTION_KID" in str(exc_info.value)
    assert "AEGIS_DATA_ENCRYPTION_ACTIVE_KEY_ID" not in str(exc_info.value)

    # Writing a clinical audit record without encryption when require_data_encryption=True MUST fail closed (no plaintext!)
    rec = AuditRecord(
        call_id="call_no_plaintext_01",
        patient_id="pat_sec_01",
        cycle_id="cyc_sec_01",
        stage="athena_chat",
        model_role="flash",
        model_name="gemini-2.5-flash",
        prompt="SENSITIVE_MEDICAL_SECRET_PHI_MARKER",
        raw_response_text="RESPONSE_PHI_MARKER",
        status="SUCCESS",
        latency_ms=42.0,
        created_at_utc="2026-12-07T12:00:00+00:00",
    )
    with pytest.raises(EncryptionError):
        svc_no_key.record_call(rec)
    assert svc_no_key.last_write_succeeded is False
    assert list((tmp_path / "no_key_audit").rglob("*.json")) == []

    # With AES-256-GCM encryption configured: startup passes, on-disk file is encrypted, zero plaintext PHI
    enc = _make_enc_service("k1")
    svc_enc = _make_audit_service(tmp_path, enc)
    svc_enc.validate_startup_configuration()
    saved_path = svc_enc.record_call(rec)
    assert svc_enc.last_write_succeeded is True

    raw_disk = saved_path.read_text(encoding="utf-8")
    assert "SENSITIVE_MEDICAL_SECRET_PHI_MARKER" not in raw_disk
    assert "RESPONSE_PHI_MARKER" not in raw_disk
    parsed_disk = json.loads(raw_disk)
    assert ENVELOPE_MARKER_KEY in parsed_disk
    assert parsed_disk["kid"] == "k1"

    # AAD binding: transplanting encrypted file across patient/cycle MUST fail closed
    victim_dir = svc_enc.storage_dir / "pat_victim" / "cyc_sec_01"
    victim_dir.mkdir(parents=True, exist_ok=True)
    transplanted = victim_dir / saved_path.name
    transplanted.write_text(raw_disk, encoding="utf-8")
    with pytest.raises(EncryptionError):
        svc_enc._read_and_decrypt_record_dict(transplanted)


# ==============================================================================
# 2. ENRICHED INVOCATION RECORD, PROMPT TRACEABILITY & TOKEN USAGE HONESTY
# ==============================================================================


@pytest.mark.anyio
async def test_02_enriched_record_structured_contents_prompt_sha256_and_honest_tokens(tmp_path: Path):
    audit_svc = _make_audit_service(tmp_path)
    call_idx = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return _gemini_ok(
                {"summary": "All good", "score": 95},
                usage={"promptTokenCount": 120, "candidatesTokenCount": 35, "totalTokenCount": 155},
                finish_reason="STOP",
            )
        # Second call: provider omits usageMetadata -> MUST stay None (never fabricated!)
        return _gemini_ok("Multi-turn reply from Athena", usage=None, finish_reason="STOP")

    gw = GeminiGateway(
        api_key="test-key-secret-value-12345",
        transport=httpx.MockTransport(handler),
        sleep_func=_noop_sleep,
        audit_service=audit_svc,
    )

    with audit_scope(
        patient_id="pat_trace_02",
        cycle_id="cyc_trace_02",
        sprint_id="sprint_cyc_trace_02_w1",
        thread_id="chat_cyc_trace_02_w1",
        episode_id="ep_trace_02",
        stage="primary_consilium_deputy",
        prompt_builder="consilium_prompts.build_deputy_prompt",
        source_report_ids=["rep_m1_01", "rep_ecg_01"],
        source_call_ids=["call_spec_1", "call_spec_2"],
        audit_service=audit_svc,
    ) as ctx1:
        res = await gw.generate_structured(
            prompt="Analyze patient baseline markers",
            response_schema=_SimpleOutput,
            model=GeminiModelRole.FLASH,
            system_instruction="You are Aegis Deputy Chief Physician.",
            clinical_task=GeminiClinicalTask.PRIMARY_DEPUTY,
        )
        assert res.score == 95
        cid1 = ctx1.last_call_id
        assert cid1 is not None

    rec1 = audit_svc.get_call(cid1)
    assert rec1 is not None
    assert rec1.patient_id == "pat_trace_02"
    assert rec1.cycle_id == "cyc_trace_02"
    assert rec1.sprint_id == "sprint_cyc_trace_02_w1"
    assert rec1.thread_id == "chat_cyc_trace_02_w1"
    assert rec1.episode_id == "ep_trace_02"
    assert rec1.clinical_task == GeminiClinicalTask.PRIMARY_DEPUTY.value
    assert rec1.model_role == GeminiModelRole.FLASH.value
    assert rec1.model_name
    assert rec1.git_revision and len(rec1.git_revision) >= 7
    assert rec1.prompt_builder == "consilium_prompts.build_deputy_prompt"
    assert rec1.prompt_sha256 and len(rec1.prompt_sha256) == 64
    assert rec1.system_instruction == "You are Aegis Deputy Chief Physician."
    assert isinstance(rec1.structured_contents, list) and len(rec1.structured_contents) == 1
    assert rec1.structured_contents[0]["role"] == "user"
    assert rec1.token_usage == {
        "prompt_tokens": 120,
        "candidates_tokens": 35,
        "total_tokens": 155,
    }
    assert rec1.finish_reason == "STOP"
    assert rec1.started_at_utc is not None
    assert rec1.completed_at_utc is not None
    assert rec1.latency_ms >= 0.0
    assert rec1.raw_response_text and '"score": 95' in rec1.raw_response_text
    assert rec1.parsed_json == {"summary": "All good", "score": 95}
    assert rec1.source_report_ids == ["rep_m1_01", "rep_ecg_01"]
    assert rec1.source_call_ids == ["call_spec_1", "call_spec_2"]
    assert rec1.physical_attempts_count == 1
    assert len(rec1.attempts) == 1
    assert rec1.attempts[0].http_status == 200
    assert rec1.attempts[0].outcome == "SUCCESS"

    # Multi-turn raw text call without usageMetadata -> exact structured_contents list & token_usage is None
    multi_contents = [
        {"role": "user", "parts": [{"text": "Turn 1: hello Athena"}]},
        {"role": "model", "parts": [{"text": "Turn 1 reply"}]},
        {"role": "user", "parts": [{"text": "Turn 2: pulse is 72"}]},
    ]
    with audit_scope(
        patient_id="pat_trace_02",
        cycle_id="cyc_trace_02",
        thread_id="chat_cyc_trace_02_w1",
        stage="athena_chat",
        prompt_builder="athena_chat_service.athena_chat",
        audit_service=audit_svc,
    ) as ctx2:
        reply = await gw.generate_raw_text(
            contents=multi_contents,
            system_instruction="You are Athena.",
            model=GeminiModelRole.FLASH,
            clinical_task=GeminiClinicalTask.ATHENA_CHAT_TURN,
        )
        assert reply == "Multi-turn reply from Athena"
        cid2 = ctx2.last_call_id
        assert cid2 is not None

    rec2 = audit_svc.get_call(cid2)
    assert rec2 is not None
    assert isinstance(rec2.structured_contents, list)
    assert len(rec2.structured_contents) == 3
    assert rec2.structured_contents[0]["parts"][0]["text"] == "Turn 1: hello Athena"
    assert rec2.structured_contents[2]["parts"][0]["text"] == "Turn 2: pulse is 72"
    assert rec2.token_usage is None  # Strictly NOT fabricated when provider omits usageMetadata!
    assert rec2.raw_response_text == "Multi-turn reply from Athena"


# ==============================================================================
# 3. MULTIMODAL SOURCE TRACEABILITY (SHA-256, ORDER, RECOVERABILITY, NO BINARY BLOAT)
# ==============================================================================


@pytest.mark.anyio
async def test_03_multimodal_attachments_sha256_order_recoverability_and_no_base64_bloat(tmp_path: Path):
    audit_svc = _make_audit_service(tmp_path)
    img1 = b"\xff\xd8\xff\xe0FAKE_JPEG_PAGE_ONE_BYTES_" + os.urandom(2048)
    img2 = b"\x89PNG\r\n\x1a\nFAKE_PNG_PAGE_TWO_BYTES_" + os.urandom(3072)
    b64_1 = base64.b64encode(img1).decode("ascii")
    b64_2 = base64.b64encode(img2).decode("ascii")

    gw = GeminiGateway(
        api_key="test-key-mm",
        transport=httpx.MockTransport(lambda _r: _gemini_ok({"summary": "Lab parsed", "score": 100})),
        sleep_func=_noop_sleep,
        audit_service=audit_svc,
    )

    with audit_scope(
        patient_id="pat_mm_03",
        cycle_id="cyc_mm_03",
        stage="lab_vision_ocr_stage1_page",
        prompt_builder="consilium_prompts.build_lab_vision_ocr_prompt",
        multimodal_refs=[
            {"source_reference": "lab_document_record:doc_abc:page:1", "original_recoverable": True},
            {
                "source_reference": "ecg_transient_upload:sha256:nonpersisted",
                "original_recoverable": False,
                "recovery_limitation": "Original ECG raw image bytes are not persisted separately on server.",
            },
        ],
        audit_service=audit_svc,
    ) as ctx:
        await gw.generate_structured(
            prompt="Extract biomarkers from pages",
            response_schema=_SimpleOutput,
            model=GeminiModelRole.VISION,
            inline_images=[
                {"mime_type": "image/jpeg", "data_base64": b64_1},
                {"mime_type": "image/png", "data_base64": b64_2},
            ],
        )
        cid = ctx.last_call_id
        assert cid is not None

    rec = audit_svc.get_call(cid)
    assert rec is not None
    assert len(rec.multimodal_attachments) == 2

    a0, a1 = rec.multimodal_attachments[0], rec.multimodal_attachments[1]
    assert a0.index == 0
    assert a0.mime_type == "image/jpeg"
    assert a0.size_bytes == len(img1)
    assert a0.sha256 == hashlib.sha256(img1).hexdigest()
    assert a0.source_reference == "lab_document_record:doc_abc:page:1"
    assert a0.original_recoverable is True
    assert a0.recovery_limitation is None

    assert a1.index == 1
    assert a1.mime_type == "image/png"
    assert a1.size_bytes == len(img2)
    assert a1.sha256 == hashlib.sha256(img2).hexdigest()
    assert a1.original_recoverable is False
    assert a1.recovery_limitation and "not persisted" in a1.recovery_limitation

    # Verify raw base64 bytes are NOT duplicated in structured_contents or audit record JSON!
    dumped = rec.model_dump_json()
    assert b64_1[:80] not in dumped
    assert b64_2[:80] not in dumped


# ==============================================================================
# 4. FULL RETRY HISTORY: HTTP/TRANSPORT RETRIES + LOGICAL RETRY (503 -> INVALID JSON -> SUCCESS)
# ==============================================================================


@pytest.mark.anyio
async def test_04_full_retry_history_transport_and_logical_503_invalid_json_success(tmp_path: Path):
    audit_svc = _make_audit_service(tmp_path)

    # Case A: Internal transport/HTTP retries 503 -> 429 -> 200 under ONE call_id
    seq_a = {"n": 0}

    def handler_a(_req: httpx.Request) -> httpx.Response:
        seq_a["n"] += 1
        if seq_a["n"] == 1:
            return httpx.Response(503, json={"error": {"message": "Overloaded 503"}})
        if seq_a["n"] == 2:
            return httpx.Response(429, json={"error": {"message": "Rate limited 429"}})
        return _gemini_ok(
            {"summary": "Recovered on 3rd attempt", "score": 88},
            usage={"promptTokenCount": 50, "candidatesTokenCount": 20, "totalTokenCount": 70},
        )

    gw_a = GeminiGateway(
        api_key="test-key-retry-a",
        transport=httpx.MockTransport(handler_a),
        max_retries=3,
        sleep_func=_noop_sleep,
        audit_service=audit_svc,
    )
    with audit_scope(
        patient_id="pat_retry_04",
        cycle_id="cyc_retry_04",
        stage="weekly_consilium_deputy",
        audit_service=audit_svc,
    ) as ctx_a:
        out_a = await gw_a.generate_structured(
            prompt="Weekly summary",
            response_schema=_SimpleOutput,
            model=GeminiModelRole.FLASH,
        )
        assert out_a.score == 88
        cid_a = ctx_a.last_call_id
        assert cid_a is not None

    rec_a = audit_svc.get_call(cid_a)
    assert rec_a is not None
    assert rec_a.status == "SUCCESS"
    assert rec_a.physical_attempts_count == 3
    assert len(rec_a.attempts) == 3
    assert [a.attempt_number for a in rec_a.attempts] == [1, 2, 3]
    assert [a.http_status for a in rec_a.attempts] == [503, 429, 200]
    assert rec_a.attempts[0].retry_reason is not None
    assert rec_a.attempts[1].retry_reason is not None
    assert rec_a.attempts[2].outcome == "SUCCESS"
    assert rec_a.attempts[2].token_usage is not None

    # Case B: Logical retry chain: 503 -> invalid JSON (VALIDATION_ERROR) -> SUCCESS linked to ONE logical call_id
    seq_b = {"n": 0}

    def handler_b(_req: httpx.Request) -> httpx.Response:
        seq_b["n"] += 1
        if seq_b["n"] == 1:
            return httpx.Response(503, json={"error": {"message": "Temporary 503"}})
        if seq_b["n"] == 2:
            return _gemini_ok("{broken_json_not_valid:::", finish_reason="STOP")
        return _gemini_ok({"summary": "Clean JSON after repair", "score": 99}, finish_reason="STOP")

    gw_b = GeminiGateway(
        api_key="test-key-retry-b",
        transport=httpx.MockTransport(handler_b),
        max_retries=2,
        sleep_func=_noop_sleep,
        audit_service=audit_svc,
    )
    with audit_scope(
        patient_id="pat_retry_04",
        cycle_id="cyc_retry_04",
        stage="primary_consilium_chief",
        audit_service=audit_svc,
    ) as ctx_b:
        with pytest.raises(GeminiValidationError):
            await gw_b.generate_structured(
                prompt="Generate verdict",
                response_schema=_SimpleOutput,
                model=GeminiModelRole.PRO,
            )
        logical_cid = ctx_b.last_call_id
        assert logical_cid is not None

        # Caller performs logical retry appending into the SAME logical_call_id
        repaired = await gw_b.generate_structured(
            prompt="Generate verdict (strict JSON)",
            response_schema=_SimpleOutput,
            model=GeminiModelRole.PRO,
            logical_call_id=logical_cid,
        )
        assert repaired.score == 99

    rec_b = audit_svc.get_call(logical_cid)
    assert rec_b is not None
    assert rec_b.status == "SUCCESS"
    assert rec_b.physical_attempts_count == 3
    assert len(rec_b.attempts) == 3
    assert rec_b.attempts[0].http_status == 503
    assert rec_b.attempts[1].outcome == "JSON_DECODE_ERROR"
    assert rec_b.attempts[1].raw_response_text == "{broken_json_not_valid:::"
    assert rec_b.attempts[2].outcome == "SUCCESS"
    assert rec_b.parsed_json == {"summary": "Clean JSON after repair", "score": 99}

    # Case C: Exhausted timeout -> failed record preserved on disk
    def handler_timeout(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Simulated Gemini read timeout")

    gw_c = GeminiGateway(
        api_key="test-key-timeout",
        transport=httpx.MockTransport(handler_timeout),
        max_retries=2,
        sleep_func=_noop_sleep,
        audit_service=audit_svc,
    )
    with audit_scope(
        patient_id="pat_retry_04",
        cycle_id="cyc_retry_04",
        stage="ecg_vision",
        audit_service=audit_svc,
    ) as ctx_c:
        with pytest.raises(GeminiGatewayError):
            await gw_c.generate_structured(
                prompt="Analyze ECG",
                response_schema=_SimpleOutput,
                model=GeminiModelRole.VISION,
            )
        cid_c = ctx_c.last_call_id
        assert cid_c is not None

    rec_c = audit_svc.get_call(cid_c)
    assert rec_c is not None
    assert rec_c.status == "TIMEOUT"
    assert rec_c.physical_attempts_count == 2
    assert len(rec_c.attempts) == 2
    assert all(a.outcome == "TIMEOUT" for a in rec_c.attempts)


# ==============================================================================
# 5. ZERO PLAINTEXT USAGE TELEMETRY + RECURSIVE SECRET REDACTION
# ==============================================================================


@pytest.mark.anyio
async def test_05_no_plaintext_usage_jsonl_and_secret_redaction(tmp_path: Path):
    audit_svc = _make_audit_service(tmp_path)
    legacy_usage_file = Path(r"C:\aegis_health\backend\data\synthetic_patient_001_gemini_usage.jsonl")
    existed_before = legacy_usage_file.exists()
    mtime_before = legacy_usage_file.stat().st_mtime_ns if existed_before else None
    size_before = legacy_usage_file.stat().st_size if existed_before else None

    leaked_api_key = "AIzaSyD-FAKE_TEST_API_KEY_9876543210123456789"
    leaked_jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJwYXRfMSJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"

    gw = GeminiGateway(
        api_key=leaked_api_key,
        transport=httpx.MockTransport(
            lambda _r: _gemini_ok(
                {"summary": f"Echo Authorization: Bearer topsecret_token_999 and {leaked_api_key}", "score": 1},
                usage={"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15},
            )
        ),
        sleep_func=_noop_sleep,
        audit_service=audit_svc,
    )

    with audit_scope(
        patient_id="pat_sec_05",
        cycle_id="cyc_sec_05",
        stage="athena_chat",
        input_context_summary={"header": f"x-goog-api-key: {leaked_api_key}", "jwt": leaked_jwt},
        audit_service=audit_svc,
    ) as ctx:
        await gw.generate_structured(
            prompt=f"Check x-goog-api-key={leaked_api_key} and Bearer my_secret_bearer_token and {leaked_jwt}",
            response_schema=_SimpleOutput,
            model=GeminiModelRole.FLASH,
        )
        cid = ctx.last_call_id
        assert cid is not None

    # Plaintext usage JSONL MUST NOT be created or modified!
    if existed_before:
        assert legacy_usage_file.stat().st_mtime_ns == mtime_before
        assert legacy_usage_file.stat().st_size == size_before
    else:
        assert not legacy_usage_file.exists()

    # Decrypted audit record MUST have all secrets redacted
    rec = audit_svc.get_call(cid)
    assert rec is not None
    dumped = rec.model_dump_json()
    assert leaked_api_key not in dumped
    assert "my_secret_bearer_token" not in dumped
    assert "topsecret_token_999" not in dumped
    assert leaked_jwt not in dumped
    assert "[REDACTED" in dumped


# ==============================================================================
# 6. CONCURRENT AI CALLS & PARALLEL 8 SPECIALISTS ISOLATION
# ==============================================================================


@pytest.mark.anyio
async def test_06_concurrent_patients_and_parallel_specialists_isolation(tmp_path: Path):
    audit_svc = _make_audit_service(tmp_path)

    async def delayed_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        text = body["contents"][0]["parts"][0]["text"]
        # Out-of-order jitter by hash
        await asyncio.sleep(0.01 * ((sum(ord(c) for c in text) % 5) + 1))
        return _gemini_ok({"summary": f"Handled:{text}", "score": 77})

    gw = GeminiGateway(
        api_key="test-concurrent-key",
        transport=httpx.MockTransport(delayed_handler),
        sleep_func=_noop_sleep,
        audit_service=audit_svc,
    )

    async def run_patient_bundle(patient_id: str, cycle_id: str) -> List[str]:
        systems = ["cvs", "resp", "cns", "msk", "gi", "immune", "endo", "skin"]

        async def run_one(sys_key: str) -> str:
            with audit_scope(
                patient_id=patient_id,
                cycle_id=cycle_id,
                stage=f"organ_specialist_{sys_key}",
                prompt_builder=f"consilium_prompts.build_organ_specialist_prompt:{sys_key}",
                audit_service=audit_svc,
            ) as sc:
                await gw.generate_structured(
                    prompt=f"{patient_id}|{cycle_id}|{sys_key}",
                    response_schema=_SimpleOutput,
                    model=GeminiModelRole.FLASH_LITE,
                )
                assert sc.last_call_id is not None
                return sc.last_call_id

        return list(await asyncio.gather(*(run_one(s) for s in systems)))

    cids_p1, cids_p2 = await asyncio.gather(
        run_patient_bundle("pat_conc_A", "cyc_conc_A"),
        run_patient_bundle("pat_conc_B", "cyc_conc_B"),
    )

    assert len(set(cids_p1 + cids_p2)) == 16  # 16 unique call_ids
    assert audit_svc.list_patients() == ["pat_conc_A", "pat_conc_B"]
    assert "unassigned_patient" not in audit_svc.list_patients()

    for cid in cids_p1:
        r = audit_svc.get_call(cid)
        assert r is not None
        assert r.patient_id == "pat_conc_A"
        assert r.cycle_id == "cyc_conc_A"
        assert "pat_conc_A|cyc_conc_A|" in (r.prompt or "")
        assert "pat_conc_B" not in (r.prompt or "")

    for cid in cids_p2:
        r = audit_svc.get_call(cid)
        assert r is not None
        assert r.patient_id == "pat_conc_B"
        assert r.cycle_id == "cyc_conc_B"
        assert "pat_conc_B|cyc_conc_B|" in (r.prompt or "")
        assert "pat_conc_A" not in (r.prompt or "")


# ==============================================================================
# 7. END-TO-END COVERAGE OF ALL 5 PHASE-1 GAPS + LINK_REPORT BYPASS ELIMINATION
# ==============================================================================


@pytest.mark.anyio
async def test_07_all_five_phase1_gaps_closed_and_journal_link_report_works(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "gaps.db")
    audit_svc = _make_audit_service(tmp_path)
    t0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)

    try:
        with SessionFactory() as db:
            pat_id = "pat_gaps_07"
            cyc_id = "cyc_gaps_07"
            _seed_patient_and_cycle(db, pat_id, cyc_id)
            report_repo = ModelReportRepository(db)

            # Seed minimal Chief Physician strategy & schedule anchor T0 so Weekly Plan, Athena Chat & Daily Journal can run
            strat_rep = report_repo.create_next_version(
                cycle_id=cyc_id,
                model="gemini-2.5-pro",
                report_type="athena_active_strategy",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "active_strategy_text": "Monitor resting HR, sleep regularity, and hydration.",
                    "overall_clinical_summary": "Baseline stable.",
                },
                created_at=t0,
                commit=True,
            )
            report_repo.create_next_version(
                cycle_id=cyc_id,
                model="athena-schedule-engine",
                report_type="athena_schedule_anchor",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={"anchor_timestamp_utc": t0.isoformat(), "event_type": "initial_greeting"},
                created_at=t0,
                commit=True,
            )

            # 1) Athena Weekly Plan (Phase 1 Gap #1)
            plan_payload = {
                "plan_id": "plan_gaps_07_w1",
                "cycle_id": cyc_id,
                "week_number": 1,
                "created_at_utc": t0.isoformat(),
                "summary_for_curator": "Monitor resting HR and hydration across week 1.",
                "goals": [
                    {
                        "goal_id": "goal_1",
                        "title": "Morning HR check",
                        "clinical_rationale": "Track resting pulse",
                        "priority": 1,
                        "known_facts": ["Baseline HR 68 bpm"],
                        "target_clarification": "Ask about morning energy and pulse.",
                        "sufficiency_criteria": "Clear morning symptom report.",
                    }
                ],
            }
            gw_plan = GeminiGateway(
                api_key="test-key-plan",
                transport=httpx.MockTransport(lambda _r: _gemini_ok(plan_payload)),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )
            plan_svc = AthenaWeeklyPlanService(db=db, gateway=gw_plan, now_provider=lambda: t0)
            await plan_svc.create_or_get_weekly_plan(
                cycle_id=cyc_id,
                week_number=1,
            )

            # 2) Athena Daily Journal Assessment + save_daily_journal link_report bypass fix (Phase 1 Gap #2 + Bypass)
            dj_payload = {
                "status": "NORMAL",
                "interpretation": "Day 1 vitals and subjective state stable.",
                "observations": ["normal_hr"],
                "relevant_changes": [],
                "contradictions": [],
                "uncertainties": [],
                "red_flags": False,
            }
            gw_dj = GeminiGateway(
                api_key="test-key-dj",
                transport=httpx.MockTransport(lambda _r: _gemini_ok(dj_payload)),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )
            dj_svc = AthenaDailyJournalService(db=db, gateway=gw_dj, now_provider=lambda: t0 + timedelta(hours=25))
            journal = dj_svc.build_daily_journal(cycle_id=cyc_id, calendar_week=1, calendar_day=1, as_of=t0 + timedelta(hours=25))
            # Persist Layer 1 first, then run Gemini assessment & update
            dj_svc.save_daily_journal(cyc_id, journal, commit=True)
            assessment = await dj_svc.generate_daily_gemini_assessment(cyc_id, journal)
            journal.athena_clinical_assessment = assessment
            saved_dj_row = dj_svc.save_daily_journal(cyc_id, journal, commit=True, update_assessment_only=True)

            # 3) Legacy Lab Vision OCR (Phase 1 Gap #3)
            ocr_payload = {
                "document_metadata": {
                    "sample_date": "2026-11-09",
                    "order_id": "ORD-77",
                },
                "markers": [
                    {
                        "marker_key": "glucose",
                        "original_name": "Glucose",
                        "raw_value": "5.1",
                        "unit": "mmol/L",
                        "reference_range": "3.9-5.9",
                        "sample_date": "2026-11-09",
                        "category_id": "biochemistry",
                    }
                ],
            }
            gw_ocr = GeminiGateway(
                api_key="test-key-ocr",
                transport=httpx.MockTransport(lambda _r: _gemini_ok(ocr_payload)),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )
            sched_svc = LabSchedulingService(db=db, gateway=gw_ocr, now_provider=lambda: t0)
            sample_img = b"\xff\xd8\xff\xe0LEGACY_LAB_JPEG_BYTES_123456"
            doc_rec = sched_svc.save_uploaded_document(
                cycle_id=cyc_id,
                patient_id=pat_id,
                filename="lab_page1.jpg",
                content_bytes=sample_img,
                mime_type="image/jpeg",
            )
            await sched_svc.process_document_ocr(
                cycle_id=cyc_id,
                patient_id=pat_id,
                doc_record=doc_rec,
            )

            # 4) Athena Weekly Wrap-up & Referral Reminder (Phase 1 Gap #4)
            # Seed published weekly overall client report & active referral so both run end-to-end
            report_repo.create_next_version(
                cycle_id=cyc_id,
                model="gemini-2.5-pro",
                report_type="user_weekly_overall",
                privacy_level=PrivacyLevel.CLIENT_FACING,
                content={
                    "title": "Week 1 Summary",
                    "summary": "Stable cardiovascular trend across week 1.",
                    "highlights": ["Resting HR stable at 68 bpm"],
                },
                commit=True,
            )
            from app.schemas.consilium import ProReferralDecision

            weekly_svc = WeeklyConsiliumService(db=db, gateway=gw_plan, now_provider=lambda: t0)
            ref_rep = weekly_svc.save_referral_lifecycle_state(
                cycle_id=cyc_id,
                patient_id=pat_id,
                sprint_id=f"sprint_{cyc_id}_w1",
                sprint_number=1,
                decision=ProReferralDecision(
                    recommended=True,
                    urgency="routine",
                    target_specialties=["Cardiologist"],
                    clinical_reason_for_referral="Evaluate resting HR variability.",
                ),
                commit=True,
            )
            assert ref_rep is not None
            referral_id = str((ref_rep.content or {})["referral_id"])
            gw_wrap = GeminiGateway(
                api_key="test-key-wrap",
                transport=httpx.MockTransport(lambda _r: _gemini_ok({"message": "Weekly summary ready!"})),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )
            chat_svc = AthenaChatService(db=db, gateway=gw_wrap, now_provider=lambda: t0 + timedelta(days=7))
            await chat_svc.send_weekly_wrapup_message(
                cycle_id=cyc_id,
                sprint_number=1,
            )
            # Advance clock past the 168h reminder interval + 144h wrapup-dedup window
            chat_svc_rem = AthenaChatService(db=db, gateway=gw_wrap, now_provider=lambda: t0 + timedelta(days=15))
            rem_resp = await chat_svc_rem.send_referral_followup_reminder(
                cycle_id=cyc_id,
                referral_id=referral_id,
                target_interval=2,
            )
            assert rem_resp is not None

            # 5) ECG Vision with explicit non-recoverable binary limitation
            ecg_payload = {
                "recording_type": "single_lead_smartwatch",
                "recording_quality": "good",
                "lead_name": "Lead I",
                "heart_rate_bpm": 68,
                "rhythm_type": "sinus_rhythm",
                "rhythm_regularity": "regular",
                "pr_interval_ms": 160.0,
                "qrs_duration_ms": 88.0,
                "qt_interval_ms": 390.0,
                "qtc_interval_ms": 412.0,
                "electrical_axis": None,
                "st_segment_findings": "Isoelectric",
                "t_wave_findings": "Upright",
                "limitations": ["Single-lead smartwatch strip cannot determine frontal electrical axis."],
                "uncertainties": [],
                "ecg_summary": "Normal single-lead sinus rhythm at 68 bpm.",
            }
            gw_ecg = GeminiGateway(
                api_key="test-key-ecg",
                transport=httpx.MockTransport(lambda _r: _gemini_ok(ecg_payload)),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )
            ecg_svc = EcgVisionService(db=db, gateway=gw_ecg)
            # Valid JPEG magic header + EOI footer
            ecg_bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00ECG_STRIP_BYTES_999\xff\xd9"
            upload = UploadFile(filename="ecg_strip.jpg", file=io.BytesIO(ecg_bytes))
            await ecg_svc.process_ecg_image(
                cycle_id=cyc_id,
                file=upload,
                record_date_override="2026-11-10",
            )

            # ASSERT: ZERO calls landed in unassigned_patient or unassigned_cycle!
            assert audit_svc.list_patients() == [pat_id]
            assert audit_svc.list_cycles(pat_id) == [cyc_id]

            summaries = audit_svc.list_calls(patient_id=pat_id, cycle_id=cyc_id)
            stages = {s.stage for s in summaries}
            assert "athena_weekly_plan" in stages
            assert "athena_daily_journal" in stages
            assert "legacy_lab_vision_ocr" in stages
            assert "athena_weekly_wrapup" in stages
            assert "athena_referral_reminder" in stages
            assert "preparatory_vision_ecg" in stages

            # Verify Daily Journal link_report bypass is eliminated!
            dj_summaries = [s for s in summaries if s.stage == "athena_daily_journal"]
            assert len(dj_summaries) == 1
            dj_rec = audit_svc.get_call(dj_summaries[0].call_id)
            assert dj_rec is not None
            assert dj_rec.report_id == saved_dj_row.report_id
            assert any(lr.report_id == saved_dj_row.report_id for lr in dj_rec.linked_reports)
            assert dj_rec.prompt_builder == "consilium_prompts.build_athena_daily_assessment_prompt"

            # Verify Weekly Plan linked report & upstream strategy lineage
            wp_summaries = [s for s in summaries if s.stage == "athena_weekly_plan"]
            assert len(wp_summaries) == 1
            wp_rec = audit_svc.get_call(wp_summaries[0].call_id)
            assert wp_rec is not None
            assert wp_rec.report_id is not None
            assert strat_rep.report_id in wp_rec.source_report_ids

            # Verify Legacy Lab OCR has multimodal SHA-256 & original_recoverable=True & linked report
            leg_summaries = [s for s in summaries if s.stage == "legacy_lab_vision_ocr"]
            assert len(leg_summaries) == 1
            leg_rec = audit_svc.get_call(leg_summaries[0].call_id)
            assert leg_rec is not None
            assert len(leg_rec.multimodal_attachments) == 1
            assert leg_rec.multimodal_attachments[0].sha256 == hashlib.sha256(sample_img).hexdigest()
            assert leg_rec.multimodal_attachments[0].original_recoverable is True
            assert leg_rec.report_id is not None

            # Verify Athena Weekly Wrap-up & Referral Reminder linked their persisted chat turn reports (P1-2!)
            wrap_summaries = [s for s in summaries if s.stage == "athena_weekly_wrapup"]
            assert len(wrap_summaries) == 1
            wrap_rec = audit_svc.get_call(wrap_summaries[0].call_id)
            assert wrap_rec is not None
            assert wrap_rec.report_id is not None
            assert any(lr.report_type == "athena_chat_turn" for lr in wrap_rec.linked_reports)

            rem_summaries = [s for s in summaries if s.stage == "athena_referral_reminder"]
            assert len(rem_summaries) == 1
            rem_rec = audit_svc.get_call(rem_summaries[0].call_id)
            assert rem_rec is not None
            assert rem_rec.report_id is not None
            assert any(lr.report_type == "athena_chat_turn" for lr in rem_rec.linked_reports)

            # Verify ECG Vision has multimodal SHA-256 & original_recoverable=False + limitation
            ecg_summaries = [s for s in summaries if s.stage == "preparatory_vision_ecg"]
            assert len(ecg_summaries) == 1
            ecg_rec = audit_svc.get_call(ecg_summaries[0].call_id)
            assert ecg_rec is not None
            assert len(ecg_rec.multimodal_attachments) == 1
            assert ecg_rec.multimodal_attachments[0].sha256 == hashlib.sha256(ecg_bytes).hexdigest()
            assert ecg_rec.multimodal_attachments[0].original_recoverable is False
            assert ecg_rec.multimodal_attachments[0].recovery_limitation is not None
            assert ecg_rec.report_id is not None
    finally:
        engine.dispose()


# ==============================================================================
# 8. ONE-TO-MANY REPORT LINKING (SERVER_ONLY + CLIENT_FACING) & ADMIN AUDIT API
# ==============================================================================


@pytest.mark.anyio
async def test_08_one_to_many_report_lineage_and_admin_audit_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    engine, SessionFactory = _create_isolated_db(tmp_path, "admin_api.db")
    audit_svc = _make_audit_service(tmp_path)

    try:
        with SessionFactory() as db:
            pat_id = "pat_api_08"
            cyc_id = "cyc_api_08"
            _seed_patient_and_cycle(db, pat_id, cyc_id)
            report_repo = ModelReportRepository(db)

            gw = GeminiGateway(
                api_key="test-key-api",
                transport=httpx.MockTransport(
                    lambda _r: _gemini_ok(
                        {"summary": "Dual output", "score": 91},
                        usage={"promptTokenCount": 80, "candidatesTokenCount": 25, "totalTokenCount": 105},
                    )
                ),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )

            with audit_scope(
                patient_id=pat_id,
                cycle_id=cyc_id,
                stage="wellness_daily_dual",
                prompt_builder="consilium_prompts.build_wellness_daily_prompt",
                source_report_ids=["rep_upstream_01"],
                source_call_ids=["call_upstream_01"],
                audit_service=audit_svc,
            ) as sc:
                await gw.generate_structured(
                    prompt="Generate dual wellness",
                    response_schema=_SimpleOutput,
                    model=GeminiModelRole.FLASH,
                )
                cid = sc.last_call_id
                assert cid is not None

                # Persist BOTH server_only AND client_facing reports linked to the SAME call_id
                srv_rep = report_repo.create_next_version(
                    cycle_id=cyc_id,
                    model="gemini-2.5-flash",
                    report_type="wellness_daily_report",
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                    content={"audit_call_id": cid, "clinical_note": "Server clinical detail"},
                    commit=True,
                )
                cli_rep = report_repo.create_next_version(
                    cycle_id=cyc_id,
                    model="gemini-2.5-flash",
                    report_type="user_wellness_daily_report",
                    privacy_level=PrivacyLevel.CLIENT_FACING,
                    content={
                        "title": "Daily Wellness",
                        "summary": "You slept well and your resting pulse was calm.",
                        "highlights": ["Resting HR 64 bpm"],
                    },
                    commit=True,
                )
                srv_rep_id = srv_rep.report_id
                cli_rep_id = cli_rep.report_id

        # Verify one-to-many links directly on AuditRecord
        rec = audit_svc.get_call(cid)
        assert rec is not None
        linked_ids = {lr.report_id for lr in rec.linked_reports}
        assert linked_ids == {srv_rep_id, cli_rep_id}
        linked_privacies = {lr.privacy_level for lr in rec.linked_reports}
        assert linked_privacies == {"server_only", "client_facing"}

        # Verify Admin Audit API returns enriched CallInspectionDetailResponse + access control
        monkeypatch.setattr(settings, "api_secret", "test_admin_master_secret_hr05")

        def _override_db():
            s = SessionFactory()
            try:
                yield s
            finally:
                s.close()

        from app.services.audit_trail_service import get_audit_trail_service

        app.dependency_overrides[get_db] = _override_db
        app.dependency_overrides[get_audit_trail_service] = lambda: audit_svc
        try:
            with TestClient(app) as client:
                # Unauthenticated rejected (401)
                r_unauth = client.get(f"/api/v1/admin/audit/calls/{cid}")
                assert r_unauth.status_code == 401

                # Mobile/invalid JWT rejected (401/403)
                r_jwt = client.get(
                    f"/api/v1/admin/audit/calls/{cid}",
                    headers={"Authorization": "Bearer header.payload.signature"},
                )
                assert r_jwt.status_code in (401, 403)

                # Valid admin secret returns full enriched audit detail + BOTH persisted reports
                r_ok = client.get(
                    f"/api/v1/admin/audit/calls/{cid}",
                    headers={"Authorization": "Bearer test_admin_master_secret_hr05"},
                )
                assert r_ok.status_code == 200
                body = r_ok.json()
                assert body["call"]["call_id"] == cid
                assert body["call"]["prompt_builder"] == "consilium_prompts.build_wellness_daily_prompt"
                assert body["call"]["prompt_sha256"] == rec.prompt_sha256
                assert body["call"]["token_usage"]["total_tokens"] == 105
                assert body["call"]["source_report_ids"] == ["rep_upstream_01"]
                assert body["call"]["source_call_ids"] == ["call_upstream_01"]
                assert len(body["call"]["attempts"]) == 1
                assert len(body["linked_persisted_reports"]) == 2
                returned_rids = {p["report_id"] for p in body["linked_persisted_reports"]}
                assert returned_rids == {srv_rep_id, cli_rep_id}
        finally:
            app.dependency_overrides.clear()
    finally:
        engine.dispose()


# ==============================================================================
# 9. MODE 2 / EMERGENCY NON-BLOCKING DEGRADATION + PARTIAL/DB-ROLLBACK DURABILITY
# ==============================================================================


@pytest.mark.anyio
async def test_09_mode2_emergency_non_blocking_degradation_and_rollback_durability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    # A) Simulate broken audit storage (file path where directory is expected) during Mode 2 emergency
    blocking_file = tmp_path / "unwritable_audit_blocker"
    blocking_file.write_text("blocker", encoding="utf-8")

    # Non-strict runtime mode (production behavior)
    enc = _make_enc_service("k1")
    broken_audit_svc = AuditTrailService(
        storage_dir=blocking_file / "subdir_cannot_exist",
        enabled=True,
        strict_test_mode=False,
        encryption_service=enc,
    )

    gw_emg = GeminiGateway(
        api_key="test-key-emg",
        transport=httpx.MockTransport(lambda _r: _gemini_ok("EMERGENCY: Call 112 immediately.")),
        sleep_func=_noop_sleep,
        audit_service=broken_audit_svc,
    )

    with caplog.at_level("CRITICAL"):
        with audit_scope(
            patient_id="pat_emg_09",
            cycle_id="cyc_emg_09",
            episode_id="ep_sos_09",
            stage="athena_mode2_alert",
            audit_service=broken_audit_svc,
        ) as emg_ctx:
            # Emergency AI response MUST STILL SUCCEED without blocking!
            reply = await gw_emg.generate_raw_text(
                contents=[{"role": "user", "parts": [{"text": "Severe chest pain HR 165"}]}],
                system_instruction="Emergency Athena Mode 2",
                model=GeminiModelRole.FLASH,
                clinical_task=GeminiClinicalTask.ATHENA_MODE2_ALERT,
            )
            assert "112" in reply
            # MUST NOT claim success, MUST mark degraded, MUST log CRITICAL, MUST NOT write plaintext!
            assert broken_audit_svc.last_write_succeeded is False
            assert broken_audit_svc.last_write_error is not None
            assert emg_ctx.audit_degraded is True
            assert emg_ctx.audit_error is not None

    assert any("CRITICAL" in rec.levelname for rec in caplog.records)

    # B) Partial / DB-rollback durability: AI call succeeds, DB persistence fails & rolls back -> audit record STILL preserved!
    engine, SessionFactory = _create_isolated_db(tmp_path, "rollback.db")
    good_audit_svc = _make_audit_service(tmp_path, enc)
    try:
        gw_ok = GeminiGateway(
            api_key="test-key-dur",
            transport=httpx.MockTransport(lambda _r: _gemini_ok({"summary": "Valid AI response", "score": 80})),
            sleep_func=_noop_sleep,
            audit_service=good_audit_svc,
        )
        with audit_scope(
            patient_id="pat_dur_09",
            cycle_id="cyc_dur_09",
            stage="primary_consilium_chief",
            audit_service=good_audit_svc,
        ) as dur_ctx:
            await gw_ok.generate_structured(
                prompt="Run chief verdict",
                response_schema=_SimpleOutput,
                model=GeminiModelRole.PRO,
            )
            saved_cid = dur_ctx.last_call_id
            assert saved_cid is not None
            # Simulate downstream DB failure & rollback
            with SessionFactory() as db:
                db.rollback()

        # Simulate process restart: brand new AuditTrailService instance reads from same storage_dir
        restarted_svc = AuditTrailService(
            storage_dir=good_audit_svc.storage_dir,
            enabled=True,
            encryption_service=enc,
        )
        recovered = restarted_svc.get_call(saved_cid)
        assert recovered is not None
        assert recovered.status == "SUCCESS"
        assert recovered.parsed_json == {"summary": "Valid AI response", "score": 80}
    finally:
        engine.dispose()


# ==============================================================================
# 10. BACKUP / RESTORE & AES-256-GCM KEY ROTATION (k1 -> k2 + k1 RETIREMENT)
# ==============================================================================


@pytest.mark.anyio
async def test_10_audit_backup_restore_and_key_rotation(tmp_path: Path):
    k1_bytes = os.urandom(32)
    k2_bytes = os.urandom(32)
    enc_k1 = EncryptionService(EnvEncryptionKeyProvider(keys={"k1": k1_bytes}, active_kid="k1"))
    audit_dir = tmp_path / "audit_live"
    svc_k1 = AuditTrailService(storage_dir=audit_dir, enabled=True, encryption_service=enc_k1)

    gw = GeminiGateway(
        api_key="test-key-rot",
        transport=httpx.MockTransport(lambda _r: _gemini_ok({"summary": "Protected PHI record", "score": 93})),
        sleep_func=_noop_sleep,
        audit_service=svc_k1,
    )
    with audit_scope(
        patient_id="pat_rot_10",
        cycle_id="cyc_rot_10",
        stage="anamnesis_m1",
        audit_service=svc_k1,
    ) as sc:
        await gw.generate_structured(prompt="M1 intake", response_schema=_SimpleOutput, model=GeminiModelRole.FLASH)
        cid = sc.last_call_id
        assert cid is not None

    state_before = inspect_audit_trail_encryption_state(audit_dir, active_kid="k1")
    assert state_before["encrypted"] == 1
    assert state_before["plaintext"] == 0
    assert state_before["all_on_active_kid"] is True

    # Backup & Restore roundtrip
    backup_dir = tmp_path / "audit_backup"
    archive_path = create_audit_trail_backup(audit_dir, backup_dir)
    assert archive_path.exists()

    restored_dir = tmp_path / "audit_restored"
    restored_count = restore_audit_trail_backup(archive_path, restored_dir)
    assert restored_count == 1

    svc_restored = AuditTrailService(storage_dir=restored_dir, enabled=True, encryption_service=enc_k1)
    rec_restored = svc_restored.get_call(cid)
    assert rec_restored is not None
    assert rec_restored.parsed_json == {"summary": "Protected PHI record", "score": 93}

    # Key rotation: dual-key (k1 + k2 active=k2) -> rekey -> retire k1 -> decrypt with k2-only!
    enc_dual = EncryptionService(
        EnvEncryptionKeyProvider(keys={"k1": k1_bytes, "k2": k2_bytes}, active_kid="k2")
    )
    rekey_stats = rekey_audit_trail_directory(restored_dir, svc=enc_dual)
    assert rekey_stats["rekeyed"] == 1

    state_after = inspect_audit_trail_encryption_state(restored_dir, active_kid="k2")
    assert state_after["encrypted"] == 1
    assert state_after["plaintext"] == 0
    assert state_after["all_on_active_kid"] is True

    # Retire k1 completely -> k2-only service decrypts seamlessly!
    enc_k2_only = EncryptionService(EnvEncryptionKeyProvider(keys={"k2": k2_bytes}, active_kid="k2"))
    svc_k2 = AuditTrailService(storage_dir=restored_dir, enabled=True, encryption_service=enc_k2_only)
    rec_k2 = svc_k2.get_call(cid)
    assert rec_k2 is not None
    assert rec_k2.parsed_json == {"summary": "Protected PHI record", "score": 93}


# ==============================================================================
# 11. BEHAVIORAL EQUIVALENCE (AUDIT ON VS OFF = IDENTICAL OUTPUT & ZERO EXTRA CALLS)
# ==============================================================================


@pytest.mark.anyio
async def test_11_behavioral_equivalence_zero_extra_gemini_calls(tmp_path: Path):
    audit_on = _make_audit_service(tmp_path / "on")
    audit_off = AuditTrailService(storage_dir=tmp_path / "off", enabled=False)

    calls_on = {"count": 0}
    calls_off = {"count": 0}

    def mk_handler(counter: Dict[str, int]):
        def _h(_r: httpx.Request) -> httpx.Response:
            counter["count"] += 1
            return _gemini_ok({"summary": "Deterministic clinical answer", "score": 84})
        return _h

    gw_on = GeminiGateway(
        api_key="test-eq-key",
        transport=httpx.MockTransport(mk_handler(calls_on)),
        sleep_func=_noop_sleep,
        audit_service=audit_on,
    )
    gw_off = GeminiGateway(
        api_key="test-eq-key",
        transport=httpx.MockTransport(mk_handler(calls_off)),
        sleep_func=_noop_sleep,
        audit_service=audit_off,
    )

    with audit_scope(patient_id="pat_eq", cycle_id="cyc_eq", stage="weekly_consilium_chief", audit_service=audit_on):
        res_on = await gw_on.generate_structured(
            prompt="Same prompt",
            response_schema=_SimpleOutput,
            model=GeminiModelRole.PRO,
        )
    with audit_scope(patient_id="pat_eq", cycle_id="cyc_eq", stage="weekly_consilium_chief", audit_service=audit_off):
        res_off = await gw_off.generate_structured(
            prompt="Same prompt",
            response_schema=_SimpleOutput,
            model=GeminiModelRole.PRO,
        )

    assert res_on.model_dump() == res_off.model_dump()
    assert calls_on["count"] == calls_off["count"] == 1
    assert len(audit_on.list_calls(patient_id="pat_eq", cycle_id="cyc_eq")) == 1
    assert len(audit_off.list_calls(patient_id="pat_eq", cycle_id="cyc_eq")) == 0


# ==============================================================================
# 12. FULL END-TO-END PRIMARY CONSILIUM LINEAGE CHAIN (M1/ECG -> 8 SPEC -> DEPUTY -> CHIEF)
# ==============================================================================


@pytest.mark.anyio
async def test_12_full_primary_consilium_lineage_chain_zero_unassigned(tmp_path: Path):
    from tests.test_primary_consilium import (
        _build_consilium_mock_gateway,
        _seed_preparatory_cycle_context,
    )

    engine, SessionFactory = _create_isolated_db(tmp_path, "lineage.db")
    audit_svc = _make_audit_service(tmp_path)

    try:
        with SessionFactory() as db:
            cyc_id = "cyc_lineage_12"
            _seed_preparatory_cycle_context(db, cycle_id=cyc_id)
            cycle = db.get(MedicalCycle, cyc_id)
            assert cycle is not None
            pat_id = cycle.patient_id or "pat_lineage_12"
            if not cycle.patient_id:
                db.add(Patient(patient_id=pat_id, status="active"))
                cycle.patient_id = pat_id
                db.commit()

            recorded_calls: List[Dict[str, Any]] = []
            gw = _build_consilium_mock_gateway(recorded_calls)
            gw.audit_service = audit_svc

            svc = PrimaryConsiliumService(db=db, gateway=gw)
            resp = await svc.run_primary_consilium(cycle_id=cyc_id, report_date="2026-11-12")
            assert resp.cycle_id == cyc_id

        # Zero unassigned patients/cycles; strictly 10 unique calls (8 specialists + 1 deputy + 1 chief)
        assert audit_svc.list_patients() == [pat_id]
        assert audit_svc.list_cycles(pat_id) == [cyc_id]
        summaries = audit_svc.list_calls(patient_id=pat_id, cycle_id=cyc_id)
        assert len(summaries) == 10
        assert len({s.call_id for s in summaries}) == 10

        records = [audit_svc.get_call(s.call_id) for s in summaries]
        assert all(r is not None for r in records)
        spec_recs = [r for r in records if r and r.stage.startswith("primary_consilium_organ_")]
        dep_recs = [r for r in records if r and r.stage == "primary_consilium_deputy"]
        chief_recs = [r for r in records if r and r.stage == "primary_consilium_chief"]

        assert len(spec_recs) == 8
        assert len(dep_recs) == 1
        assert len(chief_recs) == 1

        spec_call_ids = {r.call_id for r in spec_recs if r}
        dep_rec = dep_recs[0]
        chief_rec = chief_recs[0]
        assert dep_rec is not None and chief_rec is not None

        # Specialists reference upstream preparatory reports (M1 / Labs / ECG)
        for sr in spec_recs:
            assert sr is not None
            assert len(sr.source_report_ids) >= 1
            assert sr.prompt_builder is not None
            assert sr.prompt_sha256 and len(sr.prompt_sha256) == 64
            assert sr.report_id is not None

        # Deputy references all 8 specialist call_ids
        assert set(dep_rec.source_call_ids) >= spec_call_ids
        assert dep_rec.report_id is not None

        # Chief references all 8 specialist call_ids + Deputy call_id, and links server_only + client_facing reports!
        assert set(chief_rec.source_call_ids) >= (spec_call_ids | {dep_rec.call_id})
        linked_privacies = {lr.privacy_level for lr in chief_rec.linked_reports}
        assert "server_only" in linked_privacies
        assert "client_facing" in linked_privacies
        assert len(chief_rec.linked_reports) >= 9  # chief internal + overall + 8 client system reports
    finally:
        engine.dispose()


# ==============================================================================
# 13-16. CARBON HIGH ADVERSARIAL REMEDIATION REGRESSION TESTS (P1-1..P1-4, P2-2)
# ==============================================================================


@pytest.mark.anyio
async def test_13_carbon_p1_1_ondemand_lab_revision_exact_report_lineage(tmp_path: Path):
    from tests.test_lab_revision_consilium import (
        _build_lab_revision_mock_gateway,
        _seed_primary_consilium,
    )
    from app.schemas.consilium import LabEventType, LabMarkerMutationItem

    engine, SessionFactory = _create_isolated_db(tmp_path, "od_lab_rev.db")
    audit_svc = _make_audit_service(tmp_path)

    try:
        with SessionFactory() as db:
            cyc_id = "cyc_od_rev_13"
            await _seed_primary_consilium(db, cycle_id=cyc_id)
            cycle = db.get(MedicalCycle, cyc_id)
            assert cycle is not None
            pat_id = cycle.patient_id or "pat_od_rev_13"
            if not cycle.patient_id:
                db.add(Patient(patient_id=pat_id, status="active"))
                cycle.patient_id = pat_id
                db.commit()

            recorded_calls: List[Dict[str, Any]] = []
            gw = _build_lab_revision_mock_gateway(recorded_calls)
            gw.audit_service = audit_svc

            svc = LabRevisionConsiliumService(db=db, gateway=gw)
            svc.upsert_laboratory_markers(
                cycle_id=cyc_id,
                mutations=[
                    LabMarkerMutationItem(
                        marker_key="ferritin",
                        display_name="Ferritin",
                        event_type=LabEventType.NEW_STUDY,
                        value="22",
                        unit="ng/mL",
                        sample_date="2026-11-12",
                    )
                ],
                commit=True,
            )
            await svc.run_lab_revision_consilium(cycle_id=cyc_id, report_date="2026-11-12")

        summaries = audit_svc.list_calls(patient_id=pat_id, cycle_id=cyc_id)
        assert len(summaries) == 10
        recs = [audit_svc.get_call(s.call_id) for s in summaries]
        spec_recs = [r for r in recs if r and r.stage.startswith("lab_revision_organ_")]
        dep_recs = [r for r in recs if r and r.stage == "lab_revision_deputy"]
        chief_recs = [r for r in recs if r and r.stage == "lab_revision_chief"]
        assert len(spec_recs) == 8
        assert len(dep_recs) == 1
        assert len(chief_recs) == 1

        # Each specialist MUST link to its own organ report (never empty!)
        for sr in spec_recs:
            assert sr is not None
            assert sr.report_id is not None
            assert len(sr.linked_reports) == 1

        # Deputy MUST link to deputy_chief_physician_internal
        dep = dep_recs[0]
        assert dep is not None
        assert dep.report_id is not None
        assert any(lr.report_type == "deputy_chief_physician_internal" for lr in dep.linked_reports)

        # Chief MUST link to chief_physician_internal + client_facing reports, and NEVER laboratory_diff_audit!
        chief = chief_recs[0]
        assert chief is not None
        chief_rtypes = {lr.report_type for lr in chief.linked_reports}
        assert "chief_physician_internal" in chief_rtypes
        assert "user_overall_report" in chief_rtypes
        assert "laboratory_diff_audit" not in chief_rtypes
        assert "deputy_chief_physician_internal" not in chief_rtypes
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_14_carbon_p1_2_athena_chat_turn_links_clinical_log_and_chat_turn(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "athena_link.db")
    audit_svc = _make_audit_service(tmp_path)
    t0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)

    try:
        with SessionFactory() as db:
            pat_id = "pat_chat_14"
            cyc_id = "cyc_chat_14"
            _seed_patient_and_cycle(db, pat_id, cyc_id)
            report_repo = ModelReportRepository(db)
            report_repo.create_next_version(
                cycle_id=cyc_id,
                model="gemini-2.5-pro",
                report_type="athena_active_strategy",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "active_strategy_text": "Track resting HR and sleep.",
                    "clinical_background_text": "Stable baseline background.",
                    "deputy_synthesis_text": "Deputy baseline synthesis.",
                },
                created_at=t0,
                commit=True,
            )

            reply_text = (
                "Hello! I am Athena, your health companion.\n"
                "[CLINICAL_REPORT]\n"
                '{"status":"NORMAL","symptoms_mentioned":[],"red_flags":false,"summary_for_master":"Greeting ok"}\n'
                "[/CLINICAL_REPORT]"
            )
            gw = GeminiGateway(
                api_key="test-key-chat14",
                transport=httpx.MockTransport(lambda _r: _gemini_ok(reply_text)),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )
            chat_svc = AthenaChatService(db=db, gateway=gw, now_provider=lambda: t0)
            await chat_svc.handle_turn(
                patient_id=pat_id,
                cycle_id=cyc_id,
                request=AthenaChatRequest(
                    message="Start accompaniment",
                    event_type="initial_greeting",
                    idempotency_key="idem_greet_14",
                ),
            )

        summaries = audit_svc.list_calls(patient_id=pat_id, cycle_id=cyc_id)
        assert len(summaries) == 1
        rec = audit_svc.get_call(summaries[0].call_id)
        assert rec is not None
        linked_types = {lr.report_type for lr in rec.linked_reports}
        assert "athena_clinical_log" in linked_types
        assert "athena_chat_turn" in linked_types
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_15_carbon_p1_3_no_stale_execution_trace_on_pre_try_error(tmp_path: Path):
    audit_svc = _make_audit_service(tmp_path)
    img_bytes = b"\xff\xd8\xff\xe0CALL_ONE_IMAGE_BYTES"
    gw = GeminiGateway(
        api_key="test-key-stale",
        transport=httpx.MockTransport(
            lambda _r: _gemini_ok(
                {"summary": "Call 1 succeeded", "score": 99},
                usage={"promptTokenCount": 77, "candidatesTokenCount": 11, "totalTokenCount": 88},
            )
        ),
        sleep_func=_noop_sleep,
        audit_service=audit_svc,
    )

    # Call 1 succeeds with usage + multimodal attachment -> populates _CTX_LAST_EXECUTION_TRACE
    with audit_scope(patient_id="pat_stale_15", cycle_id="cyc_stale_15", stage="call_one", audit_service=audit_svc):
        await gw.generate_structured(
            prompt="Call 1 prompt",
            response_schema=_SimpleOutput,
            model=GeminiModelRole.VISION,
            inline_images=[{"mime_type": "image/jpeg", "data_base64": base64.b64encode(img_bytes).decode("ascii")}],
        )

    # Call 2 fails BEFORE try-block (empty prompt validation error)
    with audit_scope(patient_id="pat_stale_15", cycle_id="cyc_stale_15", stage="call_two_fail", audit_service=audit_svc) as ctx2:
        with pytest.raises(GeminiValidationError):
            await gw.generate_structured(
                prompt="   ",
                response_schema=_SimpleOutput,
                model=GeminiModelRole.FLASH,
            )
        cid2 = ctx2.last_call_id
        assert cid2 is not None

    rec2 = audit_svc.get_call(cid2)
    assert rec2 is not None
    assert rec2.token_usage is None
    assert rec2.multimodal_attachments == []
    assert rec2.attempts == []
    assert rec2.raw_response_text == ""


def test_16_carbon_p1_4_call_lock_eviction_preserves_held_locks():
    from app.services.audit_trail_service import _CALL_LOCKS, _CALL_LOCKS_GUARD, _get_call_lock

    held_id = "call_held_lock_p1_4"
    held_lock = _get_call_lock(held_id)
    assert held_lock.acquire(blocking=False)
    try:
        with _CALL_LOCKS_GUARD:
            for i in range(8200):
                _CALL_LOCKS[f"call_dummy_evict_{i}"] = threading.Lock()
        # Trigger eviction
        _get_call_lock("call_trigger_evict_p1_4")
        # Held lock MUST NOT have been evicted and MUST be the exact same Lock object
        assert _get_call_lock(held_id) is held_lock
    finally:
        held_lock.release()
        with _CALL_LOCKS_GUARD:
            for k in list(_CALL_LOCKS.keys()):
                if k.startswith("call_dummy_evict_") or k in (held_id, "call_trigger_evict_p1_4"):
                    _CALL_LOCKS.pop(k, None)


@pytest.mark.anyio
async def test_17_carbon_p2_2_daily_journal_reused_instance_never_leaks_day1_call_id(tmp_path: Path):
    engine, SessionFactory = _create_isolated_db(tmp_path, "dj_reuse.db")
    audit_svc = _make_audit_service(tmp_path)
    t0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)

    try:
        with SessionFactory() as db:
            pat_id = "pat_dj_17"
            cyc_id = "cyc_dj_17"
            _seed_patient_and_cycle(db, pat_id, cyc_id)
            report_repo = ModelReportRepository(db)
            report_repo.create_next_version(
                cycle_id=cyc_id,
                model="athena-schedule-engine",
                report_type="athena_schedule_anchor",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={"anchor_timestamp_utc": t0.isoformat(), "event_type": "initial_greeting"},
                created_at=t0,
                commit=True,
            )

            dj_payload = {
                "status": "NORMAL",
                "interpretation": "Day 1 stable.",
                "observations": [],
                "relevant_changes": [],
                "contradictions": [],
                "uncertainties": [],
                "red_flags": False,
            }
            gw = GeminiGateway(
                api_key="test-key-dj17",
                transport=httpx.MockTransport(lambda _r: _gemini_ok(dj_payload)),
                sleep_func=_noop_sleep,
                audit_service=audit_svc,
            )
            dj_svc = AthenaDailyJournalService(db=db, gateway=gw, now_provider=lambda: t0 + timedelta(hours=50))

            # Day 1 with AI assessment
            j1 = dj_svc.build_daily_journal(cyc_id, 1, 1, as_of=t0 + timedelta(hours=25))
            dj_svc.save_daily_journal(cyc_id, j1, commit=True)
            j1.athena_clinical_assessment = await dj_svc.generate_daily_gemini_assessment(cyc_id, j1)
            row1 = dj_svc.save_daily_journal(cyc_id, j1, commit=True, update_assessment_only=True)
            row1_id = row1.report_id

            # Day 2 saved on SAME dj_svc instance WITHOUT an AI assessment (is_available=False)
            j2 = dj_svc.build_daily_journal(cyc_id, 1, 2, as_of=t0 + timedelta(hours=50))
            row2 = dj_svc.save_daily_journal(cyc_id, j2, commit=True)
            row2_id = row2.report_id

        summaries = audit_svc.list_calls(patient_id=pat_id, cycle_id=cyc_id)
        assert len(summaries) == 1
        rec1 = audit_svc.get_call(summaries[0].call_id)
        assert rec1 is not None
        linked_rids = {lr.report_id for lr in rec1.linked_reports}
        assert row1_id in linked_rids
        assert row2_id not in linked_rids
    finally:
        engine.dispose()
