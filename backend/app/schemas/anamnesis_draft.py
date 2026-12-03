import hashlib
import json
import re
from typing import Any, Dict, List, Optional, Union
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


MAX_DRAFT_PAYLOAD_BYTES = 65536


class AnamnesisDraftAnswers(BaseModel):
    """
    Strictly allowlisted progressive draft schema covering Cards 0–16 raw fields.
    All fields are optional because the draft is updated incrementally after each
    confirmed NEXT. Rejects unknown keys (e.g. AI outputs, vitals, labs, patient_id).
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    # Progress cursor
    anamnesis_last_page: Optional[int] = Field(default=None, ge=0, le=16)

    # Card 0: Age Gate
    age_confirmation: Optional[str] = Field(default=None, max_length=64)

    # Card 1: Biological Profile
    gender: Optional[str] = Field(default=None, max_length=32)
    age: Optional[Union[int, float, str]] = Field(default=None)
    age_confirmed_unusual: Optional[bool] = Field(default=None)
    pregnancy_status: Optional[str] = Field(default=None, max_length=64)
    pregnancy_trimester: Optional[str] = Field(default=None, max_length=128)
    pregnancy_weeks: Optional[Union[int, float, str]] = Field(default=None)
    breastfeeding_status: Optional[str] = Field(default=None, max_length=64)

    # Card 2: Dimensions & Dynamics
    height: Optional[Union[int, float, str]] = Field(default=None)
    weight: Optional[Union[int, float, str]] = Field(default=None)
    height_confirmed_unusual: Optional[bool] = Field(default=None)
    weight_confirmed_unusual: Optional[bool] = Field(default=None)
    weight_change_status: Optional[str] = Field(default=None, max_length=64)
    weight_change_amount: Optional[Union[int, float, str]] = Field(default=None)
    weight_change_intentional: Optional[str] = Field(default=None, max_length=64)

    # Card 3: Nicotine
    nicotine_status: Optional[str] = Field(default=None, max_length=128)
    nicotine_years: Optional[str] = Field(default=None, max_length=128)
    nicotine_freq: Optional[str] = Field(default=None, max_length=128)
    nicotine_products: Optional[List[str]] = Field(default=None, max_length=32)
    nicotine_product_tenure: Optional[Dict[str, str]] = Field(default=None)
    nicotine_current_frequency: Optional[str] = Field(default=None, max_length=128)
    nicotine_quantities: Optional[Dict[str, Any]] = Field(default=None)
    nicotine_quit_when: Optional[str] = Field(default=None, max_length=128)

    # Card 4: Alcohol
    alcohol_status: Optional[str] = Field(default=None, max_length=128)
    alcohol_type: Optional[str] = Field(default=None, max_length=128)
    alcohol_types: Optional[List[str]] = Field(default=None, max_length=32)
    alcohol_volumes: Optional[Dict[str, str]] = Field(default=None)
    alcohol_comment: Optional[str] = Field(default=None, max_length=1024)
    user_text_alcohol: Optional[str] = Field(default=None, max_length=1024)
    text_alcohol: Optional[str] = Field(default=None, max_length=1024)

    # Card 5: Substances & Spec Factors
    spec_factors: Optional[str] = Field(default=None, max_length=512)
    substance_types: Optional[List[str]] = Field(default=None, max_length=32)
    substance_last_use: Optional[str] = Field(default=None, max_length=128)
    substance_notes: Optional[str] = Field(default=None, max_length=1024)
    user_text_spec_factors: Optional[str] = Field(default=None, max_length=1024)
    text_spec_factors: Optional[str] = Field(default=None, max_length=1024)

    # Card 6: Sleep & Recovery
    sleep_quality: Optional[str] = Field(default=None, max_length=128)
    sleep_duration: Optional[str] = Field(default=None, max_length=128)
    sleep_symptoms: Optional[List[str]] = Field(default=None, max_length=32)
    sleep_schedule: Optional[str] = Field(default=None, max_length=128)
    sleep_schedule_notes: Optional[str] = Field(default=None, max_length=1024)
    user_text_sleep: Optional[str] = Field(default=None, max_length=1024)
    text_sleep: Optional[str] = Field(default=None, max_length=1024)

    # Card 7: Diet & Eating Habits
    diet_types: Optional[str] = Field(default=None, max_length=512)
    diet_custom_details: Optional[str] = Field(default=None, max_length=512)
    diet_meals_per_day: Optional[str] = Field(default=None, max_length=128)
    diet_snacks_per_day: Optional[str] = Field(default=None, max_length=128)
    diet_staples: Optional[List[str]] = Field(default=None, max_length=32)
    diet_occasional_foods: Optional[List[str]] = Field(default=None, max_length=32)
    diet_food_frequencies: Optional[Dict[str, str]] = Field(default=None)
    diet_excluded_foods_text: Optional[str] = Field(default=None, max_length=1024)
    diet_day_description: Optional[str] = Field(default=None, max_length=1024)
    diet_habits: Optional[str] = Field(default=None, max_length=512)
    user_text_diet_habits: Optional[str] = Field(default=None, max_length=1024)
    text_diet_habits: Optional[str] = Field(default=None, max_length=1024)
    text_diet_day: Optional[str] = Field(default=None, max_length=1024)

    # Card 8: Drinks & Hydration
    drinks_total_volume: Optional[str] = Field(default=None, max_length=128)
    drinks_types: Optional[List[str]] = Field(default=None, max_length=32)
    drinks_coffee_types: Optional[List[str]] = Field(default=None, max_length=32)
    drinks_coffee_frequency: Optional[str] = Field(default=None, max_length=128)
    drinks_caffeine_frequency: Optional[str] = Field(default=None, max_length=128)
    drinks_day_description: Optional[str] = Field(default=None, max_length=1024)
    user_text_drinks: Optional[str] = Field(default=None, max_length=1024)
    text_drinks: Optional[str] = Field(default=None, max_length=1024)

    # Card 9: GI Signals
    gi_signals: Optional[str] = Field(default=None, max_length=512)
    gi_symptoms: Optional[List[str]] = Field(default=None, max_length=32)
    gi_symptom_details: Optional[Dict[str, Dict[str, str]]] = Field(default=None)
    user_text_gi_signals: Optional[str] = Field(default=None, max_length=1024)
    text_gi_signals: Optional[str] = Field(default=None, max_length=1024)

    # Card 10: Work & Daily Routine
    work_type: Optional[str] = Field(default=None, max_length=128)
    work_occupation: Optional[str] = Field(default=None, max_length=256)
    work_schedule: Optional[str] = Field(default=None, max_length=128)
    work_stress: Optional[str] = Field(default=None, max_length=64)
    user_text_work: Optional[str] = Field(default=None, max_length=1024)
    text_work: Optional[str] = Field(default=None, max_length=1024)

    # Card 11: Physical Activity
    sport_level: Optional[str] = Field(default=None, max_length=128)
    activity_days_per_week: Optional[str] = Field(default=None, max_length=64)
    activity_duration_minutes: Optional[str] = Field(default=None, max_length=64)
    activity_types: Optional[List[str]] = Field(default=None, max_length=32)
    activity_other_details: Optional[str] = Field(default=None, max_length=256)
    user_text_sport: Optional[str] = Field(default=None, max_length=1024)
    text_sport: Optional[str] = Field(default=None, max_length=1024)

    # Card 12: Chronic Conditions
    chronic_diseases: Optional[str] = Field(default=None, max_length=1024)
    onco_status: Optional[str] = Field(default=None, max_length=128)
    chronic_categories: Optional[List[str]] = Field(default=None, max_length=32)
    chronic_condition_details: Optional[Dict[str, Dict[str, str]]] = Field(default=None)
    user_text_chronic_diseases: Optional[str] = Field(default=None, max_length=1024)
    text_chronic_diseases: Optional[str] = Field(default=None, max_length=1024)

    # Card 13: Recent Illnesses & Health Events
    recent_illness: Optional[str] = Field(default=None, max_length=512)
    recent_events: Optional[List[str]] = Field(default=None, max_length=32)
    recent_event_details: Optional[Dict[str, Dict[str, str]]] = Field(default=None)
    user_text_recent_illness: Optional[str] = Field(default=None, max_length=1024)
    text_recent_illness: Optional[str] = Field(default=None, max_length=1024)

    # Card 14: Infectious Disease History
    critical_infections: Optional[str] = Field(default=None, max_length=512)
    infectious_history_status: Optional[str] = Field(default=None, max_length=128)
    infectious_diagnosed: Optional[List[str]] = Field(default=None, max_length=32)
    infectious_tested_negative: Optional[List[str]] = Field(default=None, max_length=32)
    infectious_last_tested: Optional[str] = Field(default=None, max_length=256)
    user_text_critical_infections: Optional[str] = Field(default=None, max_length=1024)
    text_critical_infections: Optional[str] = Field(default=None, max_length=1024)

    # Card 15: Heredity & Family History
    heredity_risks: Optional[str] = Field(default=None, max_length=1024)
    family_history_status: Optional[str] = Field(default=None, max_length=128)
    family_history_relatives: Optional[List[str]] = Field(default=None, max_length=32)
    family_history_details: Optional[Dict[str, Dict[str, Any]]] = Field(default=None)
    user_text_heredity_risks: Optional[str] = Field(default=None, max_length=1024)
    text_heredity_risks: Optional[str] = Field(default=None, max_length=1024)

    # Card 16: Medications, Vitamins & Supplements
    medications: Optional[str] = Field(default=None, max_length=1024)
    medications_status: Optional[str] = Field(default=None, max_length=128)
    medication_categories: Optional[List[str]] = Field(default=None, max_length=32)
    medication_details: Optional[Dict[str, Dict[str, str]]] = Field(default=None)
    user_text_medications: Optional[str] = Field(default=None, max_length=1024)
    text_medications: Optional[str] = Field(default=None, max_length=1024)

    @field_validator("age", "height", "weight", "pregnancy_weeks", "weight_change_amount")
    @classmethod
    def _bound_scalar_length(cls, v: Any) -> Any:
        if isinstance(v, str) and len(v) > 32:
            raise ValueError("Numeric draft string exceeds maximum allowed length (32).")
        return v

    def to_compact_dict(self) -> Dict[str, Any]:
        return self.model_dump(exclude_none=True)


_NON_MEDICAL_PREFILL_KEYS = frozenset({"anamnesis_last_page", "age_confirmation"})


def sanitize_prefill_answers_for_neo(
    raw_answers: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """
    Sanitizes historical `raw_user_anamnesis` answers from the immediately preceding
    completed cycle through the strict `AnamnesisDraftAnswers` allowlist for NEO-03
    prefill.

    Guarantees:
    - Unknown / non-allowlisted keys (AI shelves, SERVER_ONLY fields, metadata) are dropped.
    - Never fabricates missing answers or substitutes clinical defaults.
    - Schema-evolution resilient: if an individual legacy field fails current validation,
      only that incompatible field is dropped while all compatible fields are preserved.
    - Resets `anamnesis_last_page` to 1 and keeps `age_confirmation = 'Confirmed'` ONLY
      when at least one compatible medical answer was recovered.
    - Returns `{}` when source answers are missing/empty so an empty form is never
      misrepresented as a restored anamnesis.
    """
    if not isinstance(raw_answers, dict) or not raw_answers:
        return {}

    allowed_fields = set(AnamnesisDraftAnswers.model_fields.keys())
    candidate: Dict[str, Any] = {}
    for key, value in raw_answers.items():
        if key not in allowed_fields or key == "anamnesis_last_page" or value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        candidate[key] = value

    if not candidate:
        return {}

    validated: Dict[str, Any]
    try:
        validated = AnamnesisDraftAnswers.model_validate(candidate).to_compact_dict()
    except Exception:
        # Schema-evolution fallback: validate each allowlisted field independently
        # so one incompatible legacy value never discards valid fields.
        validated = {}
        for key, value in candidate.items():
            try:
                single = AnamnesisDraftAnswers.model_validate({key: value}).to_compact_dict()
                if key in single:
                    validated[key] = single[key]
            except Exception:
                continue

    has_medical_answers = any(
        k not in _NON_MEDICAL_PREFILL_KEYS for k in validated.keys()
    )
    if not has_medical_answers:
        return {}

    validated["age_confirmation"] = "Confirmed"
    validated["anamnesis_last_page"] = 1
    return validated


def normalize_canonical_json_value(value: Any) -> Any:
    """
    Recursively normalizes a JSON-serializable structure for deterministic hashing:
    - Dicts: drops entries where value is None, converts keys to str, normalizes values.
    - Lists/Tuples: preserves order, normalizes elements.
    - Floats: converts integral floats (e.g. 180.0) to int (180) so numeric representations match.
    """
    if isinstance(value, dict):
        return {
            str(k): normalize_canonical_json_value(v)
            for k, v in value.items()
            if v is not None
        }
    if isinstance(value, (list, tuple)):
        return [normalize_canonical_json_value(item) for item in value]
    if isinstance(value, float) and not isinstance(value, bool) and value.is_integer():
        return int(value)
    return value


def compute_canonical_draft_hash(answers_dict: Dict[str, Any], last_completed_card: int) -> str:
    normalized_answers = normalize_canonical_json_value(answers_dict or {})
    canonical = json.dumps(
        {
            "last_completed_card": int(last_completed_card),
            "answers": normalized_answers,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_canonical_m1_payload_hash(answers: Any) -> str:
    """
    Computes the authoritative server-side SHA-256 payload_hash for an Anamnesis M1 submission.
    Accepts either a validated `AnamnesisQuestionnaireAnswers` instance or a raw answers dict.
    Normalizes nested structures, strips None values, and sorts keys deterministically.
    """
    if hasattr(answers, "model_dump"):
        raw_dict = answers.model_dump(exclude_none=True)
    elif isinstance(answers, dict):
        raw_dict = dict(answers)
    else:
        raw_dict = {}
    normalized = normalize_canonical_json_value(raw_dict)
    canonical = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AnamnesisDraftPutRequest(BaseModel):
    """
    Request schema for `PUT /api/v1/client/anamnesis/draft`.
    Does not accept `patient_id` or `cycle_id` in the body; the authenticated
    device session determines `patient_id` authoritatively.
    """

    model_config = ConfigDict(extra="forbid")

    answers: AnamnesisDraftAnswers
    last_completed_card: int = Field(..., ge=0, le=16)
    client_sequence: int = Field(..., ge=1)
    payload_hash: Optional[str] = Field(default=None, min_length=64, max_length=64)
    expected_version: Optional[int] = Field(default=None, ge=0)

    @field_validator("payload_hash")
    @classmethod
    def _validate_hex_hash(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        clean = v.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", clean):
            raise ValueError("payload_hash must be a valid 64-character SHA-256 hex digest.")
        return clean

    @model_validator(mode="after")
    def _validate_size(self) -> "AnamnesisDraftPutRequest":
        compact = self.answers.to_compact_dict()
        raw_bytes = json.dumps(compact, ensure_ascii=False).encode("utf-8")
        if len(raw_bytes) > MAX_DRAFT_PAYLOAD_BYTES:
            raise ValueError(
                f"Anamnesis draft payload exceeds maximum allowed size ({MAX_DRAFT_PAYLOAD_BYTES} bytes)."
            )
        return self


class AnamnesisDraftResponse(BaseModel):
    """Response schema for GET/PUT anamnesis draft."""

    model_config = ConfigDict(extra="forbid")

    exists: bool
    draft_version: int = 0
    client_sequence: int = 0
    last_completed_card: int = 0
    payload_hash: Optional[str] = None
    applied: bool = True
    stale_ignored: bool = False
    is_finalized: bool = False
    answers: Dict[str, Any] = Field(default_factory=dict)
    updated_at_utc: Optional[str] = None
    cycle_id: Optional[str] = None
    is_returning_cycle: bool = False
    prefilled_from_cycle_id: Optional[str] = None
    returning_banner_dismissed: bool = False
    has_prefilled_answers: bool = False


class AnamnesisDraftConflictDetail(BaseModel):
    """Structured detail returned on HTTP 409 draft conflict."""

    model_config = ConfigDict(extra="forbid")

    error: str
    reason: str
    server_draft_version: int
    server_client_sequence: int
    server_last_completed_card: int
    server_payload_hash: str
    is_finalized: bool
    server_answers: Dict[str, Any] = Field(default_factory=dict)
    updated_at_utc: Optional[str] = None
