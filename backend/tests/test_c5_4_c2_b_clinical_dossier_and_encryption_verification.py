"""
AEGIS — C5.4-C2-B: Human-Readable Clinical Dossier, AI Admin Inspector & Encryption Verification Tests.

Covers all 12 mandatory verification scenarios of C5.4-C2-B + the Mandatory Encryption & Authorized Decryption Supplement:
1. Administrative access (ServiceAdminSession + localhost) and strict rejection of client DeviceSession tokens (403).
2. Strict isolation between different patients and medical cycles (404 on cross-patient/cross-cycle access).
3. Correctness of all 8 canonical Dossier sections (A through H) and separation of facts, hypotheses, and conclusions.
4. Accurate grouping of Primary Consilium, Neo Consilium, Background 10-Model Lab Revision, and Weekly Consiliums.
5. Viewing Neon drafts and Argon review/corrections with truthful authorship provenance and historical version switching.
6. Athena Hierarchy ("Матрёшка") navigation across weeks and 5 canonical subsections.
7. Display of Day 1..Day 7 daily journals inside Week N.
8. Zero duplication of Emergency episodes (including cross-week episodes).
9. Handling of missing and legacy historical metadata ('not_established' without guessing; T0+timestamp week inference vs 'undetermined_legacy').
10. Strictly READ-ONLY behavior: zero database mutations or new rows during dossier/report inspection.
11. Scalable handling of large histories via on-demand report loading and chat pagination.
12. Preservation of SERVER_ONLY boundaries and full AES-256-GCM encryption + authorized dual-factor decryption verification.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Dict, List

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import settings
from app.database import get_db
from app.main import app
from app.models.anamnesis_draft import AnamnesisDraft
from app.models.audit_review import ClinicalAIAuditReview
from app.models.base import Base
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.patient import Patient
from app.models.weekly_sprint import WeeklySprint
from app.repositories.report_repository import ModelReportRepository
from app.routers.admin_audit import get_audit_trail_service
from app.schemas.consilium import SYSTEM_KEYS, AegisAgentRole
from app.schemas.privacy import PrivacyLevel
from app.security.auth import (
    DeviceSession,
    ServiceAdminSession,
    require_device_session,
    require_service_admin_session,
    verify_client_token,
)
from app.security.encryption import (
    EncryptionConfigurationError,
    EncryptionDecryptionError,
    EncryptionFormatError,
    is_encrypted_envelope,
)
from app.security.orm_encryption import (
    register_orm_encryption,
    reset_encryption_service_cache,
)
from app.security.tokens import (
    SCOPE_CHAT_READ,
    SCOPE_CHAT_WRITE,
    SCOPE_CYCLE_READ,
    SCOPE_REPORTS_READ,
)
from app.services.audit_trail_service import AuditRecord, AuditTrailService
from app.services.weekly_consilium_service import WeeklyConsiliumService


def _create_isolated_db(db_path: Path):
    register_orm_encryption()
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_pragma(dbapi_connection, _):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    SessionFactory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, SessionFactory


def _make_device_session(patient_id: str) -> DeviceSession:
    scopes = frozenset({SCOPE_CHAT_READ, SCOPE_CHAT_WRITE, SCOPE_CYCLE_READ, SCOPE_REPORTS_READ})
    now = datetime.now(timezone.utc)
    return DeviceSession(
        patient_id=patient_id,
        device_id=f"dev_{patient_id}",
        family_id=f"fam_{patient_id}",
        jti=f"jti_{patient_id}",
        scope=" ".join(sorted(scopes)),
        scopes=scopes,
        issued_at=now,
        expires_at=now + timedelta(hours=1),
    )


def _seed_comprehensive_clinical_cycle(
    db: Session,
    audit_svc: AuditTrailService,
    *,
    patient_id: str = "pat_dossier_01",
    cycle_id: str = "cyc_dossier_01",
    t0: datetime = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc),
) -> Dict[str, str]:
    if db.get(Patient, patient_id) is None:
        db.add(Patient(patient_id=patient_id, status="active"))
        db.flush()
    if db.get(MedicalCycle, cycle_id) is None:
        db.add(
            MedicalCycle(
                cycle_id=cycle_id,
                patient_id=patient_id,
                status="active",
                started_at=t0,
            )
        )
        db.flush()

    for w_num in (1, 2):
        sid = f"sprint_{cycle_id}_w{w_num}"
        if db.get(WeeklySprint, sid) is None:
            db.add(
                WeeklySprint(
                    sprint_id=sid,
                    cycle_id=cycle_id,
                    sprint_number=w_num,
                    status="completed" if w_num == 1 else "active",
                )
            )
    db.commit()

    repo = ModelReportRepository(db)
    weekly_svc = WeeklyConsiliumService(db=db)
    weekly_svc.record_schedule_anchor(cycle_id=cycle_id, anchor_dt=t0, source="initial_greeting_turn")

    # 1. Section A: Questionnaire, M1, Lab Ledger, ECG, Measurements
    repo.create_next_version(
        cycle_id=cycle_id,
        model="aegis-intake",
        report_type="raw_user_anamnesis",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={"raw_answers": {"age": 41, "complaints": "Утомляемость и вечерняя тахикардия"}},
    )
    m1_rep = repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="preparatory_anamnesis_m1",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "agent_role": AegisAgentRole.ANAMNESIS_M1.value,
            "clinical_task": "anamnesis_m1",
            "author_model": "gemini-4-hydrogen",
            "audit_call_id": "call_m1_01",
            "user_view": {"summary": "Пациент 41г, жалобы на вечернюю тахикардию и дефицит сна."},
            "system_logic": {
                k: {
                    "data": f"Извлечённые факты M1 для {k}",
                    "internal_comment": f"Внутренний комментарий M1 для {k}",
                }
                for k in ("cvs", "respiratory", "nervous", "musculoskeletal", "gi_tract", "immune", "endocrine", "kidneys")
            },
            "training_sandbox": {
                "raw_diagnostic_hypothesis": "Предварительная гипотеза вегетативной дисрегуляции",
                "error_probability": "LOW",
                "data_gap_analysis": "Требуется 7-дневный мониторинг ЧСС и ферритина",
            },
        },
    )
    audit_svc.record_call(
        AuditRecord(
            call_id="call_m1_01",
            patient_id=patient_id,
            cycle_id=cycle_id,
            stage="preparatory_anamnesis_m1",
            model_role="flash",
            model_name="gemini-4-hydrogen",
            clinical_task="anamnesis_m1",
            thinking_level="low",
            raw_response_text='{"ok": true}',
            parsed_json={"ok": True},
            status="SUCCESS",
            latency_ms=420.5,
            created_at_utc=t0.isoformat(),
            report_id=m1_rep.report_id,
        )
    )

    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="laboratory_ledger",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "ledger_version": 1,
            "clinical_task": "lab_reconciler",
            "author_model": "gemini-4-hydrogen",
            "active_markers": {
                "ferritin": {"display_name": "Ferritin", "value": 18.4, "unit": "ng/mL", "reference_range": "30-300"}
            },
            "observations_history": [{"observation_id": "obs_fer_1", "marker_key": "ferritin", "value": 18.4}],
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-hydrogen",
        report_type="preparatory_vision_ecg",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "clinical_task": "ecg_vision",
            "author_model": "gemini-4-hydrogen",
            "rhythm": "Синусовый ритм",
            "heart_rate_bpm": 76,
            "clinical_impression": "ЭКГ без острых ишемических изменений.",
        },
    )
    db.add(
        HealthMeasurement(
            record_uuid=f"meas_{cycle_id}_1",
            cycle_id=cycle_id,
            pulse=74,
            systolic=122,
            diastolic=78,
            spo2=98,
            source="wearable",
            phase="resting",
            note="Утренний замер",
            raw_metadata={"sleep_hours": 7.5},
            measured_at=t0 + timedelta(hours=1),
        )
    )
    db.commit()

    # 2. Section B: Primary Consilium (8 Organ Specialists, Neon Deputy, Argon Chief, User Reports with v1 -> v2)
    for sys_key in SYSTEM_KEYS:
        role = AegisAgentRole.for_system_key(sys_key)
        repo.create_next_version(
            cycle_id=cycle_id,
            model="gemini-3.5-flash-lite",
            report_type=role.value,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "agent_role": role.value,
                "system_key": sys_key,
                "clinical_task": "organ_specialist",
                "author_model": "gemini-3.5-flash-lite",
                "system_view": {"isolated_labs": {"ferritin": 18.4}},
                "system_logic": {"system_general_shelf": f"Заключение специалиста {sys_key}"},
                "training_sandbox": {"system_training_shelf": f"Гипотеза специалиста {sys_key}"},
            },
        )
        was_corr = (sys_key == "cvs")
        final_mdl = "gemini-4-argon" if was_corr else "gemini-4-neon"
        repo.create_next_version(
            cycle_id=cycle_id,
            model=final_mdl,
            report_type=f"system_user_report_{sys_key}",
            privacy_level=PrivacyLevel.CLIENT_FACING,
            content={
                "title": f"{sys_key.upper()} Report",
                "summary": f"Версия 1 отчёта для {sys_key}",
                "report_date": "2026-11-01",
                "system_key": sys_key,
                "has_changes": True,
                "entries": [{"date": "2026-11-01", "summary": f"Версия 1 отчёта для {sys_key}", "has_changes": True}],
                "metrics": {
                    "consilium_stage": "primary",
                    "author_model": "gemini-4-neon",
                    "reviewed_by_model": "gemini-4-argon",
                    "was_corrected_by_chief": was_corr,
                    "final_author_model": final_mdl,
                },
            },
        )

    # Create v2 of system_user_report_cvs to test version switching (v1 vs v2)
    cvs_v2 = repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="system_user_report_cvs",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "CVS Report v2",
            "summary": "Версия 2 (обновлённая Argon) отчёта для cvs",
            "report_date": "2026-11-02",
            "system_key": "cvs",
            "has_changes": True,
            "entries": [{"date": "2026-11-02", "summary": "Версия 2 отчёта для cvs", "has_changes": True}],
            "metrics": {
                "consilium_stage": "primary",
                "author_model": "gemini-4-neon",
                "reviewed_by_model": "gemini-4-argon",
                "was_corrected_by_chief": True,
                "final_author_model": "gemini-4-argon",
            },
        },
    )

    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-neon",
        report_type="deputy_chief_physician_internal",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "agent_role": AegisAgentRole.DEPUTY_CHIEF_PHYSICIAN.value,
            "consilium_stage": "primary",
            "clinical_task": "primary_deputy",
            "author_model": "gemini-4-neon",
            "flash_general_shelf": "Синтез Заместителя Главврача (Neon)",
            "flash_training_shelf": "Дифференциальные гипотезы Neon",
            "draft_user_system_reports": {k: f"Черновик Neon для {k}" for k in SYSTEM_KEYS},
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="chief_physician_internal",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
            "consilium_stage": "primary",
            "clinical_task": "primary_chief",
            "author_model": "gemini-4-argon",
            "reviewed_deputy_model": "gemini-4-neon",
            "pro_general_shelf": "Стратегия Главврача (Argon): контроль сна и вечернего пульса",
            "pro_training_shelf": "Разбор рисков Главврачом Argon",
            "vitals_thresholds": {
                "min_pessimum_bpm": 45,
                "max_pessimum_bpm": 115,
                "max_spike_delta_bpm": 25,
                "clinical_rationale": "Пороги для Mode 2",
            },
            "flash_quality_review": {
                "approved_for_publication": True,
                "rejection_reason": None,
                "corrected_user_system_reports": {
                    "cardiovascular": "Скорректированный Argon текст для cardiovascular"
                },
            },
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Итоговый отчёт Первичного Консилиума",
            "summary": "Общее заключение Главврача Argon для пациента.",
            "report_date": "2026-11-01",
            "highlights": ["Контроль сна", "Мониторинг пульса"],
        },
    )

    # Background 10-Model Lab Revision
    repo.create_next_version(
        cycle_id=cycle_id,
        model="gemini-4-argon",
        report_type="background_lab_revision_report",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "evaluated_ledger_version": 1,
            "baseline_ledger_version": 0,
            "consilium_stage": "lab_revision",
            "deputy_model": "gemini-4-neon",
            "chief_model": "gemini-4-argon",
            "deputy_analysis": {"synthesis": "Синтез Neon по ферритину 18.4"},
            "pro_decision": {"summary": "Решение Argon по коррекции дефицита железа"},
        },
    )

    # Weekly Consilium Week 1
    w1_sid = f"sprint_{cycle_id}_w1"
    repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=w1_sid,
        model="gemini-4-neon",
        report_type="weekly_deputy_internal",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "consilium_stage": "weekly_consilium",
            "clinical_task": "weekly_deputy",
            "author_model": "gemini-4-neon",
            "sprint_id": w1_sid,
            "sprint_number": 1,
            "weekly_deputy_analysis": "Синтез недели 1 от Neon",
            "draft_user_system_reports": {k: {"summary": f"W1 Neon draft {k}", "has_changes": True} for k in SYSTEM_KEYS},
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=w1_sid,
        model="gemini-4-argon",
        report_type="weekly_chief_physician_internal",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "consilium_stage": "weekly_consilium",
            "clinical_task": "weekly_chief",
            "author_model": "gemini-4-argon",
            "reviewed_deputy_model": "gemini-4-neon",
            "sprint_id": w1_sid,
            "sprint_number": 1,
            "updated_weekly_strategy": "Обновлённая стратегия недели 1 от Argon",
            "strategy_status": "updated",
            "flash_quality_review": {
                "approved_for_publication": True,
                "rejection_reason": None,
                "corrected_user_system_reports": {},
            },
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=w1_sid,
        model="gemini-4-argon",
        report_type="weekly_user_overall_report",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "Итоги Недели 1",
            "summary": "Клиентский отчёт за Неделю 1.",
            "report_date": "2026-11-08",
            "highlights": ["Стабилизация режима сна"],
            "metrics": {"sprint_number": 1, "author_model": "gemini-4-argon"},
        },
    )

    # 3. Section C: Athena Weekly Plan, Routine Question & Goal Progression Log
    repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=w1_sid,
        model="gemini-4-hydrogen",
        report_type="athena_weekly_plan",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "plan_id": f"plan_{cycle_id}_w1",
            "cycle_id": cycle_id,
            "week_number": 1,
            "clinical_task": "athena_weekly_plan",
            "author_model": "gemini-4-hydrogen",
            "created_at_utc": t0.isoformat(),
            "summary_for_curator": "План наблюдения на неделю 1",
            "goals": [
                {
                    "goal_id": "goal_sleep_w1",
                    "title": "Гигиена сна",
                    "category": "sleep_recovery",
                    "priority": 1,
                    "rationale": "Оценка качества ночного восстановления",
                    "target_days": [1, 2, 3],
                    "sample_questions": ["Во сколько вы легли спать?"],
                    "sufficiency_criteria": "Указано время отхода ко сну и длительность сна",
                    "status": "completed",
                    "questions_asked_count": 1,
                }
            ],
        },
    )
    repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=w1_sid,
        model="gemini-4-hydrogen",
        report_type="athena_plan_execution_log",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "log_id": "plog_w1_1",
            "cycle_id": cycle_id,
            "sprint_number": 1,
            "sprint_day": 1,
            "goal_id": "goal_sleep_w1",
            "goal_title": "Гигиена сна",
            "goal_status": "completed",
            "questions_asked_count": 1,
            "transition_reason": "Пациент сообщил точное время сна (7.5 часов).",
            "unresolved_points": [],
            "next_action": "conclude_day",
            "timestamp_utc": (t0 + timedelta(hours=2)).isoformat(),
            "question_id": "rq_w1_d1",
            "user_message_id": "msg_u_w1_1",
            "curator_message_id": "msg_c_w1_1",
            "chat_id": f"chat_{cycle_id}_w1",
        },
    )

    # 4. Section D: Athena Conversations & Clinical Log
    clog_rep = weekly_svc.save_athena_clinical_log(
        cycle_id=cycle_id,
        sprint_id=w1_sid,
        log_entry={
            "timestamp": (t0 + timedelta(hours=2)).isoformat(),
            "status": "NORMAL",
            "symptoms_mentioned": [],
            "subjective_wellbeing_score": 8,
            "adherence_to_plan": "HIGH",
            "red_flags": False,
            "summary_for_master": "Пациент спал 7.5 часов, самочувствие хорошее.",
        },
        user_message_id="msg_u_w1_1",
        curator_message_id="msg_c_w1_1",
        chat_id=f"chat_{cycle_id}_w1",
        chat_type="weekly",
        week_number=1,
        calendar_day=1,
        goal_id="goal_sleep_w1",
        question_id="rq_w1_d1",
    )
    weekly_svc.save_athena_chat_message(
        cycle_id=cycle_id,
        sender="user",
        text="Лёг в 23:00, спал 7.5 часов.",
        sprint_id=w1_sid,
        timestamp=(t0 + timedelta(hours=2)).isoformat(),
        message_id="msg_u_w1_1",
        chat_id=f"chat_{cycle_id}_w1",
        chat_type="weekly",
        week_number=1,
        calendar_day=1,
        goal_id="goal_sleep_w1",
        question_id="rq_w1_d1",
        clinical_log_report_id=clog_rep.report_id,
    )
    weekly_svc.save_athena_chat_message(
        cycle_id=cycle_id,
        sender="curator",
        text="Отлично, режим сна соблюдён.",
        sprint_id=w1_sid,
        timestamp=(t0 + timedelta(hours=2, minutes=1)).isoformat(),
        message_id="msg_c_w1_1",
        chat_id=f"chat_{cycle_id}_w1",
        chat_type="weekly",
        week_number=1,
        calendar_day=1,
        goal_id="goal_sleep_w1",
        question_id="rq_w1_d1",
        clinical_log_report_id=clog_rep.report_id,
    )

    # 5. Section E: Cross-Week Emergency Episode (started Week 1 Day 7, touched Weeks [1, 2])
    repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=w1_sid,
        model="gemini-4-hydrogen",
        report_type="athena_mode2_episode",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "episode_id": "ep_cross_w1_w2",
            "cycle_id": cycle_id,
            "patient_id": patient_id,
            "sprint_id": w1_sid,
            "status": "closed",
            "trigger_kind": "biometric_mode2",
            "emergency_chat_id": f"chat_{cycle_id}_emg_ep_cross_w1_w2",
            "calendar_week": 1,
            "calendar_day": 7,
            "touched_weeks": [1, 2],
            "started_at_utc": (t0 + timedelta(hours=167, minutes=50)).isoformat(),
            "closed_at_utc": (t0 + timedelta(hours=168, minutes=15)).isoformat(),
            "baseline_pulse": 72,
            "trigger_pulse": 128,
            "min_pulse": 74,
            "max_pulse": 130,
            "latest_pulse": 76,
            "trigger_source": "wearable",
            "trigger_reason": "Подъём ЧСС до 128 уд/мин на границе Недели 1 и Недели 2",
        },
    )

    # 6. Section F & G: All 7 Daily Journals (Day 1..Day 7) & Wellness Reports + Referral Document
    for day_idx in range(1, 8):
        w_rep = repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=w1_sid,
            model="gemini-4-hydrogen",
            report_type="wellness_daily_report",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "report_id": f"rep_well_w1_d{day_idx}",
                "cycle_id": cycle_id,
                "patient_id": patient_id,
                "sprint_id": w1_sid,
                "calendar_week": 1,
                "calendar_day": day_idx,
                "status": "ready",
                "trigger": "wake_up",
                "window": {
                    "start_utc": (t0 + timedelta(days=day_idx - 1)).isoformat(),
                    "end_utc": (t0 + timedelta(days=day_idx)).isoformat(),
                    "user_timezone": "UTC",
                    "calendar_week": 1,
                    "calendar_day": day_idx,
                },
                "factual_summary": {
                    "total_measurements": 4,
                    "questionable_datapoints_count": 0,
                },
                "interpretation": {
                    "observed_trends": [f"День {day_idx}: стабильный пульс покоя"],
                    "limitations_and_gaps": [],
                    "questionable_measurements": [],
                    "episode_evaluations": [],
                    "summary_for_athena": f"Сводка Wellness за Неделю 1 День {day_idx}",
                },
                "summary": f"Сводка Wellness за Неделю 1 День {day_idx}",
                "created_at_utc": (t0 + timedelta(days=day_idx)).isoformat(),
            },
        )
        repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=w1_sid,
            model="gemini-4-hydrogen",
            report_type="athena_daily_journal",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "journal_id": f"dj_{cycle_id}_w1_d{day_idx}",
                "cycle_id": cycle_id,
                "patient_id": patient_id,
                "calendar_week": 1,
                "calendar_day": day_idx,
                "window_start_utc": (t0 + timedelta(days=day_idx - 1)).isoformat(),
                "window_end_utc": (t0 + timedelta(days=day_idx)).isoformat(),
                "closure_timestamp_utc": (t0 + timedelta(days=day_idx, minutes=5)).isoformat(),
                "section_a_patient_reported_evidence": {
                    "routine_question": {"question_id": f"rq_w1_d{day_idx}", "was_answered": True},
                    "patient_answers": [],
                    "out_of_turn_messages": [],
                    "has_patient_interaction": True,
                },
                "section_b_biometrics_and_wellness": {
                    "wellness_report_reference": {
                        "report_id": w_rep.report_id,
                        "report_type": "wellness_daily_report",
                        "version": 1,
                        "is_available": True,
                    }
                },
                "section_c_exceptional_events": [],
                "athena_clinical_assessment": {
                    "is_available": True,
                    "status": "NORMAL",
                    "interpretation": f"Клинический итог Дня {day_idx}: динамика стабильная.",
                    "observations": [f"Наблюдение дня {day_idx}"],
                    "contradictions": [],
                    "uncertainties": [],
                    "red_flags": False,
                },
            },
        )

    repo.create_next_version(
        cycle_id=cycle_id,
        sprint_id=w1_sid,
        model="gemini-4-argon",
        report_type="referral_doctor_document",
        privacy_level=PrivacyLevel.CLIENT_FACING,
        content={
            "title": "AEGIS — HEALTH OBSERVATION SUMMARY FOR YOUR DOCTOR",
            "summary": "Структурированная выписка наблюдения для очной консультации врача.",
            "report_date": "2026-11-08",
            "metrics": {
                "author_model": "gemini-4-argon",
                "extractor_model": "gemini-4-hydrogen",
                "clinical_task": "referral_chief",
            },
        },
    )

    # 7. Section H: Non-medical background automation job (separated from medical reports)
    repo.create_next_version(
        cycle_id=cycle_id,
        model="aegis-automation-scheduler",
        report_type="auto_job_post_primary_init",
        privacy_level=PrivacyLevel.SERVER_ONLY,
        content={
            "job_id": f"job_init_{cycle_id}",
            "job_type": "post_primary_init",
            "status": "completed",
            "attempts": 1,
            "max_attempts": 3,
        },
    )

    return {
        "m1_report_id": m1_rep.report_id,
        "cvs_v2_report_id": cvs_v2.report_id,
        "clog_report_id": clog_rep.report_id,
    }


# ==============================================================================
# 1 & 2. ADMIN ACCESS, CLIENT TOKEN REJECTION & PATIENT/CYCLE ISOLATION
# ==============================================================================


def test_01_02_admin_access_client_token_rejection_and_patient_cycle_isolation(tmp_path: Path):
    db_path = tmp_path / "c2b_auth_iso.db"
    engine, SessionFactory = _create_isolated_db(db_path)
    audit_svc = AuditTrailService(storage_dir=tmp_path / "audit_01", enabled=True)

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_audit_trail_service] = lambda: audit_svc

    try:
        with SessionFactory() as db:
            ids = _seed_comprehensive_clinical_cycle(
                db, audit_svc, patient_id="pat_A", cycle_id="cyc_A"
            )
            _seed_comprehensive_clinical_cycle(
                db, audit_svc, patient_id="pat_B", cycle_id="cyc_B"
            )

        client = TestClient(app)

        # 1a. Unauthenticated request is rejected with 401
        r_unauth = client.get("/api/v1/admin/audit/patients/pat_A/cycles/cyc_A/dossier")
        assert r_unauth.status_code == 401

        # 1b. Mobile DeviceSession token is strictly rejected with 403 Forbidden
        app.dependency_overrides[verify_client_token] = lambda: _make_device_session("pat_A")
        app.dependency_overrides[require_device_session] = lambda: _make_device_session("pat_A")
        r_device = client.get("/api/v1/admin/audit/patients/pat_A/cycles/cyc_A/dossier")
        assert r_device.status_code == 403
        r_device_rep = client.get(
            f"/api/v1/admin/audit/patients/pat_A/cycles/cyc_A/reports/{ids['m1_report_id']}"
        )
        assert r_device_rep.status_code == 403

        # 1c. Authorized ServiceAdminSession succeeds on dashboard, dossier, report detail
        app.dependency_overrides[verify_client_token] = lambda: ServiceAdminSession()
        app.dependency_overrides[require_service_admin_session] = lambda: ServiceAdminSession()

        r_dash = client.get("/api/v1/admin/audit/dashboard")
        assert r_dash.status_code == 200
        assert "Clinical Dossier (A–H)" in r_dash.text
        assert "Athena Hierarchy (Матрёшка)" in r_dash.text

        r_ok = client.get("/api/v1/admin/audit/patients/pat_A/cycles/cyc_A/dossier")
        assert r_ok.status_code == 200
        assert r_ok.json()["patient_id"] == "pat_A"
        assert r_ok.json()["cycle_id"] == "cyc_A"

        # 2. Cross-patient and cross-cycle requests are rejected with 404 Not Found
        r_mismatch = client.get("/api/v1/admin/audit/patients/pat_A/cycles/cyc_B/dossier")
        assert r_mismatch.status_code == 404

        r_rep_mismatch = client.get(
            f"/api/v1/admin/audit/patients/pat_B/cycles/cyc_B/reports/{ids['m1_report_id']}"
        )
        assert r_rep_mismatch.status_code == 404
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ==============================================================================
# 3, 4, 5, 6, 7, 8. 8 DOSSIER SECTIONS, CONSILIUM GROUPING, PROVENANCE,
#                   VERSION SWITCHING, ATHENA MATRYOSHKA & DAY 1-7 JOURNALS
# ==============================================================================


def test_03_to_08_eight_sections_consiliums_provenance_athena_hierarchy_and_days_1_to_7(
    tmp_path: Path,
):
    db_path = tmp_path / "c2b_sections.db"
    engine, SessionFactory = _create_isolated_db(db_path)
    audit_svc = AuditTrailService(storage_dir=tmp_path / "audit_03", enabled=True)

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_audit_trail_service] = lambda: audit_svc
    app.dependency_overrides[verify_client_token] = lambda: ServiceAdminSession()
    app.dependency_overrides[require_service_admin_session] = lambda: ServiceAdminSession()

    try:
        with SessionFactory() as db:
            ids = _seed_comprehensive_clinical_cycle(
                db, audit_svc, patient_id="pat_main", cycle_id="cyc_main"
            )

        client = TestClient(app)
        resp = client.get("/api/v1/admin/audit/patients/pat_main/cycles/cyc_main/dossier")
        assert resp.status_code == 200
        dossier = resp.json()

        # Check all 8 sections exist
        sections = dossier["sections"]
        assert set(sections.keys()) == {
            "A_patient_clinical_facts",
            "B_clinical_ai_reports",
            "C_athena_plans_and_goals",
            "D_athena_conversations",
            "E_emergency_episodes",
            "F_clinical_history_and_referrals",
            "G_wellness",
            "H_technical_audit",
        }

        # Section A: Questionnaire, M1 facts vs hypotheses, Lab Ledger, ECG, Measurements
        sec_a = sections["A_patient_clinical_facts"]
        assert len(sec_a["patient_questionnaire"]) == 1
        assert len(sec_a["m1_anamnesis"]) == 1
        m1_card = sec_a["m1_anamnesis"][0]
        assert len(m1_card["organ_systems"]) == 8
        assert "Предварительная гипотеза" in m1_card["ai_hypotheses"]["raw_diagnostic_hypothesis"]
        assert len(sec_a["laboratory_documents_and_ledger"]["reconciled_ledgers"]) == 1
        assert len(sec_a["ecg_extractions"]) == 1
        assert sec_a["objective_measurements"]["total_count"] == 1

        # Section B: Primary Consilium, Lab Revision, Weekly Consilium, Neon vs Argon provenance
        sec_b = sections["B_clinical_ai_reports"]
        pri = sec_b["primary_consilium"]
        assert pri["is_present"] is True
        assert len(pri["organ_specialists"]) == 8
        assert len(pri["deputy_neon"]) == 1
        assert len(pri["chief_argon"]) == 1
        assert len(pri["user_system_reports"]) == 8
        assert len(sec_b["lab_revisions"]) == 1
        assert len(sec_b["weekly_consiliums"]) == 1

        # Verify Neon vs Argon authorship on user_system_reports
        by_sys = {r["system_key"]: r for r in pri["user_system_reports"]}
        assert by_sys["cvs"]["provenance"]["author_model"] == "gemini-4-neon"
        assert by_sys["cvs"]["provenance"]["reviewed_by_model"] == "gemini-4-argon"
        assert by_sys["cvs"]["provenance"]["was_corrected_by_chief"] is True
        assert by_sys["cvs"]["provenance"]["final_author_model"] == "gemini-4-argon"
        assert by_sys["respiratory"]["provenance"]["author_model"] == "gemini-4-neon"
        assert by_sys["respiratory"]["provenance"]["was_corrected_by_chief"] is False
        assert by_sys["respiratory"]["provenance"]["final_author_model"] == "gemini-4-neon"

        # Verify version switching on system_user_report_cardiovascular (v1 vs v2)
        rep_v2 = client.get(
            f"/api/v1/admin/audit/patients/pat_main/cycles/cyc_main/reports/{ids['cvs_v2_report_id']}"
        ).json()
        assert rep_v2["version"] == 2
        assert rep_v2["total_versions"] == 2
        assert "Версия 2" in rep_v2["human_readable"]["clinical_conclusions"][0]["value"]

        rep_v1 = client.get(
            f"/api/v1/admin/audit/patients/pat_main/cycles/cyc_main/reports/{ids['cvs_v2_report_id']}?version=1"
        ).json()
        assert rep_v1["version"] == 1
        assert "Версия 1" in rep_v1["human_readable"]["clinical_conclusions"][0]["value"]

        # Section E: Zero duplication of cross-week Emergency Episode
        sec_e = sections["E_emergency_episodes"]
        assert sec_e["total_unique_episodes"] == 1
        assert sec_e["duplicate_episode_instances"] == 0
        assert sec_e["episodes"][0]["episode_id"] == "ep_cross_w1_w2"
        assert sec_e["episodes"][0]["is_cross_week"] is True
        assert sec_e["episodes"][0]["touched_weeks"] == [1, 2]

        # Section F & G: All 7 Daily Journals (Day 1..Day 7) and 7 Wellness Daily Reports
        sec_f = sections["F_clinical_history_and_referrals"]
        w1_journals = sec_f["daily_journals_by_week"]["1"]
        assert [j["calendar_day"] for j in w1_journals] == [1, 2, 3, 4, 5, 6, 7]
        sec_g = sections["G_wellness"]
        assert [w["calendar_day"] for w in sec_g["daily_reports"]] == [1, 2, 3, 4, 5, 6, 7]

        # Section H: AuditRecords + Operational jobs separated from medical conclusions
        sec_h = sections["H_technical_audit"]
        assert sec_h["audit_records_count"] == 1
        assert sec_h["audit_records"][0]["clinical_task"] == "anamnesis_m1"
        assert sec_h["audit_records"][0]["thinking_level"] == "low"
        assert len(sec_h["operational_records_separated_from_medical"]["background_automation_jobs"]) == 1

        # Athena Hierarchy ("Матрёшка"): Week 1 & Week 2, 5 subsections, Day 1..Day 7 breakdown, cross-week emergency ref
        tree = dossier["athena_hierarchy"]
        assert tree["duplicate_primary_report_instances"] == 0
        assert tree["total_weeks"] == 2
        w1_node = tree["weeks"][0]
        w2_node = tree["weeks"][1]
        assert set(w1_node["categories"].keys()) == {
            "regular_chat",
            "emergency",
            "weekly_plan_and_goals",
            "daily_journals",
            "weekly_summary",
        }
        days_meta = w1_node["categories"]["daily_journals"]["metadata"]["days"]
        assert [d["day_number"] for d in days_meta] == [1, 2, 3, 4, 5, 6, 7]
        assert all(d["has_daily_journal"] and d["has_wellness_report"] for d in days_meta)

        # Emergency cross-week reference in Week 2 points to origin Week 1 without duplicating report
        w1_emg = [r for r in w1_node["categories"]["emergency"]["records"] if r["episode_id"] == "ep_cross_w1_w2"]
        w2_emg = [r for r in w2_node["categories"]["emergency"]["records"] if r["episode_id"] == "ep_cross_w1_w2"]
        assert len(w1_emg) == 1 and w1_emg[0]["is_cross_week_reference"] is False
        assert len(w2_emg) == 1 and w2_emg[0]["is_cross_week_reference"] is True
        assert w2_emg[0]["origin_week_number"] == 1
        assert w1_emg[0]["report_id"] == w2_emg[0]["report_id"]

        # Verify query filters (privacy_level, model, report_type, week_number, version_mode="all")
        resp_cf = client.get(
            "/api/v1/admin/audit/patients/pat_main/cycles/cyc_main/dossier?privacy_level=client_facing"
        ).json()
        assert resp_cf["sections"]["A_patient_clinical_facts"]["m1_anamnesis"] == []
        assert len(resp_cf["sections"]["B_clinical_ai_reports"]["primary_consilium"]["user_system_reports"]) == 8

        resp_all_ver = client.get(
            "/api/v1/admin/audit/patients/pat_main/cycles/cyc_main/dossier?version_mode=all&report_type=system_user_report_cvs"
        ).json()
        cvs_all = resp_all_ver["sections"]["B_clinical_ai_reports"]["primary_consilium"]["user_system_reports"]
        assert [r["version"] for r in cvs_all] == [1, 2]
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_04b_neo_consilium_grouping_in_reassessment_cycle(tmp_path: Path):
    db_path = tmp_path / "c2b_neo.db"
    engine, SessionFactory = _create_isolated_db(db_path)
    audit_svc = AuditTrailService(storage_dir=tmp_path / "audit_neo", enabled=True)

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_audit_trail_service] = lambda: audit_svc
    app.dependency_overrides[verify_client_token] = lambda: ServiceAdminSession()
    app.dependency_overrides[require_service_admin_session] = lambda: ServiceAdminSession()

    try:
        with SessionFactory() as db:
            _seed_comprehensive_clinical_cycle(
                db, audit_svc, patient_id="pat_neo", cycle_id="cyc_neo_2"
            )
            repo = ModelReportRepository(db)
            repo.create_next_version(
                cycle_id="cyc_neo_2",
                model="aegis-neo-orchestrator",
                report_type="neo_cycle_lineage",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={"previous_cycle_id": "cyc_neo_1", "new_cycle_id": "cyc_neo_2"},
            )

        client = TestClient(app)
        dossier = client.get("/api/v1/admin/audit/patients/pat_neo/cycles/cyc_neo_2/dossier").json()
        sec_b = dossier["sections"]["B_clinical_ai_reports"]
        assert sec_b["neo_consilium"]["is_present"] is True
        assert sec_b["primary_consilium"]["is_present"] is False
        assert len(sec_b["neo_consilium"]["organ_specialists"]) == 8
        assert len(sec_b["neo_consilium"]["deputy_neon"]) == 1
        assert len(sec_b["neo_consilium"]["chief_argon"]) == 1
        assert len(sec_b["neo_consilium"]["lineage_and_activation"]) == 1
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ==============================================================================
# 9. LEGACY & MISSING HISTORICAL METADATA HANDLING (NO GUESSING)
# ==============================================================================


def test_09_legacy_and_missing_metadata_handling_without_guessing(tmp_path: Path):
    """
    Verifies:
    1. Historical reports without C2-A provenance metadata report 'not_established' instead of guessing.
    2. Legacy multi-week Athena chat snapshot without chat_id/week_number reconstructs Week 1 vs Week 2
       from server T0 + message timestamp ('inferred_from_t0_timestamp') without mutating SQLite.
    3. Legacy messages lacking timestamp or T0 are flagged as 'undetermined_legacy'.
    """
    db_path = tmp_path / "c2b_legacy.db"
    engine, SessionFactory = _create_isolated_db(db_path)
    audit_svc = AuditTrailService(storage_dir=tmp_path / "audit_09", enabled=True)
    t0 = datetime(2026, 10, 1, 9, 0, 0, tzinfo=timezone.utc)

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_audit_trail_service] = lambda: audit_svc
    app.dependency_overrides[verify_client_token] = lambda: ServiceAdminSession()
    app.dependency_overrides[require_service_admin_session] = lambda: ServiceAdminSession()

    try:
        with SessionFactory() as db:
            db.add(Patient(patient_id="pat_leg", status="active"))
            db.add(MedicalCycle(cycle_id="cyc_leg", patient_id="pat_leg", status="active", started_at=t0))
            db.commit()

            repo = ModelReportRepository(db)
            weekly_svc = WeeklyConsiliumService(db=db)
            weekly_svc.record_schedule_anchor(cycle_id="cyc_leg", anchor_dt=t0, source="legacy_anchor")

            # Historical system report with ZERO C2-A provenance metadata
            hist_rep = repo.create_next_version(
                cycle_id="cyc_leg",
                model="gemini-pro-legacy",
                report_type="system_user_report_nervous",
                privacy_level=PrivacyLevel.CLIENT_FACING,
                content={
                    "title": "Nervous System Legacy",
                    "summary": "Исторический отчёт без author_model и reviewed_by_model.",
                    "report_date": "2026-10-01",
                },
            )
            hist_rep_id = hist_rep.report_id

            # Legacy multi-week snapshot in athena_chat_history WITHOUT chat_id, week_number, or message_id
            repo.create_next_version(
                cycle_id="cyc_leg",
                model="gemini-flash-legacy",
                report_type="athena_chat_history",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "messages": [
                        {
                            "sender": "curator",
                            "text": "Сообщение недели 1 (T0 + 2ч)",
                            "timestamp": (t0 + timedelta(hours=2)).isoformat(),
                        },
                        {
                            "sender": "user",
                            "text": "Сообщение недели 2 (T0 + 175ч, без week_number в БД)",
                            "timestamp": (t0 + timedelta(hours=175)).isoformat(),
                        },
                        {
                            "sender": "user",
                            "text": "Старое сообщение без валидного timestamp",
                            "timestamp": "",
                        },
                    ]
                },
            )

        client = TestClient(app)

        # 1. Inspect historical report -> provenance fields must be 'not_established', never guessed
        det = client.get(
            f"/api/v1/admin/audit/patients/pat_leg/cycles/cyc_leg/reports/{hist_rep_id}"
        ).json()
        prov = det["provenance"]
        assert prov["is_historical_unattributed"] is True
        assert prov["author_model"] == "not_established"
        assert prov["reviewed_by_model"] == "not_established"
        assert prov["was_corrected_by_chief"] is None
        assert prov["clinical_task"] == "not_established"
        assert prov["thinking_level"] == "not_established"

        # 2. Inspect Dossier Section D -> Week 1 vs Week 2 inferred from T0+timestamp, 3rd message flagged undetermined_legacy
        dossier = client.get("/api/v1/admin/audit/patients/pat_leg/cycles/cyc_leg/dossier").json()
        sec_d = dossier["sections"]["D_athena_conversations"]
        leg_sum = sec_d["legacy_attribution_summary"]
        assert leg_sum["inferred_from_t0_timestamp_count"] == 2
        assert leg_sum["undetermined_legacy_count"] == 1
        assert leg_sum["has_undetermined_legacy"] is True

        msgs_w1 = sec_d["messages_by_week"]["1"]
        msgs_w2 = sec_d["messages_by_week"]["2"]
        assert any("Сообщение недели 1" in m["text"] and m["week_attribution_source"] == "inferred_from_t0_timestamp" for m in msgs_w1)
        assert any("Старое сообщение без валидного timestamp" in m["text"] and m["week_attribution_source"] == "undetermined_legacy" for m in msgs_w1)
        assert len(msgs_w2) == 1
        assert "Сообщение недели 2" in msgs_w2[0]["text"]
        assert msgs_w2[0]["week_number"] == 2
        assert msgs_w2[0]["chat_id"] == "chat_cyc_leg_w2"
        assert msgs_w2[0]["week_attribution_source"] == "inferred_from_t0_timestamp"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ==============================================================================
# 10 & 11. ZERO DB MUTATION ON READ & LARGE HISTORY PAGINATION / ON-DEMAND LOAD
# ==============================================================================


def test_10_11_zero_db_mutation_and_large_history_on_demand_pagination(tmp_path: Path):
    db_path = tmp_path / "c2b_large_ro.db"
    engine, SessionFactory = _create_isolated_db(db_path)
    audit_svc = AuditTrailService(storage_dir=tmp_path / "audit_10", enabled=True)
    t0 = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_audit_trail_service] = lambda: audit_svc
    app.dependency_overrides[verify_client_token] = lambda: ServiceAdminSession()
    app.dependency_overrides[require_service_admin_session] = lambda: ServiceAdminSession()

    try:
        with SessionFactory() as db:
            ids = _seed_comprehensive_clinical_cycle(
                db, audit_svc, patient_id="pat_large", cycle_id="cyc_large", t0=t0
            )
            weekly_svc = WeeklyConsiliumService(db=db)
            # Append 80 additional delta_v2 chat messages to simulate a large multi-week history
            for i in range(80):
                weekly_svc.save_athena_chat_message(
                    cycle_id="cyc_large",
                    sender="user" if i % 2 == 0 else "curator",
                    text=f"Сообщение истории #{i + 1}",
                    timestamp=(t0 + timedelta(hours=3 + i)).isoformat(),
                    message_id=f"msg_bulk_{i + 1}",
                )

            reports_before = [
                (r.report_id, r.version, r.report_type, json.dumps(r.content, sort_keys=True))
                for r in db.scalars(select(ModelReport).order_by(ModelReport.report_id.asc())).all()
            ]

        client = TestClient(app)

        # Paginated Dossier request (chat_limit=20, chat_offset=0, include_full_content=False)
        r_page1 = client.get(
            "/api/v1/admin/audit/patients/pat_large/cycles/cyc_large/dossier?chat_limit=20&chat_offset=0"
        )
        assert r_page1.status_code == 200
        d1 = r_page1.json()
        sec_d1 = d1["sections"]["D_athena_conversations"]
        assert sec_d1["total_messages_count"] == 82
        assert sec_d1["returned_messages_count"] == 20
        assert sec_d1["has_more_messages"] is True
        # By default include_full_content is False so summary cards do not inline full raw_content
        assert "raw_content" not in d1["sections"]["A_patient_clinical_facts"]["m1_anamnesis"][0]

        # On-demand report detail loads full human-readable breakdown + raw_json
        r_det = client.get(
            f"/api/v1/admin/audit/patients/pat_large/cycles/cyc_large/reports/{ids['m1_report_id']}"
        )
        assert r_det.status_code == 200
        assert "raw_json" in r_det.json()

        # Verify strictly zero database mutations occurred across all read operations
        with SessionFactory() as db:
            reports_after = [
                (r.report_id, r.version, r.report_type, json.dumps(r.content, sort_keys=True))
                for r in db.scalars(select(ModelReport).order_by(ModelReport.report_id.asc())).all()
            ]
        assert reports_before == reports_after
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


# ==============================================================================
# 12. MANDATORY SUPPLEMENT: ENCRYPTION & AUTHORIZED DECRYPTION VERIFICATION
# ==============================================================================


def test_12_encryption_at_rest_and_authorized_dual_factor_admin_decryption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """
    Verifies all requirements of the Mandatory Encryption & Authorized Decryption Supplement:
    1. Sensitive records (ModelReport.content, HealthMeasurement, AnamnesisDraft, ClinicalAIAuditReview)
       are physically stored in SQLite as AES-256-GCM AEAD envelopes (__aegis_enc__ == 1) with zero
       plaintext medical strings or biometric numbers in raw SQLite columns.
    2. Correct encryption key + authorized ServiceAdminSession restores the original medical data in-memory.
    3. Wrong or missing encryption key fails closed (EncryptionDecryptionError / EncryptionConfigurationError).
    4. Unauthorized user / mobile DeviceSession cannot access admin dossier or SERVER_ONLY reports.
    5. Viewing the dossier creates zero unencrypted permanent files on disk and leaks no keys or medical data.
    """
    k1 = base64.b64encode(os.urandom(32)).decode("ascii")
    k_wrong = base64.b64encode(os.urandom(32)).decode("ascii")
    h1 = base64.b64encode(os.urandom(32)).decode("ascii")

    monkeypatch.setattr(settings, "api_secret", "test_c2b_master_admin_secret_12345!")
    monkeypatch.setattr(settings, "jwt_secret", "test_c2b_mobile_jwt_secret_67890_abcdef!")
    monkeypatch.setattr(settings, "pairing_secret", "test_c2b_pairing_secret_67890_abcdef!")
    monkeypatch.setattr(settings, "data_encryption_keys", json.dumps({"k1": k1}))
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    monkeypatch.setattr(settings, "blind_index_keys", json.dumps({"h1": h1}))
    monkeypatch.setattr(settings, "active_blind_index_kid", "h1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    reset_encryption_service_cache()

    db_path = tmp_path / "c2b_encrypted_vault.db"
    engine, SessionFactory = _create_isolated_db(db_path)
    audit_dir = tmp_path / "audit_enc"
    audit_svc = AuditTrailService(storage_dir=audit_dir, enabled=True)

    canary_m1_fact = "CANARY_SECRET_CARDIAC_FIBROSIS_HYPOTHESIS_9912"
    canary_meas_note = "CANARY_SECRET_MEASUREMENT_NOTE_ARRHYTHMIA"
    canary_draft_text = "CANARY_SECRET_DRAFT_ALLERGY_PENICILLIN"
    canary_review_note = "CANARY_SECRET_AUDITOR_REVIEW_NOTE"

    def _override_db():
        with SessionFactory() as s:
            yield s

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_audit_trail_service] = lambda: audit_svc

    try:
        with SessionFactory() as db:
            ids = _seed_comprehensive_clinical_cycle(
                db, audit_svc, patient_id="pat_enc", cycle_id="cyc_enc"
            )
            # Store synthetic canary medical records across all protected tables
            repo = ModelReportRepository(db)
            canary_rep = repo.create_next_version(
                cycle_id="cyc_enc",
                model="gemini-4-argon",
                report_type="chief_physician_internal",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content={
                    "agent_role": AegisAgentRole.CHIEF_PHYSICIAN.value,
                    "consilium_stage": "primary",
                    "clinical_task": "primary_chief",
                    "author_model": "gemini-4-argon",
                    "pro_general_shelf": canary_m1_fact,
                    "pro_training_shelf": "Internal training shelf",
                    "vitals_thresholds": {"min_pessimum_bpm": 45, "max_pessimum_bpm": 115, "max_spike_delta_bpm": 25},
                    "flash_quality_review": {"approved_for_publication": True, "corrected_user_system_reports": {}},
                },
            )
            canary_rep_id = canary_rep.report_id
            db.add(
                AnamnesisDraft(
                    draft_id="draft_enc_01",
                    patient_id="pat_enc",
                    payload_hash="sha256_canary_draft_hash_01",
                    draft_data={"allergy_details": canary_draft_text},
                )
            )
            db.add(
                HealthMeasurement(
                    record_uuid="meas_enc_canary_01",
                    cycle_id="cyc_enc",
                    pulse=137,
                    systolic=154,
                    diastolic=96,
                    spo2=94,
                    source="wearable",
                    phase="resting",
                    note=canary_meas_note,
                    raw_metadata={"canary_meta": canary_meas_note},
                    measured_at=datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc),
                )
            )
            db.add(
                ClinicalAIAuditReview(
                    review_id="rev_enc_01",
                    call_id="call_m1_01",
                    patient_id="pat_enc",
                    cycle_id="cyc_enc",
                    stage="preparatory_anamnesis_m1",
                    status="REVIEWED_PASS",
                    reviewer_id="dr_carbon",
                    notes=canary_review_note,
                )
            )
            db.commit()

        # 1. Raw SQLite physical inspection: verify ciphertext envelopes & cleared plaintext columns
        raw_conn = sqlite3.connect(str(db_path))
        try:
            rep_rows = raw_conn.execute(
                "SELECT report_type, content FROM model_reports WHERE cycle_id = 'cyc_enc'"
            ).fetchall()
            assert len(rep_rows) > 0
            for rtype, raw_c in rep_rows:
                parsed_c = json.loads(raw_c) if isinstance(raw_c, str) else raw_c
                if not rtype.startswith("auto_job_"):
                    assert is_encrypted_envelope(parsed_c), f"{rtype} must be encrypted at rest"
                    assert canary_m1_fact not in str(raw_c)

            meas_row = raw_conn.execute(
                "SELECT pulse, systolic, diastolic, spo2, note, raw_metadata, encrypted_payload "
                "FROM health_measurements WHERE record_uuid = 'meas_enc_canary_01'"
            ).fetchone()
            assert meas_row is not None
            assert meas_row[0] is None  # pulse column cleared at rest
            assert meas_row[1] is None  # systolic column cleared at rest
            assert meas_row[2] is None  # diastolic column cleared at rest
            assert meas_row[3] is None  # spo2 column cleared at rest
            assert meas_row[4] == ""    # note column cleared at rest
            assert meas_row[5] in (None, "null")  # raw_metadata column cleared at rest
            assert is_encrypted_envelope(json.loads(meas_row[6]))
            assert canary_meas_note not in str(meas_row[6])

            draft_row = raw_conn.execute(
                "SELECT draft_data FROM anamnesis_drafts WHERE draft_id = 'draft_enc_01'"
            ).fetchone()
            assert is_encrypted_envelope(json.loads(draft_row[0]))
            assert canary_draft_text not in str(draft_row[0])

            rev_row = raw_conn.execute(
                "SELECT notes FROM clinical_ai_audit_reviews WHERE review_id = 'rev_enc_01'"
            ).fetchone()
            assert is_encrypted_envelope(json.loads(rev_row[0]))
            assert canary_review_note not in str(rev_row[0])
        finally:
            raw_conn.close()

        # 1b. Raw AuditTrailService physical file inspection on disk
        audit_files = list((audit_dir / "pat_enc" / "cyc_enc").glob("*.json"))
        assert len(audit_files) >= 1
        for af in audit_files:
            raw_file_text = af.read_text(encoding="utf-8")
            raw_file_obj = json.loads(raw_file_text)
            assert is_encrypted_envelope(raw_file_obj), f"Audit file {af.name} must be encrypted at rest"
            assert "prompt" not in raw_file_obj
            assert "system_instruction" not in raw_file_obj
            assert "raw_response_text" not in raw_file_obj
            assert "parsed_json" not in raw_file_obj

        # 2. Authorized Administrator (Factor 1: AEGIS_API_SECRET + Factor 2: valid k1 in EncryptionService)
        client = TestClient(app)
        login_res = client.post(
            "/api/v1/admin/audit/login",
            json={"secret": "test_c2b_master_admin_secret_12345!"},
        )
        assert login_res.status_code == 200
        ephemeral_token = login_res.json()["access_token"]
        assert ephemeral_token.startswith("adm_sess_")

        files_before = sorted([p.as_posix() for p in tmp_path.rglob("*") if p.is_file()])

        dossier_res = client.get(
            "/api/v1/admin/audit/patients/pat_enc/cycles/cyc_enc/dossier",
            headers={"Authorization": f"Bearer {ephemeral_token}"},
        )
        assert dossier_res.status_code == 200
        dossier_json = dossier_res.json()
        assert dossier_json["encryption_status"]["encryption_active"] is True
        assert dossier_json["encryption_status"]["persistent_plaintext_copies_created"] == 0

        # Verify decrypted content is readable in-memory by the authorized administrator
        chief_cards = dossier_json["sections"]["B_clinical_ai_reports"]["primary_consilium"]["chief_argon"]
        assert any(canary_m1_fact in c["final_strategy"] for c in chief_cards)

        rep_det_res = client.get(
            f"/api/v1/admin/audit/patients/pat_enc/cycles/cyc_enc/reports/{canary_rep_id}",
            headers={"Authorization": f"Bearer {ephemeral_token}"},
        )
        assert rep_det_res.status_code == 200
        assert canary_m1_fact in json.dumps(rep_det_res.json()["human_readable"])

        # Verify zero unencrypted permanent copies or extra files were created on disk during viewing
        files_after = sorted([p.as_posix() for p in tmp_path.rglob("*") if p.is_file()])
        assert files_before == files_after

        # 3. Wrong encryption key fails closed (EncryptionDecryptionError)
        monkeypatch.setattr(settings, "data_encryption_keys", json.dumps({"k1": k_wrong}))
        reset_encryption_service_cache()
        with pytest.raises(EncryptionDecryptionError):
            with SessionFactory() as db_wrong:
                _ = db_wrong.scalars(
                    select(ModelReport).where(ModelReport.report_id == canary_rep_id)
                ).first()

        # 4. Missing encryption key fails closed (EncryptionConfigurationError)
        monkeypatch.setattr(settings, "data_encryption_keys", "")
        monkeypatch.setattr(settings, "active_encryption_kid", "")
        monkeypatch.setattr(settings, "require_data_encryption", False)
        reset_encryption_service_cache()
        with pytest.raises(EncryptionConfigurationError):
            with SessionFactory() as db_nokey:
                _ = db_nokey.scalars(
                    select(ModelReport).where(ModelReport.report_id == canary_rep_id)
                ).first()
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
        reset_encryption_service_cache()


def test_13_c2_b1_audit_trail_file_encryption_at_rest_aad_binding_and_fail_closed(tmp_path, monkeypatch):
    """
    C5.4-C2-B.1 Security Gate:
    1. Physical file format of {patient_id}/{cycle_id}/{call_id}.json on disk is strictly an
       AES-256-GCM AEAD envelope (__aegis_enc__=1, alg=AES-256-GCM, kid, nonce, ct).
    2. Zero plaintext occurrences of prompt, system_instruction, raw_response_text,
       cleaned_json_text, parsed_json, input_context_summary, or clinical facts on disk.
    3. Zero unencrypted temporary (.tmp.*) files remain on disk.
    4. Authorized reading (get_call, list_calls, link_report call_id <-> report_id) works
       seamlessly and keeps the physical file encrypted on disk after link_report.
    5. Fail-closed verification:
       - Wrong key raises EncryptionDecryptionError without leaking plaintext or key material.
       - Missing key raises EncryptionConfigurationError (on read, and on write when require_data_encryption=True).
       - AAD mismatch (file copied to a different call_id, patient_id, or cycle_id) raises EncryptionDecryptionError.
       - Plaintext legacy JSON file when allow_plaintext_legacy_read=False raises EncryptionFormatError.
    """
    k1_bytes = b"\x33" * 32
    k1_b64 = base64.b64encode(k1_bytes).decode("ascii")
    k_wrong_b64 = base64.b64encode(b"\x77" * 32).decode("ascii")

    monkeypatch.setattr(settings, "data_encryption_keys", json.dumps({"k1": k1_b64}))
    monkeypatch.setattr(settings, "active_encryption_kid", "k1")
    monkeypatch.setattr(settings, "require_data_encryption", True)
    monkeypatch.setattr(settings, "allow_plaintext_legacy_read", False)
    monkeypatch.setattr(settings, "enable_clinical_audit", True)
    reset_encryption_service_cache()

    audit_dir = tmp_path / "c2b1_encrypted_audit_trail"
    audit_svc = AuditTrailService(storage_dir=str(audit_dir))

    canary_prompt = "SYNTHETIC_C2B1_CANARY_PROMPT_TROFOBLAST_998123"
    canary_sys = "SYNTHETIC_C2B1_CANARY_SYSTEM_INSTRUCTION_887123"
    canary_raw = '{"clinical_fact": "SYNTHETIC_C2B1_CANARY_RAW_RESPONSE_776123"}'
    canary_parsed = {"clinical_fact": "SYNTHETIC_C2B1_CANARY_PARSED_FACT_665123"}
    canary_ctx = {"patient_summary": "SYNTHETIC_C2B1_CANARY_CTX_SUMMARY_554123"}

    try:
        call_id = "call_c2b1_enc_01"
        rec_path = audit_svc.record_call(
            AuditRecord(
                call_id=call_id,
                patient_id="pat_c2b1",
                cycle_id="cyc_c2b1",
                stage="primary_consilium_specialist_cvs",
                model_role=AegisAgentRole.for_system_key("cvs").value,
                model_name="gemini-3.1-flash-lite-preview",
                clinical_task="organ_specialist",
                thinking_level="MEDIUM",
                system_instruction=canary_sys,
                prompt=canary_prompt,
                input_context_summary=canary_ctx,
                raw_response_text=canary_raw,
                cleaned_json_text=canary_raw,
                parsed_json=canary_parsed,
                status="SUCCESS",
                latency_ms=142.5,
                created_at_utc="2026-11-28T10:00:00+00:00",
            )
        )
        assert rec_path.exists()

        # 1. Inspect physical file on disk
        target_file = audit_dir / "pat_c2b1" / "cyc_c2b1" / f"{call_id}.json"
        assert target_file.exists()

        # Verify zero .tmp.* files remain anywhere in storage_dir
        tmp_files = list(audit_dir.rglob("*.tmp.*"))
        assert tmp_files == [], f"Unexpected temporary files left on disk: {tmp_files}"

        raw_bytes = target_file.read_bytes()
        raw_text = raw_bytes.decode("utf-8")
        raw_json = json.loads(raw_text)

        assert is_encrypted_envelope(raw_json)
        assert set(raw_json.keys()) == {"__aegis_enc__", "alg", "kid", "nonce", "ct"}
        assert raw_json["__aegis_enc__"] == 1
        assert raw_json["alg"] == "AES-256-GCM"
        assert raw_json["kid"] == "k1"

        # 2. Verify zero canary plaintext or field names appear in physical file bytes
        for forbidden_plaintext in (
            canary_prompt,
            canary_sys,
            "SYNTHETIC_C2B1_CANARY_RAW_RESPONSE_776123",
            "SYNTHETIC_C2B1_CANARY_PARSED_FACT_665123",
            "SYNTHETIC_C2B1_CANARY_CTX_SUMMARY_554123",
            "system_instruction",
            "raw_response_text",
            "cleaned_json_text",
            "parsed_json",
            "input_context_summary",
        ):
            assert forbidden_plaintext not in raw_text

        # 3. Verify authorized reading and call_id <-> report_id linkage (link_report)
        linked_ok = audit_svc.link_report(
            call_id,
            "rep_c2b1_linked_99",
            patient_id="pat_c2b1",
            cycle_id="cyc_c2b1",
        )
        assert linked_ok is True

        # Physical file after link_report must still be an encrypted envelope with zero plaintext
        post_link_text = target_file.read_text(encoding="utf-8")
        post_link_json = json.loads(post_link_text)
        assert is_encrypted_envelope(post_link_json)
        assert canary_prompt not in post_link_text
        assert "rep_c2b1_linked_99" not in post_link_text
        assert list(audit_dir.rglob("*.tmp.*")) == []

        loaded = audit_svc.get_call(call_id, patient_id="pat_c2b1", cycle_id="cyc_c2b1")
        assert loaded is not None
        assert loaded.report_id == "rep_c2b1_linked_99"
        assert loaded.prompt == canary_prompt
        assert loaded.system_instruction == canary_sys
        assert loaded.parsed_json == canary_parsed
        assert loaded.input_context_summary == canary_ctx

        listed = audit_svc.list_calls(patient_id="pat_c2b1", cycle_id="cyc_c2b1")
        assert len(listed) == 1
        assert listed[0].call_id == call_id
        assert listed[0].report_id == "rep_c2b1_linked_99"

        # 4. AAD binding verification: copying encrypted envelope to another call_id or patient_id fails closed
        spoofed_call_file = audit_dir / "pat_c2b1" / "cyc_c2b1" / "call_spoofed_99.json"
        spoofed_call_file.write_text(post_link_text, encoding="utf-8")
        with pytest.raises(EncryptionDecryptionError):
            audit_svc.get_call("call_spoofed_99", patient_id="pat_c2b1", cycle_id="cyc_c2b1")
        spoofed_call_file.unlink()

        other_pat_dir = audit_dir / "pat_other" / "cyc_c2b1"
        other_pat_dir.mkdir(parents=True, exist_ok=True)
        spoofed_pat_file = other_pat_dir / f"{call_id}.json"
        spoofed_pat_file.write_text(post_link_text, encoding="utf-8")
        with pytest.raises(EncryptionDecryptionError):
            audit_svc.get_call(call_id, patient_id="pat_other", cycle_id="cyc_c2b1")
        spoofed_pat_file.unlink()

        # 5. Plaintext legacy file rejection when allow_plaintext_legacy_read=False
        plaintext_file = audit_dir / "pat_c2b1" / "cyc_c2b1" / "call_legacy_plain.json"
        plaintext_file.write_text(
            json.dumps({"call_id": "call_legacy_plain", "patient_id": "pat_c2b1", "cycle_id": "cyc_c2b1"}),
            encoding="utf-8",
        )
        with pytest.raises(EncryptionFormatError):
            audit_svc.get_call("call_legacy_plain", patient_id="pat_c2b1", cycle_id="cyc_c2b1")
        plaintext_file.unlink()

        # 6. Wrong key fails closed (EncryptionDecryptionError) without leaking plaintext or key
        monkeypatch.setattr(settings, "data_encryption_keys", json.dumps({"k1": k_wrong_b64}))
        reset_encryption_service_cache()
        with pytest.raises(EncryptionDecryptionError) as exc_wrong:
            audit_svc.get_call(call_id, patient_id="pat_c2b1", cycle_id="cyc_c2b1")
        assert canary_prompt not in str(exc_wrong.value)
        assert k1_b64 not in str(exc_wrong.value)
        assert k_wrong_b64 not in str(exc_wrong.value)

        with pytest.raises(EncryptionDecryptionError):
            audit_svc.list_calls(patient_id="pat_c2b1", cycle_id="cyc_c2b1")

        with pytest.raises(EncryptionDecryptionError):
            audit_svc.link_report(call_id, "rep_should_fail", patient_id="pat_c2b1", cycle_id="cyc_c2b1")

        # 7. Missing key fails closed (EncryptionConfigurationError)
        monkeypatch.setattr(settings, "data_encryption_keys", "")
        monkeypatch.setattr(settings, "active_encryption_kid", "")
        monkeypatch.setattr(settings, "require_data_encryption", True)
        reset_encryption_service_cache()
        with pytest.raises(EncryptionConfigurationError):
            audit_svc.get_call(call_id, patient_id="pat_c2b1", cycle_id="cyc_c2b1")

        with pytest.raises(EncryptionConfigurationError):
            audit_svc.record_call(
                AuditRecord(
                    call_id="call_must_not_write",
                    patient_id="pat_c2b1",
                    cycle_id="cyc_c2b1",
                    stage="test_stage",
                    model_role="test_role",
                    model_name="gemini-4-hydrogen",
                    prompt=canary_prompt,
                    raw_response_text="",
                    status="SUCCESS",
                    latency_ms=10.0,
                    created_at_utc="2026-11-28T10:00:00+00:00",
                )
            )
        assert not (audit_dir / "pat_c2b1" / "cyc_c2b1" / "call_must_not_write.json").exists()
    finally:
        reset_encryption_service_cache()
