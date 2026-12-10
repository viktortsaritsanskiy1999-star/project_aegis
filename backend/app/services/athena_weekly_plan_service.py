import inspect
import json
import logging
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

logger = logging.getLogger("aegis.athena_weekly_plan")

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
        """
        Recursively compacts questionnaire structures while STRICTLY preserving:
        - boolean `False` (never dropped by truthiness checks),
        - numeric `0` and `0.0` (never dropped by truthiness checks),
        - explicit negative answers (e.g. 'None', 'No', 'Нет', 'Never'),
        - non-empty strings, lists, and nested dicts.
        Drops only `None`, whitespace-only strings, and empty containers.
        """
        if value is None:
            return None
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            return stripped if stripped else None
        if isinstance(value, list):
            cleaned_items = []
            for item in value:
                cleaned = AthenaWeeklyPlanService._clean_questionnaire_value(item)
                if cleaned is not None:
                    cleaned_items.append(cleaned)
            return cleaned_items if cleaned_items else None
        if isinstance(value, dict):
            cleaned_dict: Dict[str, Any] = {}
            for k, v in value.items():
                cleaned = AthenaWeeklyPlanService._clean_questionnaire_value(v)
                if cleaned is not None:
                    cleaned_dict[str(k)] = cleaned
            return cleaned_dict if cleaned_dict else None
        return value

    @classmethod
    def extract_active_questionnaire_answers(
        cls, raw_answers: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Produces a complete, authoritative dictionary of active user questionnaire
        answers from `raw_user_anamnesis.content['answers']` without AI calls:
        - Preserves ALL filled fields across all 16 cards, nested structures, follow-ups,
          custom free-text notes (`user_text_*`), explicit negative answers, boolean `False`,
          and numeric `0`.
        - Excludes UI-only navigation keys (`anamnesis_last_page`).
        - Deterministically prunes stale answers from cancelled / hidden conditional branches
          consistent with `AnamnesisQuestionnaireAnswers.validate_clinical_consistency` so
          inactive branch leftovers (e.g., after switching answers or NEO prefill edits)
          are never presented as active facts.
        """
        if not isinstance(raw_answers, dict) or not raw_answers:
            return {}

        cleaned: Dict[str, Any] = {}
        for key, raw_val in raw_answers.items():
            key_str = str(key)
            if key_str == "anamnesis_last_page":
                continue
            val = cls._clean_questionnaire_value(raw_val)
            if val is not None:
                cleaned[key_str] = val

        if not cleaned:
            return {}

        def _norm(v: Any) -> str:
            return str(v).strip().lower() if v is not None else ""

        def _drop(*keys: str) -> None:
            for k in keys:
                cleaned.pop(k, None)

        # Card 1: Biological profile & pregnancy branch
        gender_low = _norm(cleaned.get("gender"))
        if gender_low in ("male", "m", "мужской", "м"):
            _drop("pregnancy_status", "pregnancy_trimester", "pregnancy_weeks", "breastfeeding_status")
        else:
            preg_low = _norm(cleaned.get("pregnancy_status"))
            if preg_low in (
                "нет",
                "no",
                "not pregnant",
                "предпочитаю не отвечать",
                "prefer_not_to_say",
                "prefer not to say",
                "prefer not to answer",
                "declined",
            ):
                _drop("pregnancy_trimester", "pregnancy_weeks")

        # Card 2: Weight change branch
        wc_low = _norm(cleaned.get("weight_change_status"))
        if wc_low in (
            "вес примерно одинаковый",
            "stable",
            "weight is approximately the same",
            "не знаю / не отслеживаю",
            "unknown",
            "i don't know / don't track",
        ):
            _drop("weight_change_amount", "weight_change_intentional")

        # Card 3: Nicotine branch
        nic_low = _norm(cleaned.get("nicotine_status"))
        if nic_low in (
            "никогда",
            "never",
            "non-user",
            "не курю",
            "no",
            "none",
            "предпочитаю не отвечать",
            "prefer_not_to_say",
            "prefer not to say",
            "prefer not to answer",
            "declined",
        ):
            _drop(
                "nicotine_years",
                "nicotine_freq",
                "nicotine_products",
                "nicotine_product_tenure",
                "nicotine_current_frequency",
                "nicotine_quantities",
                "nicotine_quit_when",
            )
        else:
            is_former_nic = nic_low in (
                "употреблял(а) раньше, сейчас нет",
                "former",
                "former smoker / user",
                "quit",
                "used before, not now",
            )
            if is_former_nic:
                _drop("nicotine_current_frequency", "nicotine_quantities", "nicotine_freq")
            elif nic_low:
                _drop("nicotine_quit_when")

            if isinstance(cleaned.get("nicotine_products"), list):
                active_prods = set(cleaned["nicotine_products"])
                active_prods_low = {_norm(p) for p in active_prods}

                # nicotine_product_tenure is keyed by product display label
                if isinstance(cleaned.get("nicotine_product_tenure"), dict):
                    pruned_tenure = {
                        k: v for k, v in cleaned["nicotine_product_tenure"].items() if k in active_prods
                    }
                    if pruned_tenure:
                        cleaned["nicotine_product_tenure"] = pruned_tenure
                    else:
                        cleaned.pop("nicotine_product_tenure", None)

                # nicotine_quantities is keyed by metric identifiers (not product names):
                #   cigarettes_per_day -> Conventional cigarettes (and NOT Occasional)
                #   sticks_per_day     -> Heated tobacco (IQOS, etc.)
                #   vape_nicotine_type -> E-cigarettes / vape
                # Unknown keys are preserved intact (never dropped for not matching product names).
                if not is_former_nic and isinstance(cleaned.get("nicotine_quantities"), dict):
                    is_occasional_nic = nic_low in (
                        "occasional",
                        "occasionally",
                        "редко / иногда",
                        "эпизодически",
                        "иногда",
                    )
                    pruned_quantities: Dict[str, Any] = {}
                    for qk, qv in cleaned["nicotine_quantities"].items():
                        if qk == "cigarettes_per_day":
                            if "conventional cigarettes" in active_prods_low and not is_occasional_nic:
                                pruned_quantities[qk] = qv
                        elif qk == "sticks_per_day":
                            if "heated tobacco (iqos, etc.)" in active_prods_low:
                                pruned_quantities[qk] = qv
                        elif qk == "vape_nicotine_type":
                            if "e-cigarettes / vape" in active_prods_low:
                                pruned_quantities[qk] = qv
                        else:
                            pruned_quantities[qk] = qv
                    if pruned_quantities:
                        cleaned["nicotine_quantities"] = pruned_quantities
                    else:
                        cleaned.pop("nicotine_quantities", None)

        # Card 4: Alcohol branch
        alc_low = _norm(cleaned.get("alcohol_status"))
        if alc_low in (
            "не употребляю",
            "none",
            "non-drinker",
            "non-user",
            "не пью",
            "no",
            "0",
            "предпочитаю не отвечать",
            "prefer_not_to_say",
            "prefer not to say",
            "prefer not to answer",
            "declined",
        ):
            _drop("alcohol_type", "alcohol_types", "alcohol_volumes")
        elif isinstance(cleaned.get("alcohol_types"), list) and isinstance(cleaned.get("alcohol_volumes"), dict):
            active_alc = set(cleaned["alcohol_types"])
            pruned = {k: v for k, v in cleaned["alcohol_volumes"].items() if k in active_alc}
            if pruned:
                cleaned["alcohol_volumes"] = pruned
            else:
                cleaned.pop("alcohol_volumes", None)

        # Card 5: Substances branch
        if isinstance(cleaned.get("substance_types"), list):
            sub_neg = {
                "не употребляю",
                "предпочитаю не отвечать",
                "none",
                "no",
                "prefer_not_to_say",
                "prefer not to say",
                "prefer not to answer",
                "declined",
            }
            if any(_norm(s) in sub_neg for s in cleaned["substance_types"]):
                _drop("substance_last_use")

        # Card 7: Diet branch
        dt_low = _norm(cleaned.get("diet_types"))
        if dt_low and not any(w in dt_low for w in ("other", "другое", "special diet")):
            _drop("diet_custom_details")
        if isinstance(cleaned.get("diet_occasional_foods"), list):
            has_none_occ = any(
                _norm(s) in ("none of the above", "ничего из перечисленного", "none")
                for s in cleaned["diet_occasional_foods"]
            )
            if has_none_occ:
                _drop("diet_food_frequencies")
            elif isinstance(cleaned.get("diet_food_frequencies"), dict):
                active_occ = set(cleaned["diet_occasional_foods"])
                pruned = {k: v for k, v in cleaned["diet_food_frequencies"].items() if k in active_occ}
                if pruned:
                    cleaned["diet_food_frequencies"] = pruned
                else:
                    cleaned.pop("diet_food_frequencies", None)

        # Card 8: Drinks / coffee branch
        if isinstance(cleaned.get("drinks_types"), list):
            dt_types_low = [_norm(d) for d in cleaned["drinks_types"]]
            has_coffee = any(
                "coffee and coffee beverages" in d
                or "кофе и кофейные напитки" in d
                or (d.startswith("coffee") and "decaf" not in d)
                for d in dt_types_low
            )
            if not has_coffee:
                _drop("drinks_coffee_types", "drinks_coffee_frequency")

        # Card 9: GI symptoms branch
        if isinstance(cleaned.get("gi_symptoms"), list):
            has_none_gi = any(
                _norm(s) in ("none of the above", "ничего из перечисленного", "none", "no discomfort")
                for s in cleaned["gi_symptoms"]
            )
            if has_none_gi:
                _drop("gi_symptom_details")
            elif isinstance(cleaned.get("gi_symptom_details"), dict):
                active_gi = set(cleaned["gi_symptoms"])
                pruned = {k: v for k, v in cleaned["gi_symptom_details"].items() if k in active_gi}
                if pruned:
                    cleaned["gi_symptom_details"] = pruned
                else:
                    cleaned.pop("gi_symptom_details", None)

        # Card 11: Physical activity branch
        sl_low = _norm(cleaned.get("sport_level"))
        if sl_low and any(w in sl_low for w in ("almost no", "нет активности", "couch", "none")):
            _drop(
                "activity_days_per_week",
                "activity_duration_minutes",
                "activity_types",
                "activity_other_details",
            )
        elif isinstance(cleaned.get("activity_types"), list):
            has_other_act = any(
                _norm(t) == "other" or "другое" in _norm(t) for t in cleaned["activity_types"]
            )
            if not has_other_act:
                _drop("activity_other_details")

        # Card 12: Chronic conditions branch
        if isinstance(cleaned.get("chronic_categories"), list):
            neg_cats = {"no diagnosed chronic conditions", "not sure / haven't been evaluated"}
            if any(_norm(c) in neg_cats for c in cleaned["chronic_categories"]):
                _drop("chronic_condition_details", "onco_status")
            else:
                active_cats = set(cleaned["chronic_categories"])
                if "Cancer or oncological history" not in active_cats:
                    _drop("onco_status")
                if isinstance(cleaned.get("chronic_condition_details"), dict):
                    pruned_chronic: Dict[str, Any] = {}
                    no_sym_bothers = {"No, it doesn't currently bother me", "Not sure"}
                    for cat, details in cleaned["chronic_condition_details"].items():
                        if cat not in active_cats:
                            continue
                        if isinstance(details, dict):
                            entry = dict(details)
                            if entry.get("currently_bothers") in no_sym_bothers:
                                entry.pop("current_symptoms_text", None)
                            pruned_chronic[cat] = entry
                        else:
                            pruned_chronic[cat] = details
                    if pruned_chronic:
                        cleaned["chronic_condition_details"] = pruned_chronic
                    else:
                        cleaned.pop("chronic_condition_details", None)

        # Card 13: Recent health events branch
        if isinstance(cleaned.get("recent_events"), list):
            has_none_ev = any(_norm(e) in ("none of the above", "none") for e in cleaned["recent_events"])
            if has_none_ev:
                _drop("recent_event_details")
            elif isinstance(cleaned.get("recent_event_details"), dict):
                active_ev = set(cleaned["recent_events"])
                pruned = {k: v for k, v in cleaned["recent_event_details"].items() if k in active_ev}
                if pruned:
                    cleaned["recent_event_details"] = pruned
                else:
                    cleaned.pop("recent_event_details", None)

        # Card 14: Infectious history branch
        inf_status = cleaned.get("infectious_history_status")
        if inf_status is not None:
            if inf_status == "I have been diagnosed with one or more of these infections":
                _drop("infectious_tested_negative", "infectious_last_tested")
            elif inf_status == "I have had negative test results":
                _drop("infectious_diagnosed", "user_text_critical_infections")
            else:
                _drop(
                    "infectious_diagnosed",
                    "infectious_tested_negative",
                    "infectious_last_tested",
                    "user_text_critical_infections",
                )

        # Card 15: Family history branch
        fh_status = cleaned.get("family_history_status")
        if fh_status is not None:
            if fh_status != "Yes":
                _drop("family_history_relatives", "family_history_details")
            elif isinstance(cleaned.get("family_history_relatives"), list) and isinstance(
                cleaned.get("family_history_details"), dict
            ):
                active_rels = set(cleaned["family_history_relatives"])
                pruned_fh: Dict[str, Any] = {}
                for rel, rel_detail in cleaned["family_history_details"].items():
                    if rel not in active_rels:
                        continue
                    if isinstance(rel_detail, dict):
                        entry = dict(rel_detail)
                        if rel != "Other blood relatives":
                            entry.pop("relationship_detail", None)
                        pruned_fh[rel] = entry
                    else:
                        pruned_fh[rel] = rel_detail
                if pruned_fh:
                    cleaned["family_history_details"] = pruned_fh
                else:
                    cleaned.pop("family_history_details", None)

        # Card 16: Medications & supplements branch
        med_status = cleaned.get("medications_status")
        if med_status is not None:
            if med_status != "Yes":
                _drop("medication_categories", "medication_details")
            elif isinstance(cleaned.get("medication_categories"), list) and isinstance(
                cleaned.get("medication_details"), dict
            ):
                active_meds = set(cleaned["medication_categories"])
                pruned = {k: v for k, v in cleaned["medication_details"].items() if k in active_meds}
                if pruned:
                    cleaned["medication_details"] = pruned
                else:
                    cleaned.pop("medication_details", None)

        return cleaned

    def _gather_complete_questionnaire(self, cycle_id: str) -> Optional[Dict[str, Any]]:
        """
        Loads the latest authoritative `raw_user_anamnesis` for the current cycle
        and returns a structured self-reported questionnaire payload preserving all
        active filled answers, units, nested follow-ups, negative answers, `false`, and `0`.
        """
        raw_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
        )
        if not raw_reports:
            return None

        latest = raw_reports[0]
        content = latest.content or {}
        raw_answers = content.get("answers")
        if not isinstance(raw_answers, dict):
            return None

        active_answers = self.extract_active_questionnaire_answers(raw_answers)
        if not active_answers:
            return None

        unit_map = {
            "age": "years",
            "height": "cm",
            "weight": "kg",
            "weight_change_amount": "kg",
            "pregnancy_weeks": "weeks",
            "activity_duration_minutes": "minutes",
        }
        present_units = {k: u for k, u in unit_map.items() if k in active_answers}

        payload: Dict[str, Any] = {
            "source": "patient_self_reported_questionnaire",
            "questionnaire_version": latest.version,
            "answers": active_answers,
        }
        if present_units:
            payload["field_units"] = present_units
        return payload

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

    def update_goal_status(
        self,
        cycle_id: str,
        goal_id: str,
        status: AthenaGoalStatus,
        progress_notes: Optional[str] = None,
        commit: bool = True,
    ) -> Optional[AthenaGoalItem]:
        """Updates status and progress notes for a goal."""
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
                updates: Dict[str, Any] = {"status": status}
                if progress_notes is not None:
                    updates["progress_notes"] = progress_notes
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
        self, cycle_id: str, goal_id: str, notes: Optional[str] = None, commit: bool = True
    ) -> Optional[AthenaGoalItem]:
        """Marks goal as COMPLETED."""
        return self.update_goal_status(
            cycle_id=cycle_id,
            goal_id=goal_id,
            status=AthenaGoalStatus.COMPLETED,
            progress_notes=notes,
            commit=commit,
        )

    def defer_goal(
        self, cycle_id: str, goal_id: str, reason: Optional[str] = None, commit: bool = True
    ) -> Optional[AthenaGoalItem]:
        """
        Postpones goal to next day (DEFERRED) ONLY if it can still legally receive a question
        (questions_asked_count < 2). If 2 questions have already been asked on this goal,
        transitions it to UNRESOLVED instead of DEFERRED.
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
                    commit=commit,
                )
        return self.update_goal_status(
            cycle_id=cycle_id,
            goal_id=goal_id,
            status=AthenaGoalStatus.DEFERRED,
            progress_notes=reason,
            commit=commit,
        )

    def mark_goal_unresolved(
        self, cycle_id: str, goal_id: str, reason: Optional[str] = None, commit: bool = True
    ) -> Optional[AthenaGoalItem]:
        """Marks goal as UNRESOLVED when further questioning is clinically inappropriate."""
        return self.update_goal_status(
            cycle_id=cycle_id,
            goal_id=goal_id,
            status=AthenaGoalStatus.UNRESOLVED,
            progress_notes=reason,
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
