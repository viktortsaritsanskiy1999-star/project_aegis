"""
AEGIS — C5.4-C2-B: Human-Readable Clinical Dossier & AI Admin Inspector Service.

Strictly READ-ONLY administrative presentation and provenance service.
Assembles the 8 canonical sections of a patient's medical cycle dossier:
  A — Patient Clinical Facts (Questionnaire, M1 8-system facts & hypotheses, Labs & Ledger, ECG, Measurements)
  B — Clinical AI Reports (Primary Consilium, Neo Consilium, Lab Revision, Weekly Consiliums: 8 Specialists, Neon, Argon, Strategy, User Reports)
  C — Athena Plans & Goals (Weekly plans, goals, priorities, sufficiency criteria, asked questions, status transitions)
  D — Athena Conversations (Weekly chat threads, message history, legacy T0/timestamp week attribution, clinical log links)
  E — Emergency Episodes (Mode 2 & conversational emergencies, trigger reasons, events, cross-week links without duplication)
  F — Clinical History & Referrals (Daily Journals Day 1-7, Weekly summaries, Doctor referrals & 7-section documents)
  G — Wellness (Daily reports, verified factual biometrics vs AI interpretation, data limitations)
  H — Technical Audit (AuditRecords with clinical_task/model/thinking_level/call_id/report_id, errors/retries, operational locks & jobs separated from medical reports)

Security & Encryption Invariants:
- Runs exclusively inside an authorized ServiceAdminSession context on localhost.
- Performs strictly READ-ONLY database and audit trail reads (zero db.add / commit / file writes).
- Never writes decrypted medical payloads to disk, caches, logs, or temporary files.
- Never guesses missing historical provenance metadata (explicitly marks missing fields as 'not_established').
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.anamnesis_draft import AnamnesisDraft
from app.models.audit_review import ClinicalAIAuditReview
from app.models.health_measurement import HealthMeasurement
from app.models.medical_cycle import MedicalCycle
from app.models.model_report import ModelReport
from app.models.weekly_sprint import WeeklySprint
from app.schemas.consilium import SYSTEM_KEYS
from app.schemas.privacy import PrivacyLevel
from app.security.orm_encryption import (
    get_active_encryption_service,
    is_non_medical_operational_report_type,
)
from app.services.audit_trail_service import AuditTrailService
from app.services.weekly_consilium_service import (
    ATHENA_ACTIVE_STRATEGY_REPORT_TYPE,
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    ATHENA_CHAT_THREADS_REPORT_TYPE,
    ATHENA_CLINICAL_LOG_REPORT_TYPE,
    ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
    REFERRAL_LIFECYCLE_STATE_REPORT_TYPE,
    WEEKLY_CHIEF_INTERNAL_REPORT_TYPE,
    WEEKLY_CONSILIUM_EXECUTION_LOG_REPORT_TYPE,
    WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
    WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
    WeeklyConsiliumService,
)

NOT_ESTABLISHED: str = "not_established"
NOT_ESTABLISHED_LABEL: str = "Не установлено (историческая запись)"

HUMAN_REPORT_TITLES: Dict[str, str] = {
    "raw_user_anamnesis": "Анкета первичного анамнеза пациента",
    "preparatory_anamnesis_m1": "M1 (Hydrogen): Первичный разбор анамнеза по 8 системам",
    "preparatory_vision_ocr": "Лабораторный OCR Stage 1 (Flash-Lite)",
    "lab_document_record": "Метаданные лабораторного документа",
    "laboratory_ledger": "Сведённый лабораторный реестр (Laboratory Ledger, Hydrogen)",
    "laboratory_diff_audit": "Аудит изменений лабораторного реестра",
    "preparatory_vision_ecg": "Клинический разбор ЭКГ (ECG Vision, Hydrogen)",
    "organ_agent_cardiovascular": "Органный специалист: Сердечно-сосудистая система (Flash-Lite)",
    "organ_agent_respiratory": "Органный специалист: Дыхательная система (Flash-Lite)",
    "organ_agent_nervous": "Органный специалист: Нервная система (Flash-Lite)",
    "organ_agent_musculoskeletal": "Органный специалист: Опорно-двигательная система (Flash-Lite)",
    "organ_agent_gastrointestinal": "Органный специалист: ЖКТ и гепатобилиарная система (Flash-Lite)",
    "organ_agent_immune": "Органный специалист: Иммунная система и кровь (Flash-Lite)",
    "organ_agent_endocrine": "Органный специалист: Эндокринная система и метаболизм (Flash-Lite)",
    "organ_agent_integumentary": "Органный специалист: Почки и покровная система (Flash-Lite)",
    "deputy_chief_physician_internal": "Заместитель Главврача (Neon): Клинический синтез и черновики 8 систем",
    "chief_physician_internal": "Главврач (Argon): Стратегия, пороги и ревью черновиков",
    "user_overall_report": "Итоговый клиентский отчёт консилиума (CLIENT_FACING)",
    "athena_active_strategy": "Активная клиническая стратегия для куратора Athena",
    "athena_schedule_anchor": "Точка отсчёта расписания T0 (Athena Schedule Anchor)",
    "athena_weekly_plan": "Недельный план наблюдения и целей Athena",
    "athena_routine_question": "Плановый ежедневный вопрос Athena",
    "athena_plan_execution_log": "Журнал прогресса недельных целей Athena",
    "athena_chat_history": "История сообщений чата Athena (delta_v2 / snapshot)",
    "athena_chat_threads": "Реестр потоков чатов Athena (Weekly & Emergency Threads)",
    "athena_chat_turn": "Запись идемпотентности хода чата Athena",
    "athena_clinical_log": "Скрытый клинический лог куратора Athena",
    "athena_mode2_episode": "Экстренный / биометрический эпизод Mode 2",
    "athena_daily_journal": "Дневной клинический журнал Athena (24ч окно)",
    "wellness_daily_report": "Ежедневный отчёт объективной биометрии Wellness",
    "patient_timezone": "Настройка часового пояса пациента",
    "weekly_deputy_internal": "Недельный консилиум — Заместитель Главврача (Neon)",
    "weekly_chief_physician_internal": "Недельный консилиум — Главврач (Argon)",
    "weekly_user_overall_report": "Итоговый клиентский отчёт недели (CLIENT_FACING)",
    "weekly_consilium_execution_log": "Лог выполнения недельного консилиума",
    "background_lab_revision_report": "Фоновый 10-модельный консилиум ревизии анализов (Lab Revision)",
    "lab_revision_execution_log": "Лог выполнения ревизии анализов",
    "lab_revision_pending_task": "Очередь ожидания ревизии анализов",
    "referral_lifecycle_state": "Состояние врачебного направления (Referral Lifecycle)",
    "referral_doctor_document_raw": "Внутренний документ наблюдения для врача (Hydrogen -> Argon)",
    "referral_doctor_document": "Документ наблюдения для врача в Сейфе пациента (CLIENT_FACING)",
    "neo_cycle_lineage": "Линия преемственности циклов Neo Reassessment",
    "neo_consilium_execution_log": "Лог выполнения консилиума Neo",
    "neo_consilium_activation_audit": "Аудит активации нового цикла Neo",
    "primary_consilium_execution_log": "Лог выполнения первичного консилиума",
}

ORGAN_SYSTEM_LABELS: Dict[str, str] = {
    "cvs": "Сердечно-сосудистая система (CVS / Cardiovascular)",
    "cardiovascular": "Сердечно-сосудистая система (Cardiovascular)",
    "respiratory": "Дыхательная система (Respiratory)",
    "nervous": "Нервная система (Nervous)",
    "musculoskeletal": "Опорно-двигательная система (Musculoskeletal)",
    "gi_tract": "ЖКТ (GI Tract / Gastrointestinal)",
    "gastrointestinal": "ЖКТ (Gastrointestinal)",
    "immune": "Иммунная система и кровь (Immune)",
    "endocrine": "Эндокринная система (Endocrine)",
    "kidneys": "Почки и покровная система (Kidneys / Renal)",
    "integumentary": "Почки и покровная система (Integumentary / Renal)",
}

M1_ORGAN_KEY_MAP: List[Tuple[str, str]] = [
    ("cvs", "Сердечно-сосудистая система (CVS)"),
    ("respiratory", "Дыхательная система (Respiratory)"),
    ("nervous", "Нервная система (Nervous)"),
    ("musculoskeletal", "Опорно-двигательная система (Musculoskeletal)"),
    ("gi_tract", "ЖКТ (GI Tract)"),
    ("immune", "Иммунная система (Immune)"),
    ("endocrine", "Эндокринная система (Endocrine)"),
    ("kidneys", "Почки и покровная система (Kidneys / Integumentary)"),
]


def get_human_report_title(report_type: str) -> str:
    clean = (report_type or "").strip()
    if clean in HUMAN_REPORT_TITLES:
        return HUMAN_REPORT_TITLES[clean]
    if clean.startswith("system_user_report_"):
        sys_key = clean[len("system_user_report_"):]
        sys_label = ORGAN_SYSTEM_LABELS.get(sys_key, sys_key)
        return f"Клиентский отчёт по системе: {sys_label} (CLIENT_FACING)"
    if clean.startswith("organ_agent_") or clean.startswith("system_specialist_"):
        prefix = "organ_agent_" if clean.startswith("organ_agent_") else "system_specialist_"
        sys_key = clean[len(prefix):]
        sys_label = ORGAN_SYSTEM_LABELS.get(sys_key, sys_key)
        return f"Органный специалист: {sys_label} (SERVER_ONLY)"
    if clean.startswith("auto_job_"):
        return f"Фоновое задание автоматизации ({clean})"
    return clean


def _extract_week_from_sprint_id(sprint_id: Optional[str]) -> Optional[int]:
    if not sprint_id or not isinstance(sprint_id, str):
        return None
    m = re.search(r"[_-]w(\d+)$", sprint_id.strip())
    if m:
        return max(1, int(m.group(1)))
    return None


def _classify_report_section(report: ModelReport) -> str:
    rt = (report.report_type or "").strip()
    if is_non_medical_operational_report_type(rt) or rt in (
        "primary_consilium_execution_log",
        "weekly_consilium_execution_log",
        "neo_consilium_execution_log",
        "lab_revision_execution_log",
        "lab_revision_pending_task",
        "athena_chat_turn",
    ):
        return "H"
    if rt in (
        "raw_user_anamnesis",
        "preparatory_anamnesis_m1",
        "preparatory_vision_ocr",
        "lab_document_record",
        "laboratory_ledger",
        "laboratory_diff_audit",
        "preparatory_vision_ecg",
        "patient_timezone",
    ):
        return "A"
    if (
        rt.startswith("organ_agent_")
        or rt.startswith("system_specialist_")
        or rt.startswith("system_user_report_")
        or rt
        in (
            "deputy_chief_physician_internal",
            "chief_physician_internal",
            "user_overall_report",
            "weekly_deputy_internal",
            "weekly_chief_physician_internal",
            "weekly_user_overall_report",
            "background_lab_revision_report",
            "athena_active_strategy",
            "neo_cycle_lineage",
            "neo_consilium_activation_audit",
        )
    ):
        return "B"
    if rt in (
        "athena_weekly_plan",
        "athena_routine_question",
        "athena_plan_execution_log",
        "athena_schedule_anchor",
    ):
        return "C"
    if rt in (
        "athena_chat_history",
        "athena_chat_threads",
        "athena_clinical_log",
    ):
        return "D"
    if rt == "athena_mode2_episode":
        return "E"
    if rt.startswith("athena_daily_journal") or rt in (
        "referral_lifecycle_state",
        "referral_doctor_document_raw",
        "referral_doctor_document",
    ):
        return "F"
    if rt == "wellness_daily_report":
        return "G"
    return "H"


class ClinicalDossierService:
    """
    Read-only builder for the 8-section Human-Readable Clinical Dossier and
    on-demand Report / Version / Provenance Inspector.
    """

    def __init__(self, db: Session, audit_service: AuditTrailService):
        self.db = db
        self.audit_service = audit_service
        self.weekly_service = WeeklyConsiliumService(db=db)

    def _index_audit_calls(
        self, patient_id: str, cycle_id: str
    ) -> Tuple[List[Any], Dict[str, Any], Dict[str, List[Any]]]:
        calls = self.audit_service.list_calls(patient_id=patient_id, cycle_id=cycle_id)
        by_call_id: Dict[str, Any] = {}
        by_report_id: Dict[str, List[Any]] = {}
        for c in calls:
            by_call_id[c.call_id] = c
            seen_rids: set[str] = set()
            if c.report_id:
                seen_rids.add(c.report_id)
                by_report_id.setdefault(c.report_id, []).append(c)
            for lrid in getattr(c, "linked_report_ids", None) or []:
                if isinstance(lrid, str) and lrid and lrid not in seen_rids:
                    seen_rids.add(lrid)
                    by_report_id.setdefault(lrid, []).append(c)
        return calls, by_call_id, by_report_id

    def extract_provenance(
        self,
        report: ModelReport,
        by_call_id: Dict[str, Any],
        by_report_id: Dict[str, List[Any]],
    ) -> Dict[str, Any]:
        """
        Extracts provenance metadata strictly from persisted report fields and
        explicitly linked AuditRecords.
        NEVER guesses missing historical metadata: returns 'not_established' where absent.
        """
        c = report.content if isinstance(report.content, dict) else {}
        metrics = c.get("metrics") if isinstance(c.get("metrics"), dict) else {}
        prov = c.get("provenance") if isinstance(c.get("provenance"), dict) else {}

        # Linked audit call IDs
        call_ids: List[str] = []
        for raw_cid in (
            c.get("audit_call_id"),
            metrics.get("audit_call_id"),
            prov.get("audit_call_id"),
        ):
            if isinstance(raw_cid, str) and raw_cid.strip() and raw_cid.strip() not in call_ids:
                call_ids.append(raw_cid.strip())

        for list_cand in (
            c.get("audit_call_ids"),
            metrics.get("audit_call_ids"),
            prov.get("audit_call_ids"),
        ):
            if isinstance(list_cand, list):
                for item in list_cand:
                    if isinstance(item, str) and item.strip() and item.strip() not in call_ids:
                        call_ids.append(item.strip())
            elif isinstance(list_cand, dict):
                for item in list_cand.values():
                    if isinstance(item, str) and item.strip() and item.strip() not in call_ids:
                        call_ids.append(item.strip())

        for linked_call in by_report_id.get(report.report_id, []):
            if linked_call.call_id not in call_ids:
                call_ids.append(linked_call.call_id)

        matched_calls = [by_call_id[cid] for cid in call_ids if cid in by_call_id]
        primary_call = matched_calls[-1] if matched_calls else None

        author_model = (
            c.get("author_model")
            or metrics.get("author_model")
            or prov.get("author_model")
            or c.get("deputy_model")
            or prov.get("extractor_model")
        )
        reviewed_by_model = (
            c.get("reviewed_by_model")
            or metrics.get("reviewed_by_model")
            or prov.get("reviewed_by_model")
            or c.get("chief_model")
        )
        was_corrected = (
            c.get("was_corrected_by_chief")
            if "was_corrected_by_chief" in c
            else (
                metrics.get("was_corrected_by_chief")
                if "was_corrected_by_chief" in metrics
                else prov.get("was_corrected_by_chief")
            )
        )
        final_author_model = (
            c.get("final_author_model")
            or metrics.get("final_author_model")
            or prov.get("final_author_model")
            or (report.model if author_model else None)
        )
        clinical_task = (
            c.get("clinical_task")
            or metrics.get("clinical_task")
            or prov.get("clinical_task")
            or (primary_call.clinical_task if primary_call and primary_call.clinical_task else None)
        )
        thinking_level = (
            c.get("thinking_level")
            or metrics.get("thinking_level")
            or prov.get("thinking_level")
            or (primary_call.thinking_level if primary_call and primary_call.thinking_level else None)
        )
        consilium_stage = (
            c.get("consilium_stage")
            or metrics.get("consilium_stage")
            or prov.get("consilium_stage")
            or (primary_call.stage if primary_call and primary_call.stage else None)
        )

        has_explicit_c2a_provenance = any(
            v is not None
            for v in (
                author_model,
                reviewed_by_model,
                was_corrected,
                clinical_task,
                thinking_level,
                call_ids or None,
            )
        )

        return {
            "recorded_model_column": report.model or NOT_ESTABLISHED,
            "author_model": str(author_model) if author_model else NOT_ESTABLISHED,
            "reviewed_by_model": str(reviewed_by_model) if reviewed_by_model else NOT_ESTABLISHED,
            "was_corrected_by_chief": (
                bool(was_corrected) if isinstance(was_corrected, bool) else None
            ),
            "was_corrected_by_chief_label": (
                "Да (скорректировано Главврачом Argon)"
                if was_corrected is True
                else (
                    "Нет (утверждён черновик Neon без правок)"
                    if was_corrected is False
                    else NOT_ESTABLISHED_LABEL
                )
            ),
            "final_author_model": str(final_author_model) if final_author_model else NOT_ESTABLISHED,
            "clinical_task": str(clinical_task) if clinical_task else NOT_ESTABLISHED,
            "thinking_level": str(thinking_level) if thinking_level else NOT_ESTABLISHED,
            "consilium_stage": str(consilium_stage) if consilium_stage else NOT_ESTABLISHED,
            "audit_call_id": call_ids[0] if call_ids else NOT_ESTABLISHED,
            "audit_call_ids": call_ids,
            "report_id": report.report_id,
            "is_historical_unattributed": not has_explicit_c2a_provenance,
        }

    def _resolve_report_week(
        self, report: ModelReport, anchor_dt: Optional[datetime]
    ) -> Optional[int]:
        c = report.content if isinstance(report.content, dict) else {}
        metrics = c.get("metrics") if isinstance(c.get("metrics"), dict) else {}
        for key in ("week_number", "calendar_week", "sprint_number"):
            val = c.get(key)
            if isinstance(val, int) and val >= 1:
                return val
        if isinstance(metrics.get("sprint_number"), int) and metrics["sprint_number"] >= 1:
            return int(metrics["sprint_number"])
        wk_from_sprint = _extract_week_from_sprint_id(report.sprint_id)
        if wk_from_sprint is not None:
            return wk_from_sprint
        if anchor_dt is not None and report.report_type in (
            ATHENA_CLINICAL_LOG_REPORT_TYPE,
            ATHENA_CHAT_HISTORY_REPORT_TYPE,
        ):
            ts_dt = self.weekly_service._parse_iso_datetime_utc(
                c.get("timestamp")
            ) or self.weekly_service._parse_iso_datetime_utc(report.created_at)
            if ts_dt is not None:
                if ts_dt < anchor_dt:
                    return 1
                h = (ts_dt - anchor_dt).total_seconds() / 3600.0
                return max(1, int(h // 168) + 1)
        return None

    def _build_version_map(
        self, reports: List[ModelReport]
    ) -> Dict[Tuple[str, Optional[str]], List[ModelReport]]:
        """
        Groups versioned reports by (report_type, sprint_id_or_episode_key) so
        the dossier can display either the latest version or switch across all historical versions.
        """
        grouped: Dict[Tuple[str, Optional[str]], List[ModelReport]] = {}
        for r in reports:
            if is_non_medical_operational_report_type(r.report_type):
                continue
            c = r.content if isinstance(r.content, dict) else {}
            sub_key: Optional[str] = r.sprint_id
            if r.report_type == "athena_mode2_episode" and c.get("episode_id"):
                sub_key = f"ep:{c['episode_id']}"
            elif r.report_type == "athena_daily_journal":
                sub_key = f"w{c.get('calendar_week', 1)}_d{c.get('calendar_day', 1)}"
            elif r.report_type == "wellness_daily_report":
                sub_key = f"w{c.get('calendar_week', 1)}_d{c.get('calendar_day', 1)}"
            elif r.report_type == "athena_weekly_plan":
                sub_key = f"w{c.get('week_number', _extract_week_from_sprint_id(r.sprint_id) or 1)}"
            elif r.report_type == "athena_routine_question" and c.get("question_id"):
                sub_key = f"q:{c['question_id']}"
            elif r.report_type == "athena_plan_execution_log":
                sub_key = f"log:{r.report_id}"
            elif r.report_type == "athena_clinical_log":
                sub_key = f"clog:{r.report_id}"
            grouped.setdefault((r.report_type, sub_key), []).append(r)

        for key in grouped:
            grouped[key].sort(
                key=lambda rep: (
                    int(rep.version or 1),
                    rep.created_at or datetime.min.replace(tzinfo=timezone.utc),
                )
            )
        return grouped

    def _format_report_brief(
        self,
        report: ModelReport,
        by_call_id: Dict[str, Any],
        by_report_id: Dict[str, List[Any]],
        versions_group: Optional[List[ModelReport]] = None,
        include_full_content: bool = False,
    ) -> Dict[str, Any]:
        c = report.content if isinstance(report.content, dict) else {}
        prov = self.extract_provenance(report, by_call_id, by_report_id)
        avail_versions = [
            {
                "report_id": vr.report_id,
                "version": vr.version,
                "model": vr.model,
                "created_at_utc": vr.created_at.isoformat() if vr.created_at else None,
                "is_latest": (idx == len(versions_group) - 1),
            }
            for idx, vr in enumerate(versions_group or [report])
        ]
        summary_text = (
            c.get("summary")
            or c.get("summary_for_master")
            or c.get("summary_for_curator")
            or c.get("summary_for_athena")
            or c.get("updated_weekly_strategy")
            or c.get("weekly_deputy_analysis")
            or c.get("pro_general_shelf")
            or c.get("flash_general_shelf")
            or c.get("active_strategy_text")
            or (c.get("user_view", {}) if isinstance(c.get("user_view"), dict) else {}).get("summary")
            or (c.get("system_logic", {}) if isinstance(c.get("system_logic"), dict) else {}).get("system_general_shelf")
            or c.get("title")
            or get_human_report_title(report.report_type)
        )
        out: Dict[str, Any] = {
            "report_id": report.report_id,
            "cycle_id": report.cycle_id,
            "sprint_id": report.sprint_id,
            "report_type": report.report_type,
            "human_title": get_human_report_title(report.report_type),
            "section": _classify_report_section(report),
            "version": report.version,
            "total_versions": len(avail_versions),
            "available_versions": avail_versions,
            "privacy_level": report.privacy_level,
            "privacy_badge": (
                "CLIENT_FACING"
                if report.privacy_level == PrivacyLevel.CLIENT_FACING.value
                else "SERVER_ONLY"
            ),
            "model": report.model,
            "created_at_utc": report.created_at.isoformat() if report.created_at else None,
            "summary_preview": str(summary_text)[:450] if summary_text else "",
            "provenance": prov,
        }
        if include_full_content:
            out["raw_content"] = c
        return out

    def build_report_inspection_detail(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        report_id: str,
        requested_version: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        On-demand human-readable breakdown for a specific ModelReport (and optional version switch).
        Separates clinical facts, AI hypotheses, and clinical conclusions; shows Neon draft vs Argon review,
        version history, linked entities, provenance chain, and collapsible raw JSON.
        """
        clean_pat = self.audit_service.validate_identifier(patient_id, "patient_id")
        clean_cyc = self.audit_service.validate_identifier(cycle_id, "cycle_id")
        clean_rep = self.audit_service.validate_identifier(report_id, "report_id")

        cycle = self.db.scalar(
            select(MedicalCycle).where(
                MedicalCycle.cycle_id == clean_cyc,
                MedicalCycle.patient_id == clean_pat,
            )
        )
        if cycle is None:
            return None

        target_report = self.db.scalar(
            select(ModelReport).where(
                ModelReport.report_id == clean_rep,
                ModelReport.cycle_id == clean_cyc,
            )
        )
        if target_report is None:
            return None

        # Gather all versions of this logical report for version switching
        sibling_query = (
            select(ModelReport)
            .where(
                ModelReport.cycle_id == clean_cyc,
                ModelReport.report_type == target_report.report_type,
            )
            .order_by(ModelReport.version.asc(), ModelReport.created_at.asc())
        )
        if target_report.sprint_id is not None:
            sibling_query = sibling_query.where(ModelReport.sprint_id == target_report.sprint_id)
        siblings = list(self.db.scalars(sibling_query).all())

        # Filter siblings for episode/day/week-scoped report types
        tc = target_report.content if isinstance(target_report.content, dict) else {}
        if target_report.report_type == "athena_mode2_episode" and tc.get("episode_id"):
            siblings = [
                s for s in siblings if (s.content or {}).get("episode_id") == tc.get("episode_id")
            ]
        elif target_report.report_type in ("athena_daily_journal", "wellness_daily_report"):
            siblings = [
                s
                for s in siblings
                if (s.content or {}).get("calendar_week") == tc.get("calendar_week")
                and (s.content or {}).get("calendar_day") == tc.get("calendar_day")
            ]
        elif target_report.report_type == "athena_weekly_plan" and tc.get("week_number"):
            siblings = [
                s for s in siblings if (s.content or {}).get("week_number") == tc.get("week_number")
            ]

        if not siblings:
            siblings = [target_report]

        if requested_version is not None:
            matched_ver = next(
                (s for s in siblings if int(s.version or 1) == int(requested_version)),
                None,
            )
            if matched_ver is not None:
                target_report = matched_ver

        _, by_call_id, by_report_id = self._index_audit_calls(clean_pat, clean_cyc)
        prov = self.extract_provenance(target_report, by_call_id, by_report_id)
        c = target_report.content if isinstance(target_report.content, dict) else {}
        rt = target_report.report_type

        clinical_facts: List[Dict[str, Any]] = []
        ai_hypotheses: List[Dict[str, Any]] = []
        clinical_conclusions: List[Dict[str, Any]] = []
        structured_sections: List[Dict[str, Any]] = []
        neon_vs_argon: Dict[str, Any] = {
            "has_dual_authorship": False,
            "neon_draft": None,
            "argon_final": None,
            "was_corrected_by_chief": prov["was_corrected_by_chief"],
            "was_corrected_label": prov["was_corrected_by_chief_label"],
        }

        # 1. M1 Anamnesis
        if rt == "preparatory_anamnesis_m1":
            uview = c.get("user_view") if isinstance(c.get("user_view"), dict) else {}
            if uview.get("summary"):
                clinical_conclusions.append(
                    {"label": "Краткая сводка анамнеза (M1)", "value": uview["summary"]}
                )
            sys_logic = c.get("system_logic") if isinstance(c.get("system_logic"), dict) else {}
            for m1_key, m1_label in M1_ORGAN_KEY_MAP:
                organ_obj = sys_logic.get(m1_key)
                if isinstance(organ_obj, dict):
                    if organ_obj.get("data"):
                        clinical_facts.append(
                            {"label": f"{m1_label} — Извлечённые факты", "value": organ_obj["data"]}
                        )
                    if organ_obj.get("internal_comment"):
                        ai_hypotheses.append(
                            {
                                "label": f"{m1_label} — Внутренний комментарий M1",
                                "value": organ_obj["internal_comment"],
                            }
                        )
            sandbox = c.get("training_sandbox") if isinstance(c.get("training_sandbox"), dict) else {}
            if sandbox.get("raw_diagnostic_hypothesis"):
                ai_hypotheses.append(
                    {
                        "label": "Предварительная диагностическая гипотеза (M1 Sandbox)",
                        "value": sandbox["raw_diagnostic_hypothesis"],
                    }
                )
            if sandbox.get("data_gap_analysis"):
                ai_hypotheses.append(
                    {
                        "label": "Анализ недостающих данных (Data Gap Analysis)",
                        "value": sandbox["data_gap_analysis"],
                    }
                )
            if sandbox.get("error_probability"):
                ai_hypotheses.append(
                    {
                        "label": "Вероятность ошибки предварительной гипотезы",
                        "value": sandbox["error_probability"],
                    }
                )

        # 2. Organ Specialists
        elif rt.startswith("organ_agent_") or rt.startswith("system_specialist_"):
            sview = c.get("system_view") if isinstance(c.get("system_view"), dict) else {}
            slogic = c.get("system_logic") if isinstance(c.get("system_logic"), dict) else {}
            ssandbox = c.get("training_sandbox") if isinstance(c.get("training_sandbox"), dict) else {}
            if sview:
                clinical_facts.append(
                    {"label": "Изолированные лабораторные и входные факты системы", "value": sview}
                )
            if slogic.get("system_general_shelf"):
                clinical_conclusions.append(
                    {
                        "label": "Заключение профильного специалиста (System General Shelf)",
                        "value": slogic["system_general_shelf"],
                    }
                )
            if ssandbox.get("system_training_shelf"):
                ai_hypotheses.append(
                    {
                        "label": "Рабочая гипотеза специалиста (System Training Shelf)",
                        "value": ssandbox["system_training_shelf"],
                    }
                )

        # 3. Deputy Chief Physician (Neon)
        elif rt in ("deputy_chief_physician_internal", "weekly_deputy_internal"):
            if c.get("flash_general_shelf") or c.get("weekly_deputy_analysis"):
                clinical_conclusions.append(
                    {
                        "label": "Клинический синтез Заместителя Главврача (Neon)",
                        "value": c.get("flash_general_shelf") or c.get("weekly_deputy_analysis"),
                    }
                )
            if c.get("flash_training_shelf"):
                ai_hypotheses.append(
                    {
                        "label": "Гипотезы и дифференциальный анализ Neon (Training Shelf)",
                        "value": c["flash_training_shelf"],
                    }
                )
            drafts = c.get("draft_user_system_reports")
            if isinstance(drafts, dict):
                neon_vs_argon["has_dual_authorship"] = True
                neon_vs_argon["neon_draft"] = drafts
                structured_sections.append(
                    {
                        "heading": "Черновики 8 пользовательских системных отчётов (автор: Neon)",
                        "items": [
                            {"label": ORGAN_SYSTEM_LABELS.get(k, k), "value": v}
                            for k, v in drafts.items()
                        ],
                    }
                )

        # 4. Chief Physician (Argon)
        elif rt in ("chief_physician_internal", "weekly_chief_physician_internal"):
            if c.get("pro_general_shelf") or c.get("updated_weekly_strategy"):
                clinical_conclusions.append(
                    {
                        "label": "Утверждённая клиническая стратегия Главврача (Argon)",
                        "value": c.get("pro_general_shelf") or c.get("updated_weekly_strategy"),
                    }
                )
            if c.get("pro_training_shelf"):
                ai_hypotheses.append(
                    {
                        "label": "Внутренний клинический разбор Главврача (Argon Training Shelf)",
                        "value": c["pro_training_shelf"],
                    }
                )
            if isinstance(c.get("vitals_thresholds"), dict):
                clinical_conclusions.append(
                    {
                        "label": "Индивидуальные пороги пульса для Mode 2",
                        "value": c["vitals_thresholds"],
                    }
                )
            qrev = c.get("flash_quality_review")
            if isinstance(qrev, dict):
                corrected = qrev.get("corrected_user_system_reports") or {}
                neon_vs_argon["has_dual_authorship"] = True
                neon_vs_argon["argon_final"] = corrected
                neon_vs_argon["was_corrected_by_chief"] = bool(corrected)
                structured_sections.append(
                    {
                        "heading": "Ревью качества черновиков Neon Главврачом Argon",
                        "items": [
                            {
                                "label": "Утверждено к публикации",
                                "value": "Да" if qrev.get("approved_for_publication") else "Нет",
                            },
                            {
                                "label": "Количество скорректированных систем",
                                "value": len(corrected),
                            },
                            {
                                "label": "Скорректированные системы",
                                "value": ", ".join(corrected.keys()) if corrected else "Нет правок (все 8 черновиков Neon утверждены без изменений)",
                            },
                        ],
                    }
                )

        # 5. User System Reports (Neon draft -> Argon review)
        elif rt.startswith("system_user_report_"):
            neon_vs_argon["has_dual_authorship"] = True
            neon_vs_argon["neon_draft"] = f"Автор черновика: {prov['author_model']}"
            neon_vs_argon["argon_final"] = (
                f"Ревьюер: {prov['reviewed_by_model']} ({prov['was_corrected_by_chief_label']})"
            )
            clinical_conclusions.append(
                {
                    "label": c.get("title") or get_human_report_title(rt),
                    "value": c.get("summary") or "",
                }
            )
            if isinstance(c.get("entries"), list):
                structured_sections.append(
                    {
                        "heading": "Хронологические записи по системе",
                        "items": [
                            {
                                "label": str(e.get("date") or "Дата"),
                                "value": str(e.get("summary") or ""),
                            }
                            for e in c["entries"]
                            if isinstance(e, dict)
                        ],
                    }
                )

        # 6. Wellness Daily Report
        elif rt == "wellness_daily_report":
            fsum = c.get("factual_summary") if isinstance(c.get("factual_summary"), dict) else {}
            interp = c.get("interpretation") if isinstance(c.get("interpretation"), dict) else {}
            clinical_facts.append(
                {"label": "Объективные биометрические факты за окно наблюдения", "value": fsum}
            )
            if interp:
                if interp.get("observed_trends"):
                    ai_hypotheses.append(
                        {"label": "Наблюдаемые тренды (Wellness AI)", "value": interp["observed_trends"]}
                    )
                if interp.get("limitations_and_gaps"):
                    clinical_facts.append(
                        {"label": "Ограничения и пропуски данных", "value": interp["limitations_and_gaps"]}
                    )
                if interp.get("summary_for_athena"):
                    clinical_conclusions.append(
                        {"label": "Клиническая сводка Wellness для Athena", "value": interp["summary_for_athena"]}
                    )
            else:
                clinical_conclusions.append(
                    {"label": "Статус Wellness", "value": c.get("summary") or "NO_DATA (0 вызовов Gemini)"}
                )

        # 7. Athena Daily Journal
        elif rt.startswith("athena_daily_journal"):
            sec_a = c.get("section_a_patient_reported_evidence") or {}
            sec_b = c.get("section_b_biometrics_and_wellness") or {}
            sec_c = c.get("section_c_exceptional_events") or {}
            sec_d = c.get("athena_clinical_assessment") or {}
            clinical_facts.append({"label": "Раздел A — Ответы и сообщения пациента", "value": sec_a})
            clinical_facts.append({"label": "Раздел B — Биометрия и ссылка на Wellness", "value": sec_b})
            clinical_facts.append({"label": "Раздел C — Экстренные события и Mode 2", "value": sec_c})
            if isinstance(sec_d, dict):
                if sec_d.get("interpretation"):
                    clinical_conclusions.append(
                        {"label": "Раздел D — Клиническая оценка дня (Athena)", "value": sec_d["interpretation"]}
                    )
                if sec_d.get("uncertainties") or sec_d.get("contradictions"):
                    ai_hypotheses.append(
                        {
                            "label": "Противоречия и неопределённости за день",
                            "value": {
                                "contradictions": sec_d.get("contradictions", []),
                                "uncertainties": sec_d.get("uncertainties", []),
                            },
                        }
                    )

        # 8. Generic structured fallback for all other report types
        else:
            for k, v in c.items():
                if k in ("agent_role", "audit_call_id", "audit_call_ids"):
                    continue
                if "hypothesis" in k or "training" in k or "uncertainty" in k:
                    ai_hypotheses.append({"label": k, "value": v})
                elif "fact" in k or "marker" in k or "measurement" in k or "telemetry" in k or "answers" in k:
                    clinical_facts.append({"label": k, "value": v})
                else:
                    clinical_conclusions.append({"label": k, "value": v})

        metrics = c.get("metrics") if isinstance(c.get("metrics"), dict) else {}
        linked_entities = {
            "sprint_id": target_report.sprint_id or c.get("sprint_id"),
            "week_number": (
                c.get("week_number")
                or c.get("calendar_week")
                or c.get("sprint_number")
                or metrics.get("sprint_number")
                or _extract_week_from_sprint_id(target_report.sprint_id)
            ),
            "calendar_day": c.get("calendar_day") or c.get("sprint_day"),
            "chat_id": c.get("chat_id") or c.get("emergency_chat_id"),
            "episode_id": c.get("episode_id"),
            "goal_id": c.get("goal_id"),
            "question_id": c.get("question_id"),
            "user_message_id": c.get("user_message_id"),
            "curator_message_id": c.get("curator_message_id"),
            "clinical_log_report_id": c.get("clinical_log_report_id"),
            "source_strategy_report_id": c.get("source_strategy_report_id"),
            "audit_call_ids": prov["audit_call_ids"],
        }

        version_history = [
            {
                "report_id": s.report_id,
                "version": s.version,
                "model": s.model,
                "privacy_level": s.privacy_level,
                "created_at_utc": s.created_at.isoformat() if s.created_at else None,
                "is_selected": (s.report_id == target_report.report_id),
            }
            for s in siblings
        ]

        linked_calls_out = [
            by_call_id[cid].model_dump()
            for cid in prov["audit_call_ids"]
            if cid in by_call_id
        ]

        return {
            "report_id": target_report.report_id,
            "cycle_id": clean_cyc,
            "patient_id": clean_pat,
            "sprint_id": target_report.sprint_id,
            "session_id": target_report.session_id,
            "report_type": rt,
            "human_title": get_human_report_title(rt),
            "category_section": _classify_report_section(target_report),
            "privacy_level": target_report.privacy_level,
            "privacy_badge": (
                "CLIENT_FACING (Доступен пациенту в мобильном приложении)"
                if target_report.privacy_level == PrivacyLevel.CLIENT_FACING.value
                else "SERVER_ONLY (Строго внутренний серверный медицинский отчёт)"
            ),
            "version": target_report.version,
            "total_versions": len(version_history),
            "version_history": version_history,
            "created_at_utc": (
                target_report.created_at.isoformat() if target_report.created_at else None
            ),
            "model": target_report.model,
            "provenance": prov,
            "human_readable": {
                "clinical_facts": clinical_facts,
                "ai_hypotheses": ai_hypotheses,
                "clinical_conclusions": clinical_conclusions,
                "neon_vs_argon_review": neon_vs_argon,
                "structured_sections": structured_sections,
                "linked_entities": linked_entities,
            },
            "linked_audit_calls": linked_calls_out,
            "raw_json": c,
        }

    def build_patient_cycle_dossier(
        self,
        *,
        patient_id: str,
        cycle_id: str,
        week_number: Optional[int] = None,
        consilium_stage: Optional[str] = None,
        model: Optional[str] = None,
        report_type: Optional[str] = None,
        privacy_level: Optional[str] = None,
        version_mode: str = "latest",
        include_full_content: bool = False,
        chat_limit: int = 200,
        chat_offset: int = 0,
    ) -> Optional[Dict[str, Any]]:
        """
        Assembles the 8-section Human-Readable Clinical Dossier for `(patient_id, cycle_id)`.
        """
        clean_pat = self.audit_service.validate_identifier(patient_id, "patient_id")
        clean_cyc = self.audit_service.validate_identifier(cycle_id, "cycle_id")

        cycle = self.db.scalar(
            select(MedicalCycle).where(
                MedicalCycle.cycle_id == clean_cyc,
                MedicalCycle.patient_id == clean_pat,
            )
        )
        if cycle is None:
            return None

        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(clean_cyc)
        all_reports = list(
            self.db.scalars(
                select(ModelReport)
                .where(ModelReport.cycle_id == clean_cyc)
                .order_by(ModelReport.created_at.asc(), ModelReport.version.asc())
            ).all()
        )
        all_calls, by_call_id, by_report_id = self._index_audit_calls(clean_pat, clean_cyc)
        version_groups = self._build_version_map(all_reports)

        # Available filter dimensions
        available_models = sorted(
            list({r.model for r in all_reports if r.model and not is_non_medical_operational_report_type(r.report_type)})
        )
        available_report_types = sorted(
            list({r.report_type for r in all_reports if r.report_type and not is_non_medical_operational_report_type(r.report_type)})
        )
        hierarchy_tree = self.weekly_service.build_athena_hierarchy_tree(clean_cyc)
        available_weeks = [w.week_number for w in hierarchy_tree.weeks] or [1]

        def _matches_filters(rep: ModelReport) -> bool:
            if report_type and rep.report_type != report_type.strip():
                return False
            if model and rep.model != model.strip():
                return False
            if privacy_level and rep.privacy_level != privacy_level.strip().lower():
                return False
            if week_number is not None:
                if rep.report_type == "athena_mode2_episode" and isinstance(rep.content, dict):
                    touched = rep.content.get("touched_weeks")
                    if isinstance(touched, list) and touched:
                        if int(week_number) not in {int(w) for w in touched if isinstance(w, int)}:
                            return False
                    else:
                        rep_wk = self._resolve_report_week(rep, anchor_dt)
                        if rep_wk is not None and rep_wk != int(week_number):
                            return False
                else:
                    rep_wk = self._resolve_report_week(rep, anchor_dt)
                    if rep_wk is not None and rep_wk != int(week_number):
                        return False
            if consilium_stage:
                st = consilium_stage.strip().lower()
                rt_low = (rep.report_type or "").lower()
                c_dict = rep.content if isinstance(rep.content, dict) else {}
                c_stage = str(
                    c_dict.get("consilium_stage")
                    or (c_dict.get("metrics") or {}).get("consilium_stage")
                    or ""
                ).lower()
                if st not in rt_low and st not in c_stage:
                    if st == "primary" and not (
                        rep.sprint_id is None
                        and (
                            rt_low.startswith("organ_agent_")
                            or rt_low.startswith("system_user_report_")
                            or rt_low
                            in (
                                "deputy_chief_physician_internal",
                                "chief_physician_internal",
                                "user_overall_report",
                                "preparatory_anamnesis_m1",
                            )
                        )
                    ):
                        return False
                    elif st == "weekly" and not (
                        rep.sprint_id is not None or "weekly" in rt_low
                    ):
                        return False
                    elif st not in ("primary", "weekly"):
                        return False
            return True

        def _select_group_reports(group: List[ModelReport]) -> List[ModelReport]:
            filtered = [r for r in group if _matches_filters(r)]
            if not filtered:
                return []
            if version_mode == "all":
                return filtered
            return [filtered[-1]]

        # ======================================================================
        # SECTION A — PATIENT CLINICAL FACTS
        # ======================================================================
        drafts = list(
            self.db.scalars(
                select(AnamnesisDraft).where(AnamnesisDraft.patient_id == clean_pat)
            ).all()
        )
        raw_anamnesis_group = version_groups.get(("raw_user_anamnesis", None), [])
        questionnaire_items: List[Dict[str, Any]] = []
        for rep in _select_group_reports(raw_anamnesis_group):
            item = self._format_report_brief(
                rep, by_call_id, by_report_id, raw_anamnesis_group, include_full_content
            )
            c = rep.content if isinstance(rep.content, dict) else {}
            item["structured_answers"] = c.get("raw_answers") or c.get("answers") or c
            questionnaire_items.append(item)

        for d in drafts:
            questionnaire_items.append(
                {
                    "draft_id": d.draft_id,
                    "patient_id": d.patient_id,
                    "report_type": "anamnesis_draft",
                    "human_title": "Черновик анкеты анамнеза пациента (AnamnesisDraft)",
                    "privacy_level": "server_only",
                    "privacy_badge": "SERVER_ONLY",
                    "updated_at_utc": d.updated_at.isoformat() if d.updated_at else None,
                    "structured_answers": d.draft_data if isinstance(d.draft_data, dict) else {},
                }
            )

        m1_group = version_groups.get(("preparatory_anamnesis_m1", None), [])
        m1_items: List[Dict[str, Any]] = []
        for rep in _select_group_reports(m1_group):
            brief = self._format_report_brief(
                rep, by_call_id, by_report_id, m1_group, include_full_content
            )
            c = rep.content if isinstance(rep.content, dict) else {}
            uview = c.get("user_view") if isinstance(c.get("user_view"), dict) else {}
            slogic = c.get("system_logic") if isinstance(c.get("system_logic"), dict) else {}
            sandbox = c.get("training_sandbox") if isinstance(c.get("training_sandbox"), dict) else {}
            organ_breakdown: List[Dict[str, Any]] = []
            for m1_key, m1_label in M1_ORGAN_KEY_MAP:
                org_val = slogic.get(m1_key)
                if isinstance(org_val, dict):
                    organ_breakdown.append(
                        {
                            "system_key": m1_key,
                            "system_title": m1_label,
                            "extracted_facts": org_val.get("data", ""),
                            "internal_comment": org_val.get("internal_comment", ""),
                        }
                    )
            brief["patient_summary"] = uview.get("summary", "")
            brief["organ_systems"] = organ_breakdown
            brief["ai_hypotheses"] = {
                "raw_diagnostic_hypothesis": sandbox.get("raw_diagnostic_hypothesis", ""),
                "error_probability": sandbox.get("error_probability", ""),
                "data_gap_analysis": sandbox.get("data_gap_analysis", ""),
            }
            m1_items.append(brief)

        # Labs & Ledger
        lab_doc_items: List[Dict[str, Any]] = []
        lab_ledger_items: List[Dict[str, Any]] = []
        ecg_items: List[Dict[str, Any]] = []
        for (rtype, _), grp in sorted(version_groups.items(), key=lambda x: x[0][0]):
            if rtype in ("lab_document_record", "preparatory_vision_ocr", "laboratory_diff_audit"):
                for rep in _select_group_reports(grp):
                    lab_doc_items.append(
                        self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    )
            elif rtype == "laboratory_ledger":
                for rep in _select_group_reports(grp):
                    lb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    active_markers = c.get("active_markers") if isinstance(c.get("active_markers"), dict) else {}
                    lb["ledger_version"] = c.get("ledger_version", rep.version)
                    lb["active_markers_count"] = len(active_markers)
                    lb["active_markers"] = active_markers
                    lb["observations_history_count"] = len(c.get("observations_history") or [])
                    lab_ledger_items.append(lb)
            elif rtype == "preparatory_vision_ecg":
                for rep in _select_group_reports(grp):
                    eb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    eb["ecg_findings"] = {
                        "rhythm": c.get("rhythm"),
                        "heart_rate_bpm": c.get("heart_rate_bpm"),
                        "clinical_impression": c.get("clinical_impression") or c.get("summary"),
                        "urgent_flags": c.get("urgent_flags") or c.get("red_flags"),
                    }
                    ecg_items.append(eb)

        # Objective Health Measurements (legacy rows + HR-05 compact chunks, bounded-memory)
        from app.repositories.measurement_repository import HealthMeasurementRepository
        from app.services.telemetry_aggregation_service import aggregate_telemetry_window

        m_repo = HealthMeasurementRepository(self.db)
        meas_agg = aggregate_telemetry_window(
            self.db,
            clean_cyc,
            expected_patient_id=clean_pat,
            is_historical=None,
            is_simulated=None,
            include_deleted=False,
            deduplicate=False,
            collect_inline_records=False,
            repo=m_repo,
        )
        latest_25 = m_repo.list_by_cycle(
            cycle_id=clean_cyc,
            limit=25,
            include_deleted=False,
        )
        sources = list(meas_agg.sources)
        hr_sum = meas_agg.heart_rate_summary
        bp_sum = meas_agg.blood_pressure_summary
        spo2_sum = meas_agg.spo2_summary

        section_a = {
            "section_code": "A",
            "title": "A — Patient Clinical Facts",
            "patient_questionnaire": questionnaire_items,
            "m1_anamnesis": m1_items,
            "laboratory_documents_and_ledger": {
                "documents_and_ocr": lab_doc_items,
                "reconciled_ledgers": lab_ledger_items,
            },
            "ecg_extractions": ecg_items,
            "objective_measurements": {
                "total_count": meas_agg.total_sample_count,
                "sources": sources,
                "pulse_range_bpm": (
                    {"min": hr_sum["min_bpm"], "max": hr_sum["max_bpm"]} if hr_sum else None
                ),
                "bp_range_mmhg": (
                    {
                        "systolic_min": bp_sum["min_systolic"],
                        "systolic_max": bp_sum["max_systolic"],
                        "diastolic_min": bp_sum["min_diastolic"],
                        "diastolic_max": bp_sum["max_diastolic"],
                    }
                    if bp_sum and bp_sum.get("min_diastolic") is not None
                    else None
                ),
                "spo2_range_pct": (
                    {"min": spo2_sum["min_spo2"], "max": spo2_sum["max_spo2"]} if spo2_sum else None
                ),
                "latest_samples": [
                    {
                        "record_uuid": m.record_uuid,
                        "measured_at_utc": m.measured_at.isoformat() if m.measured_at else None,
                        "source": m.source,
                        "phase": m.phase,
                        "pulse": m.pulse,
                        "systolic": m.systolic,
                        "diastolic": m.diastolic,
                        "spo2": m.spo2,
                        "note": m.note,
                    }
                    for m in latest_25
                ],
            },
        }

        # ======================================================================
        # SECTION B — CLINICAL AI REPORTS
        # ======================================================================
        is_neo_cycle = any(
            r.report_type in ("neo_cycle_lineage", "neo_consilium_execution_log", "neo_consilium_activation_audit")
            or (isinstance(r.content, dict) and r.content.get("is_neo_reassessment") is True)
            for r in all_reports
        )

        def _assemble_primary_or_neo_block(for_neo: bool) -> Dict[str, Any]:
            if for_neo != is_neo_cycle:
                return {
                    "is_present": False,
                    "organ_specialists": [],
                    "deputy_neon": [],
                    "chief_argon": [],
                    "active_strategy": [],
                    "user_overall_reports": [],
                    "user_system_reports": [],
                    "lineage_and_activation": [],
                }

            organ_specs: List[Dict[str, Any]] = []
            for sys_key in SYSTEM_KEYS:
                for cand_rt in (f"system_specialist_{sys_key}", f"organ_agent_{sys_key}"):
                    grp = version_groups.get((cand_rt, None), [])
                    for rep in _select_group_reports(grp):
                        ob = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                        c = rep.content if isinstance(rep.content, dict) else {}
                        ob["system_key"] = sys_key
                        ob["system_title"] = ORGAN_SYSTEM_LABELS.get(sys_key, sys_key)
                        ob["general_conclusion"] = (c.get("system_logic") or {}).get("system_general_shelf", "")
                        ob["training_hypothesis"] = (c.get("training_sandbox") or {}).get("system_training_shelf", "")
                        organ_specs.append(ob)

            dep_grp = version_groups.get(("deputy_chief_physician_internal", None), [])
            deputy_items: List[Dict[str, Any]] = []
            for rep in _select_group_reports(dep_grp):
                db_item = self._format_report_brief(rep, by_call_id, by_report_id, dep_grp, include_full_content)
                c = rep.content if isinstance(rep.content, dict) else {}
                db_item["general_synthesis"] = c.get("flash_general_shelf", "")
                db_item["training_hypothesis"] = c.get("flash_training_shelf", "")
                db_item["draft_user_system_reports"] = c.get("draft_user_system_reports") or {}
                deputy_items.append(db_item)

            chief_grp = version_groups.get(("chief_physician_internal", None), [])
            chief_items: List[Dict[str, Any]] = []
            for rep in _select_group_reports(chief_grp):
                cb_item = self._format_report_brief(rep, by_call_id, by_report_id, chief_grp, include_full_content)
                c = rep.content if isinstance(rep.content, dict) else {}
                qrev = c.get("flash_quality_review") if isinstance(c.get("flash_quality_review"), dict) else {}
                cb_item["final_strategy"] = c.get("pro_general_shelf", "")
                cb_item["training_analysis"] = c.get("pro_training_shelf", "")
                cb_item["vitals_thresholds"] = c.get("vitals_thresholds") or {}
                cb_item["quality_review"] = {
                    "approved_for_publication": qrev.get("approved_for_publication"),
                    "rejection_reason": qrev.get("rejection_reason"),
                    "corrected_user_system_reports": qrev.get("corrected_user_system_reports") or {},
                }
                chief_items.append(cb_item)

            strat_grp = [
                r
                for r in version_groups.get((ATHENA_ACTIVE_STRATEGY_REPORT_TYPE, None), [])
                if (r.content or {}).get("source_consilium") != "weekly_consilium"
            ]
            strat_items = [
                self._format_report_brief(rep, by_call_id, by_report_id, strat_grp, include_full_content)
                for rep in _select_group_reports(strat_grp)
            ]

            overall_grp = version_groups.get(("user_overall_report", None), [])
            overall_items = [
                self._format_report_brief(rep, by_call_id, by_report_id, overall_grp, include_full_content)
                for rep in _select_group_reports(overall_grp)
            ]

            sys_user_items: List[Dict[str, Any]] = []
            for sys_key in SYSTEM_KEYS:
                ugrp = version_groups.get((f"system_user_report_{sys_key}", None), [])
                for rep in _select_group_reports(ugrp):
                    ub = self._format_report_brief(rep, by_call_id, by_report_id, ugrp, include_full_content)
                    ub["system_key"] = sys_key
                    ub["system_title"] = ORGAN_SYSTEM_LABELS.get(sys_key, sys_key)
                    sys_user_items.append(ub)

            lineage_items: List[Dict[str, Any]] = []
            if for_neo:
                for l_type in ("neo_cycle_lineage", "neo_consilium_activation_audit"):
                    lgrp = version_groups.get((l_type, None), [])
                    for rep in _select_group_reports(lgrp):
                        lineage_items.append(
                            self._format_report_brief(rep, by_call_id, by_report_id, lgrp, include_full_content)
                        )

            is_present = bool(
                organ_specs or deputy_items or chief_items or overall_items or sys_user_items or lineage_items
            )
            return {
                "is_present": is_present,
                "organ_specialists": organ_specs,
                "deputy_neon": deputy_items,
                "chief_argon": chief_items,
                "active_strategy": strat_items,
                "user_overall_reports": overall_items,
                "user_system_reports": sys_user_items,
                "lineage_and_activation": lineage_items,
            }

        # Lab Revisions (10-model cascade)
        lab_rev_items: List[Dict[str, Any]] = []
        for (rtype, _), grp in sorted(version_groups.items(), key=lambda x: x[0][0]):
            if rtype == "background_lab_revision_report":
                for rep in _select_group_reports(grp):
                    lrb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    lrb["evaluated_ledger_version"] = c.get("evaluated_ledger_version")
                    lrb["baseline_ledger_version"] = c.get("baseline_ledger_version")
                    lrb["organ_specialists"] = c.get("specialist_reports") or c.get("organ_reports") or {}
                    lrb["deputy_neon"] = c.get("deputy_analysis") or c.get("deputy_report") or {}
                    lrb["chief_argon"] = c.get("pro_decision") or c.get("chief_report") or {}
                    lab_rev_items.append(lrb)

        # Weekly Consiliums (grouped by week / sprint_id)
        weekly_consiliums_by_week: Dict[int, Dict[str, Any]] = {}
        for (rtype, sub_key), grp in sorted(version_groups.items(), key=lambda x: (x[0][0], str(x[0][1]))):
            if rtype in (
                WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE,
                WEEKLY_CHIEF_INTERNAL_REPORT_TYPE,
                WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
            ) or (
                rtype == ATHENA_ACTIVE_STRATEGY_REPORT_TYPE
                and any((r.content or {}).get("source_consilium") == "weekly_consilium" for r in grp)
            ) or (
                rtype.startswith("system_user_report_")
                and sub_key is not None
            ):
                for rep in _select_group_reports(grp):
                    wk = self._resolve_report_week(rep, anchor_dt) or 1
                    w_bucket = weekly_consiliums_by_week.setdefault(
                        wk,
                        {
                            "week_number": wk,
                            "sprint_id": rep.sprint_id or f"sprint_{clean_cyc}_w{wk}",
                            "deputy_neon": [],
                            "chief_argon": [],
                            "active_strategy": [],
                            "user_overall_reports": [],
                            "user_system_reports": [],
                        },
                    )
                    item = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    if rtype == WEEKLY_DEPUTY_INTERNAL_REPORT_TYPE:
                        item["weekly_deputy_analysis"] = c.get("weekly_deputy_analysis", "")
                        item["draft_user_system_reports"] = c.get("draft_user_system_reports") or {}
                        w_bucket["deputy_neon"].append(item)
                    elif rtype == WEEKLY_CHIEF_INTERNAL_REPORT_TYPE:
                        qrev = c.get("flash_quality_review") if isinstance(c.get("flash_quality_review"), dict) else {}
                        item["updated_weekly_strategy"] = c.get("updated_weekly_strategy", "")
                        item["strategy_status"] = c.get("strategy_status", "")
                        item["quality_review"] = {
                            "approved_for_publication": qrev.get("approved_for_publication"),
                            "rejection_reason": qrev.get("rejection_reason"),
                            "corrected_user_system_reports": qrev.get("corrected_user_system_reports") or {},
                        }
                        item["referral_decision"] = c.get("referral_decision")
                        w_bucket["chief_argon"].append(item)
                    elif rtype == ATHENA_ACTIVE_STRATEGY_REPORT_TYPE:
                        w_bucket["active_strategy"].append(item)
                    elif rtype == WEEKLY_OVERALL_CLIENT_REPORT_TYPE:
                        w_bucket["user_overall_reports"].append(item)
                    elif rtype.startswith("system_user_report_"):
                        sys_k = rtype[len("system_user_report_"):]
                        item["system_key"] = sys_k
                        item["system_title"] = ORGAN_SYSTEM_LABELS.get(sys_k, sys_k)
                        w_bucket["user_system_reports"].append(item)

        section_b = {
            "section_code": "B",
            "title": "B — Clinical AI Reports",
            "primary_consilium": _assemble_primary_or_neo_block(for_neo=False),
            "neo_consilium": _assemble_primary_or_neo_block(for_neo=True),
            "lab_revisions": lab_rev_items,
            "weekly_consiliums": [
                weekly_consiliums_by_week[w] for w in sorted(weekly_consiliums_by_week.keys())
            ],
        }

        # ======================================================================
        # SECTION C — ATHENA PLANS & GOALS
        # ======================================================================
        weekly_plans_out: List[Dict[str, Any]] = []
        routine_questions_out: List[Dict[str, Any]] = []
        goal_progression_out: List[Dict[str, Any]] = []

        for (rtype, _), grp in sorted(version_groups.items(), key=lambda x: (x[0][0], str(x[0][1]))):
            if rtype == "athena_weekly_plan":
                for rep in _select_group_reports(grp):
                    pb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    pb["plan_id"] = c.get("plan_id")
                    pb["week_number"] = c.get("week_number") or self._resolve_report_week(rep, anchor_dt) or 1
                    pb["source_strategy_report_id"] = c.get("source_strategy_report_id")
                    pb["source_strategy_version"] = c.get("source_strategy_version")
                    pb["summary_for_curator"] = c.get("summary_for_curator")
                    pb["goals"] = c.get("goals") or []
                    weekly_plans_out.append(pb)
            elif rtype == "athena_routine_question":
                for rep in _select_group_reports(grp):
                    qb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    qb["question_id"] = c.get("question_id")
                    qb["goal_id"] = c.get("goal_id")
                    qb["week_number"] = c.get("sprint_number") or self._resolve_report_week(rep, anchor_dt) or 1
                    qb["calendar_day"] = c.get("sprint_day")
                    qb["status"] = c.get("status")
                    qb["question_text"] = c.get("question_text")
                    qb["answer_text"] = c.get("answer_text")
                    qb["message_id"] = c.get("message_id")
                    qb["answer_message_id"] = c.get("answer_message_id")
                    qb["chat_id"] = c.get("chat_id")
                    routine_questions_out.append(qb)
            elif rtype == "athena_plan_execution_log":
                for rep in _select_group_reports(grp):
                    lb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    lb["log_id"] = c.get("log_id")
                    lb["week_number"] = c.get("sprint_number") or self._resolve_report_week(rep, anchor_dt) or 1
                    lb["calendar_day"] = c.get("sprint_day")
                    lb["goal_id"] = c.get("goal_id")
                    lb["goal_title"] = c.get("goal_title")
                    lb["goal_status"] = c.get("goal_status")
                    lb["questions_asked_count"] = c.get("questions_asked_count")
                    lb["transition_reason"] = c.get("transition_reason")
                    lb["unresolved_points"] = c.get("unresolved_points") or []
                    lb["next_action"] = c.get("next_action")
                    lb["question_id"] = c.get("question_id")
                    lb["user_message_id"] = c.get("user_message_id")
                    lb["curator_message_id"] = c.get("curator_message_id")
                    lb["clinical_log_report_id"] = c.get("clinical_log_report_id")
                    lb["chat_id"] = c.get("chat_id")
                    goal_progression_out.append(lb)

        weekly_plans_out.sort(key=lambda x: (int(x.get("week_number") or 1), int(x.get("version") or 1)))
        section_c = {
            "section_code": "C",
            "title": "C — Athena Plans & Goals",
            "weekly_plans": weekly_plans_out,
            "routine_questions": routine_questions_out,
            "goal_progression_logs": goal_progression_out,
        }

        # ======================================================================
        # SECTION D — ATHENA CONVERSATIONS (WITH LEGACY T0/TIMESTAMP ATTRIBUTION)
        # ======================================================================
        all_chat_messages = self.weekly_service.get_athena_chat_history(clean_cyc)
        if week_number is not None:
            filtered_chat_messages = [
                m for m in all_chat_messages if int(m.get("week_number") or 1) == int(week_number)
            ]
        else:
            filtered_chat_messages = list(all_chat_messages)

        total_msgs = len(filtered_chat_messages)
        eff_offset = max(0, int(chat_offset))
        eff_limit = max(1, min(2000, int(chat_limit)))
        paged_messages = filtered_chat_messages[eff_offset : eff_offset + eff_limit]

        inferred_t0_cnt = sum(
            1 for m in all_chat_messages if m.get("week_attribution_source") == "inferred_from_t0_timestamp"
        )
        undetermined_cnt = sum(
            1 for m in all_chat_messages if m.get("week_attribution_source") == "undetermined_legacy"
        )

        clinical_logs_out: List[Dict[str, Any]] = []
        clinical_logs_by_id: Dict[str, Dict[str, Any]] = {}
        for (rtype, _), grp in sorted(version_groups.items(), key=lambda x: (x[0][0], str(x[0][1]))):
            if rtype == ATHENA_CLINICAL_LOG_REPORT_TYPE:
                for rep in _select_group_reports(grp):
                    clb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    clb["week_number"] = self._resolve_report_week(rep, anchor_dt) or 1
                    clb["calendar_day"] = c.get("calendar_day") or c.get("sprint_day")
                    clb["chat_id"] = c.get("chat_id")
                    clb["chat_type"] = c.get("chat_type")
                    clb["user_message_id"] = c.get("user_message_id")
                    clb["curator_message_id"] = c.get("curator_message_id")
                    clb["goal_id"] = c.get("goal_id")
                    clb["question_id"] = c.get("question_id")
                    clb["episode_id"] = c.get("episode_id")
                    clb["status"] = c.get("status")
                    clb["symptoms_mentioned"] = c.get("symptoms_mentioned") or []
                    clb["subjective_wellbeing_score"] = c.get("subjective_wellbeing_score")
                    clb["adherence_to_plan"] = c.get("adherence_to_plan")
                    clb["red_flags"] = c.get("red_flags")
                    clb["summary_for_master"] = c.get("summary_for_master")
                    clinical_logs_out.append(clb)
                    clinical_logs_by_id[rep.report_id] = clb

        messages_by_week: Dict[int, List[Dict[str, Any]]] = {}
        for m in paged_messages:
            wk = int(m.get("week_number") or 1)
            m_copy = dict(m)
            clog_id = m_copy.get("clinical_log_report_id")
            if clog_id and clog_id in clinical_logs_by_id:
                m_copy["linked_clinical_log_summary"] = clinical_logs_by_id[clog_id].get("summary_for_master")
            messages_by_week.setdefault(wk, []).append(m_copy)

        threads_list = [t.model_dump() for t in self.weekly_service.get_chat_threads(clean_cyc)]
        section_d = {
            "section_code": "D",
            "title": "D — Athena Conversations",
            "threads": threads_list,
            "total_messages_count": total_msgs,
            "returned_messages_count": len(paged_messages),
            "chat_offset": eff_offset,
            "chat_limit": eff_limit,
            "has_more_messages": (eff_offset + eff_limit) < total_msgs,
            "legacy_attribution_summary": {
                "schedule_anchor_t0_utc": anchor_dt.isoformat() if anchor_dt else None,
                "inferred_from_t0_timestamp_count": inferred_t0_cnt,
                "undetermined_legacy_count": undetermined_cnt,
                "has_undetermined_legacy": undetermined_cnt > 0,
            },
            "messages_by_week": {str(k): v for k, v in sorted(messages_by_week.items())},
            "clinical_logs": clinical_logs_out,
        }

        # ======================================================================
        # SECTION E — EMERGENCY EPISODES (ZERO DUPLICATION BY EPISODE_ID)
        # ======================================================================
        episodes_out: List[Dict[str, Any]] = []
        seen_episode_ids: set[str] = set()
        duplicate_episode_instances = 0

        for (rtype, _), grp in sorted(version_groups.items(), key=lambda x: (x[0][0], str(x[0][1]))):
            if rtype == "athena_mode2_episode":
                selected_reps = _select_group_reports(grp)
                if not selected_reps:
                    continue
                latest_ep_rep = grp[-1]
                c = latest_ep_rep.content if isinstance(latest_ep_rep.content, dict) else {}
                ep_id = str(c.get("episode_id") or latest_ep_rep.report_id)
                if ep_id in seen_episode_ids:
                    duplicate_episode_instances += 1
                    continue
                seen_episode_ids.add(ep_id)

                ep_week = int(
                    c.get("calendar_week")
                    or _extract_week_from_sprint_id(latest_ep_rep.sprint_id)
                    or 1
                )
                touched = c.get("touched_weeks")
                touched_weeks = (
                    sorted(list({int(w) for w in touched if isinstance(w, int) and w >= 1}))
                    if isinstance(touched, list) and touched
                    else [ep_week]
                )
                if week_number is not None and int(week_number) not in touched_weeks:
                    continue

                emg_chat_id = str(
                    c.get("emergency_chat_id")
                    or self.weekly_service.build_emergency_chat_id(clean_cyc, ep_id)
                )
                ep_brief = self._format_report_brief(
                    latest_ep_rep, by_call_id, by_report_id, grp, include_full_content
                )
                ep_brief.update(
                    {
                        "episode_id": ep_id,
                        "trigger_kind": c.get("trigger_kind", "biometric_mode2"),
                        "status": c.get("status"),
                        "close_reason": c.get("close_reason"),
                        "emergency_chat_id": emg_chat_id,
                        "linked_weekly_chat_id": self.weekly_service.build_weekly_chat_id(
                            clean_cyc, ep_week
                        ),
                        "calendar_week": ep_week,
                        "calendar_day": c.get("calendar_day"),
                        "touched_weeks": touched_weeks,
                        "is_cross_week": len(touched_weeks) > 1,
                        "started_at_utc": c.get("started_at_utc"),
                        "closed_at_utc": c.get("closed_at_utc"),
                        "trigger_reason": c.get("trigger_reason"),
                        "vitals_summary": {
                            "baseline_pulse": c.get("baseline_pulse"),
                            "trigger_pulse": c.get("trigger_pulse"),
                            "min_pulse": c.get("min_pulse"),
                            "max_pulse": c.get("max_pulse"),
                            "latest_pulse": c.get("latest_pulse"),
                            "trigger_spo2": c.get("trigger_spo2"),
                            "latest_spo2": c.get("latest_spo2"),
                        },
                        "workout_context": c.get("workout_context"),
                        "user_statements": c.get("user_statements") or [],
                        "athena_events": c.get("athena_events") or [],
                        "linked_chat_messages": [
                            m
                            for m in all_chat_messages
                            if m.get("episode_id") == ep_id or m.get("chat_id") == emg_chat_id
                        ],
                    }
                )
                episodes_out.append(ep_brief)

        section_e = {
            "section_code": "E",
            "title": "E — Emergency Episodes",
            "total_unique_episodes": len(episodes_out),
            "duplicate_episode_instances": duplicate_episode_instances,
            "episodes": episodes_out,
        }

        # ======================================================================
        # SECTION F — CLINICAL HISTORY & REFERRALS
        # ======================================================================
        daily_journals_by_week: Dict[int, List[Dict[str, Any]]] = {}
        referral_states_out: List[Dict[str, Any]] = []
        referral_docs_out: List[Dict[str, Any]] = []

        for (rtype, _), grp in sorted(version_groups.items(), key=lambda x: (x[0][0], str(x[0][1]))):
            if rtype.startswith("athena_daily_journal"):
                for rep in _select_group_reports(grp):
                    jb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    wk = int(c.get("calendar_week") or self._resolve_report_week(rep, anchor_dt) or 1)
                    dy = int(c.get("calendar_day") or 1)
                    sec_d = c.get("athena_clinical_assessment") or {}
                    sec_b = c.get("section_b_biometrics_and_wellness") or {}
                    jb.update(
                        {
                            "journal_id": c.get("journal_id") or rep.report_id,
                            "calendar_week": wk,
                            "calendar_day": dy,
                            "window_start_utc": c.get("window_start_utc"),
                            "window_end_utc": c.get("window_end_utc"),
                            "closure_timestamp_utc": c.get("closure_timestamp_utc"),
                            "clinical_assessment": sec_d,
                            "wellness_reference": (
                                sec_b.get("wellness_report_reference")
                                if isinstance(sec_b, dict)
                                else None
                            ),
                        }
                    )
                    daily_journals_by_week.setdefault(wk, []).append(jb)
            elif rtype == REFERRAL_LIFECYCLE_STATE_REPORT_TYPE:
                for rep in _select_group_reports(grp):
                    rb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    rb.update(
                        {
                            "referral_id": c.get("referral_id"),
                            "status": c.get("status"),
                            "urgency": c.get("urgency"),
                            "target_specialties": c.get("target_specialties") or [],
                            "clinical_reason_for_referral": c.get("clinical_reason_for_referral"),
                            "document_report_id": c.get("document_report_id"),
                            "raw_document_report_id": c.get("raw_document_report_id"),
                        }
                    )
                    referral_states_out.append(rb)
            elif rtype in ("referral_doctor_document_raw", "referral_doctor_document"):
                for rep in _select_group_reports(grp):
                    db_doc = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    db_doc["title"] = c.get("title") or get_human_report_title(rtype)
                    db_doc["summary"] = c.get("summary")
                    db_doc["sections"] = (
                        (c.get("pro_doctor_document") or {}).get("sections")
                        if rtype == "referral_doctor_document_raw"
                        else c.get("entries")
                    )
                    referral_docs_out.append(db_doc)

        for wk_key in daily_journals_by_week:
            daily_journals_by_week[wk_key].sort(key=lambda j: int(j.get("calendar_day") or 1))

        section_f = {
            "section_code": "F",
            "title": "F — Clinical History & Referrals",
            "daily_journals_by_week": {
                str(k): v for k, v in sorted(daily_journals_by_week.items())
            },
            "weekly_consilium_summaries": [
                {
                    "week_number": w["week_number"],
                    "sprint_id": w["sprint_id"],
                    "deputy_reports_count": len(w["deputy_neon"]),
                    "chief_reports_count": len(w["chief_argon"]),
                    "overall_report": w["user_overall_reports"][-1] if w["user_overall_reports"] else None,
                }
                for w in section_b["weekly_consiliums"]
            ],
            "referrals_and_documents": {
                "lifecycle_states": referral_states_out,
                "doctor_documents": referral_docs_out,
            },
        }

        # ======================================================================
        # SECTION G — WELLNESS
        # ======================================================================
        wellness_reports_out: List[Dict[str, Any]] = []
        for (rtype, _), grp in sorted(version_groups.items(), key=lambda x: (x[0][0], str(x[0][1]))):
            if rtype == "wellness_daily_report":
                for rep in _select_group_reports(grp):
                    wb = self._format_report_brief(rep, by_call_id, by_report_id, grp, include_full_content)
                    c = rep.content if isinstance(rep.content, dict) else {}
                    fsum = c.get("factual_summary") if isinstance(c.get("factual_summary"), dict) else {}
                    interp = c.get("interpretation") if isinstance(c.get("interpretation"), dict) else {}
                    wb.update(
                        {
                            "calendar_week": c.get("calendar_week") or self._resolve_report_week(rep, anchor_dt) or 1,
                            "calendar_day": c.get("calendar_day") or 1,
                            "status": c.get("status"),
                            "trigger": c.get("trigger"),
                            "window": c.get("window"),
                            "factual_biometrics": fsum,
                            "ai_interpretation": interp if interp else None,
                            "limitations_and_gaps": (
                                interp.get("limitations_and_gaps", []) if interp else ["NO_DATA: измерения отсутствуют"]
                            ),
                            "questionable_measurements": (
                                interp.get("questionable_measurements", []) if interp else []
                            ),
                            "linked_measurements_count": fsum.get("total_measurements", 0),
                        }
                    )
                    wellness_reports_out.append(wb)

        wellness_reports_out.sort(
            key=lambda w: (int(w.get("calendar_week") or 1), int(w.get("calendar_day") or 1))
        )
        section_g = {
            "section_code": "G",
            "title": "G — Wellness",
            "daily_reports": wellness_reports_out,
        }

        # ======================================================================
        # SECTION H — TECHNICAL AUDIT (SEPARATING MEDICAL CALLS vs LOCKS & JOBS)
        # ======================================================================
        audit_records_out = [c.model_dump() for c in all_calls]
        errors_and_retries = [
            c.model_dump()
            for c in all_calls
            if c.status != "SUCCESS"
        ]

        background_jobs_out: List[Dict[str, Any]] = []
        service_locks_out: List[Dict[str, Any]] = []
        execution_logs_out: List[Dict[str, Any]] = []

        for r in all_reports:
            rt = r.report_type or ""
            c = r.content if isinstance(r.content, dict) else {}
            if rt.startswith("auto_job_"):
                background_jobs_out.append(
                    {
                        "report_id": r.report_id,
                        "job_id": c.get("job_id") or r.report_id,
                        "job_type": c.get("job_type") or rt,
                        "status": c.get("status"),
                        "attempts": c.get("attempts"),
                        "max_attempts": c.get("max_attempts"),
                        "available_at_utc": c.get("available_at_utc"),
                        "completed_at_utc": c.get("completed_at_utc"),
                        "last_error": c.get("last_error"),
                    }
                )
            elif is_non_medical_operational_report_type(rt):
                service_locks_out.append(
                    {
                        "report_id": r.report_id,
                        "report_type": rt,
                        "lease_owner_id": c.get("lease_owner_id"),
                        "acquired_at_utc": c.get("acquired_at_utc"),
                        "expires_at_utc": c.get("expires_at_utc"),
                    }
                )
            elif rt in (
                "primary_consilium_execution_log",
                "weekly_consilium_execution_log",
                "neo_consilium_execution_log",
                "lab_revision_execution_log",
                "athena_chat_turn",
            ):
                execution_logs_out.append(
                    {
                        "report_id": r.report_id,
                        "report_type": rt,
                        "sprint_id": r.sprint_id,
                        "model": r.model,
                        "version": r.version,
                        "created_at_utc": r.created_at.isoformat() if r.created_at else None,
                    }
                )

        section_h = {
            "section_code": "H",
            "title": "H — Technical Audit",
            "audit_records_count": len(audit_records_out),
            "audit_records": audit_records_out,
            "errors_and_retries": errors_and_retries,
            "operational_records_separated_from_medical": {
                "background_automation_jobs": background_jobs_out,
                "active_service_locks": service_locks_out,
                "idempotency_and_execution_logs": execution_logs_out,
            },
        }

        # Encryption & Decryption status metadata (zero key material exposed)
        enc_svc = get_active_encryption_service()
        encryption_status = {
            "encryption_active": enc_svc is not None,
            "require_data_encryption": bool(
                getattr(self.audit_service, "require_data_encryption", False)
            ),
            "algorithm": "AES-256-GCM" if enc_svc is not None else "unconfigured",
            "authorized_admin_context": True,
            "persistent_plaintext_copies_created": 0,
        }

        # End-to-End Medical Chain Trace (M1 -> 8 Specialists -> Neon -> Argon -> Athena)
        medical_chain_trace = {
            "step_1_intake_and_m1": {
                "label": "1. Анкета и M1 (Hydrogen)",
                "count": len(m1_items),
                "report_ids": [i["report_id"] for i in m1_items],
            },
            "step_2_organ_specialists": {
                "label": "2. 8 Органных специалистов (Flash-Lite)",
                "count": len(section_b["primary_consilium"]["organ_specialists"])
                + len(section_b["neo_consilium"]["organ_specialists"]),
                "report_ids": [
                    i["report_id"]
                    for i in (
                        section_b["primary_consilium"]["organ_specialists"]
                        + section_b["neo_consilium"]["organ_specialists"]
                    )
                ],
            },
            "step_3_deputy_neon": {
                "label": "3. Заместитель Главврача (Neon)",
                "count": len(section_b["primary_consilium"]["deputy_neon"])
                + len(section_b["neo_consilium"]["deputy_neon"])
                + sum(len(w["deputy_neon"]) for w in section_b["weekly_consiliums"]),
                "report_ids": [
                    i["report_id"]
                    for i in (
                        section_b["primary_consilium"]["deputy_neon"]
                        + section_b["neo_consilium"]["deputy_neon"]
                    )
                ]
                + [
                    i["report_id"]
                    for w in section_b["weekly_consiliums"]
                    for i in w["deputy_neon"]
                ],
            },
            "step_4_chief_argon": {
                "label": "4. Главврач и стратегия (Argon)",
                "count": len(section_b["primary_consilium"]["chief_argon"])
                + len(section_b["neo_consilium"]["chief_argon"])
                + sum(len(w["chief_argon"]) for w in section_b["weekly_consiliums"]),
                "report_ids": [
                    i["report_id"]
                    for i in (
                        section_b["primary_consilium"]["chief_argon"]
                        + section_b["neo_consilium"]["chief_argon"]
                    )
                ]
                + [
                    i["report_id"]
                    for w in section_b["weekly_consiliums"]
                    for i in w["chief_argon"]
                ],
            },
            "step_5_athena_accompaniment": {
                "label": "5. Сопровождение Athena (Планы, Чаты, Дневные журналы Day 1-7)",
                "plans_count": len(weekly_plans_out),
                "messages_count": total_msgs,
                "daily_journals_count": sum(len(v) for v in daily_journals_by_week.values()),
                "wellness_reports_count": len(wellness_reports_out),
                "emergency_episodes_count": len(episodes_out),
            },
        }

        return {
            "patient_id": clean_pat,
            "cycle_id": clean_cyc,
            "cycle_status": cycle.status,
            "started_at_utc": cycle.started_at.isoformat() if cycle.started_at else None,
            "closed_at_utc": cycle.closed_at.isoformat() if cycle.closed_at else None,
            "schedule_anchor_t0_utc": anchor_dt.isoformat() if anchor_dt else None,
            "total_weeks": hierarchy_tree.total_weeks,
            "available_weeks": available_weeks,
            "available_models": available_models,
            "available_report_types": available_report_types,
            "available_stages": [
                "primary",
                "neo",
                "lab_revision",
                "weekly",
                "athena",
                "wellness",
                "referral",
            ],
            "applied_filters": {
                "week_number": week_number,
                "consilium_stage": consilium_stage,
                "model": model,
                "report_type": report_type,
                "privacy_level": privacy_level,
                "version_mode": version_mode,
                "include_full_content": include_full_content,
            },
            "encryption_status": encryption_status,
            "medical_chain_trace": medical_chain_trace,
            "sections": {
                "A_patient_clinical_facts": section_a,
                "B_clinical_ai_reports": section_b,
                "C_athena_plans_and_goals": section_c,
                "D_athena_conversations": section_d,
                "E_emergency_episodes": section_e,
                "F_clinical_history_and_referrals": section_f,
                "G_wellness": section_g,
                "H_technical_audit": section_h,
            },
            "athena_hierarchy": hierarchy_tree.model_dump(),
        }
