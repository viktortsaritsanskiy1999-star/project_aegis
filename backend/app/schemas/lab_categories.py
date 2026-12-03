from __future__ import annotations

import re
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict


class LabCategoryId(str, Enum):
    """
    Canonical CLOSED SET of 10 clinical laboratory categories for AEGIS Lab Ledger.
    Backend is the single source of truth for category IDs, ordering, and display names.
    """

    CBC = "cbc"
    BIOCHEMISTRY = "biochemistry"
    LIPIDS = "lipids"
    ELECTROLYTES_VITAMINS = "electrolytes_vitamins"
    HORMONES = "hormones"
    INFLAMMATION_IMMUNE = "inflammation_immune"
    COAGULATION = "coagulation"
    INFECTIONS = "infections"
    URINALYSIS_STOOL = "urinalysis_stool"
    OTHER = "other"


LAB_CATEGORY_ORDER: Tuple[LabCategoryId, ...] = (
    LabCategoryId.CBC,
    LabCategoryId.BIOCHEMISTRY,
    LabCategoryId.LIPIDS,
    LabCategoryId.ELECTROLYTES_VITAMINS,
    LabCategoryId.HORMONES,
    LabCategoryId.INFLAMMATION_IMMUNE,
    LabCategoryId.COAGULATION,
    LabCategoryId.INFECTIONS,
    LabCategoryId.URINALYSIS_STOOL,
    LabCategoryId.OTHER,
)

LAB_CATEGORY_DISPLAY_NAMES: Dict[LabCategoryId, str] = {
    LabCategoryId.CBC: "Complete Blood Count",
    LabCategoryId.BIOCHEMISTRY: "Biochemistry & Metabolic",
    LabCategoryId.LIPIDS: "Lipid Profile",
    LabCategoryId.ELECTROLYTES_VITAMINS: "Electrolytes, Iron & Vitamins",
    LabCategoryId.HORMONES: "Hormones & Endocrine",
    LabCategoryId.INFLAMMATION_IMMUNE: "Inflammation & Immunology",
    LabCategoryId.COAGULATION: "Coagulation",
    LabCategoryId.INFECTIONS: "Infections & Microbiology",
    LabCategoryId.URINALYSIS_STOOL: "Urinalysis & Stool",
    LabCategoryId.OTHER: "Other & Specialized",
}


class LabCategoryDescriptor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category_id: LabCategoryId
    display_name: str


def build_lab_category_catalog() -> List[LabCategoryDescriptor]:
    return [
        LabCategoryDescriptor(
            category_id=cat_id,
            display_name=LAB_CATEGORY_DISPLAY_NAMES[cat_id],
        )
        for cat_id in LAB_CATEGORY_ORDER
    ]


_CANONICAL_VALUE_MAP: Dict[str, LabCategoryId] = {c.value: c for c in LAB_CATEGORY_ORDER}

_LEGACY_CATEGORY_ALIAS_MAP: Dict[str, LabCategoryId] = {
    # Legacy 8-category OCR values & Mock transport values
    "blood_count": LabCategoryId.CBC,
    "complete_blood_count": LabCategoryId.CBC,
    "hematology": LabCategoryId.CBC,
    "haematology": LabCategoryId.CBC,
    "cbc": LabCategoryId.CBC,
    "oak": LabCategoryId.CBC,
    "оак": LabCategoryId.CBC,
    "biochemistry": LabCategoryId.BIOCHEMISTRY,
    "biochemistry_metabolic": LabCategoryId.BIOCHEMISTRY,
    "metabolic": LabCategoryId.BIOCHEMISTRY,
    "renal": LabCategoryId.BIOCHEMISTRY,
    "liver": LabCategoryId.BIOCHEMISTRY,
    "hepatic": LabCategoryId.BIOCHEMISTRY,
    "chemistry": LabCategoryId.BIOCHEMISTRY,
    "lipids": LabCategoryId.LIPIDS,
    "lipid_profile": LabCategoryId.LIPIDS,
    "lipid_panel": LabCategoryId.LIPIDS,
    "electrolytes_vitamins": LabCategoryId.ELECTROLYTES_VITAMINS,
    "vitamins": LabCategoryId.ELECTROLYTES_VITAMINS,
    "electrolytes": LabCategoryId.ELECTROLYTES_VITAMINS,
    "iron": LabCategoryId.ELECTROLYTES_VITAMINS,
    "iron_studies": LabCategoryId.ELECTROLYTES_VITAMINS,
    "minerals": LabCategoryId.ELECTROLYTES_VITAMINS,
    "hormones": LabCategoryId.HORMONES,
    "hormones_endocrine": LabCategoryId.HORMONES,
    "endocrine": LabCategoryId.HORMONES,
    "thyroid": LabCategoryId.HORMONES,
    "inflammation_immune": LabCategoryId.INFLAMMATION_IMMUNE,
    "immunology": LabCategoryId.INFLAMMATION_IMMUNE,
    "inflammation": LabCategoryId.INFLAMMATION_IMMUNE,
    "autoimmune": LabCategoryId.INFLAMMATION_IMMUNE,
    "allergy": LabCategoryId.INFLAMMATION_IMMUNE,
    "coagulation": LabCategoryId.COAGULATION,
    "hemostasis": LabCategoryId.COAGULATION,
    "coagulogram": LabCategoryId.COAGULATION,
    "infections": LabCategoryId.INFECTIONS,
    "infections_microbiology": LabCategoryId.INFECTIONS,
    "microbiology": LabCategoryId.INFECTIONS,
    "serology": LabCategoryId.INFECTIONS,
    "infection": LabCategoryId.INFECTIONS,
    "urinalysis_stool": LabCategoryId.URINALYSIS_STOOL,
    "urinalysis": LabCategoryId.URINALYSIS_STOOL,
    "urine": LabCategoryId.URINALYSIS_STOOL,
    "stool": LabCategoryId.URINALYSIS_STOOL,
    "coprogram": LabCategoryId.URINALYSIS_STOOL,
    "other": LabCategoryId.OTHER,
    "other_specialized": LabCategoryId.OTHER,
    "specialized": LabCategoryId.OTHER,
}

# Specimen-first cues for Urinalysis & Stool (MUST run before serum biochemistry/CBC).
_URINE_STOOL_KEY_EXACT = {
    "uacr",
    "acr",
    "microalbumin",
    "urine_microalbumin",
    "urine_albumin",
    "urine_creatinine",
    "urine_glucose",
    "urine_protein",
    "protein_urine",
    "glucose_urine",
    "creatinine_urine",
    "urine_ph",
    "urine_specific_gravity",
    "specific_gravity",
    "urobilinogen",
    "ketones_urine",
    "urine_ketones",
    "nitrites_urine",
    "urine_nitrites",
    "leukocytes_urine",
    "urine_leukocytes",
    "erythrocytes_urine",
    "urine_erythrocytes",
    "urine_bilirubin",
    "urine_color",
    "urine_transparency",
    "fecal_calprotectin",
    "calprotectin",
    "stool_calprotectin",
    "occult_blood",
    "fecal_occult_blood",
    "fob",
    "fit_test",
    "stool_elastase",
    "pancreatic_elastase",
    "coprogram",
    "helminth_eggs",
}

_URINE_STOOL_SUBSTRINGS = (
    "urine",
    "urinalysis",
    "urobilinogen",
    "microalbumin",
    "uacr",
    "stool",
    "fecal",
    "faecal",
    "calprotectin",
    "copro",
    "occult_blood",
    "occult blood",
    "нечипоренк",
    "зимницк",
    "копрограмм",
    "кальпротектин",
    "уробилиноген",
    "скрытую кровь",
    "скрытая кровь",
    "микроальбумин",
)

# Word-boundary Cyrillic patterns so 'мочевина'/'мочевая кислота'/'калий'/'кальций' never false-match!
_URINE_STOOL_REGEXES = (
    re.compile(r"(?<![а-яёa-z])моч(?:а|е|и|у|ой)(?![а-яёa-z])", re.IGNORECASE),
    re.compile(r"(?<![а-яёa-z])оам(?![а-яёa-z])", re.IGNORECASE),
    re.compile(r"(?<![а-яёa-z])кал(?:а|е|у|ом)?(?![а-яёa-z])", re.IGNORECASE),
    re.compile(r"(?<![а-яёa-z])удельн[а-яё]+\s+вес", re.IGNORECASE),
)

# High-precision exact marker_key dictionary (checked BEFORE broad legacy aliases like "biochemistry").
_EXACT_MARKER_KEY_TO_CATEGORY: Dict[str, LabCategoryId] = {
    # 1. CBC (Complete Blood Count) — includes ESR (СОЭ) per canonical boundary rules
    "hemoglobin": LabCategoryId.CBC,
    "hb": LabCategoryId.CBC,
    "hgb": LabCategoryId.CBC,
    "rbc": LabCategoryId.CBC,
    "erythrocytes": LabCategoryId.CBC,
    "red_blood_cells": LabCategoryId.CBC,
    "hematocrit": LabCategoryId.CBC,
    "hct": LabCategoryId.CBC,
    "color_index": LabCategoryId.CBC,
    "colour_index": LabCategoryId.CBC,
    "reticulocytes": LabCategoryId.CBC,
    "mcv": LabCategoryId.CBC,
    "mch": LabCategoryId.CBC,
    "mchc": LabCategoryId.CBC,
    "rdw": LabCategoryId.CBC,
    "rdw_cv": LabCategoryId.CBC,
    "rdw_sd": LabCategoryId.CBC,
    "wbc": LabCategoryId.CBC,
    "leukocytes": LabCategoryId.CBC,
    "white_blood_cells": LabCategoryId.CBC,
    "neutrophils": LabCategoryId.CBC,
    "neutrophils_abs": LabCategoryId.CBC,
    "neutrophils_pct": LabCategoryId.CBC,
    "band_neutrophils": LabCategoryId.CBC,
    "segmented_neutrophils": LabCategoryId.CBC,
    "lymphocytes": LabCategoryId.CBC,
    "lymphocytes_abs": LabCategoryId.CBC,
    "lymphocytes_pct": LabCategoryId.CBC,
    "monocytes": LabCategoryId.CBC,
    "monocytes_abs": LabCategoryId.CBC,
    "monocytes_pct": LabCategoryId.CBC,
    "eosinophils": LabCategoryId.CBC,
    "eosinophils_abs": LabCategoryId.CBC,
    "eosinophils_pct": LabCategoryId.CBC,
    "basophils": LabCategoryId.CBC,
    "basophils_abs": LabCategoryId.CBC,
    "basophils_pct": LabCategoryId.CBC,
    "platelets": LabCategoryId.CBC,
    "plt": LabCategoryId.CBC,
    "mpv": LabCategoryId.CBC,
    "pdw": LabCategoryId.CBC,
    "pct_platelet": LabCategoryId.CBC,
    "esr": LabCategoryId.CBC,
    "soe": LabCategoryId.CBC,
    "gemoglobin": LabCategoryId.CBC,
    "eritrocity": LabCategoryId.CBC,
    "leikocity": LabCategoryId.CBC,
    "trombocity": LabCategoryId.CBC,
    "gematokrit": LabCategoryId.CBC,

    # 2. Lipid Profile
    "total_cholesterol": LabCategoryId.LIPIDS,
    "cholesterol": LabCategoryId.LIPIDS,
    "cholesterol_total": LabCategoryId.LIPIDS,
    "ldl": LabCategoryId.LIPIDS,
    "ldl_cholesterol": LabCategoryId.LIPIDS,
    "ldl_c": LabCategoryId.LIPIDS,
    "hdl": LabCategoryId.LIPIDS,
    "hdl_cholesterol": LabCategoryId.LIPIDS,
    "hdl_c": LabCategoryId.LIPIDS,
    "vldl": LabCategoryId.LIPIDS,
    "vldl_cholesterol": LabCategoryId.LIPIDS,
    "non_hdl_cholesterol": LabCategoryId.LIPIDS,
    "non_hdl": LabCategoryId.LIPIDS,
    "triglycerides": LabCategoryId.LIPIDS,
    "tg": LabCategoryId.LIPIDS,
    "atherogenic_index": LabCategoryId.LIPIDS,
    "atherogenic_coefficient": LabCategoryId.LIPIDS,
    "apoa": LabCategoryId.LIPIDS,
    "apoa1": LabCategoryId.LIPIDS,
    "apo_a1": LabCategoryId.LIPIDS,
    "apob": LabCategoryId.LIPIDS,
    "apo_b": LabCategoryId.LIPIDS,
    "lipoprotein_a": LabCategoryId.LIPIDS,
    "lp_a": LabCategoryId.LIPIDS,
    "holesterin": LabCategoryId.LIPIDS,
    "lpnp": LabCategoryId.LIPIDS,
    "lpvp": LabCategoryId.LIPIDS,
    "trigliceridy": LabCategoryId.LIPIDS,

    # 3. Electrolytes, Iron & Vitamins
    "potassium": LabCategoryId.ELECTROLYTES_VITAMINS,
    "k": LabCategoryId.ELECTROLYTES_VITAMINS,
    "sodium": LabCategoryId.ELECTROLYTES_VITAMINS,
    "na": LabCategoryId.ELECTROLYTES_VITAMINS,
    "chloride": LabCategoryId.ELECTROLYTES_VITAMINS,
    "cl": LabCategoryId.ELECTROLYTES_VITAMINS,
    "calcium": LabCategoryId.ELECTROLYTES_VITAMINS,
    "total_calcium": LabCategoryId.ELECTROLYTES_VITAMINS,
    "ionized_calcium": LabCategoryId.ELECTROLYTES_VITAMINS,
    "ca": LabCategoryId.ELECTROLYTES_VITAMINS,
    "magnesium": LabCategoryId.ELECTROLYTES_VITAMINS,
    "mg": LabCategoryId.ELECTROLYTES_VITAMINS,
    "phosphorus": LabCategoryId.ELECTROLYTES_VITAMINS,
    "phosphate": LabCategoryId.ELECTROLYTES_VITAMINS,
    "iron": LabCategoryId.ELECTROLYTES_VITAMINS,
    "serum_iron": LabCategoryId.ELECTROLYTES_VITAMINS,
    "fe": LabCategoryId.ELECTROLYTES_VITAMINS,
    "ferritin": LabCategoryId.ELECTROLYTES_VITAMINS,
    "transferrin": LabCategoryId.ELECTROLYTES_VITAMINS,
    "transferrin_saturation": LabCategoryId.ELECTROLYTES_VITAMINS,
    "tibc": LabCategoryId.ELECTROLYTES_VITAMINS,
    "uibc": LabCategoryId.ELECTROLYTES_VITAMINS,
    "ozhss": LabCategoryId.ELECTROLYTES_VITAMINS,
    "vitamin_d": LabCategoryId.ELECTROLYTES_VITAMINS,
    "vitamin_d_25_oh": LabCategoryId.ELECTROLYTES_VITAMINS,
    "25_oh_vitamin_d": LabCategoryId.ELECTROLYTES_VITAMINS,
    "25_oh_d": LabCategoryId.ELECTROLYTES_VITAMINS,
    "vitamin_b12": LabCategoryId.ELECTROLYTES_VITAMINS,
    "b12": LabCategoryId.ELECTROLYTES_VITAMINS,
    "cobalamin": LabCategoryId.ELECTROLYTES_VITAMINS,
    "folate": LabCategoryId.ELECTROLYTES_VITAMINS,
    "folic_acid": LabCategoryId.ELECTROLYTES_VITAMINS,
    "vitamin_b9": LabCategoryId.ELECTROLYTES_VITAMINS,
    "vitamin_b6": LabCategoryId.ELECTROLYTES_VITAMINS,
    "vitamin_c": LabCategoryId.ELECTROLYTES_VITAMINS,
    "zinc": LabCategoryId.ELECTROLYTES_VITAMINS,
    "selenium": LabCategoryId.ELECTROLYTES_VITAMINS,
    "copper": LabCategoryId.ELECTROLYTES_VITAMINS,
    "kalii": LabCategoryId.ELECTROLYTES_VITAMINS,
    "natrii": LabCategoryId.ELECTROLYTES_VITAMINS,
    "kalcii": LabCategoryId.ELECTROLYTES_VITAMINS,
    "magnii": LabCategoryId.ELECTROLYTES_VITAMINS,
    "zhelezo": LabCategoryId.ELECTROLYTES_VITAMINS,

    # 4. Hormones & Endocrine
    "tsh": LabCategoryId.HORMONES,
    "ttg": LabCategoryId.HORMONES,
    "ft3": LabCategoryId.HORMONES,
    "free_t3": LabCategoryId.HORMONES,
    "t3": LabCategoryId.HORMONES,
    "total_t3": LabCategoryId.HORMONES,
    "ft4": LabCategoryId.HORMONES,
    "free_t4": LabCategoryId.HORMONES,
    "t4": LabCategoryId.HORMONES,
    "total_t4": LabCategoryId.HORMONES,
    "testosterone": LabCategoryId.HORMONES,
    "total_testosterone": LabCategoryId.HORMONES,
    "free_testosterone": LabCategoryId.HORMONES,
    "estradiol": LabCategoryId.HORMONES,
    "progesterone": LabCategoryId.HORMONES,
    "lh": LabCategoryId.HORMONES,
    "fsh": LabCategoryId.HORMONES,
    "prolactin": LabCategoryId.HORMONES,
    "shbg": LabCategoryId.HORMONES,
    "dhea": LabCategoryId.HORMONES,
    "dhea_s": LabCategoryId.HORMONES,
    "dheas": LabCategoryId.HORMONES,
    "cortisol": LabCategoryId.HORMONES,
    "insulin": LabCategoryId.HORMONES,
    "fasting_insulin": LabCategoryId.HORMONES,
    "homa_ir": LabCategoryId.HORMONES,
    "c_peptide": LabCategoryId.HORMONES,
    "pth": LabCategoryId.HORMONES,
    "parathyroid_hormone": LabCategoryId.HORMONES,
    "acth": LabCategoryId.HORMONES,
    "igf_1": LabCategoryId.HORMONES,
    "amh": LabCategoryId.HORMONES,
    "aldosterone": LabCategoryId.HORMONES,
    "renin": LabCategoryId.HORMONES,
    "kortizol": LabCategoryId.HORMONES,

    # 5. Inflammation & Immunology
    "crp": LabCategoryId.INFLAMMATION_IMMUNE,
    "hs_crp": LabCategoryId.INFLAMMATION_IMMUNE,
    "hscrp": LabCategoryId.INFLAMMATION_IMMUNE,
    "c_reactive_protein": LabCategoryId.INFLAMMATION_IMMUNE,
    "srb": LabCategoryId.INFLAMMATION_IMMUNE,
    "procalcitonin": LabCategoryId.INFLAMMATION_IMMUNE,
    "rf": LabCategoryId.INFLAMMATION_IMMUNE,
    "rheumatoid_factor": LabCategoryId.INFLAMMATION_IMMUNE,
    "aso": LabCategoryId.INFLAMMATION_IMMUNE,
    "aslo": LabCategoryId.INFLAMMATION_IMMUNE,
    "ana": LabCategoryId.INFLAMMATION_IMMUNE,
    "anti_dsdna": LabCategoryId.INFLAMMATION_IMMUNE,
    "anti_ccp": LabCategoryId.INFLAMMATION_IMMUNE,
    "anti_tpo": LabCategoryId.INFLAMMATION_IMMUNE,
    "at_tpo": LabCategoryId.INFLAMMATION_IMMUNE,
    "anti_tg": LabCategoryId.INFLAMMATION_IMMUNE,
    "at_tg": LabCategoryId.INFLAMMATION_IMMUNE,
    "iga": LabCategoryId.INFLAMMATION_IMMUNE,
    "igg": LabCategoryId.INFLAMMATION_IMMUNE,
    "igm": LabCategoryId.INFLAMMATION_IMMUNE,
    "ige": LabCategoryId.INFLAMMATION_IMMUNE,
    "total_ige": LabCategoryId.INFLAMMATION_IMMUNE,
    "complement_c3": LabCategoryId.INFLAMMATION_IMMUNE,
    "complement_c4": LabCategoryId.INFLAMMATION_IMMUNE,
    "il_6": LabCategoryId.INFLAMMATION_IMMUNE,

    # 6. Coagulation
    "inr": LabCategoryId.COAGULATION,
    "mno": LabCategoryId.COAGULATION,
    "pt": LabCategoryId.COAGULATION,
    "prothrombin": LabCategoryId.COAGULATION,
    "prothrombin_time": LabCategoryId.COAGULATION,
    "prothrombin_quick": LabCategoryId.COAGULATION,
    "aptt": LabCategoryId.COAGULATION,
    "achtv": LabCategoryId.COAGULATION,
    "ptt": LabCategoryId.COAGULATION,
    "thrombin_time": LabCategoryId.COAGULATION,
    "fibrinogen": LabCategoryId.COAGULATION,
    "d_dimer": LabCategoryId.COAGULATION,
    "antithrombin": LabCategoryId.COAGULATION,
    "antithrombin_iii": LabCategoryId.COAGULATION,
    "protein_c": LabCategoryId.COAGULATION,
    "protein_s": LabCategoryId.COAGULATION,
    "lupus_anticoagulant": LabCategoryId.COAGULATION,

    # 7. Infections & Microbiology
    "hbsag": LabCategoryId.INFECTIONS,
    "anti_hbs": LabCategoryId.INFECTIONS,
    "anti_hbc": LabCategoryId.INFECTIONS,
    "anti_hcv": LabCategoryId.INFECTIONS,
    "hcv": LabCategoryId.INFECTIONS,
    "hbv": LabCategoryId.INFECTIONS,
    "hiv": LabCategoryId.INFECTIONS,
    "syphilis": LabCategoryId.INFECTIONS,
    "rpr": LabCategoryId.INFECTIONS,
    "tpha": LabCategoryId.INFECTIONS,
    "vdrl": LabCategoryId.INFECTIONS,
    "h_pylori": LabCategoryId.INFECTIONS,
    "helicobacter_pylori": LabCategoryId.INFECTIONS,
    "toxoplasma": LabCategoryId.INFECTIONS,
    "cmv": LabCategoryId.INFECTIONS,
    "ebv": LabCategoryId.INFECTIONS,
    "hsv": LabCategoryId.INFECTIONS,
    "rubella": LabCategoryId.INFECTIONS,
    "chlamydia": LabCategoryId.INFECTIONS,
    "mycoplasma": LabCategoryId.INFECTIONS,
    "ureaplasma": LabCategoryId.INFECTIONS,
    "borrelia": LabCategoryId.INFECTIONS,
    "sars_cov_2": LabCategoryId.INFECTIONS,

    # 8. Biochemistry & Metabolic (serum liver, renal, glucose, proteins, enzymes)
    "alt": LabCategoryId.BIOCHEMISTRY,
    "alat": LabCategoryId.BIOCHEMISTRY,
    "ast": LabCategoryId.BIOCHEMISTRY,
    "asat": LabCategoryId.BIOCHEMISTRY,
    "ggt": LabCategoryId.BIOCHEMISTRY,
    "ggtp": LabCategoryId.BIOCHEMISTRY,
    "alp": LabCategoryId.BIOCHEMISTRY,
    "alkaline_phosphatase": LabCategoryId.BIOCHEMISTRY,
    "bilirubin": LabCategoryId.BIOCHEMISTRY,
    "total_bilirubin": LabCategoryId.BIOCHEMISTRY,
    "direct_bilirubin": LabCategoryId.BIOCHEMISTRY,
    "indirect_bilirubin": LabCategoryId.BIOCHEMISTRY,
    "creatinine": LabCategoryId.BIOCHEMISTRY,
    "kreatinin": LabCategoryId.BIOCHEMISTRY,
    "urea": LabCategoryId.BIOCHEMISTRY,
    "mochevina": LabCategoryId.BIOCHEMISTRY,
    "bun": LabCategoryId.BIOCHEMISTRY,
    "egfr": LabCategoryId.BIOCHEMISTRY,
    "gfr": LabCategoryId.BIOCHEMISTRY,
    "skf": LabCategoryId.BIOCHEMISTRY,
    "cystatin_c": LabCategoryId.BIOCHEMISTRY,
    "glucose": LabCategoryId.BIOCHEMISTRY,
    "fasting_glucose": LabCategoryId.BIOCHEMISTRY,
    "glukoza": LabCategoryId.BIOCHEMISTRY,
    "hba1c": LabCategoryId.BIOCHEMISTRY,
    "glycated_hemoglobin": LabCategoryId.BIOCHEMISTRY,
    "hemoglobin_a1c": LabCategoryId.BIOCHEMISTRY,
    "total_protein": LabCategoryId.BIOCHEMISTRY,
    "albumin": LabCategoryId.BIOCHEMISTRY,
    "uric_acid": LabCategoryId.BIOCHEMISTRY,
    "amylase": LabCategoryId.BIOCHEMISTRY,
    "lipase": LabCategoryId.BIOCHEMISTRY,
    "ck": LabCategoryId.BIOCHEMISTRY,
    "cpk": LabCategoryId.BIOCHEMISTRY,
    "creatine_kinase": LabCategoryId.BIOCHEMISTRY,
    "ldh": LabCategoryId.BIOCHEMISTRY,
}

# Word-boundary short acronyms (avoids substring false positives like 'вич' in 'первичный' or 'esr' in 'ESR1').
_DISPLAY_WORD_BOUNDARY_RULES: Tuple[Tuple[LabCategoryId, Tuple[re.Pattern[str], ...]], ...] = tuple(
    (
        cat_id,
        tuple(
            re.compile(rf"(?<![а-яёa-z0-9]){re.escape(tok)}(?![а-яёa-z0-9])", re.IGNORECASE)
            for tok in tokens
        ),
    )
    for cat_id, tokens in (
        (LabCategoryId.ELECTROLYTES_VITAMINS, ("ожсс", "лжсс", "tibc", "uibc")),
        (LabCategoryId.COAGULATION, ("мно", "ачтв", "aptt")),
        (LabCategoryId.INFECTIONS, ("вич", "hiv")),
        (LabCategoryId.INFLAMMATION_IMMUNE, ("асло",)),
        (LabCategoryId.HORMONES, ("ттг", "актг", "гспг", "дгэа", "амг")),
        (LabCategoryId.CBC, ("соэ", "esr")),
        (LabCategoryId.BIOCHEMISTRY, ("скф", "egfr")),
    )
)

# Ordered substring matchers on lowercased display_name + marker_key (supports Cyrillic + English + translit).
# NOTE: Checked AFTER specimen-first urinalysis/stool and exact marker_key match, BEFORE broad legacy aliases.
_DISPLAY_TEXT_RULES: Tuple[Tuple[LabCategoryId, Tuple[str, ...]], ...] = (
    # Check HbA1c BEFORE generic hemoglobin so "гликированный гемоглобин" / "glycated hemoglobin" -> biochemistry
    (
        LabCategoryId.BIOCHEMISTRY,
        (
            "hba1c",
            "гликирован",
            "glycated hemoglobin",
            "hemoglobin a1c",
        ),
    ),
    (
        LabCategoryId.LIPIDS,
        (
            "cholesterol",
            "холестерин",
            "лпнп",
            "лпвп",
            "лпонп",
            "триглицерид",
            "triglyceride",
            "атероген",
            "atherogenic",
            "apoa",
            "apob",
            "аполипопротеин",
            "липопротеин",
            "lipoprotein",
        ),
    ),
    (
        LabCategoryId.ELECTROLYTES_VITAMINS,
        (
            "ferritin",
            "ферритин",
            "transferrin",
            "трансферрин",
            "железо",
            "serum iron",
            "витамин",
            "vitamin",
            "25-oh",
            "25(oh)",
            "фолиев",
            "фолат",
            "folate",
            "folic acid",
            "cobalamin",
            "кобаламин",
            "калий",
            "potassium",
            "натрий",
            "sodium",
            "хлор",
            "chloride",
            "кальций",
            "calcium",
            "магний",
            "magnesium",
            "фосфор",
            "phosphorus",
            "цинк",
            "селен",
        ),
    ),
    (
        LabCategoryId.COAGULATION,
        (
            "фибриноген",
            "fibrinogen",
            "протромбин",
            "prothrombin",
            "д-димер",
            "d-dimer",
            "d-димер",
            "антитромбин",
            "antithrombin",
            "тромбинов",
            "thrombin time",
            "коагулограмм",
        ),
    ),
    (
        LabCategoryId.INFECTIONS,
        (
            "гепатит",
            "hepatitis",
            "hbsag",
            "anti-hcv",
            "anti-hbs",
            "сифилис",
            "syphilis",
            "хеликобактер",
            "helicobacter",
            "h. pylori",
            "h.pylori",
            "токсоплазм",
            "toxoplasma",
            "цитомегаловирус",
            "cytomegalovirus",
            "эпштейн",
            "epstein",
            "герпес",
            "herpes",
            "краснух",
            "rubella",
            "хламид",
            "chlamydia",
            "микоплазм",
            "уреаплазм",
            "боррели",
            "бакпосев",
            "посев на",
            "sars-cov",
            "covid",
        ),
    ),
    (
        LabCategoryId.INFLAMMATION_IMMUNE,
        (
            "с-реактив",
            "c-reactive",
            "hs-crp",
            "вч-срб",
            "прокальцитонин",
            "procalcitonin",
            "ревматоидн",
            "rheumatoid factor",
            "антистрептолизин",
            "ат-тпо",
            "ат к тпо",
            "anti-tpo",
            "ат-тг",
            "ат к тг",
            "anti-tg",
            "аутоантител",
            "autoantibod",
            "иммуноглобулин",
            "immunoglobulin",
            "аллерген",
            "allergy",
            "интерлейкин",
        ),
    ),
    (
        LabCategoryId.HORMONES,
        (
            "тиреотропн",
            "thyroid stimulating",
            "тироксин",
            "трийодтиронин",
            "free t3",
            "free t4",
            "тестостерон",
            "testosterone",
            "эстрадиол",
            "estradiol",
            "прогестерон",
            "progesterone",
            "пролактин",
            "prolactin",
            "кортизол",
            "cortisol",
            "инсулин",
            "insulin",
            "с-пептид",
            "c-peptide",
            "паратгормон",
            "parathyroid",
            "лютеинизирующ",
            "фолликулостимулирующ",
            "альдостерон",
            "ренин",
        ),
    ),
    (
        LabCategoryId.CBC,
        (
            "гемоглобин",
            "hemoglobin",
            "эритроцит",
            "erythrocyte",
            "гематокрит",
            "hematocrit",
            "цветовой показатель",
            "color index",
            "colour index",
            "ретикулоцит",
            "reticulocyte",
            "лейкоцит",
            "leukocyte",
            "нейтрофил",
            "neutrophil",
            "лимфоцит",
            "lymphocyte",
            "моноцит",
            "monocyte",
            "эозинофил",
            "eosinophil",
            "базофил",
            "basophil",
            "тромбоцит",
            "platelet",
            "скорость оседания эритроцитов",
        ),
    ),
    (
        LabCategoryId.BIOCHEMISTRY,
        (
            "аланинаминотрансфераз",
            "аспартатаминотрансфераз",
            "гамма-гт",
            "гамма-глутамил",
            "щелочная фосфатаз",
            "alkaline phosphatase",
            "билирубин",
            "bilirubin",
            "креатинин",
            "creatinine",
            "мочевин",
            "urea",
            "цистатин",
            "глюкоз",
            "glucose",
            "общий белок",
            "total protein",
            "альбумин",
            "albumin",
            "мочевая кислот",
            "uric acid",
            "амилаз",
            "amylase",
            "липаз",
            "lipase",
            "креатинкиназ",
            "креатинфосфокиназ",
            "creatine kinase",
            "лактатдегидрогеназ",
        ),
    ),
)


def _normalize_token(raw: Any) -> str:
    return re.sub(r"[^a-zа-яё0-9_]+", "_", str(raw or "").strip().lower()).strip("_")


def coerce_lab_category_id(raw: Any) -> Optional[LabCategoryId]:
    """
    Non-throwing strict coercion for the 10 canonical `LabCategoryId` values.
    Returns None for missing, empty, or legacy/unknown values.
    """
    if isinstance(raw, LabCategoryId):
        return raw
    if raw is None:
        return None
    cleaned = str(raw).strip().lower()
    if not cleaned:
        return None
    return _CANONICAL_VALUE_MAP.get(cleaned)


def map_legacy_category_alias(raw: Any) -> Optional[LabCategoryId]:
    """
    Non-throwing safe mapping for legacy 8-category OCR values and Mock categories
    (e.g. 'Lipids', 'Metabolic', 'Renal', 'Inflammation', 'Hematology', 'blood_count').
    """
    direct = coerce_lab_category_id(raw)
    if direct is not None:
        return direct
    if raw is None:
        return None
    norm = _normalize_token(raw)
    if not norm:
        return None
    return _LEGACY_CATEGORY_ALIAS_MAP.get(norm)


def _has_urine_or_stool_context(
    marker_key: str,
    display_name: Optional[str],
    legacy_category: Optional[str],
    section_name: Optional[str],
) -> bool:
    if legacy_category:
        leg_norm = _normalize_token(legacy_category)
        if leg_norm in ("urinalysis", "urine", "stool", "urinalysis_stool", "coprogram"):
            return True

    key_low = str(marker_key or "").strip().lower()
    if key_low in _URINE_STOOL_KEY_EXACT:
        return True
    if key_low.startswith("urine_") or key_low.endswith("_urine"):
        return True
    if key_low.startswith("stool_") or key_low.endswith("_stool") or key_low.startswith("fecal_"):
        return True

    combined_text = " ".join(
        part.strip().lower()
        for part in (marker_key or "", display_name or "", section_name or "")
        if part and str(part).strip()
    )
    if not combined_text:
        return False
    for substr in _URINE_STOOL_SUBSTRINGS:
        if substr in combined_text:
            return True
    for rx in _URINE_STOOL_REGEXES:
        if rx.search(combined_text):
            return True
    return False


def classify_lab_marker_category(
    *,
    marker_key: str,
    display_name: Optional[str] = None,
    explicit_category: Any = None,
    legacy_category: Optional[str] = None,
    section_name: Optional[str] = None,
    respect_explicit_other: bool = False,
) -> LabCategoryId:
    """
    Deterministic, specimen-first, multilingual (EN + RU + translit) clinical category resolver.

    Priority order:
    1. Valid canonical explicit `category_id` (non-`other`, or `other` when `respect_explicit_other=True`),
       subject to specimen-first urine/stool safeguard unless explicitly overridden by user.
    2. Specimen-first Urinalysis & Stool detection (keeps urine glucose/creatinine/protein out of serum biochemistry).
    3. High-precision exact marker_key + multilingual display_name clinical dictionary
       (runs BEFORE broad legacy aliases like 'biochemistry'/'renal'/'metabolic').
    4. Safe legacy alias map ('Hematology'->cbc, 'Lipids'->lipids, 'Metabolic'/'Renal'->biochemistry, etc.).
    5. Safe fallback to `LabCategoryId.OTHER`.
    """
    canonical_explicit = coerce_lab_category_id(explicit_category)
    is_urine_stool = _has_urine_or_stool_context(
        marker_key=marker_key,
        display_name=display_name,
        legacy_category=legacy_category,
        section_name=section_name,
    )

    # 1. Explicit canonical category
    # Distinguish direct marker/name/legacy urine cues from page-level section_name cues
    # so a multi-panel page header like "Общий анализ мочи" never hijacks serum-only panels (e.g. ferritin, TSH, LDL).
    direct_urine_stool = _has_urine_or_stool_context(
        marker_key=marker_key,
        display_name=display_name,
        legacy_category=legacy_category,
        section_name=None,
    )
    if canonical_explicit is not None:
        if canonical_explicit != LabCategoryId.OTHER:
            if not respect_explicit_other and canonical_explicit != LabCategoryId.URINALYSIS_STOOL:
                if direct_urine_stool:
                    return LabCategoryId.URINALYSIS_STOOL
                if is_urine_stool and canonical_explicit in (
                    LabCategoryId.BIOCHEMISTRY,
                    LabCategoryId.CBC,
                ):
                    return LabCategoryId.URINALYSIS_STOOL
            return canonical_explicit
        if respect_explicit_other:
            return LabCategoryId.OTHER

    # 2. Specimen-first Urinalysis & Stool check
    if is_urine_stool:
        return LabCategoryId.URINALYSIS_STOOL

    # 3. High-precision exact marker_key dictionary
    key_norm = re.sub(r"[^a-z0-9_]+", "_", str(marker_key or "").strip().lower()).strip("_")
    if key_norm in _EXACT_MARKER_KEY_TO_CATEGORY:
        return _EXACT_MARKER_KEY_TO_CATEGORY[key_norm]

    # Check stripped suffixes like "_serum", "_blood", "_plasma", "_fasting", "_total"
    for suffix in ("_serum", "_blood", "_plasma", "_venous"):
        if key_norm.endswith(suffix):
            base_key = key_norm[: -len(suffix)].strip("_")
            if base_key in _EXACT_MARKER_KEY_TO_CATEGORY:
                return _EXACT_MARKER_KEY_TO_CATEGORY[base_key]

    # 3b. Multilingual display_name + marker_key text rules (word-boundary acronyms + multi-char terms)
    search_blob = f"{key_norm.replace('_', ' ')} {(display_name or '').strip().lower()}".strip()
    if search_blob:
        for cat_id, regexes in _DISPLAY_WORD_BOUNDARY_RULES:
            for rx in regexes:
                if rx.search(search_blob):
                    return cat_id
        for cat_id, patterns in _DISPLAY_TEXT_RULES:
            for pattern in patterns:
                if pattern in search_blob:
                    return cat_id

    # 4. Safe legacy alias fallback (e.g. legacy 8-category OCR or Mock categories)
    for candidate in (legacy_category, explicit_category):
        mapped = map_legacy_category_alias(candidate)
        if mapped is not None:
            return mapped

    # 5. Safe fallback
    return LabCategoryId.OTHER
