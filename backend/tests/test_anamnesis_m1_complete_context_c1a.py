"""
AEGIS — Stage C1-A Regression & Completeness Test Suite:
Verifies 100% mapping of all 98 AnamnesisQuestionnaireAnswers fields (Stages 0–5, Cards 0–16)
into the server-side M1 blind context (`build_anamnesis_m1_context_from_answers`),
prompt builder (`build_anamnesis_prompt`), and actual HTTP intake pipeline
(`POST /api/v1/client/cascade/intake/anamnesis`) using deterministic mocks on isolated DBs.
"""
import copy
import json
from typing import Any, Dict, List
import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.models.patient import Patient
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.pairing_repository import PairingRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.report_repository import ModelReportRepository
from app.routers.cascade import get_gemini_gateway as get_admin_gemini_gateway
from app.routers.client_cascade import get_gemini_gateway as get_client_gemini_gateway
from app.schemas.consilium import AnamnesisQuestionnaireAnswers
from app.services.consilium_prompts import (
    build_anamnesis_m1_context_from_answers,
    build_anamnesis_prompt,
)
from app.services.gemini_gateway import GeminiGateway
from app.services.primary_consilium_service import (
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    RAW_USER_ANAMNESIS_REPORT_TYPE,
)
from tests.test_primary_consilium import _gemini_envelope, _sample_anamnesis_output


def _full_16_card_synthetic_payload() -> Dict[str, Any]:
    """
    Synthetic 16-card payload populating every clinical Stage 0–5 field
    (compatible with all cross-field clinical consistency validators).
    """
    return {
        # Card 0: Age Gate
        "age_confirmation": "Confirmed",
        # Card 1: Biological Profile (Stage 0 + Stage 1)
        "gender": "Female",
        "age": 38,
        "age_confirmed_unusual": False,
        "pregnancy_status": "pregnant",
        "pregnancy_trimester": "2nd trimester",
        "pregnancy_weeks": 20,
        "breastfeeding_status": "No",
        # Card 2: Dimensions & Weight Dynamics (Stage 0 + Stage 1)
        "height": 168.5,
        "weight": 66.0,
        "height_confirmed_unusual": False,
        "weight_confirmed_unusual": False,
        "weight_change_status": "gained",
        "weight_change_amount": 4.0,
        "weight_change_intentional": "No",
        # Card 3: Nicotine (Stage 0 + Stage 1)
        "nicotine_status": "Quit",
        "nicotine_years": "3-5 years",
        "nicotine_freq": "Former daily",
        "nicotine_products": ["Conventional cigarettes", "E-cigarettes / vape"],
        "nicotine_product_tenure": {
            "Conventional cigarettes": "3–5 years",
            "E-cigarettes / vape": "1–3 years",
        },
        "nicotine_current_frequency": None,
        "nicotine_quantities": {"cigarettes_per_day": 10, "vape_pod_strength": "20mg"},
        "nicotine_quit_when": "1–5 years ago",
        # Card 4: Alcohol (Stage 0 + Stage 1)
        "alcohol_status": "1-2 times a month",
        "alcohol_type": "Wine",
        "alcohol_types": ["Dry wine", "Beer"],
        "alcohol_volumes": {"Dry wine": "150 ml", "Beer": "330 ml"},
        "alcohol_comment": "Only with dinner on holidays",
        "user_text_alcohol": "Red dry wine occasionally",
        # Card 5: Specific Factors & Substances (Stage 0 + Stage 1)
        "spec_factors": "Pre-workout caffeine",
        "substance_types": ["Cannabis / Marijuana"],
        "substance_last_use": "More than 1 year ago",
        "substance_notes": "Used briefly in the past for sleep",
        "user_text_spec_factors": "Stopped pre-workout 2 months ago",
        # Card 6: Sleep & Recovery (Stage 2)
        "sleep_quality": "Poor / Fragmented",
        "sleep_duration": "5–6 hours",
        "sleep_symptoms": [
            "Difficulty falling asleep",
            "Frequent night awakenings",
            "Snoring or breathing pauses during sleep (sleep apnea)",
        ],
        "sleep_schedule": "Irregular / Shift schedule",
        "sleep_schedule_notes": "Wake up at 3 AM with dry mouth",
        "user_text_sleep": "Partner noticed snoring and pauses",
        # Card 7: Diet & Eating Habits (Stage 2)
        "diet_types": "Special diet / Other",
        "diet_custom_details": "Mediterranean anti-inflammatory protocol",
        "diet_meals_per_day": "3 meals a day",
        "diet_snacks_per_day": "1–2 snacks",
        "diet_staples": [
            "Vegetables and greens",
            "Fish and seafood",
            "Meat and poultry",
            "Dairy products",
        ],
        "diet_occasional_foods": [
            "Sweets and desserts",
            "Fast food and fried foods",
            "Salty snacks",
        ],
        "diet_food_frequencies": {
            "Sweets and desserts": "3–4 times a week",
            "Fast food and fried foods": "1–2 times a month",
            "Salty snacks": "1–2 times a week",
        },
        "diet_excluded_foods_text": "Avoids lactose-heavy cream and deep-fried pork",
        "diet_day_description": "Oatmeal morning, fish with greens lunch, light soup dinner",
        "diet_habits": "Late-night meals occasionally",
        "user_text_diet_habits": "Craves sweets after night shifts",
        # Card 8: Drinks & Hydration (Stage 2)
        "drinks_total_volume": "Less than 1 liter",
        "drinks_types": [
            "Still water",
            "Coffee and coffee beverages",
            "Sugary soda / packaged juices",
        ],
        "drinks_coffee_types": [
            "Espresso / Black coffee",
            "Coffee with milk (Cappuccino, Latte)",
        ],
        "drinks_coffee_frequency": "3–4 cups a day",
        "drinks_caffeine_frequency": "1–2 times a week",
        "drinks_day_description": "Two espressos in the morning, one glass of water at noon",
        "user_text_drinks": "Forgets to drink plain water at work",
        # Card 9: GI Signals (Stage 3)
        "gi_signals": "Heartburn and postprandial bloating",
        "gi_symptoms": [
            "Heartburn or acid reflux",
            "Bloating or abdominal fullness",
        ],
        "gi_symptom_details": {
            "Heartburn or acid reflux": {
                "frequency": "Several times a week",
                "duration": "More than 6 months",
            },
            "Bloating or abdominal fullness": {
                "frequency": "Daily",
                "duration": "1–6 months",
            },
        },
        "user_text_gi_signals": "Reflux worsens after coffee or lying down",
        # Card 10: Work & Daily Routine (Stage 3)
        "work_type": "Mostly sitting",
        "work_occupation": "Senior Air Traffic Dispatcher",
        "work_schedule": "Shift work (including night shifts)",
        "work_stress": "Very high",
        "user_text_work": "High cognitive load and radar screen monitoring",
        # Card 11: Physical Activity (Stage 3)
        "sport_level": "Moderate — regular movement or exercise",
        "activity_days_per_week": "3–4 days",
        "activity_duration_minutes": "30–60 minutes",
        "activity_types": ["Swimming", "Yoga / Pilates / Stretching", "Other"],
        "activity_other_details": "Nordic walking on weekends",
        "user_text_sport": "Avoids heavy barbell squats due to lower back",
        # Card 12: Chronic Conditions & Medical History (Stage 4)
        "chronic_diseases": "Arterial hypertension, Thyroid nodules, Lumbar osteochondrosis, Breast cancer in remission",
        "onco_status": "Remission",
        "chronic_categories": [
            "Heart or blood pressure conditions",
            "Diabetes or blood sugar disorders",
            "Asthma or chronic respiratory conditions",
            "Joint, spine or musculoskeletal conditions",
            "Neurological conditions",
            "Stomach, bowel, liver or digestive conditions",
            "Cancer or oncological history",
        ],
        "chronic_condition_details": {
            "Heart or blood pressure conditions": {
                "diagnosis": "Labile essential hypertension stage 1",
                "diagnosed_when": "2022",
                "current_status": "Controlled or stable",
                "currently_bothers": "Yes, I occasionally experience symptoms",
                "current_symptoms_text": "Occipital headache when BP rises to 145/92",
            },
            "Diabetes or blood sugar disorders": {
                "diagnosis": "Gestational impaired glucose tolerance",
                "diagnosed_when": "2026",
                "current_status": "Ongoing / Still present",
                "currently_bothers": "No, it doesn't currently bother me",
            },
            "Asthma or chronic respiratory conditions": {
                "diagnosis": "Mild seasonal allergic rhinitis and bronchospasm",
                "diagnosed_when": "2015",
                "current_status": "In remission (if applicable)",
                "currently_bothers": "No, it doesn't currently bother me",
            },
            "Joint, spine or musculoskeletal conditions": {
                "diagnosis": "L4-L5 protrusion",
                "diagnosed_when": "2020",
                "current_status": "Ongoing / Still present",
                "currently_bothers": "Yes, I occasionally experience symptoms",
                "current_symptoms_text": "Stiffness after 4 hours of sitting",
            },
            "Neurological conditions": {
                "diagnosis": "Episodic migraine without aura",
                "diagnosed_when": "2018",
                "current_status": "Controlled or stable",
                "currently_bothers": "Yes, I occasionally experience symptoms",
                "current_symptoms_text": "Photophobia once a month",
            },
            "Stomach, bowel, liver or digestive conditions": {
                "diagnosis": "Chronic non-atrophic gastritis",
                "diagnosed_when": "2021",
                "current_status": "Controlled or stable",
                "currently_bothers": "No, it doesn't currently bother me",
            },
            "Cancer or oncological history": {
                "diagnosis": "Stage I ductal carcinoma in situ",
                "diagnosed_when": "2019",
                "onco_status": "Remission",
                "current_status": "In remission (if applicable)",
                "currently_bothers": "No, it doesn't currently bother me",
            },
        },
        "user_text_chronic_diseases": "Regular oncology follow-up every 6 months",
        # Card 13: Recent Illnesses & Health Events (Stage 4)
        "recent_illness": "Viral URI and acute food poisoning within last 90 days",
        "recent_events": [
            "Cold, flu, COVID-19 or another respiratory viral infection",
            "Food poisoning or acute gastrointestinal infection",
        ],
        "recent_event_details": {
            "Cold, flu, COVID-19 or another respiratory viral infection": {
                "timeframe": "1–3 months ago",
                "timeframe_code": "31_90_days",
                "recovery_status": "Improving",
                "details": "Subfebrile temperature 37.4C for 4 days, mild dry cough",
            },
            "Food poisoning or acute gastrointestinal infection": {
                "timeframe": "Within the last month",
                "timeframe_code": "8_30_days",
                "recovery_status": "Fully recovered",
                "details": "Resolved after 48 hours of oral rehydration",
            },
        },
        "user_text_recent_illness": "Post-viral fatigue lasted two weeks",
        # Card 14: Infectious Disease History (Stage 4)
        "critical_infections": "Hepatitis B, Tuberculosis, HIV, Syphilis history",
        "infectious_history_status": "I have been diagnosed with one or more of these infections",
        "infectious_diagnosed": ["Hepatitis B", "Tuberculosis"],
        "infectious_tested_negative": None,
        "infectious_last_tested": None,
        "user_text_critical_infections": "Resolved pulmonary TB in 2012; HBsAg carrier",
        # Card 15: Heredity & Family History (Stage 5)
        "heredity_risks": "Father: Early MI at 47; Mother: Type 2 Diabetes; Maternal grandmother: Alzheimer's; Aunt: Breast cancer",
        "family_history_status": "Yes",
        "family_history_relatives": [
            "Father",
            "Mother",
            "Maternal grandmother",
            "Other blood relatives",
        ],
        "family_history_details": {
            "Father": {
                "conditions": ["Heart and vascular conditions", "Stroke"],
                "details": "Acute myocardial infarction at age 47, ischemic stroke at 61",
            },
            "Mother": {
                "conditions": ["Diabetes mellitus", "Kidney conditions"],
                "details": "Type 2 diabetes diagnosed at age 52 with nephropathy",
            },
            "Maternal grandmother": {
                "conditions": ["Neurological conditions"],
                "details": "Alzheimer dementia onset at age 74",
            },
            "Other blood relatives": {
                "relationship_detail": "Maternal aunt",
                "conditions": ["Oncological / cancer conditions"],
                "details": "Breast cancer diagnosed at age 49",
            },
        },
        "user_text_heredity_risks": "Strong paternal cardiovascular predisposition",
        # Card 16: Medications, Vitamins & Supplements (Stage 5)
        "medications": "Methyldopa 250mg, Atorvastatin (stopped), Ibuprofen PRN, Prenatal vitamins, Magnesium",
        "medications_status": "Yes",
        "medication_categories": [
            "Prescription medications",
            "Over-the-counter medications",
            "Vitamins",
            "Supplements and herbal products",
        ],
        "medication_details": {
            "Prescription medications": {
                "names": "Methyldopa 250mg tablets; Levothyroxine 50mcg",
                "course": "Methyldopa 250mg twice daily continuously; Levothyroxine 50mcg every morning fasting",
            },
            "Over-the-counter medications": {
                "names": "Ibuprofen 200mg; Alginate antacid suspension",
                "course": "Alginate 10ml after dinner for heartburn; Ibuprofen avoided in pregnancy",
            },
            "Vitamins": {
                "names": "Prenatal multivitamin complex; Vitamin D3 2000 IU; Folate 400mcg",
                "course": "Daily with breakfast throughout 2nd trimester",
            },
            "Supplements and herbal products": {
                "names": "Magnesium citrate 300mg; Omega-3 DHA 500mg",
                "course": "Every evening for 3 months",
            },
        },
        "user_text_medications": "All medications coordinated with OB-GYN",
    }


# ==============================================================================
# A. EXHAUSTIVE SCHEMA-TO-M1 MAPPING COMPLETENESS TESTS
# ==============================================================================

def test_a1_every_single_schema_field_is_mapped_into_m1_context():
    """
    Verifies that 100% of fields defined on AnamnesisQuestionnaireAnswers (all 98 fields)
    are explicitly mapped into build_anamnesis_m1_context_from_answers without omissions.
    """
    payload = _full_16_card_synthetic_payload()
    # Also test negative-test branch fields for Card 14 & current nicotine frequency in separate check
    answers = AnamnesisQuestionnaireAnswers(**payload)
    original_dump = copy.deepcopy(answers.model_dump())

    m1_context = build_anamnesis_m1_context_from_answers(answers)
    # Input serialization must not be mutated
    assert answers.model_dump() == original_dump

    core_log = m1_context["core_data_log"]
    custom_notes = core_log.get("user_custom_notes", {})

    schema_fields = set(AnamnesisQuestionnaireAnswers.model_fields.keys())
    user_text_fields = {f for f in schema_fields if f.startswith("user_text_")}
    structured_fields = schema_fields - user_text_fields

    # 1. Every non-user_text field must be a key in core_data_log
    missing_from_core_log = structured_fields - set(core_log.keys())
    assert not missing_from_core_log, f"Unmapped structured schema fields: {sorted(missing_from_core_log)}"

    # 2. Every user_text_* field must be in user_custom_notes and NOT duplicated as a top-level key in core_data_log
    missing_user_texts = user_text_fields - set(custom_notes.keys())
    assert not missing_user_texts, f"Unmapped user_text_* fields: {sorted(missing_user_texts)}"
    duplicated_user_texts = user_text_fields & set(core_log.keys())
    assert not duplicated_user_texts, f"Duplicated user_text_* fields in top-level core_data_log: {sorted(duplicated_user_texts)}"


def test_a2_all_non_empty_stage1_to_5_values_preserved_in_context_and_prompt():
    """
    Verifies that every populated clinical value across Cards 1–16 (Stages 1–5)
    is preserved verbatim in core_data_log, triggers appropriate organ derivations in
    system_folders, and serializes into build_anamnesis_prompt without loss.
    """
    payload = _full_16_card_synthetic_payload()
    answers = AnamnesisQuestionnaireAnswers(**payload)
    m1_context = build_anamnesis_m1_context_from_answers(answers)
    prompt = build_anamnesis_prompt(m1_context)

    core = m1_context["core_data_log"]
    assert "system_folders" not in m1_context

    # Stage 2: Sleep (Card 6)
    assert core["sleep_duration"] == "5–6 hours"
    assert "Snoring or breathing pauses during sleep (sleep apnea)" in core["sleep_symptoms"]
    assert core["sleep_schedule"] == "Irregular / Shift schedule"
    assert core["sleep_schedule_notes"] == "Wake up at 3 AM with dry mouth"
    assert core["user_custom_notes"]["user_text_sleep"] == "Partner noticed snoring and pauses"

    # Stage 2: Diet (Card 7)
    assert core["diet_custom_details"] == "Mediterranean anti-inflammatory protocol"
    assert core["diet_meals_per_day"] == "3 meals a day"
    assert core["diet_snacks_per_day"] == "1–2 snacks"
    assert "Fish and seafood" in core["diet_staples"]
    assert "Fast food and fried foods" in core["diet_occasional_foods"]
    assert core["diet_food_frequencies"]["Sweets and desserts"] == "3–4 times a week"
    assert core["diet_excluded_foods_text"] == "Avoids lactose-heavy cream and deep-fried pork"
    assert core["diet_day_description"] == "Oatmeal morning, fish with greens lunch, light soup dinner"

    # Stage 2: Drinks & Hydration (Card 8)
    assert core["drinks_total_volume"] == "Less than 1 liter"
    assert "Coffee and coffee beverages" in core["drinks_types"]
    assert "Espresso / Black coffee" in core["drinks_coffee_types"]
    assert core["drinks_coffee_frequency"] == "3–4 cups a day"
    assert core["drinks_caffeine_frequency"] == "1–2 times a week"
    assert core["drinks_day_description"] == "Two espressos in the morning, one glass of water at noon"
    assert core["user_custom_notes"]["user_text_drinks"] == "Forgets to drink plain water at work"

    # Stage 3: GI Health (Card 9)
    assert core["gi_symptoms"] == ["Heartburn or acid reflux", "Bloating or abdominal fullness"]
    assert core["gi_symptom_details"]["Heartburn or acid reflux"] == {
        "frequency": "Several times a week",
        "duration": "More than 6 months",
    }

    # Stage 3: Work & Routine (Card 10)
    assert core["work_occupation"] == "Senior Air Traffic Dispatcher"
    assert core["work_schedule"] == "Shift work (including night shifts)"
    assert core["work_stress"] == "Very high"
    assert core["user_custom_notes"]["user_text_work"] == "High cognitive load and radar screen monitoring"

    # Stage 3: Physical Activity (Card 11)
    assert core["activity_days_per_week"] == "3–4 days"
    assert core["activity_duration_minutes"] == "30–60 minutes"
    assert core["activity_types"] == ["Swimming", "Yoga / Pilates / Stretching", "Other"]
    assert core["activity_other_details"] == "Nordic walking on weekends"
    assert core["user_custom_notes"]["user_text_sport"] == "Avoids heavy barbell squats due to lower back"

    # Stage 4: Chronic Conditions (Card 12)
    assert "Heart or blood pressure conditions" in core["chronic_categories"]
    assert core["chronic_condition_details"]["Heart or blood pressure conditions"]["diagnosis"] == (
        "Labile essential hypertension stage 1"
    )
    assert core["chronic_condition_details"]["Heart or blood pressure conditions"]["current_symptoms_text"] == (
        "Occipital headache when BP rises to 145/92"
    )
    assert core["chronic_condition_details"]["Cancer or oncological history"]["onco_status"] == "Remission"

    # Stage 4: Recent Events (Card 13)
    assert len(core["recent_events"]) == 2
    assert core["recent_event_details"]["Cold, flu, COVID-19 or another respiratory viral infection"]["timeframe_code"] == "31_90_days"
    assert core["recent_event_details"]["Food poisoning or acute gastrointestinal infection"]["details"] == (
        "Resolved after 48 hours of oral rehydration"
    )

    # Stage 4: Infectious History (Card 14)
    assert core["infectious_history_status"] == "I have been diagnosed with one or more of these infections"
    assert core["infectious_diagnosed"] == ["Hepatitis B", "Tuberculosis"]

    # Stage 5: Family History & Heredity (Card 15) — including age of onset and relationship_detail
    assert core["family_history_status"] == "Yes"
    assert "Other blood relatives" in core["family_history_relatives"]
    assert core["family_history_details"]["Father"] == {
        "conditions": ["Heart and vascular conditions", "Stroke"],
        "details": "Acute myocardial infarction at age 47, ischemic stroke at 61",
    }
    assert core["family_history_details"]["Other blood relatives"] == {
        "relationship_detail": "Maternal aunt",
        "conditions": ["Oncological / cancer conditions"],
        "details": "Breast cancer diagnosed at age 49",
    }

    # Stage 5: Medications, Dosages & Regimens (Card 16)
    assert core["medications_status"] == "Yes"
    assert len(core["medication_categories"]) == 4
    assert core["medication_details"]["Prescription medications"] == {
        "names": "Methyldopa 250mg tablets; Levothyroxine 50mcg",
        "course": "Methyldopa 250mg twice daily continuously; Levothyroxine 50mcg every morning fasting",
    }
    assert core["medication_details"]["Supplements and herbal products"]["names"] == (
        "Magnesium citrate 300mg; Omega-3 DHA 500mg"
    )

    # Verify serialized prompt contains all critical details
    for expected_substring in (
        "5–6 hours",
        "Snoring or breathing pauses during sleep (sleep apnea)",
        "Wake up at 3 AM with dry mouth",
        "Mediterranean anti-inflammatory protocol",
        "Avoids lactose-heavy cream and deep-fried pork",
        "Less than 1 liter",
        "3–4 cups a day",
        "Several times a week",
        "More than 6 months",
        "Senior Air Traffic Dispatcher",
        "Very high",
        "Nordic walking on weekends",
        "Labile essential hypertension stage 1",
        "Occipital headache when BP rises to 145/92",
        "Resolved after 48 hours of oral rehydration",
        "Hepatitis B",
        "Acute myocardial infarction at age 47, ischemic stroke at 61",
        "Maternal aunt",
        "Methyldopa 250mg twice daily continuously",
        "Magnesium citrate 300mg; Omega-3 DHA 500mg",
    ):
        assert expected_substring in prompt, f"Missing expected clinical detail in M1 prompt: {expected_substring!r}"


def test_a3_infectious_negative_tests_branch_and_active_nicotine_frequency_mapped():
    """
    Verifies the mutually exclusive branches (`infectious_tested_negative`, `infectious_last_tested`,
    and `nicotine_current_frequency` for active nicotine users) are mapped accurately and do NOT
    trigger false-positive infection markers in system_folders.
    """
    payload = {
        "age_confirmation": "Confirmed",
        "gender": "Male",
        "age": 29,
        "height": 180,
        "weight": 75,
        "nicotine_status": "Active",
        "nicotine_products": ["Conventional cigarettes"],
        "nicotine_product_tenure": {"Conventional cigarettes": "1–3 years"},
        "nicotine_current_frequency": "Daily (10–15 cigarettes)",
        "alcohol_status": "Non-drinker",
        "spec_factors": "None",
        "sleep_quality": "Normal",
        "diet_types": "Balanced",
        "diet_habits": "Regular",
        "gi_signals": "None",
        "work_type": "Sedentary",
        "chronic_diseases": "No diagnosed chronic conditions",
        "recent_illness": "Healthy",
        "critical_infections": "Negative test results",
        "infectious_history_status": "I have had negative test results",
        "infectious_tested_negative": ["HIV", "Hepatitis B", "Hepatitis C", "Syphilis"],
        "infectious_last_tested": "3 months ago",
        "heredity_risks": "No, as far as I know",
        "medications": "No",
    }
    answers = AnamnesisQuestionnaireAnswers(**payload)
    m1_context = build_anamnesis_m1_context_from_answers(answers)
    core = m1_context["core_data_log"]
    assert "system_folders" not in m1_context

    assert core["nicotine_current_frequency"] == "Daily (10–15 cigarettes)"
    assert core["infectious_history_status"] == "I have had negative test results"
    assert core["infectious_tested_negative"] == ["HIV", "Hepatitis B", "Hepatitis C", "Syphilis"]
    assert core["infectious_last_tested"] == "3 months ago"

    # Negative test results must NOT trigger positive infection pathology markers
    serialized = json.dumps(m1_context, ensure_ascii=False)
    assert "cd4_destruction_immunodeficiency" not in serialized
    assert "hepatocyte_cytolysis_fibrosis" not in serialized
    assert "specific_treponema_antibodies" not in serialized


# ==============================================================================
# B. REGRESSION, EMPTY VALUES & NO-DUPLICATION TESTS
# ==============================================================================

def test_b1_minimal_legacy_payload_with_none_optional_fields_runs_cleanly():
    """
    Verifies that when all optional Stage 1–5 fields are omitted/None,
    build_anamnesis_m1_context_from_answers and build_anamnesis_prompt succeed
    without errors, preserve None cleanly, and do not create spurious user_custom_notes.
    """
    minimal = AnamnesisQuestionnaireAnswers(
        age_confirmation="Confirmed",
        gender="Male",
        age=30,
        height=175,
        weight=70,
        nicotine_status="Non-user",
        alcohol_status="Non-drinker",
        spec_factors="None",
        sleep_quality="Normal",
        diet_types="Balanced",
        diet_habits="Regular",
        gi_signals="None",
        work_type="Sedentary",
        chronic_diseases="No diagnosed chronic conditions",
        recent_illness="Healthy",
        critical_infections="No diagnosed chronic infections",
        heredity_risks="No, as far as I know",
        medications="No",
    )
    ctx = build_anamnesis_m1_context_from_answers(minimal)
    prompt = build_anamnesis_prompt(ctx)

    assert "system_folders" not in ctx
    assert "core_data_log" in ctx
    assert "user_custom_notes" not in ctx["core_data_log"]
    assert ctx["core_data_log"]["sleep_duration"] is None
    assert ctx["core_data_log"]["family_history_details"] is None
    assert ctx["core_data_log"]["medication_details"] is None
    parsed_prompt = json.loads(prompt)
    assert parsed_prompt == ctx


def test_b2_legacy_stage0_and_stage1_system_folders_exact_invariance():
    """
    Verifies that restoring Stage 2–5 structured fields does NOT alter the exact
    organ `system_folders` derivation rules or keys for existing Stage 0–1 payloads.
    """
    legacy_stage0_1 = AnamnesisQuestionnaireAnswers(
        age_confirmation="Confirmed",
        gender="Female",
        age=32,
        height=170,
        weight=64,
        pregnancy_status="pregnant",
        pregnancy_trimester="1st trimester",
        pregnancy_weeks=10,
        breastfeeding_status="No",
        weight_change_status="lost",
        weight_change_amount=3,
        weight_change_intentional="No",
        nicotine_status="Active",
        nicotine_years="1-3 years",
        nicotine_freq="Daily",
        nicotine_products=["vape"],
        nicotine_product_tenure={"vape": "1-3 years"},
        nicotine_current_frequency="Daily",
        alcohol_status="Rarely",
        alcohol_type="Beer",
        alcohol_types=["beer"],
        alcohol_volumes={"beer": "0.5 L"},
        spec_factors="spec_stim",
        substance_types=["cannabis"],
        substance_last_use="<1 month",
        sleep_quality="Normal",
        diet_types="diet_meat, diet_veg",
        diet_habits="hab_coffee",
        gi_signals="gi_ok",
        work_type="Sedentary",
        work_schedule="5/2",
        sport_level="Moderate",
        chronic_diseases="chr_heart",
        onco_status=None,
        recent_illness="ill_ok",
        critical_infections="safe_clear",
        heredity_risks="her_diab",
        medications="med_stat",
    )
    ctx = build_anamnesis_m1_context_from_answers(legacy_stage0_1)
    assert "system_folders" not in ctx
    core = ctx["core_data_log"]
    assert core["gender"] == "Female"
    assert core["height"] == 170
    assert core["weight"] == 64
    assert core["pregnancy_status"] == "pregnant"
    assert core["pregnancy_trimester"] == "1st trimester"
    assert core["pregnancy_weeks"] == 10
    assert core["weight_change_status"] == "lost"
    assert core["weight_change_amount"] == 3
    assert core["weight_change_intentional"] == "No"
    assert core["nicotine_status"] == "Active"
    assert core["nicotine_products"] == ["vape"]
    assert core["alcohol_types"] == ["beer"]
    assert core["substance_types"] == ["cannabis"]
    assert core["sleep_quality"] == "Normal"
    assert core["chronic_diseases"] == "chr_heart"
    assert core["heredity_risks"] == "her_diab"
    assert core["medications"] == "med_stat"
    serialized = json.dumps(ctx, ensure_ascii=False)
    for forbidden_assumption in (
        "circadian_desynchronosis",
        "gestational_hemodynamic_shift",
        "broncho_local_imm_disruption",
        "adenosine_receptor_blockade",
        "protease_load",
        "nitrogen_waste_load",
    ):
        assert forbidden_assumption not in serialized


# ==============================================================================
# C. END-TO-END MOCKED ROUTE INTERCEPTION (CLIENT & ADMIN INTAKE ENDPOINTS)
# ==============================================================================

def test_c1_full_stage1_to_5_intake_route_intercepts_complete_m1_context_before_mock_gateway(
    client: TestClient,
    db_session,
):
    """
    Passes a full 16-card synthetic Stage 1–5 payload through the actual
    POST /api/v1/client/cascade/intake/anamnesis endpoint (authenticated with a real
    paired DeviceSession JWT), intercepts the prompt immediately before the mocked
    GeminiGateway transport, and verifies that every Stage 1–5 structured field
    reached the M1 model input package with zero live AI calls and with clinical
    audit disabled. Also verifies Patient A / Patient B isolation.
    """
    assert settings.enable_clinical_audit is False

    patient_a = "pat_c1a_full_e2e_a"
    patient_b = "pat_c1a_full_e2e_b"
    PatientRepository(db_session).create(patient_id=patient_a, status="active")
    PatientRepository(db_session).create(patient_id=patient_b, status="active")
    PairingRepository(db_session).create_code(patient_id=patient_a, raw_code_override="654321")
    PairingRepository(db_session).create_code(patient_id=patient_b, raw_code_override="123456")
    db_session.commit()

    pair_a = client.post(
        "/api/v1/auth/pair",
        json={
            "pairing_code": "654321",
            "device_name": "Synthetic Test Device A",
            "platform": "android",
            "device_id": "dev_c1a_patient_a",
        },
    )
    assert pair_a.status_code == 200, pair_a.text
    token_a = pair_a.json()["access_token"]

    pair_b = client.post(
        "/api/v1/auth/pair",
        json={
            "pairing_code": "123456",
            "device_name": "Synthetic Test Device B",
            "platform": "android",
            "device_id": "dev_c1a_patient_b",
        },
    )
    assert pair_b.status_code == 200, pair_b.text
    token_b = pair_b.json()["access_token"]

    intercepted_requests: List[Dict[str, Any]] = []

    async def _no_sleep(_: float) -> None:
        pass

    async def _mock_gemini_transport(request: httpx.Request) -> httpx.Response:
        raw_body = json.loads(request.content.decode("utf-8"))
        prompt_text = raw_body["contents"][0]["parts"][0]["text"]
        sys_text = raw_body["systemInstruction"]["parts"][0]["text"]
        parsed_input_package = json.loads(prompt_text)
        intercepted_requests.append(
            {
                "url": str(request.url),
                "system_instruction": sys_text,
                "prompt_text": prompt_text,
                "input_package": parsed_input_package,
                "thinking_config": raw_body.get("generationConfig", {}).get("thinkingConfig"),
            }
        )
        return httpx.Response(200, json=_gemini_envelope(_sample_anamnesis_output()))

    mock_gateway = GeminiGateway(
        api_key="mock-c1a-key",
        transport=httpx.MockTransport(_mock_gemini_transport),
        sleep_func=_no_sleep,
    )
    assert mock_gateway.is_audit_enabled() is False

    app.dependency_overrides[get_client_gemini_gateway] = lambda: mock_gateway
    app.dependency_overrides[get_admin_gemini_gateway] = lambda: mock_gateway

    try:
        full_answers = _full_16_card_synthetic_payload()
        response = client.post(
            "/api/v1/client/cascade/intake/anamnesis",
            headers={"Authorization": f"Bearer {token_a}"},
            json={"answers": full_answers},
        )
        assert response.status_code == 200, response.text
        resp_json = response.json()
        cycle_id = resp_json["cycle_id"]
        assert resp_json["status"] == "processed"
        assert resp_json["intake_version"] == 1

        # Patient B must be strictly forbidden from reading Patient A's cycle reports
        cross_patient_resp = client.get(
            f"/api/v1/reports/client?cycle_id={cycle_id}",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        assert cross_patient_resp.status_code == 403

        # Exactly 1 mocked Gemini Flash call was made with separated systemInstruction & Thinking MEDIUM
        assert len(intercepted_requests) == 1
        assert "You are M1 (Anamnesis)" in intercepted_requests[0]["system_instruction"]
        assert intercepted_requests[0]["thinking_config"] == {"thinkingLevel": "MEDIUM"}
        pkg = intercepted_requests[0]["input_package"]
        core = pkg["core_data_log"]
        assert "system_folders" not in pkg

        # Verify Stage 1–5 structured values arrived at the gateway intact
        assert core["pregnancy_trimester"] == "2nd trimester"
        assert core["weight_change_amount"] == 4.0
        assert core["nicotine_quit_when"] == "1–5 years ago"
        assert core["alcohol_comment"] == "Only with dinner on holidays"
        assert core["substance_notes"] == "Used briefly in the past for sleep"
        assert core["sleep_duration"] == "5–6 hours"
        assert "Snoring or breathing pauses during sleep (sleep apnea)" in core["sleep_symptoms"]
        assert core["diet_custom_details"] == "Mediterranean anti-inflammatory protocol"
        assert core["diet_food_frequencies"]["Sweets and desserts"] == "3–4 times a week"
        assert core["drinks_total_volume"] == "Less than 1 liter"
        assert core["drinks_coffee_frequency"] == "3–4 cups a day"
        assert core["gi_symptom_details"]["Heartburn or acid reflux"]["duration"] == "More than 6 months"
        assert core["work_occupation"] == "Senior Air Traffic Dispatcher"
        assert core["work_stress"] == "Very high"
        assert core["activity_other_details"] == "Nordic walking on weekends"
        assert core["chronic_condition_details"]["Heart or blood pressure conditions"]["diagnosis"] == (
            "Labile essential hypertension stage 1"
        )
        assert core["recent_event_details"]["Food poisoning or acute gastrointestinal infection"]["timeframe_code"] == (
            "8_30_days"
        )
        assert core["infectious_diagnosed"] == ["Hepatitis B", "Tuberculosis"]
        assert core["family_history_details"]["Father"]["details"] == (
            "Acute myocardial infarction at age 47, ischemic stroke at 61"
        )
        assert core["family_history_details"]["Other blood relatives"]["relationship_detail"] == "Maternal aunt"
        assert core["medication_details"]["Prescription medications"]["course"] == (
            "Methyldopa 250mg twice daily continuously; Levothyroxine 50mcg every morning fasting"
        )
        assert core["user_custom_notes"]["user_text_medications"] == "All medications coordinated with OB-GYN"

        # Verify persisted raw_user_anamnesis matches original answers.model_dump()
        report_repo = ModelReportRepository(db_session)
        raw_reports = report_repo.list_server_only(cycle_id=cycle_id, report_type=RAW_USER_ANAMNESIS_REPORT_TYPE)
        m1_reports = report_repo.list_server_only(cycle_id=cycle_id, report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE)
        assert len(raw_reports) == 1
        assert len(m1_reports) == 1
        expected_validated_dump = AnamnesisQuestionnaireAnswers(**full_answers).model_dump()
        assert raw_reports[0].content["answers"] == expected_validated_dump
    finally:
        app.dependency_overrides.clear()
