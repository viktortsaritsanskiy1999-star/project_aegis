import inspect
import json
import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models.health_measurement import HealthMeasurement
from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import ModelReportRepository
from app.repositories.sprint_repository import WeeklySprintRepository
from app.services.primary_consilium_service import ConsiliumError
from app.services.weekly_consilium_service import ConsiliumCycleInactiveError
from app.schemas.chat import (
    AthenaGoalItem,
    AthenaGoalProgressionDecision,
    AthenaGoalStatus,
    AthenaPlanExecutionLogEntry,
    AthenaWeeklyPlanRecord,
)
from app.schemas.privacy import PrivacyLevel
from app.services.consilium_prompts import (
    build_athena_weekly_plan_prompt,
    build_athena_weekly_plan_prompt_parts,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
    GeminiValidationError,
    resolve_gateway_report_model,
)
from app.services.questionnaire_context_service import (
    clean_questionnaire_value,
    extract_active_questionnaire_answers as _shared_extract_active_questionnaire_answers,
    gather_complete_questionnaire as _shared_gather_complete_questionnaire,
)

logger = logging.getLogger("aegis.athena_weekly_plan")

_GOAL_FACT_CONTROL_TAG_RE = re.compile(
    r"\[/?(?:CLINICAL_REPORT|GOAL_PROGRESSION|EMERGENCY_TRIGGER)\]",
    re.IGNORECASE,
)
_GOAL_FACT_HISTORICAL_PREFIX_RE = re.compile(
    r"^\[(?:Prior|Earlier)(?:\s+(?P<date>\d{4}-\d{2}-\d{2}))?\]:\s*",
    re.IGNORECASE,
)
_GOAL_FACT_UPDATED_PREFIX_RE = re.compile(
    r"^\[Updated(?:\s+(?P<date>\d{4}-\d{2}-\d{2}))?\]:\s*",
    re.IGNORECASE,
)
_GOAL_FACT_TEMPORAL_PREFIX_RE = re.compile(
    r"^\[(?:Prior|Earlier|Updated)(?:\s+\d{4}-\d{2}-\d{2})?\]:\s*",
    re.IGNORECASE,
)
_GOAL_FACT_NUMBER_TOKEN_RE = re.compile(r"\d+(?:[.,:/-]\d+)*")
_GOAL_FACT_INJECTION_PATTERNS = (
    "ignore previous instructions",
    "ignore all instructions",
    "disregard previous",
    "system prompt",
    "developer instruction",
    "you are now ",
    "set status to",
    "emit [emergency_trigger]",
)
_GOAL_FACT_STOPWORDS = frozenset(
    {
        "a", "an", "the", "is", "are", "was", "were", "be", "been", "to", "of",
        "in", "on", "at", "for", "per", "by", "as", "it", "its", "or", "and",
        "that", "this", "with", "from", "have", "has", "had", "about", "user",
        "patient", "reported", "reports", "stated", "states", "around", "usually",
        "currently", "still", "very", "more", "less", "than", "into", "during",
        "after", "before", "their", "they", "them", "there", "when", "does",
        "did", "will", "would", "could", "should", "some", "most", "much", "many",
        "every", "each", "only", "also", "just", "over", "under", "now", "updated",
        "changed", "anymore",
    }
)
_GOAL_FACT_SHORT_DOMAIN_TOKENS = frozenset(
    {"hr", "bp", "bed", "tea", "nap", "run", "gym", "mg", "ml", "iu", "bpm", "ecg", "lab"}
)
_GOAL_FACT_NEGATIVE_TOKENS = frozenset(
    {"no", "not", "never", "none", "without", "stopped", "quit", "denies", "denied"}
)
_GOAL_FACT_POLARITY_STRIP_TOKENS = _GOAL_FACT_NEGATIVE_TOKENS | frozenset({"longer"})
_GOAL_FACT_CONTRASTIVE_GROUPS = (
    frozenset({"morning", "afternoon", "evening", "night", "bedtime", "overnight", "noon", "midnight"}),
    frozenset({"weekday", "weekdays", "weekend", "weekends", "workday", "workdays"}),
    frozenset({"rest", "resting", "exercise", "exercising", "workout", "walking", "running"}),
)


def _is_historical_goal_fact(text: str) -> bool:
    return bool(_GOAL_FACT_HISTORICAL_PREFIX_RE.match(text.strip()))


def _demote_goal_fact_to_prior(text: str) -> str:
    """
    Transitions a currently active fact entry to historical `[Prior]` / `[Prior YYYY-MM-DD]`
    without ever stacking temporal prefixes and while preserving any existing update date.
    """
    stripped = text.strip()
    if _GOAL_FACT_HISTORICAL_PREFIX_RE.match(stripped):
        return stripped
    m_upd = _GOAL_FACT_UPDATED_PREFIX_RE.match(stripped)
    if m_upd:
        body = stripped[m_upd.end():].strip()
        upd_date = m_upd.group("date")
        return f"[Prior {upd_date}]: {body}" if upd_date else f"[Prior]: {body}"
    return f"[Prior]: {stripped}"


def _normalize_goal_fact_key(text: str) -> str:
    stripped = _GOAL_FACT_TEMPORAL_PREFIX_RE.sub("", text).strip()
    collapsed = re.sub(r"\s+", " ", stripped).lower()
    return collapsed.rstrip(".,;:!? ")


def _extract_fact_numbers(text: str) -> List[str]:
    base = _normalize_goal_fact_key(text)
    return _GOAL_FACT_NUMBER_TOKEN_RE.findall(base)


def _fact_has_negative_polarity(text: str) -> bool:
    base = _normalize_goal_fact_key(text)
    tokens = set(re.findall(r"[a-zа-яё0-9]+", base))
    return bool(tokens & _GOAL_FACT_NEGATIVE_TOKENS) or ("no longer" in base)


def _extract_fact_content_tokens(text: str, *, strip_numbers: bool = True) -> set[str]:
    base = _normalize_goal_fact_key(text)
    if strip_numbers:
        base = _GOAL_FACT_NUMBER_TOKEN_RE.sub(" ", base)
    raw_tokens = re.findall(r"[a-zа-яё0-9]+", base)
    return {
        t
        for t in raw_tokens
        if not t.isdigit()
        and t not in _GOAL_FACT_STOPWORDS
        and t not in _GOAL_FACT_POLARITY_STRIP_TOKENS
        and (len(t) >= 3 or t in _GOAL_FACT_SHORT_DOMAIN_TOKENS)
    }


def _extract_fact_numeric_skeleton(text: str) -> str:
    base = _normalize_goal_fact_key(text)
    skeleton = _GOAL_FACT_NUMBER_TOKEN_RE.sub("<NUM>", base)
    tokens = [
        t
        for t in re.findall(r"<num>|[a-zа-яё0-9]+", skeleton)
        if t not in ("now", "currently", "updated", "changed")
    ]
    return " ".join(tokens)


def _has_contrastive_context_qualifiers(existing_fact: str, new_fact: str) -> bool:
    existing_all = set(re.findall(r"[a-zа-яё0-9]+", _normalize_goal_fact_key(existing_fact)))
    new_all = set(re.findall(r"[a-zа-яё0-9]+", _normalize_goal_fact_key(new_fact)))
    for group in _GOAL_FACT_CONTRASTIVE_GROUPS:
        e_q = existing_all & group
        n_q = new_all & group
        if e_q and n_q and e_q.isdisjoint(n_q):
            return True
    return False


def _facts_represent_update_or_conflict(existing_fact: str, new_fact: str) -> bool:
    """
    Conservative update/conflict detector:
    - Never treats single-word overlap, differing numbers alone, or polarity alone as conflict.
    - Preserves complementary facts with distinct context qualifiers (e.g., morning vs evening,
      weekdays vs weekends, magnesium vs vitamin D, sleep hours vs night awakenings).
    - Marks an update ONLY when subject, metric, and context unambiguously match.
    """
    if _has_contrastive_context_qualifiers(existing_fact, new_fact):
        return False

    existing_tokens = _extract_fact_content_tokens(existing_fact, strip_numbers=True)
    new_tokens = _extract_fact_content_tokens(new_fact, strip_numbers=True)
    if not existing_tokens or not new_tokens:
        return False

    shared = existing_tokens & new_tokens
    union = existing_tokens | new_tokens
    jaccard = len(shared) / len(union) if union else 0.0

    # 1. Unambiguous numeric value update on the exact same subject/metric template
    existing_nums = _extract_fact_numbers(existing_fact)
    new_nums = _extract_fact_numbers(new_fact)
    if existing_nums and new_nums and existing_nums != new_nums:
        if _extract_fact_numeric_skeleton(existing_fact) == _extract_fact_numeric_skeleton(new_fact):
            return True
        if len(shared) >= 2 and jaccard >= 0.75:
            return True
        return False

    # 2. Unambiguous polarity reversal on the exact same subject/context
    if _fact_has_negative_polarity(existing_fact) != _fact_has_negative_polarity(new_fact):
        if len(shared) >= 2 and jaccard >= 0.75:
            return True
        return False

    return False


def merge_goal_known_facts(
    existing_facts: Optional[List[str]],
    extracted_facts: Any,
    *,
    observed_at_date: Optional[str] = None,
    max_facts: int = 25,
) -> List[str]:
    """
    Deterministically and conservatively merges newly extracted P-14 observation facts into a goal's `known_facts`:
    - Backward-compatible: `None` or empty input leaves existing facts untouched.
    - Strictly rejects non-list inputs and non-string items (never iterates a raw string).
    - Strips control tags, rejects empty/whitespace strings and prompt-injection artifacts.
    - Preserves quantities, units, frequency, timing, explicit negative answers, and uncertainty.
    - Deduplicates exact and normalized duplicates against currently ACTIVE facts (not historical `[Prior]` records),
      so re-processing the same event produces zero duplicates while reverting to an earlier state works cleanly.
    - Demotes superseded active entries (`plain` -> `[Prior]:`, `[Updated YYYY-MM-DD]:` -> `[Prior YYYY-MM-DD]:`)
      without stacking temporal prefixes and while preserving historical dates.
    - Keeps complementary/ambiguous facts separate without falsely marking earlier independent facts as `[Prior]`.
    """
    merged: List[str] = [
        str(f).strip()
        for f in (existing_facts or [])
        if isinstance(f, str) and f.strip()
    ]
    if extracted_facts is None:
        return merged
    if not isinstance(extracted_facts, list):
        logger.warning(
            "Ignoring invalid extracted_facts payload of type %s (expected list[str]).",
            type(extracted_facts).__name__,
        )
        return merged

    active_keys = {
        _normalize_goal_fact_key(f)
        for f in merged
        if not _is_historical_goal_fact(f) and _normalize_goal_fact_key(f)
    }
    date_tag = f"[Updated {observed_at_date}]: " if observed_at_date else "[Updated]: "

    for raw_item in extracted_facts:
        if not isinstance(raw_item, str):
            continue
        cleaned = _GOAL_FACT_CONTROL_TAG_RE.sub("", raw_item)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if not cleaned:
            continue
        lower_cleaned = cleaned.lower()
        if any(pat in lower_cleaned for pat in _GOAL_FACT_INJECTION_PATTERNS):
            logger.warning("Skipped instruction-like item in extracted_facts.")
            continue
        if len(cleaned) > 280:
            cleaned = cleaned[:277].rstrip() + "..."

        norm_key = _normalize_goal_fact_key(cleaned)
        if not norm_key or norm_key in active_keys:
            continue

        conflict_indices = [
            idx
            for idx, existing in enumerate(merged)
            if not _is_historical_goal_fact(existing)
            and _facts_represent_update_or_conflict(existing, cleaned)
        ]
        if conflict_indices:
            for idx in conflict_indices:
                old_key = _normalize_goal_fact_key(merged[idx])
                merged[idx] = _demote_goal_fact_to_prior(merged[idx])
                active_keys.discard(old_key)
            body_no_prefix = _GOAL_FACT_TEMPORAL_PREFIX_RE.sub("", cleaned).strip()
            entry_to_add = f"{date_tag}{body_no_prefix}" if body_no_prefix else cleaned
        else:
            entry_to_add = cleaned

        if len(merged) >= max_facts:
            logger.warning("Goal known_facts reached max capacity (%d); skipping overflow fact.", max_facts)
            break

        merged.append(entry_to_add)
        active_keys.add(norm_key)

    return merged

ATHENA_WEEKLY_PLAN_REPORT_TYPE: str = "athena_weekly_plan"
ATHENA_WEEKLY_PLAN_MODEL: str = "aegis-athena-weekly-plan"
ATHENA_ACTIVE_STRATEGY_REPORT_TYPE: str = "athena_active_strategy"
CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE: str = "chief_physician_internal"
PREPARATORY_ANAMNESIS_REPORT_TYPE: str = "preparatory_anamnesis_m1"
RAW_USER_ANAMNESIS_REPORT_TYPE: str = "raw_user_anamnesis"
ATHENA_PLAN_EXECUTION_LOG_REPORT_TYPE: str = "athena_plan_execution_log"
ATHENA_ROUTINE_QUESTION_REPORT_TYPE: str = "athena_routine_question"
ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE: str = "athena_schedule_anchor"


class AthenaWeeklyPlanService:
    """
    Server-side service managing Athena's autonomous 7-day observation plan (Stage 1).
    Invariants:
    1. Plan consists of priority observation goals based on clinical necessity,
       not a rigid set of 7 daily questions.
    2. Stored strictly under server_only privacy level in model_reports; never exposed to user.
    3. Fully idempotent: once a plan for (cycle_id, week_number) is generated, subsequent calls
       reuse the persisted plan with zero additional Gemini calls.
    4. Upon validation failure from Gemini, rejects partial/corrupted plans and raises an error
       so the caller or automation worker can retry safely.
    """

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider or (lambda: datetime.now(timezone.utc))
        self.report_repo = ModelReportRepository(db)
        self.sprint_repo = WeeklySprintRepository(db)
        self.cycle_repo = MedicalCycleRepository(db)

    def _now_utc(self) -> datetime:
        dt = self.now_provider()
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def get_active_weekly_plan(
        self, cycle_id: str, week_number: Optional[int] = None
    ) -> Optional[AthenaWeeklyPlanRecord]:
        """Returns the latest persisted weekly plan record for cycle_id."""
        clean_cycle = cycle_id.strip()
        reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
        )
        if not reports:
            return None

        # Filter by week_number if provided, otherwise pick latest
        for r in reports:
            content = r.content or {}
            if week_number is not None and content.get("week_number") != week_number:
                continue
            try:
                return AthenaWeeklyPlanRecord.model_validate(content)
            except Exception as exc:
                logger.warning(f"Corrupted athena_weekly_plan content in report {r.report_id}: {exc}")
                continue
        return None

    def _is_goal_deferred_or_asked_in_current_window(
        self,
        cycle_id: str,
        goal_id: str,
        as_of: Optional[datetime] = None,
    ) -> bool:
        """
        Checks whether `goal_id` was deferred or had a planned question asked/answered
        within the current 24-hour observation window [window_start, window_end) relative to T0.
        Ensures a DEFERRED goal cannot resume on the same observation day it was deferred.
        """
        clean_cycle = cycle_id.strip()
        ref_dt = as_of or self._now_utc()
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        else:
            ref_dt = ref_dt.astimezone(timezone.utc)

        window_start, window_end, _, _ = self.resolve_daily_window(
            clean_cycle, as_of=ref_dt
        )

        # 1. Check plan execution log for a DEFERRED transition in the current 24h window
        for entry in self.list_plan_execution_logs(clean_cycle):
            if entry.goal_id != goal_id:
                continue
            if entry.goal_status == AthenaGoalStatus.DEFERRED:
                log_dt = self._parse_iso_utc(entry.timestamp_utc)
                if log_dt is not None and window_start <= log_dt < window_end:
                    return True

        # 2. Check routine question records for questions asked/answered on goal_id in the current 24h window
        rq_reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
        )
        for rq in rq_reports:
            c = rq.content or {}
            if c.get("goal_id") != goal_id:
                continue
            asked_dt = self._parse_iso_utc(c.get("asked_at_utc"), rq.created_at)
            if asked_dt is not None and window_start <= asked_dt < window_end:
                return True
            ans_dt = self._parse_iso_utc(c.get("answered_at_utc"))
            if ans_dt is not None and window_start <= ans_dt < window_end:
                return True

        return False

    def get_current_active_goal(
        self,
        cycle_id: str,
        week_number: Optional[int] = None,
        as_of: Optional[datetime] = None,
    ) -> Optional[AthenaGoalItem]:
        """
        Retrieves the highest priority eligible observation goal from the current weekly plan:
        1. Prioritizes lowest numerical priority rank (1 is highest priority).
        2. NEVER returns a COMPLETED, UNRESOLVED, or exhausted (questions_asked_count >= 2) goal.
        3. Selects an ACTIVE goal with questions_asked_count < 2 first.
        4. If no eligible ACTIVE goals remain, selects the highest-priority DEFERRED goal
           with questions_asked_count < 2 ONLY if it was not deferred/asked in the current
           24-hour observation window (preventing same-day resumption).
        5. Returns None when no eligible goals are available.
        """
        plan = self.get_active_weekly_plan(cycle_id, week_number=week_number)
        if not plan or not plan.goals:
            return None

        active_goals = [
            g
            for g in plan.goals
            if g.status == AthenaGoalStatus.ACTIVE and g.questions_asked_count < 2
        ]
        if active_goals:
            active_goals.sort(key=lambda g: g.priority)
            return active_goals[0]

        deferred_goals = [
            g
            for g in plan.goals
            if g.status == AthenaGoalStatus.DEFERRED
            and g.questions_asked_count < 2
            and not self._is_goal_deferred_or_asked_in_current_window(
                cycle_id, g.goal_id, as_of=as_of
            )
        ]
        if deferred_goals:
            deferred_goals.sort(key=lambda g: g.priority)
            return deferred_goals[0]

        return None

    def _gather_pro_strategy(self, cycle_id: str) -> tuple[str, Optional[str], Optional[int]]:
        """Resolves Chief Physician Pro strategy text and source report metadata."""
        reports = self.report_repo.list_server_only(cycle_id=cycle_id)
        # 1. Try athena_active_strategy
        for r in reports:
            if r.report_type == ATHENA_ACTIVE_STRATEGY_REPORT_TYPE:
                content = r.content or {}
                text = content.get("active_strategy_text") or content.get("strategy_text")
                if text and str(text).strip():
                    return str(text).strip(), r.report_id, r.version

        # 2. Try chief_physician_internal
        for r in reports:
            if r.report_type == CHIEF_PHYSICIAN_INTERNAL_REPORT_TYPE:
                content = r.content or {}
                shelf = content.get("pro_general_shelf")
                if shelf and str(shelf).strip():
                    return str(shelf).strip(), r.report_id, r.version

        # Fallback default strategy
        default_strat = (
            "Установить первичное доверительное наблюдение, уточнить базовое самочувствие, "
            "режим сна и реакцию на умеренную активность без постановки диагнозов."
        )
        return default_strat, None, None

    @staticmethod
    def _callable_accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
        try:
            sig = inspect.signature(fn)
        except (ValueError, TypeError):
            return True
        for param in sig.parameters.values():
            if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg_name:
                return True
        return False

    @staticmethod
    def _clean_questionnaire_value(value: Any) -> Any:
        return clean_questionnaire_value(value)

    @classmethod
    def extract_active_questionnaire_answers(
        cls, raw_answers: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        return _shared_extract_active_questionnaire_answers(raw_answers)

    def _gather_complete_questionnaire(self, cycle_id: str) -> Optional[Dict[str, Any]]:
        """
        Loads the latest authoritative `raw_user_anamnesis` for the current cycle
        via the shared `questionnaire_context_service`, preserving 100% P-09 equivalence.
        """
        return _shared_gather_complete_questionnaire(
            self.db,
            cycle_id,
            report_repo=self.report_repo,
        )

    def _gather_known_facts(self, cycle_id: str) -> List[str]:
        """
        Extracts established factual information from:
        - Latest preparatory Anamnesis M1 (`user_view.summary` and `system_logic.<system>.data` ONLY;
          strictly EXCLUDES M1 `internal_comment` and `training_sandbox` hypotheses/data_gap_analysis),
        - Active authoritative questionnaire answers (`raw_user_anamnesis`, preserving explicit
          negative answers, `false`, `0`, and units, while pruning cancelled branches),
        - Active laboratory ledger (or OCR fallback), excluding superseded entries,
        - Authoritative ECG examination context (if conducted).
        Reads only the latest version of each report type so superseded/stale records are never duplicated.
        """
        from app.schemas.consilium import SYSTEM_KEYS, SYSTEM_TITLES
        from app.services.ecg_context_service import assemble_consilium_ecg_context
        from app.services.lab_context_service import assemble_consilium_laboratory_context

        facts: List[str] = []

        # 1. Latest preparatory_anamnesis_m1 (FACTUAL M1 outputs ONLY — zero M1 hypotheses/comments)
        m1_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        )
        if m1_reports:
            content = m1_reports[0].content or {}

            # 1a. Authoritative AnamnesisModelOutput: user_view.summary
            user_view = content.get("user_view")
            if isinstance(user_view, dict):
                uv_summary = user_view.get("summary")
                if isinstance(uv_summary, str) and uv_summary.strip():
                    facts.append(f"Сводка анамнеза (M1): {uv_summary.strip()}")

            # 1b. Authoritative AnamnesisModelOutput: system_logic.<system>.data ONLY
            # (internal_comment and training_sandbox hypotheses are strictly excluded for P-09)
            system_logic = content.get("system_logic")
            if isinstance(system_logic, dict):
                ordered_sys_keys = list(SYSTEM_KEYS) + [
                    k for k in sorted(system_logic.keys()) if k not in SYSTEM_KEYS
                ]
                for sys_key in ordered_sys_keys:
                    organ_entry = system_logic.get(sys_key)
                    if not isinstance(organ_entry, dict):
                        continue
                    sys_title = SYSTEM_TITLES.get(sys_key, sys_key)
                    data_val = organ_entry.get("data")
                    if isinstance(data_val, str) and data_val.strip():
                        facts.append(f"Анамнез [{sys_title} ({sys_key})]: {data_val.strip()}")

            # 1c. Legacy / partial factual M1 fallback keys (strictly excluding hypotheses/training_sandbox)
            extracted = content.get("extracted_facts") or []
            if isinstance(extracted, list):
                facts.extend(str(f).strip() for f in extracted if str(f).strip())
            summary = content.get("summary")
            if isinstance(summary, str) and summary.strip():
                facts.append(f"Анамнез: {summary.strip()}")
            lifestyle = content.get("lifestyle") or {}
            if isinstance(lifestyle, dict):
                for k, v in lifestyle.items():
                    if v is not None and (not isinstance(v, str) or v.strip()):
                        facts.append(f"{k}: {v}")
            allergies = content.get("allergies")
            if allergies is not None and (not isinstance(allergies, str) or allergies.strip()):
                facts.append(f"Аллергии: {allergies}")
            complaints = content.get("complaints")
            if isinstance(complaints, list):
                facts.extend(f"Жалоба: {c}" for c in complaints if c)

        # 2. Latest raw_user_anamnesis (complete active questionnaire summary lines)
        questionnaire = self._gather_complete_questionnaire(cycle_id)
        if questionnaire and isinstance(questionnaire.get("answers"), dict):
            answers = questionnaire["answers"]
            if "age" in answers:
                facts.append(f"Возраст: {answers['age']}")
            if "gender" in answers:
                facts.append(f"Пол: {answers['gender']}")
            if "height" in answers and "weight" in answers:
                facts.append(
                    f"Антропометрия (со слов пациента): рост {answers['height']} см, вес {answers['weight']} кг"
                )
            if "chronic_diseases" in answers:
                cd_str = str(answers["chronic_diseases"]).strip()
                cd_low = cd_str.lower()
                if cd_low in (
                    "none",
                    "no",
                    "нет",
                    "no diagnosed chronic conditions",
                    "нет диагностированных хронических заболеваний",
                ):
                    facts.append(f"Хронические заболевания (со слов пациента): отрицает ({cd_str})")
                elif cd_low in (
                    "not sure / haven't been evaluated",
                    "not sure",
                    "не уверен / не обследовался",
                    "не знаю",
                ):
                    facts.append(
                        f"Хронические заболевания (со слов пациента): не уверен / не обследован ({cd_str})"
                    )
                else:
                    facts.append(f"Указанные хронические особенности: {cd_str}")
            if "medications" in answers:
                med_str = str(answers["medications"]).strip()
                if med_str.lower() in ("none", "no", "нет"):
                    facts.append(f"Принимаемые препараты (со слов пациента): не принимает ({med_str})")
                else:
                    facts.append(f"Принимаемые препараты: {med_str}")
            if "nicotine_status" in answers:
                facts.append(f"Статус курения/никотина (со слов пациента): {answers['nicotine_status']}")
            if "alcohol_status" in answers:
                facts.append(f"Употребление алкоголя (со слов пациента): {answers['alcohol_status']}")
            if "sleep_quality" in answers:
                facts.append(f"Качество сна (со слов пациента): {answers['sleep_quality']}")
            if "diet_types" in answers:
                facts.append(f"Питание (со слов пациента): {answers['diet_types']}")
            if "work_type" in answers:
                facts.append(f"Характер работы (со слов пациента): {answers['work_type']}")
            if "sport_level" in answers:
                facts.append(f"Физическая активность (со слов пациента): {answers['sport_level']}")

        # 3. Active Laboratory Results from authoritative ledger (or OCR fallback), excluding superseded entries
        try:
            lab_ctx = assemble_consilium_laboratory_context(self.db, cycle_id)
            if lab_ctx.shared_labs_table:
                for marker_key in sorted(lab_ctx.shared_labs_table.keys()):
                    marker = lab_ctx.shared_labs_table[marker_key]
                    if isinstance(marker, dict):
                        disp = marker.get("display_name") or marker_key
                        val = marker.get("value")
                        unit = marker.get("unit") or ""
                        ref = marker.get("reference_range")
                        ref_str = ""
                        if isinstance(ref, dict):
                            ref_text = ref.get("text") or (
                                f"{ref.get('low')}-{ref.get('high')}"
                                if ref.get("low") is not None or ref.get("high") is not None
                                else ""
                            )
                            if ref_text:
                                ref_str = f" [ норма: {ref_text} ]"
                        date_str = f" (дата: {marker.get('sample_date')})" if marker.get("sample_date") else ""
                        facts.append(
                            f"Лаборатория (объективный анализ): {disp} = {val} {unit}{ref_str}{date_str}".strip()
                        )
                    elif marker is not None:
                        facts.append(f"Лаборатория (объективный анализ): {marker_key} = {marker}")
        except Exception as exc:
            logger.warning(f"Failed to load laboratory context for weekly plan in cycle {cycle_id}: {exc}")

        # 4. Authoritative ECG Examination context (if conducted)
        try:
            ecg_ctx = assemble_consilium_ecg_context(self.db, cycle_id)
            if ecg_ctx.is_conducted and ecg_ctx.ecg_summary:
                ecg_details: List[str] = [ecg_ctx.ecg_summary.strip()]
                if ecg_ctx.heart_rate_bpm is not None:
                    ecg_details.append(f"ЧСС {ecg_ctx.heart_rate_bpm} bpm")
                if ecg_ctx.rhythm_type:
                    ecg_details.append(f"ритм: {ecg_ctx.rhythm_type}")
                if ecg_ctx.record_date:
                    ecg_details.append(f"дата: {ecg_ctx.record_date}")
                facts.append(f"ЭКГ (объективное исследование): {'; '.join(ecg_details)}")
        except Exception as exc:
            logger.warning(f"Failed to load ECG context for weekly plan in cycle {cycle_id}: {exc}")

        return list(dict.fromkeys(facts))  # Unique preserved order

    def _gather_objective_measurements(self, cycle_id: str) -> str:
        """
        Summarizes known real baseline measurements (strictly excluding simulated data:
        HealthMeasurement.is_simulated == False) alongside available laboratory and ECG findings.
        """
        from app.services.ecg_context_service import assemble_consilium_ecg_context
        from app.services.lab_context_service import assemble_consilium_laboratory_context
        from app.services.telemetry_aggregation_service import aggregate_telemetry_window

        # HR-05 Phase 4A: Bounded-memory chunk-by-chunk aggregation (avoids materializing
        # multi-month cycle ORM arrays with limit=0 just for min/max pulse, last 3 BPs, and SpO2).
        agg = aggregate_telemetry_window(
            self.db,
            cycle_id,
            is_historical=None,
            is_simulated=False,
            deduplicate=False,
            collect_inline_records=False,
        )

        parts: List[str] = []
        if agg.total_sample_count > 0:
            if agg.heart_rate_summary is not None:
                parts.append(
                    f"Зафиксированный пульс: min {agg.heart_rate_summary['min_bpm']}, "
                    f"max {agg.heart_rate_summary['max_bpm']} bpm"
                )
            if agg.recent_bp_formatted:
                parts.append(f"Последние замеры АД: {', '.join(agg.recent_bp_formatted[-3:])}")
            if agg.latest_spo2 is not None:
                parts.append(f"Сатурация SpO2: {agg.latest_spo2}%")

        try:
            lab_ctx = assemble_consilium_laboratory_context(self.db, cycle_id)
            if lab_ctx.shared_labs_table:
                lab_items: List[str] = []
                for mk in sorted(lab_ctx.shared_labs_table.keys()):
                    mv = lab_ctx.shared_labs_table[mk]
                    if isinstance(mv, dict):
                        disp = mv.get("display_name") or mk
                        val = mv.get("value")
                        unit = mv.get("unit") or ""
                        lab_items.append(f"{disp}: {val} {unit}".strip())
                    elif mv is not None:
                        lab_items.append(f"{mk}: {mv}")
                if lab_items:
                    parts.append(f"Лабораторные маркеры: {', '.join(lab_items)}")
        except Exception:
            pass

        try:
            ecg_ctx = assemble_consilium_ecg_context(self.db, cycle_id)
            if ecg_ctx.is_conducted and ecg_ctx.ecg_summary:
                parts.append(f"ЭКГ: {ecg_ctx.ecg_summary.strip()}")
        except Exception:
            pass

        if not parts:
            return "Объективные измерения пока отсутствуют."
        return "; ".join(parts)

    def _gather_identified_gaps(self, cycle_id: str, measurements_summary: str) -> List[str]:
        """
        Collects strictly factual objective data gaps (missing real vitals, missing anamnesis,
        missing labs, missing ECG). Strictly excludes M1 `training_sandbox.data_gap_analysis`.
        """
        from app.repositories.measurement_repository import HealthMeasurementRepository
        from app.services.ecg_context_service import assemble_consilium_ecg_context
        from app.services.lab_context_service import assemble_consilium_laboratory_context

        gaps: List[str] = []
        latest_real = HealthMeasurementRepository(self.db).get_latest_vital_metrics(
            cycle_id=cycle_id,
            is_historical=None,
            is_simulated=False,
        )
        has_real_vitals = any(
            latest_real.get(k) is not None for k in ("pulse", "systolic", "diastolic", "spo2")
        )
        if not has_real_vitals or not measurements_summary or "отсутствуют" in measurements_summary:
            gaps.append("Нет исходных данных пульса в покое и динамики АД")

        m1_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        )
        raw_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
        )
        if not m1_reports and not raw_reports:
            gaps.append("Анамнез пациента (M1 и анкета) не заполнен")

        try:
            lab_ctx = assemble_consilium_laboratory_context(self.db, cycle_id)
            if not lab_ctx.shared_labs_table:
                gaps.append("Лабораторные анализы в текущем цикле не загружены")
        except Exception:
            pass

        try:
            ecg_ctx = assemble_consilium_ecg_context(self.db, cycle_id)
            if not ecg_ctx.is_conducted:
                gaps.append("ЭКГ в текущем цикле не проводилась")
        except Exception:
            pass

        return list(dict.fromkeys(gaps))

    async def create_or_get_weekly_plan(
        self, cycle_id: str, week_number: int = 1
    ) -> AthenaWeeklyPlanRecord:
        """
        Creates or retrieves Athena's weekly plan for (cycle_id, week_number).
        If already persisted, reuses it without calling Gemini.
        If generating, invokes Gemini Flash with structured validation.
        """
        clean_cycle = cycle_id.strip()
        existing = self.get_active_weekly_plan(clean_cycle, week_number=week_number)
        if existing is not None:
            return existing

        strategy_text, rep_id, rep_ver = self._gather_pro_strategy(clean_cycle)
        known_facts = self._gather_known_facts(clean_cycle)
        questionnaire_data = self._gather_complete_questionnaire(clean_cycle)
        measurements_summary = self._gather_objective_measurements(clean_cycle)
        identified_gaps = self._gather_identified_gaps(clean_cycle, measurements_summary)

        # HR-05 Phase 4B: Incorporate latest valid consolidated conversational memory AND
        # latest valid cross-cycle Patient Lifetime Memory alongside the newly approved
        # ARGON strategy (strictly non-blocking fallback if absent; current cycle medical
        # data and ARGON strategy strictly take precedence over historical memory).
        memory_report_id: Optional[str] = None
        lifetime_memory_report_id: Optional[str] = None
        weekly_memory_facts: List[str] = []
        lifetime_memory_facts: List[str] = []
        pre_cycle = self.cycle_repo.get(clean_cycle)
        try:
            from app.services.athena_archivist_service import (
                AthenaArchivistService,
                format_consolidated_memory_for_weekly_plan,
            )

            archivist_svc = AthenaArchivistService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            latest_memory, memory_report_id = archivist_svc.get_latest_consolidated_memory_report(
                clean_cycle
            )
            memory_fact_lines = format_consolidated_memory_for_weekly_plan(latest_memory)
            if memory_fact_lines:
                weekly_memory_facts = list(memory_fact_lines)
        except Exception:
            memory_report_id = None

        if pre_cycle is not None and pre_cycle.patient_id:
            try:
                from app.services.athena_cycle_archivist_service import (
                    AthenaCycleArchivistService,
                    format_lifetime_memory_for_weekly_plan,
                )

                cycle_arch_svc = AthenaCycleArchivistService(
                    db=self.db, gateway=self.gateway, now_provider=self.now_provider
                )
                latest_lifetime_memory, lifetime_memory_report_id = (
                    cycle_arch_svc.get_latest_lifetime_memory_report(pre_cycle.patient_id)
                )
                lifetime_fact_lines = format_lifetime_memory_for_weekly_plan(
                    latest_lifetime_memory
                )
                if lifetime_fact_lines:
                    lifetime_memory_facts = list(lifetime_fact_lines)
            except Exception:
                lifetime_memory_report_id = None

        prev_goals_summary = None
        if week_number > 1:
            prev_plan = self.get_active_weekly_plan(clean_cycle, week_number=week_number - 1)
            if prev_plan and prev_plan.goals:
                summary_lines = []
                for g in prev_plan.goals:
                    if g.status in (AthenaGoalStatus.COMPLETED, "completed"):
                        status_desc = "Завершена (completed)"
                    elif g.status in (AthenaGoalStatus.UNRESOLVED, "unresolved"):
                        status_desc = "Не закрыта / лимит 2 вопросов исчерпан (unresolved)"
                    elif g.status in (AthenaGoalStatus.DEFERRED, "deferred"):
                        status_desc = "Отложена (deferred)"
                    else:
                        status_desc = "В процессе (active)"
                    clar_count = getattr(g, "clarifications_asked_count", 0)
                    clar_info = f", уточнений {clar_count}" if clar_count else ""
                    summary_lines.append(
                        f"- [ID: {g.goal_id}] {g.title} ({status_desc}): вопросов задано {g.questions_asked_count}{clar_info}"
                    )
                prev_goals_summary = "\n".join(summary_lines)

        system_instruction, user_prompt = build_athena_weekly_plan_prompt_parts(
            cycle_id=clean_cycle,
            week_number=week_number,
            pro_strategy_text=strategy_text,
            known_anamnesis_facts=known_facts,
            objective_measurements_summary=measurements_summary,
            identified_gaps=identified_gaps,
            previous_goals_summary=prev_goals_summary,
            questionnaire_data=questionnaire_data,
            weekly_memory_facts=weekly_memory_facts,
            lifetime_memory_facts=lifetime_memory_facts,
        )

        from app.services.audit_trail_service import audit_scope

        eff_patient_id = (
            (pre_cycle.patient_id if pre_cycle is not None and pre_cycle.patient_id else None)
            or "unassigned_patient"
        )
        cand_sprint = f"sprint_{clean_cycle}_w{week_number}"
        pre_sprint_id = cand_sprint if self.sprint_repo.get(cand_sprint) is not None else None
        plan_source_report_ids = [
            rid
            for rid in (rep_id, memory_report_id, lifetime_memory_report_id)
            if isinstance(rid, str) and rid
        ]

        plan_gen_kwargs: Dict[str, Any] = {}
        if self._callable_accepts_kwarg(self.gateway.generate_structured, "clinical_task"):
            plan_gen_kwargs["clinical_task"] = GeminiClinicalTask.ATHENA_WEEKLY_PLAN

        with audit_scope(
            patient_id=eff_patient_id,
            cycle_id=clean_cycle,
            sprint_id=pre_sprint_id or cand_sprint,
            stage="athena_weekly_plan",
            prompt_builder="consilium_prompts.build_athena_weekly_plan_prompt_parts",
            source_report_ids=plan_source_report_ids,
            audit_service=getattr(self.gateway, "audit_service", None),
        ) as plan_audit_ctx:
            plan = await self.gateway.generate_structured(
                system_instruction=system_instruction,
                prompt=user_prompt,
                response_schema=AthenaWeeklyPlanRecord,
                model=GeminiModelRole.FLASH,
                **plan_gen_kwargs,
            )
            plan_audit_call_id = (
                plan_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
            )

            # Enforce cycle and metadata consistency
            now_iso = self._now_utc().isoformat()
            normalized_plan = AthenaWeeklyPlanRecord(
                plan_id=plan.plan_id or f"plan_{clean_cycle}_w{week_number}_{uuid.uuid4().hex[:8]}",
                cycle_id=clean_cycle,
                week_number=week_number,
                source_strategy_report_id=rep_id,
                source_strategy_version=rep_ver,
                created_at_utc=now_iso,
                summary_for_curator=plan.summary_for_curator,
                goals=plan.goals,
                status="active",
            )

            if not normalized_plan.goals:
                raise GeminiValidationError("Athena weekly plan must contain at least 1 goal.")

            # Stage 8B.1: Fencing check against in-flight cycle closure
            cycle = self.cycle_repo.get_fresh(clean_cycle)
            if cycle is not None and cycle.status != "active":
                raise ConsiliumCycleInactiveError(
                    f"Cannot persist weekly plan for inactive cycle '{clean_cycle}' (status='{cycle.status}')."
                )

            # Persist safely under SERVER_ONLY (inside audit_scope so report_repo auto-links report)
            eff_sprint_id = cand_sprint if self.sprint_repo.get(cand_sprint) is not None else None
            plan_model_id = resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_WEEKLY_PLAN,
            )
            plan_content = normalized_plan.model_dump()
            saved_plan_report = self.report_repo.create_next_version(
                cycle_id=clean_cycle,
                sprint_id=eff_sprint_id,
                model=plan_model_id,
                report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=plan_content,
                commit=True,
            )
            if plan_audit_call_id:
                try:
                    from app.services.audit_trail_service import get_audit_trail_service
                    _plan_audit_svc = getattr(self.gateway, "audit_service", None) or get_audit_trail_service()
                    if getattr(_plan_audit_svc, "enabled", False):
                        _plan_audit_svc.link_report(
                            call_id=plan_audit_call_id,
                            report_id=saved_plan_report.report_id,
                            patient_id=eff_patient_id,
                            cycle_id=clean_cycle,
                            privacy_level=PrivacyLevel.SERVER_ONLY.value,
                            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
                            version=saved_plan_report.version,
                        )
                except Exception:
                    pass

        return normalized_plan

    def record_goal_question_asked(
        self, cycle_id: str, goal_id: str, commit: bool = True
    ) -> Optional[AthenaGoalItem]:
        """
        Increments question counter for the specified goal in the active plan.
        Enforces the hard maximum of 2 planned questions per goal across the weekly program.
        When a previously DEFERRED goal (< 2 questions) is resumed on a new day, restores its
        status to ACTIVE while awaiting the patient's answer.
        """
        clean_cycle = cycle_id.strip()
        reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
        )
        if not reports:
            return None

        latest_rep = reports[0]
        content = dict(latest_rep.content or {})
        try:
            plan = AthenaWeeklyPlanRecord.model_validate(content)
        except Exception:
            return None

        matched_goal: Optional[AthenaGoalItem] = None
        updated_goals: List[AthenaGoalItem] = []
        for g in plan.goals:
            if g.goal_id == goal_id:
                if g.status in (AthenaGoalStatus.COMPLETED, AthenaGoalStatus.UNRESOLVED) or g.questions_asked_count >= 2:
                    matched_goal = g
                    updated_goals.append(g)
                else:
                    updates: Dict[str, Any] = {
                        "questions_asked_count": g.questions_asked_count + 1,
                    }
                    if g.status == AthenaGoalStatus.DEFERRED:
                        updates["status"] = AthenaGoalStatus.ACTIVE
                    updated_g = g.model_copy(update=updates)
                    matched_goal = updated_g
                    updated_goals.append(updated_g)
            else:
                updated_goals.append(g)

        if matched_goal is None:
            return None

        updated_plan = plan.model_copy(update={"goals": updated_goals})
        self.report_repo.create_next_version(
            cycle_id=clean_cycle,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_WEEKLY_PLAN,
            ),
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=updated_plan.model_dump(),
            commit=commit,
        )
        return matched_goal

    def _verify_cycle_patient_isolation(
        self,
        clean_cycle: str,
        expected_patient_id: Optional[str],
    ) -> bool:
        if expected_patient_id is None:
            return True
        clean_patient = expected_patient_id.strip()
        cycle_row = self.cycle_repo.get(clean_cycle)
        if cycle_row is None or cycle_row.patient_id != clean_patient:
            logger.warning(
                "Weekly plan goal update blocked due to cycle/patient mismatch: "
                "cycle_id=%s expected_patient_id=%s actual_patient_id=%s",
                clean_cycle,
                clean_patient,
                getattr(cycle_row, "patient_id", None),
            )
            return False
        return True

    def update_goal_known_facts(
        self,
        cycle_id: str,
        goal_id: str,
        extracted_facts: Any,
        *,
        expected_patient_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Optional[AthenaGoalItem]:
        """
        Safely merges newly extracted observation facts into `known_facts` of ONLY
        the specified `goal_id` within the active weekly plan of `cycle_id`.
        Enforces cycle/patient ownership when `expected_patient_id` is provided.
        """
        clean_cycle = cycle_id.strip()
        if not self._verify_cycle_patient_isolation(clean_cycle, expected_patient_id):
            return None

        reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
        )
        if not reports:
            return None

        latest_rep = reports[0]
        content = dict(latest_rep.content or {})
        try:
            plan = AthenaWeeklyPlanRecord.model_validate(content)
        except Exception:
            return None

        obs_date = (as_of or self._now_utc()).strftime("%Y-%m-%d")
        matched_goal: Optional[AthenaGoalItem] = None
        updated_goals: List[AthenaGoalItem] = []
        changed = False
        for g in plan.goals:
            if g.goal_id == goal_id:
                merged_facts = merge_goal_known_facts(
                    g.known_facts,
                    extracted_facts,
                    observed_at_date=obs_date,
                )
                if merged_facts != list(g.known_facts or []):
                    changed = True
                    updated_g = g.model_copy(update={"known_facts": merged_facts})
                else:
                    updated_g = g
                matched_goal = updated_g
                updated_goals.append(updated_g)
            else:
                updated_goals.append(g)

        if matched_goal is None or not changed:
            return matched_goal

        updated_plan = plan.model_copy(update={"goals": updated_goals})
        self.report_repo.create_next_version(
            cycle_id=clean_cycle,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_WEEKLY_PLAN,
            ),
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=updated_plan.model_dump(),
            commit=commit,
        )
        return matched_goal

    def update_goal_status(
        self,
        cycle_id: str,
        goal_id: str,
        status: AthenaGoalStatus,
        progress_notes: Optional[str] = None,
        extracted_facts: Optional[Any] = None,
        expected_patient_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Optional[AthenaGoalItem]:
        """Updates status, progress notes, and optionally merges new `known_facts` for a goal."""
        clean_cycle = cycle_id.strip()
        if not self._verify_cycle_patient_isolation(clean_cycle, expected_patient_id):
            return None

        reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
        )
        if not reports:
            return None

        latest_rep = reports[0]
        content = dict(latest_rep.content or {})
        try:
            plan = AthenaWeeklyPlanRecord.model_validate(content)
        except Exception:
            return None

        obs_date = (as_of or self._now_utc()).strftime("%Y-%m-%d")
        matched_goal: Optional[AthenaGoalItem] = None
        updated_goals: List[AthenaGoalItem] = []
        for g in plan.goals:
            if g.goal_id == goal_id:
                updates: Dict[str, Any] = {"status": status}
                if progress_notes is not None:
                    updates["progress_notes"] = progress_notes
                if extracted_facts is not None:
                    merged_facts = merge_goal_known_facts(
                        g.known_facts,
                        extracted_facts,
                        observed_at_date=obs_date,
                    )
                    if merged_facts != list(g.known_facts or []):
                        updates["known_facts"] = merged_facts
                updated_g = g.model_copy(update=updates)
                matched_goal = updated_g
                updated_goals.append(updated_g)
            else:
                updated_goals.append(g)

        if matched_goal is None:
            return None

        updated_plan = plan.model_copy(update={"goals": updated_goals})
        self.report_repo.create_next_version(
            cycle_id=clean_cycle,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_WEEKLY_PLAN,
            ),
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=updated_plan.model_dump(),
            commit=commit,
        )
        return matched_goal

    def get_next_active_goal(
        self,
        cycle_id: str,
        current_goal_id: Optional[str] = None,
        week_number: Optional[int] = None,
        as_of: Optional[datetime] = None,
    ) -> Optional[AthenaGoalItem]:
        """
        Retrieves the next eligible observation goal excluding current_goal_id,
        prioritized by lowest numerical rank:
        - Never returns COMPLETED, UNRESOLVED, or exhausted (questions_asked_count >= 2) goals.
        - Selects ACTIVE goals (< 2 questions) first, then DEFERRED goals (< 2 questions)
          that were not deferred/asked in the current 24h observation window.
        """
        plan = self.get_active_weekly_plan(cycle_id, week_number=week_number)
        if not plan or not plan.goals:
            return None

        active_goals = [
            g
            for g in plan.goals
            if g.status == AthenaGoalStatus.ACTIVE
            and g.questions_asked_count < 2
            and (current_goal_id is None or g.goal_id != current_goal_id)
        ]
        if active_goals:
            active_goals.sort(key=lambda g: g.priority)
            return active_goals[0]

        deferred_goals = [
            g
            for g in plan.goals
            if g.status == AthenaGoalStatus.DEFERRED
            and g.questions_asked_count < 2
            and (current_goal_id is None or g.goal_id != current_goal_id)
            and not self._is_goal_deferred_or_asked_in_current_window(
                cycle_id, g.goal_id, as_of=as_of
            )
        ]
        if deferred_goals:
            deferred_goals.sort(key=lambda g: g.priority)
            return deferred_goals[0]

        return None

    def are_all_goals_completed(
        self, cycle_id: str, week_number: Optional[int] = None
    ) -> bool:
        """
        Returns True if all goals in the active weekly plan are terminal
        (COMPLETED, UNRESOLVED, or have reached the maximum 2 planned questions).
        """
        plan = self.get_active_weekly_plan(cycle_id, week_number=week_number)
        if not plan or not plan.goals:
            return False

        return all(
            g.status in (AthenaGoalStatus.COMPLETED, AthenaGoalStatus.UNRESOLVED)
            or g.questions_asked_count >= 2
            for g in plan.goals
        )

    def resolve_daily_window(
        self, cycle_id: str, as_of: Optional[datetime] = None
    ) -> Tuple[datetime, datetime, int, int]:
        """
        Resolves the 24-hour observation window [window_start, window_end)
        relative to schedule anchor T0: [T0 + k*24h, T0 + (k+1)*24h).
        Returns (window_start, window_end, sprint_number, sprint_day).
        """
        clean_cycle = cycle_id.strip()
        ref_dt = as_of or self._now_utc()
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        else:
            ref_dt = ref_dt.astimezone(timezone.utc)

        anchor_reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
        )
        anchor_dt: Optional[datetime] = None
        if anchor_reports:
            c = anchor_reports[0].content or {}
            raw_anchor = c.get("anchor_timestamp_utc") or c.get("anchor_dt")
            if raw_anchor:
                try:
                    anchor_dt = datetime.fromisoformat(str(raw_anchor).replace("Z", "+00:00"))
                    if anchor_dt.tzinfo is None:
                        anchor_dt = anchor_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    anchor_dt = None

        if anchor_dt is not None:
            elapsed_seconds = (ref_dt - anchor_dt).total_seconds()
            if elapsed_seconds >= 0:
                k = int(elapsed_seconds // 86400)
            else:
                k = -1
            window_start = anchor_dt + timedelta(days=k)
            window_end = anchor_dt + timedelta(days=k + 1)
            sprint_number = max(1, (k // 7) + 1) if k >= 0 else 1
            sprint_day = max(1, (k % 7) + 1) if k >= 0 else 1
        else:
            window_start = ref_dt.replace(hour=0, minute=0, second=0, microsecond=0)
            window_end = window_start + timedelta(days=1)
            sprint_number = 1
            sprint_day = 1

        return window_start, window_end, sprint_number, sprint_day

    @staticmethod
    def _parse_iso_utc(raw_str: Optional[str], fallback_dt: Optional[datetime] = None) -> Optional[datetime]:
        if raw_str:
            try:
                dt = datetime.fromisoformat(str(raw_str).replace("Z", "+00:00"))
                return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
            except Exception:
                pass
        if fallback_dt is not None:
            return (
                fallback_dt.replace(tzinfo=timezone.utc)
                if fallback_dt.tzinfo is None
                else fallback_dt.astimezone(timezone.utc)
            )
        return None

    def get_latest_session_first_question_timestamp(
        self, cycle_id: str, before_or_at: Optional[datetime] = None
    ) -> Optional[datetime]:
        """
        Authoritatively resolves the server UTC creation timestamp (`asked_at_utc`)
        of the FIRST question of the most recent daily session for `cycle_id`.
        Invariants:
        - NEVER uses `answered_at_utc` (patient reply time does not restart the 24h clock).
        - NEVER treats reactive Stage 2 questions (`clarify` / `ask_next_goal` created during
          `routine_answer` / `user_message`) as session-opening first questions.
        - Survives server restarts because it reads durable `model_reports` records.
        """
        clean_cycle = cycle_id.strip()
        cutoff_dt: Optional[datetime] = None
        if before_or_at is not None:
            cutoff_dt = (
                before_or_at.replace(tzinfo=timezone.utc)
                if before_or_at.tzinfo is None
                else before_or_at.astimezone(timezone.utc)
            )

        # 1. Map question_id -> turn event_type from athena_chat_turn records
        turn_reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type="athena_chat_turn",
        )
        turn_event_by_qid: Dict[str, str] = {}
        session_turn_timestamps: List[datetime] = []
        for tr in turn_reports:
            tc = tr.content or {}
            ev = str(tc.get("event_type") or "").strip()
            qid = tc.get("question_id")
            if qid and ev:
                turn_event_by_qid[str(qid)] = ev
            if ev in ("first_planned_question", "daily_pulse"):
                t_dt = self._parse_iso_utc(tc.get("created_at"), tr.created_at)
                if t_dt is not None and (cutoff_dt is None or t_dt <= cutoff_dt):
                    session_turn_timestamps.append(t_dt)

        # 2. Collect distinct routine questions with their earliest asked_at_utc
        rq_reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
        )
        distinct_questions: Dict[str, Dict[str, Any]] = {}
        for r in reversed(rq_reports):
            c = r.content or {}
            qid = c.get("question_id")
            if not qid:
                continue
            q_dt = self._parse_iso_utc(c.get("asked_at_utc"), r.created_at)
            if q_dt is None:
                continue
            if cutoff_dt is not None and q_dt > cutoff_dt:
                continue
            qid_str = str(qid)
            if qid_str not in distinct_questions:
                distinct_questions[qid_str] = {
                    "question_id": qid_str,
                    "asked_dt": q_dt,
                    "is_session_first_question": c.get("is_session_first_question"),
                    "source_event_type": c.get("source_event_type"),
                }
            else:
                if q_dt < distinct_questions[qid_str]["asked_dt"]:
                    distinct_questions[qid_str]["asked_dt"] = q_dt
                if distinct_questions[qid_str]["is_session_first_question"] is None and c.get("is_session_first_question") is not None:
                    distinct_questions[qid_str]["is_session_first_question"] = c.get("is_session_first_question")
                if not distinct_questions[qid_str]["source_event_type"] and c.get("source_event_type"):
                    distinct_questions[qid_str]["source_event_type"] = c.get("source_event_type")

        if not distinct_questions:
            if session_turn_timestamps:
                return max(session_turn_timestamps)
            return None

        # Resolve schedule anchor T0 for window grouping fallback on raw test-seeded rows
        anchor_dt: Optional[datetime] = None
        anchor_reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_SCHEDULE_ANCHOR_REPORT_TYPE,
        )
        if anchor_reports:
            ac = anchor_reports[0].content or {}
            anchor_dt = self._parse_iso_utc(
                ac.get("anchor_timestamp_utc") or ac.get("anchor_dt"),
                anchor_reports[0].created_at,
            )

        sorted_qs = sorted(distinct_questions.values(), key=lambda item: item["asked_dt"])
        session_first_dts: List[datetime] = []
        seen_untagged_windows: set[int] = set()

        for q in sorted_qs:
            qid_str = q["question_id"]
            q_dt: datetime = q["asked_dt"]
            explicit_flag = q.get("is_session_first_question")
            src_ev = str(q.get("source_event_type") or turn_event_by_qid.get(qid_str) or "").strip()

            if explicit_flag is True or src_ev in ("first_planned_question", "daily_pulse"):
                session_first_dts.append(q_dt)
                if anchor_dt is not None:
                    win_idx = int((q_dt - anchor_dt).total_seconds() // 86400)
                    seen_untagged_windows.add(win_idx)
            elif explicit_flag is False or src_ev in ("routine_answer", "user_message"):
                # Reactive Stage 2 clarification or next-goal question — never a session start
                continue
            else:
                # Fallback for raw test-seeded questions without event metadata:
                # only the earliest question in a 24h calendar window is the session start.
                if anchor_dt is not None:
                    win_idx = int((q_dt - anchor_dt).total_seconds() // 86400)
                    if win_idx not in seen_untagged_windows:
                        seen_untagged_windows.add(win_idx)
                        session_first_dts.append(q_dt)
                else:
                    if not session_first_dts or (q_dt - session_first_dts[-1]).total_seconds() >= 86400:
                        session_first_dts.append(q_dt)

        if session_first_dts:
            return max(session_first_dts)
        return sorted_qs[0]["asked_dt"]

    def get_planned_questions_count_in_range(
        self, cycle_id: str, start_dt: datetime, end_dt: datetime
    ) -> int:
        """
        Counts distinct planned questions asked within [start_dt, end_dt).
        """
        clean_cycle = cycle_id.strip()
        eff_start = start_dt.replace(tzinfo=timezone.utc) if start_dt.tzinfo is None else start_dt.astimezone(timezone.utc)
        eff_end = end_dt.replace(tzinfo=timezone.utc) if end_dt.tzinfo is None else end_dt.astimezone(timezone.utc)

        reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
        )
        if not reports:
            return 0

        seen_qids = set()
        for r in reports:
            c = r.content or {}
            qid = c.get("question_id")
            if not qid:
                continue
            dt = self._parse_iso_utc(c.get("asked_at_utc"), r.created_at)
            if dt is not None and (eff_start <= dt < eff_end):
                seen_qids.add(str(qid))
        return len(seen_qids)

    def get_daily_planned_questions_count(
        self, cycle_id: str, as_of: Optional[datetime] = None
    ) -> int:
        """
        Authoritatively counts the number of distinct planned questions/clarifications
        asked within the active daily session / 24-hour window [T0 + k*24h, T0 + (k+1)*24h).
        If a new daily session started inside [window_start, window_end) at `session_start_dt`,
        counts questions in [session_start_dt, window_end) so spillover clarifications from
        a prior day's session before `session_start_dt` do not reduce the new session's budget.
        """
        clean_cycle = cycle_id.strip()
        ref_dt = as_of or self._now_utc()
        if ref_dt.tzinfo is None:
            ref_dt = ref_dt.replace(tzinfo=timezone.utc)
        else:
            ref_dt = ref_dt.astimezone(timezone.utc)

        window_start, window_end, _, _ = self.resolve_daily_window(clean_cycle, as_of=ref_dt)
        latest_session_start = self.get_latest_session_first_question_timestamp(
            clean_cycle, before_or_at=ref_dt
        )
        effective_start = window_start
        if latest_session_start is not None and window_start <= latest_session_start < window_end:
            effective_start = latest_session_start

        return self.get_planned_questions_count_in_range(clean_cycle, effective_start, window_end)

    def get_remaining_daily_budget(
        self, cycle_id: str, as_of: Optional[datetime] = None, max_daily: int = 3
    ) -> int:
        asked = self.get_daily_planned_questions_count(cycle_id, as_of=as_of)
        return max(0, max_daily - asked)

    def record_plan_execution_log(
        self,
        *,
        cycle_id: str,
        goal_id: str,
        goal_title: str,
        goal_status: AthenaGoalStatus,
        questions_asked_count: int,
        transition_reason: str,
        unresolved_points: Optional[List[str]] = None,
        next_action: str,
        sprint_number: int = 1,
        sprint_day: int = 1,
        question_id: Optional[str] = None,
        user_message_id: Optional[str] = None,
        curator_message_id: Optional[str] = None,
        clinical_log_report_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> AthenaPlanExecutionLogEntry:
        """
        Records a technical execution log entry for Athena's weekly plan progression.
        Persisted under report_type='athena_plan_execution_log', SERVER_ONLY.
        Strictly isolated from Weekly Consilium.
        """
        clean_cycle = cycle_id.strip()
        now_dt = as_of or self._now_utc()
        now_iso = now_dt.isoformat()
        log_id = f"log_exec_{clean_cycle}_s{sprint_number}_d{sprint_day}_{uuid.uuid4().hex[:8]}"
        resolved_chat_id = chat_id or f"chat_{clean_cycle}_w{sprint_number}"
        cand_sprint = f"sprint_{clean_cycle}_w{sprint_number}"[:64]
        eff_sprint_id = cand_sprint if self.sprint_repo.get(cand_sprint) is not None else None

        entry = AthenaPlanExecutionLogEntry(
            log_id=log_id,
            cycle_id=clean_cycle,
            sprint_number=sprint_number,
            sprint_day=sprint_day,
            goal_id=goal_id,
            goal_title=goal_title,
            goal_status=goal_status,
            questions_asked_count=questions_asked_count,
            transition_reason=transition_reason,
            unresolved_points=list(unresolved_points or []),
            next_action=next_action,
            timestamp_utc=now_iso,
            question_id=question_id,
            user_message_id=user_message_id,
            curator_message_id=curator_message_id,
            clinical_log_report_id=clinical_log_report_id,
            chat_id=resolved_chat_id,
        )

        self.report_repo.create_next_version(
            cycle_id=clean_cycle,
            sprint_id=eff_sprint_id,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_WEEKLY_PLAN,
            ),
            report_type=ATHENA_PLAN_EXECUTION_LOG_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=entry.model_dump(),
            commit=commit,
        )
        return entry

    def list_plan_execution_logs(self, cycle_id: str) -> List[AthenaPlanExecutionLogEntry]:
        """Lists technical execution log entries for cycle_id in chronological order."""
        clean_cycle = cycle_id.strip()
        reports = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=ATHENA_PLAN_EXECUTION_LOG_REPORT_TYPE,
        )
        entries: List[AthenaPlanExecutionLogEntry] = []
        for r in reversed(reports):
            try:
                entries.append(AthenaPlanExecutionLogEntry.model_validate(r.content or {}))
            except Exception:
                continue
        return entries

    def mark_goal_completed(
        self,
        cycle_id: str,
        goal_id: str,
        notes: Optional[str] = None,
        extracted_facts: Optional[Any] = None,
        expected_patient_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Optional[AthenaGoalItem]:
        """Marks goal as COMPLETED and optionally merges newly extracted known_facts."""
        return self.update_goal_status(
            cycle_id=cycle_id,
            goal_id=goal_id,
            status=AthenaGoalStatus.COMPLETED,
            progress_notes=notes,
            extracted_facts=extracted_facts,
            expected_patient_id=expected_patient_id,
            as_of=as_of,
            commit=commit,
        )

    def defer_goal(
        self,
        cycle_id: str,
        goal_id: str,
        reason: Optional[str] = None,
        extracted_facts: Optional[Any] = None,
        expected_patient_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Optional[AthenaGoalItem]:
        """
        Postpones goal to next day (DEFERRED) ONLY if it can still legally receive a question
        (questions_asked_count < 2). If 2 questions have already been asked on this goal,
        transitions it to UNRESOLVED instead of DEFERRED.
        Optionally merges newly extracted `known_facts` into the target goal.
        """
        plan = self.get_active_weekly_plan(cycle_id)
        if plan and plan.goals:
            target = next((g for g in plan.goals if g.goal_id == goal_id), None)
            if target is not None and target.questions_asked_count >= 2:
                return self.update_goal_status(
                    cycle_id=cycle_id,
                    goal_id=goal_id,
                    status=AthenaGoalStatus.UNRESOLVED,
                    progress_notes=(
                        reason
                        or "Maximum clarification attempts (2 questions per goal) reached without meeting sufficiency criteria."
                    ),
                    extracted_facts=extracted_facts,
                    expected_patient_id=expected_patient_id,
                    as_of=as_of,
                    commit=commit,
                )
        return self.update_goal_status(
            cycle_id=cycle_id,
            goal_id=goal_id,
            status=AthenaGoalStatus.DEFERRED,
            progress_notes=reason,
            extracted_facts=extracted_facts,
            expected_patient_id=expected_patient_id,
            as_of=as_of,
            commit=commit,
        )

    def mark_goal_unresolved(
        self,
        cycle_id: str,
        goal_id: str,
        reason: Optional[str] = None,
        extracted_facts: Optional[Any] = None,
        expected_patient_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
        commit: bool = True,
    ) -> Optional[AthenaGoalItem]:
        """Marks goal as UNRESOLVED when further questioning is clinically inappropriate."""
        return self.update_goal_status(
            cycle_id=cycle_id,
            goal_id=goal_id,
            status=AthenaGoalStatus.UNRESOLVED,
            progress_notes=reason,
            extracted_facts=extracted_facts,
            expected_patient_id=expected_patient_id,
            as_of=as_of,
            commit=commit,
        )

    def add_substantive_goal(
        self,
        cycle_id: str,
        goal_item: AthenaGoalItem,
        rationale: str,
        commit: bool = True,
    ) -> Optional[AthenaGoalItem]:
        """
        Appends a new substantive goal to the active weekly plan only if
        all prior goals are completed/unresolved AND a non-empty clinical rationale is provided.
        """
        clean_cycle = cycle_id.strip()
        if not rationale or not rationale.strip():
            raise ValueError("Cannot add substantive goal without a non-empty clinical rationale.")

        plan = self.get_active_weekly_plan(clean_cycle)
        if not plan:
            raise ValueError(f"No active weekly plan found for cycle '{clean_cycle}'.")

        if not self.are_all_goals_completed(clean_cycle):
            raise ValueError("Cannot add new substantive goal while prior active/deferred goals remain in progress.")

        updated_goals = list(plan.goals) + [goal_item]
        updated_plan = plan.model_copy(update={"goals": updated_goals})

        self.report_repo.create_next_version(
            cycle_id=clean_cycle,
            model=resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_WEEKLY_PLAN,
            ),
            report_type=ATHENA_WEEKLY_PLAN_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=updated_plan.model_dump(),
            commit=commit,
        )
        return goal_item
