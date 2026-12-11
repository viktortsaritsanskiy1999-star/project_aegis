from datetime import datetime, timedelta, timezone
import asyncio
import hashlib
import inspect
import threading
import time
import json
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
import uuid
import weakref
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from fastapi import HTTPException, status
from sqlalchemy import delete, text as sql_text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models.model_report import ModelReport
from app.repositories.cycle_repository import MedicalCycleRepository
from app.repositories.report_repository import (
    ModelReportRepository,
    ReportVersionConflictError,
)
from app.schemas.chat import (
    AthenaChatRequest,
    AthenaChatResponse,
    AthenaChatMessageItem,
    AthenaChatHistoryResponse,
    AthenaChatThreadListResponse,
    AthenaChatThreadStatus,
    AthenaChatThreadType,
    AthenaDailyQuotaStatusResponse,
    AthenaEmergencyEpisodeCloseRequest,
    AthenaEmergencyEpisodeCloseResponse,
    AthenaEmergencyTransitionContract,
    AthenaManualSosRequest,
    AthenaManualSosResponse,
    AthenaReferralReminderOutput,
    AthenaVitalsAlertContext,
    AthenaWeeklyWrapupOutput,
)
from app.schemas.consilium import (
    AegisAgentRole,
    AthenaClinicalLogEntry,
    SYSTEM_KEYS,
)
from app.schemas.mode2 import (
    Mode2AthenaEvent,
    Mode2EpisodeRecord,
    Mode2EpisodeStatus,
    Mode2UserStatement,
    Mode2WorkoutContext,
)
from app.schemas.privacy import PrivacyLevel
from app.services.audit_trail_service import (
    AuditContext,
    audit_scope,
    set_current_audit_context,
    reset_current_audit_context,
)
from app.services.consilium_prompts import (
    build_athena_referral_context_block,
    build_athena_referral_followup_reminder_prompt,
    build_athena_referral_followup_reminder_prompt_parts,
    build_athena_system_prompt,
    build_athena_turn_referral_addendum,
    build_athena_weekly_wrapup_prompt,
    build_athena_weekly_wrapup_prompt_parts,
)
from app.services.gemini_gateway import (
    GeminiClinicalTask,
    GeminiGateway,
    GeminiModelRole,
    resolve_gateway_report_model,
)
from app.services.primary_consilium_service import (
    ConsiliumContextMissingError,
    PREPARATORY_ANAMNESIS_REPORT_TYPE,
    RAW_USER_ANAMNESIS_REPORT_TYPE,
)
from app.services.questionnaire_context_service import (
    format_questionnaire_data_envelope,
    gather_complete_questionnaire,
    is_emergency_questionnaire_scenario,
    should_include_questionnaire_for_scenario,
)
from app.services.weekly_consilium_service import (
    AthenaChatArchivedError,
    ConsiliumCycleInactiveError,
    WeeklyConsiliumService,
    ATHENA_CHAT_HISTORY_REPORT_TYPE,
    WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
)

logger = logging.getLogger("aegis.athena_chat")

ATHENA_CHAT_TURN_REPORT_TYPE = "athena_chat_turn"
ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE = "athena_chat_in_flight_lock"
ATHENA_ROUTINE_QUESTION_REPORT_TYPE = "athena_routine_question"
ATHENA_DAILY_MESSAGE_QUOTA_REPORT_TYPE = "athena_daily_message_quota"
PATIENT_TIMEZONE_REPORT_TYPE = "patient_timezone"
POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX = "athena_init_greeting_"
DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT = 5
DEFAULT_MAX_ROUTINE_REMINDERS = 2
DEFAULT_REMINDER_COOLDOWN_SECONDS = 0
DEFAULT_ATHENA_CHAT_LEASE_TTL_SECONDS: float = 45.0
DEFAULT_ATHENA_CHAT_LEASE_HEARTBEAT_SECONDS: float = 5.0
DEFAULT_ATHENA_CHAT_LEASE_WAIT_TIMEOUT_SECONDS: float = 15.0

MANUAL_SOS_CONFIRMATION_TITLE = "Start Emergency Athena Chat?"
MANUAL_SOS_CONFIRMATION_WARNING_TEXT = (
    "You are about to open an Emergency Athena session for urgent medical symptoms or acute health concerns. "
    "Important: Emergency Athena provides AI clinical guidance and does NOT automatically dispatch an ambulance "
    "or emergency medical services. If you are experiencing a life-threatening emergency, call your local "
    "emergency number (such as 112, 911, or 999) immediately."
)
MANUAL_SOS_CONFIRM_ACTION_LABEL = "I understand — Start Emergency Chat"
MANUAL_SOS_CANCEL_ACTION_LABEL = "Cancel"

MANUAL_SOS_TEST_ONLY_SERIOUS_WARNING_EN = (
    "Important Medical Safety Notice: The Emergency SOS channel is strictly reserved for real, acute medical "
    "situations and urgent symptoms. Please do not activate Emergency SOS for routine testing. "
    "Because you confirmed that you have no acute symptoms and opened this session only as a test, "
    "this emergency session is now being closed and archived as a non-medical test. "
    "In a real life-threatening emergency, always contact your local emergency services (112, 911, or 999) immediately."
)

MANUAL_SOS_NON_EMERGENCY_ABUSE_WARNING_EN = (
    "Important Notice: The Emergency SOS channel is dedicated strictly to acute medical symptoms and urgent "
    "health concerns, and cannot be used for ordinary non-emergency conversation or to bypass the daily regular "
    "message limit. Since no acute medical symptoms were reported, this emergency session is now closed and "
    "archived. If you experience urgent or dangerous symptoms at any time, you may start a new Emergency SOS "
    "session or contact local emergency medical services (112, 911, or 999)."
)


class AthenaChatInFlightError(Exception):
    """
    Raised when an Athena Chat turn for the cycle is actively in flight in another
    worker/process and the configured wait budget expired before completion.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        patient_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        in_flight_idempotency_key: Optional[str] = None,
        same_key: bool = False,
        expires_at_utc: Optional[str] = None,
        retry_after_seconds: int = 2,
    ) -> None:
        super().__init__(message)
        self.cycle_id = cycle_id
        self.patient_id = patient_id
        self.idempotency_key = idempotency_key
        self.in_flight_idempotency_key = in_flight_idempotency_key
        self.same_key = same_key
        self.expires_at_utc = expires_at_utc
        self.retry_after_seconds = max(1, int(retry_after_seconds))


class AthenaChatIdempotencyConflictError(Exception):
    """Raised when an idempotency_key conflict cannot be resolved safely."""

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        idempotency_key: str,
    ) -> None:
        super().__init__(message)
        self.cycle_id = cycle_id
        self.idempotency_key = idempotency_key


class AthenaChatLeaseLostError(Exception):
    """
    Raised when a worker's cross-process execution lease expired and was lost or
    superseded by a newer owner before final turn persistence.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        lease_owner_id: str,
    ) -> None:
        super().__init__(message)
        self.cycle_id = cycle_id
        self.lease_owner_id = lease_owner_id


class AthenaChatRolloverPendingError(Exception):
    """
    Raised when a regular weekly chat turn arrives while a weekly rollover
    (Weekly Consilium Step A -> Step B -> Step C -> Thread Archival & Next Thread Creation)
    is currently in progress, preventing messages from being routed to the wrong week
    or to an archived thread without destroying or losing the client's message.
    Emergency / Mode 2 turns are never blocked by this error.
    """

    def __init__(
        self,
        message: str,
        *,
        cycle_id: str,
        weekly_rollover_status: str = "weekly_consilium_in_progress",
        rollover_from_week: Optional[int] = None,
        rollover_to_week: Optional[int] = None,
        retry_after_seconds: int = 3,
    ) -> None:
        super().__init__(message)
        self.cycle_id = cycle_id
        self.weekly_rollover_status = weekly_rollover_status
        self.rollover_from_week = rollover_from_week
        self.rollover_to_week = rollover_to_week
        self.retry_after_seconds = max(1, int(retry_after_seconds))

# Regex for stripping [CLINICAL_REPORT] JSON block
CLINICAL_REPORT_REGEX = re.compile(r"\[CLINICAL_REPORT\]([\s\S]*?)\[/CLINICAL_REPORT\]", re.IGNORECASE)
GOAL_PROGRESSION_REGEX = re.compile(r"\[GOAL_PROGRESSION\]([\s\S]*?)\[/GOAL_PROGRESSION\]", re.IGNORECASE)
EMERGENCY_TRIGGER_REGEX = re.compile(r"\[EMERGENCY_TRIGGER\]", re.IGNORECASE)

CONVERSATIONAL_EMERGENCY_TRANSFER_MESSAGE = (
    "I've noticed something that needs closer attention. "
    "I'm transferring you to an emergency conversation now."
)

IMMEDIATE_LIFE_THREAT_EMERGENCY_GUIDANCE = (
    "If you are experiencing an immediate life-threatening condition, please contact your local "
    "emergency medical services right away (such as 112, 911, 999, or your local emergency department) "
    "without waiting for the chat transition."
)

UNREGISTERED_GOAL_PROGRESSION_FALLBACK_REPLY = (
    "Thank you for sharing your update. I have noted your response for today's observation, "
    "and we can continue next time."
)

PATIENT_EXIT_EMERGENCY_SAFETY_WARNING = (
    "Важно: выход из экстренного чата по вашей просьбе не означает, что медицинская проблема решена. "
    "Если опасные симптомы сохраняются или усиливаются, пожалуйста, немедленно обратитесь в местную "
    "службу экстренной медицинской помощи (например, 112, 911, 999 или ближайшее отделение неотложной помощи)."
)

# Keywords indicating acute emergency triggers in user messages
ACUTE_EMERGENCY_KEYWORDS = (
    "боль в груди",
    "давит в груди",
    "жжение в груди",
    "сжимает грудь",
    "сжимает за грудиной",
    "давит за грудиной",
    "печёт за грудиной",
    "печет за грудиной",
    "тяжесть за грудиной",
    "боль за грудиной",
    "задыхаюсь",
    "не могу дышать",
    "тяжело дышать",
    "трудно дышать",
    "нехватка воздуха",
    "не хватает воздуха",
    "потерял сознание",
    "теряю сознание",
    "падаю в обморок",
    "потемнело в глазах",
    "темнеет в глазах",
    "онемела левая рука",
    "онемело лицо",
    "перекосило лицо",
    "трудно говорить",
    "нарушилась речь",
    "сильное кровотечение",
    "вызовите скорую",
    "нужна скорая",
    "chest pain",
    "crushing chest",
    "tightness in my chest",
    "pressure in my chest",
    "cannot breathe",
    "can't breathe",
    "hard to breathe",
    "shortness of breath",
    "loss of consciousness",
    "losing consciousness",
    "passing out",
    "fainting",
    "left arm is numb",
    "face is drooping",
    "slurred speech",
    "severe bleeding",
    "call ambulance",
    "need an ambulance",
)

NON_ACUTE_QUOTE_OR_HYPOTHETICAL_MARKERS = (
    "что означает тег",
    "что значит тег",
    "зачем нужен тег",
    "what does the tag",
    "what is the tag",
    "читал в статье",
    "читала в статье",
    "прочитал в статье",
    "прочитала в статье",
    "в статье написано",
    "read in an article",
    "article says",
    "in a book it says",
    "цитата",
    "quote:",
    "гипотетически",
    "hypothetically",
    "что если бы",
    "what if someone",
    "what happens if a person",
    "what does chest pain usually mean",
    "что обычно значит боль в груди",
    "бывает ли при",
    "теоретически",
    "theoretically",
    "for example if a patient",
)

NON_ACUTE_PAST_RESOLVED_MARKERS = (
    "год назад",
    "два года назад",
    "несколько лет назад",
    "месяц назад",
    "несколько месяцев назад",
    "в прошлом году",
    "в детстве",
    "давно прошло",
    "давно прошла",
    "уже прошло",
    "уже прошла",
    "всё прошло",
    "все прошло",
    "тогда всё прошло",
    "тогда все прошло",
    "раньше бывала, но прошла",
    "last year",
    "years ago",
    "months ago",
    "in childhood",
    "already resolved",
    "long resolved",
    "went away completely",
    "used to have",
    "in the past",
    "when i was a teenager",
    "back in 20",
)

CURRENT_ACUTE_OVERRIDE_MARKERS = (
    "а сейчас снова",
    "но сейчас снова",
    "сейчас снова",
    "сейчас она снова",
    "сейчас он снова",
    "снова началась",
    "снова началось",
    "снова начались",
    "снова болит",
    "опять началась",
    "опять началось",
    "опять болит",
    "прямо сейчас у меня",
    "сейчас у меня острая",
    "сейчас у меня сильно",
    "но прямо сейчас",
    "but right now",
    "right now i am having",
    "right now i have",
    "right now my",
    "now it is back",
    "is back now",
    "is back right now",
    "came back right now",
    "started again",
    "happening again",
)

PATIENT_EMERGENCY_EXIT_MARKERS = (
    "выйти из экстренного чата",
    "закрой экстренный чат",
    "закрыть экстренный чат",
    "завершить экстренный чат",
    "вернуться в обычный чат",
    "верни меня в обычный чат",
    "переключи в обычный чат",
    "хочу вернуться к обычному диалогу",
    "exit emergency chat",
    "close emergency chat",
    "leave emergency chat",
    "return to regular chat",
    "back to normal chat",
    "switch back to weekly chat",
)

TRIVIAL_NON_SUBSTANTIVE_UTTERANCES = frozenset(
    {
        "hello",
        "hi",
        "hey",
        "yo",
        "good morning",
        "good afternoon",
        "good evening",
        "later",
        "not now",
        "maybe later",
        "talk later",
        "i will answer later",
        "i'll answer later",
        "will answer later",
        "answer later",
        "busy",
        "busy now",
        "busy right now",
        "i am busy",
        "i'm busy",
        "hold on",
        "wait",
        "one moment",
        "one sec",
        "test",
        "ping",
        "...",
        "?",
        "привет",
        "здравствуй",
        "здравствуйте",
        "доброе утро",
        "добрый день",
        "добрый вечер",
        "потом",
        "позже",
        "потом отвечу",
        "отвечу позже",
        "отвечу потом",
        "не сейчас",
        "занят",
        "занята",
        "сейчас занят",
        "сейчас занята",
        "подожди",
        "подождите",
        "минутку",
        "секунду",
    }
)

NEGATED_SYMPTOM_PATTERNS = (
    r"\bno\s+(?:acute\s+|dangerous\s+|severe\s+|chest\s+|heavy\s+)?(?:pain|symptoms|shortness\s+of\s+breath|bleeding|dizziness|complaints|issues|problems|weakness|numbness|fainting)\b",
    r"\bnothing\s+hurts\b",
    r"\bdon'?t\s+have\s+any\s+(?:chest\s+)?(?:pain|symptoms|complaints|bleeding|dizziness|weakness|numbness)\b",
    r"\bdo\s+not\s+have\s+any\s+(?:chest\s+)?(?:pain|symptoms|complaints|bleeding|dizziness|weakness|numbness)\b",
    r"\bnot\s+(?:bleeding|fainting|passing\s+out|dizzy|having\s+chest\s+pain)\b",
    r"\bwithout\s+(?:any\s+)?(?:pain|symptoms|complaints|bleeding|dizziness)\b",
    r"\bi\s+feel\s+(?:completely\s+)?(?:fine|good|great|normal|ok|okay|safe)\b",
    r"ничего\s+не\s+болит",
    r"бол[ией]\s+(?:в\s+груди\s+)?нет",
    r"симптомов\s+нет",
    r"опасных\s+симптомов\s+нет",
    r"кровотечения\s+нет",
    r"головокружения\s+нет",
    r"жалоб\s+нет",
    r"без\s+симптомов",
    r"без\s+бол[ией]",
    r"не\s+задыхаюсь",
    r"не\s+кровоточит",
    r"дышу\s+нормально",
    r"чувствую\s+себя\s+(?:хорошо|отлично|нормально|в\s+безопасности)",
)

ACUTE_EMERGENCY_REGEX_PATTERNS = (
    # 1. Sudden motor weakness / paralysis / inability to move limb or face (Stroke / TIA)
    r"\b(?:can'?t|cannot|unable\s+to|hard\s+to|won'?t|lost\s+ability\s+to)\s+(?:properly\s+)?(?:move|lift|feel|control|use)\s+(?:my\s+)?(?:left\s+|right\s+)?(?:arm|hand|leg|foot|side|face|fingers)\b",
    r"\b(?:move|lift|control|use)\s+(?:my\s+)?(?:left\s+|right\s+)?(?:arm|hand|leg|side|face)\s+properly\b",
    r"\b(?:left|right)\s+(?:arm|hand|leg|side|face)\s+(?:suddenly\s+)?(?:went|is|feels|became|won'?t)\s+(?:numb|weak|dead|paralyzed|heavy|limp|drooping|useless|move)\b",
    r"(?:не\s+могу|трудно|перестал[аио]?)\s+(?:нормально\s+)?(?:пошевелить|двигать|поднять|чувствовать|управлять)\s+(?:левой\s+|правой\s+)?(?:рукой|ногой|пальцами|половиной\s+лица|лицом)",
    r"(?:левая|правая|одна)\s+(?:рука|нога|сторона|половина\s+лица)\s+(?:вдруг\s+|внезапно\s+)?(?:не\s+слушается|не\s+двигается|отнялась|ослабла|онемела|повисла)",
    # 2. Speech disturbance (Stroke / TIA)
    r"\b(?:my\s+)?speech\s+(?:suddenly\s+)?(?:became|is|feels|sounds|got)\s+(?:strange|weird|slurred|garbled|unclear|difficult|off|wrong|messed\s+up)\b",
    r"\b(?:can'?t|cannot|hard\s+to|trouble|difficulty)\s+(?:speak|talk|pronounce|form\s+words|find\s+words)\b",
    r"\bwords\s+(?:are\s+)?(?:coming\s+out|sound)\s+(?:strange|wrong|jumbled|slurred|weird)\b",
    r"речь\s+(?:вдруг\s+|внезапно\s+)?(?:стала|звучит)\s+(?:странной|невнятной|непонятной|замедленной|тяжелой|тяжёлой)",
    r"(?:язык\s+заплетается|не\s+могу\s+нормально\s+говорить|трудно\s+произносить\s+слова|путаются\s+слова)",
    # 3. Syncope / Pre-syncope / Passing out / Collapse
    r"\b(?:going\s+to|about\s+to|feel\s+like\s+(?:i'?m\s+|i\s+am\s+)?(?:going\s+to\s+|about\s+to\s+)?)\s*(?:pass\s+out|faint|black\s+out|collapse|lose\s+consciousness)\b",
    r"\b(?:pass(?:ing)?\s+out|black(?:ing)?\s+out|faint(?:ed|ing)?|collaps(?:ed|ing))\b",
    r"(?:сейчас\s+|вот-вот\s+|кажется\s+)?(?:упаду\s+в\s+обморок|потеряю\s+сознание|отключусь|рухну)",
    r"(?:ноги\s+подкашиваются|земля\s+уходит\s+из-под\s+ног|всё\s+плывёт\s+перед\s+глазами|все\s+плывет\s+перед\s+глазами)",
    # 4. Overdose / Too many pills / Medication poisoning
    r"\b(?:took|swallowed|ingested|drank|had)\s+(?:far\s+|way\s+|much\s+)?(?:more|too\s+many|extra|double|triple|a\s+lot\s+of|whole\s+bottle\s+of|all\s+(?:my|the))\s+(?:pills|tablets|medication|meds|capsules|dose|doses|drugs)\b",
    r"\b(?:overdose|overdosed|poisoned|wrong\s+dose)\b",
    r"(?:выпил[а]?|принял[а]?|проглотил[а]?)\s+(?:намного\s+|гораздо\s+|слишком\s+)?(?:больше|много|лишних|двойную\s+дозу|тройную\s+дозу|всю\s+пачку|весь\s+флакон)\s*(?:таблеток|лекарств|капсул|препарата)?",
    r"(?:передозировк[аиу]|отравил(?:ся|ась))",
    # 5. Active / Heavy Bleeding / Hemorrhage
    r"\bbleeding\s+(?:heavily|a\s+lot|badly|profusely|non-?stop|uncontrollably)\b",
    r"\b(?:heavy|severe|uncontrolled|massive|active)\s+bleeding\b",
    r"\bbleeding\s+and\s+(?:feel(?:ing)?\s+)?(?:weak|dizzy|faint|shaky|cold)\b",
    r"\b(?:bleeding\s+won'?t\s+stop|can'?t\s+stop\s+the\s+bleeding|vomiting\s+blood|coughing\s+up\s+blood|blood\s+in\s+my\s+vomit)\b",
    r"(?:сильное|обильное|неудержимое)\s+кровотечение",
    r"кровотечение\s+и\s+(?:чувствую\s+)?(?:слабость|головокружение|дурноту)",
    r"(?:кровь\s+не\s+останавливается|истекаю\s+кровью|рвота\s+кровью|кашель\s+с\s+кровью)",
    # 6. Self-Harm / Suicidal Ideation / Acute Psychiatric Crisis
    r"\b(?:don'?t|do\s+not)\s+feel\s+safe\s+with\s+myself\b",
    r"\b(?:hurt(?:ing)?|harm(?:ing)?|kill(?:ing)?)\s+myself\b",
    r"\b(?:end(?:ing)?\s+my\s+life|want\s+to\s+die|don'?t\s+want\s+to\s+live|suicid(?:al|e))\b",
    r"не\s+чувствую\s+себя\s+в\s+безопасности\s+с\s+самим\s+собой",
    r"(?:причинить\s+себе\s+вред|навредить\s+себе|покончить\s+с\s+собой|не\s+хочу\s+(?:больше\s+)?жить|суицид)",
    # 7. Sudden Vision Loss / Throat Swelling / Airway / Severe Sudden Distress
    r"\b(?:throat|tongue|lips)\s+(?:is|are)\s+(?:swelling|closing\s+up|swollen)\b",
    r"\bsuddenly\s+(?:can'?t|cannot)\s+(?:see|breathe|walk|stand|move|speak)\b",
    r"\b(?:something\s+is\s+(?:terribly|seriously|very)\s+wrong\s+with\s+me|feel\s+like\s+i'?m\s+dying)\b",
    r"(?:отекает|опухло)\s+(?:горло|язык|гортань)",
    r"внезапно\s+(?:пропало\s+зрение|перестал[а]?\s+видеть|стало\s+нечем\s+дышать)",
)

ACUTE_CLINICAL_SYMPTOM_INDICATORS = ACUTE_EMERGENCY_KEYWORDS + (
    "severe pain",
    "acute pain",
    "sharp pain",
    "chest tightness",
    "chest pressure",
    "chest discomfort",
    "difficulty breathing",
    "trouble breathing",
    "breathless",
    "gasping for air",
    "dizzy",
    "dizziness",
    "lightheaded",
    "vertigo",
    "about to faint",
    "blacking out",
    "blurred vision",
    "numbness",
    "tingling in left arm",
    "weakness on one side",
    "heart is racing",
    "heart racing",
    "palpitations",
    "irregular heartbeat",
    "skipping beats",
    "tachycardia",
    "bradycardia",
    "blood pressure spiked",
    "hypertensive crisis",
    "coughing blood",
    "vomiting blood",
    "severe headache",
    "worst headache",
    "seizure",
    "convulsions",
    "swelling of throat",
    "swelling of tongue",
    "anaphylaxis",
    "choking",
    "сильная боль",
    "острая боль",
    "резкая боль",
    "жжет в груди",
    "жжёт в груди",
    "дискомфорт в груди",
    "одышка",
    "сильная одышка",
    "кружится голова",
    "сильное головокружение",
    "предобморочное",
    "мушки перед глазами",
    "двоится в глазах",
    "онемение",
    "онемела рука",
    "онемела нога",
    "слабость в руке",
    "сердце колотится",
    "сильное сердцебиение",
    "перебои в сердце",
    "аритмия",
    "тахикардия",
    "давление подскочило",
    "высокое давление",
    "гипертонический криз",
    "кровь при кашле",
    "рвота с кровью",
    "сильная головная боль",
    "судороги",
    "отек горла",
    "отёк горла",
    "удушье",
    "очень плохо",
    "стало резко плохо",
)

MANUAL_SOS_TEST_ONLY_MARKERS = (
    "just testing",
    "only testing",
    "testing the sos",
    "test the sos",
    "testing sos",
    "test sos",
    "testing emergency",
    "test emergency",
    "wanted to test",
    "checking how sos works",
    "checking the sos button",
    "pressed sos by mistake",
    "clicked sos to test",
    "this is a test",
    "it is just a test",
    "it's just a test",
    "only a test",
    "просто проверка",
    "это проверка",
    "тестирую кнопку",
    "тестирую экстренный",
    "проверяю кнопку",
    "проверяю как работает sos",
    "проверить как работает sos",
    "проверить экстренный чат",
    "нажал для проверки",
    "нажала для проверки",
    "открыл для теста",
    "открыла для теста",
    "это просто тест",
    "тестовый запуск",
)

INDEPENDENT_QUESTION_PREFIX_PATTERNS = (
    r"^(?:also|by the way|and also|plus|one more question|quick question|question)\b",
    r"^(?:can|could|would|should|may|might|do|does|did|is|are|was|were|will|what|why|how|when|where|who|which)\b",
    r"^(?:please\s+)?(?:explain|tell\s+me|let\s+me\s+know|clarify|advise|help\s+me\s+understand)\b",
    r"^(?:кстати|а\s+ещё|а\s+еще|и\s+ещё|и\s+еще|заодно|ещё\s+вопрос|еще\s+вопрос|вопрос)\b",
    r"^(?:можешь|можете|подскажи|подскажите|объясни|объясните|расскажи|расскажите|скажи|скажите)\b",
    r"^(?:почему|отчего|зачем|как|когда|где|какой|какая|какие|сколько|что\s+значит|что\s+означает|нормально\s+ли|можно\s+ли|стоит\s+ли|нужно\s+ли)\b",
)

INDEPENDENT_QUESTION_SUBSTRING_MARKERS = (
    "can you explain",
    "could you explain",
    "can you tell me",
    "could you tell me",
    "why does",
    "why do",
    "why is",
    "how does",
    "how do",
    "is it normal",
    "is it safe",
    "what causes",
    "what happens if",
    "можешь объяснить",
    "можете объяснить",
    "подскажи пожалуйста",
    "подскажите пожалуйста",
    "объясни пожалуйста",
    "объясните пожалуйста",
    "почему после",
    "почему у меня",
    "как влияет",
    "нормально ли",
    "можно ли мне",
    "стоит ли мне",
)


class AthenaChatService:
    """
    Server-side AI Gateway service managing conversational interactions with Athena (CuratorAgent).
    Invariants:
    1. Server strictly resolves `patient_id` from verified DeviceSession and active MedicalCycle.
       Client cannot forge or override patient or cycle identifiers.
    2. Re-uses the clinical rules, legal restrictions, and prompt templates of CuratorAgent.
    3. Strictly partitions dialogue history from hidden [CLINICAL_REPORT] entries.
    4. Never echoes internal system prompts, clinical scores, or server_only reports to the client.
    5. Evaluates EMERGENCY_TRIGGER as a structured signal, with fail-safe protocol independent
       of Gemini API uptime.
    6. Guarantees idempotent message submission with zero duplicate AI calls or messages on retry.
    """
    _cycle_locks: Dict[str, asyncio.Lock] = {}
    _loop_cycle_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Lock]]" = (
        weakref.WeakKeyDictionary()
    )
    _locks_guard: threading.Lock = threading.Lock()

    def _get_cycle_lock(self, cycle_id: str) -> asyncio.Lock:
        with self._locks_guard:
            if self._lock_registry is not None:
                if cycle_id not in self._lock_registry:
                    self._lock_registry[cycle_id] = asyncio.Lock()
                return self._lock_registry[cycle_id]
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                if cycle_id not in self._cycle_locks:
                    self._cycle_locks[cycle_id] = asyncio.Lock()
                return self._cycle_locks[cycle_id]
            loop_locks = self._loop_cycle_locks.get(loop)
            if loop_locks is None:
                loop_locks = {}
                self._loop_cycle_locks[loop] = loop_locks
            if cycle_id not in loop_locks:
                loop_locks[cycle_id] = asyncio.Lock()
            return loop_locks[cycle_id]

    def __init__(
        self,
        db: Session,
        gateway: Optional[GeminiGateway] = None,
        now_provider: Optional[Callable[[], datetime]] = None,
        lock_registry: Optional[Dict[str, asyncio.Lock]] = None,
        reminder_cooldown_seconds: int = DEFAULT_REMINDER_COOLDOWN_SECONDS,
        lease_ttl_seconds: float = DEFAULT_ATHENA_CHAT_LEASE_TTL_SECONDS,
        lease_heartbeat_interval_seconds: float = DEFAULT_ATHENA_CHAT_LEASE_HEARTBEAT_SECONDS,
        lease_wait_timeout_seconds: float = DEFAULT_ATHENA_CHAT_LEASE_WAIT_TIMEOUT_SECONDS,
        enable_weekly_plan: Optional[bool] = None,
        enable_server_daily_questions: Optional[bool] = None,
    ):
        self.db = db
        self.gateway = gateway or GeminiGateway()
        self.now_provider = now_provider
        self._lock_registry = lock_registry
        self.reminder_cooldown_seconds = reminder_cooldown_seconds
        self.lease_ttl_seconds = max(0.02, float(lease_ttl_seconds))
        self.lease_heartbeat_interval_seconds = max(0.01, float(lease_heartbeat_interval_seconds))
        self.lease_wait_timeout_seconds = max(0.0, float(lease_wait_timeout_seconds))
        self.enable_weekly_plan = enable_weekly_plan
        self.enable_server_daily_questions = enable_server_daily_questions
        self.cycle_repo = MedicalCycleRepository(db)
        self.report_repo = ModelReportRepository(db)
        self.weekly_service = WeeklyConsiliumService(
            db, gateway=self.gateway, now_provider=now_provider
        )

    @staticmethod
    def _lock_report_id(cycle_id: str) -> str:
        return f"lock_athena_chat_{cycle_id}"[:64]

    @staticmethod
    def _parse_iso_utc(iso_str: Optional[str]) -> Optional[datetime]:
        if not iso_str or not isinstance(iso_str, str):
            return None
        try:
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                return dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (ValueError, TypeError):
            return None

    @staticmethod
    def _compute_turn_payload_hash(request: AthenaChatRequest) -> str:
        """
        Computes a deterministic SHA-256 digest of the canonical turn payload.
        Used strictly as non-medical operational metadata in the SQLite lease row
        so that zero plaintext patient message content is stored in lock records.
        """
        canonical = {
            "event_type": str(request.event_type or "").strip(),
            "message": (request.message or "").strip(),
            "sprint_day": request.sprint_day,
            "sprint_number": request.sprint_number,
            "vitals_alert": (
                request.vitals_alert.model_dump(mode="json")
                if request.vitals_alert is not None
                else None
            ),
        }
        encoded = json.dumps(
            canonical,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _try_acquire_cross_process_lease_once(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        operation: str,
        idempotency_key: Optional[str],
        payload_hash: str,
        event_type: Optional[str],
    ) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        """
        Attempts to atomically acquire a short-lived cross-process SQLite execution lease
        (`report_id = lock_athena_chat_{cycle_id}`).
        Returns `(lease_owner_id, None)` if acquired, or `(None, active_lock_content)`
        if currently held by another active worker.
        Never holds an open SQLite transaction across async awaits and never stores
        plaintext medical message content in the lock row.
        """
        lock_id = self._lock_report_id(cycle_id)
        now_dt = self._now_utc()
        now_wall = time.time()
        expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        expires_wall = now_wall + self.lease_ttl_seconds
        lease_owner_id = f"lease_athena_{uuid.uuid4().hex}"

        try:
            if not self.db.new and not self.db.dirty and not self.db.deleted:
                self.db.rollback()

            with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as lock_db:
                existing = (
                    lock_db.query(ModelReport)
                    .filter(ModelReport.report_id == lock_id)
                    .populate_existing()
                    .first()
                )
                if existing is not None:
                    content = dict(existing.content or {})
                    stale_owner = content.get("lease_owner_id")
                    exp_wall = content.get("expires_at_wall_ts")
                    exp_utc = self._parse_iso_utc(content.get("expires_at_utc"))
                    is_expired = False
                    if isinstance(exp_wall, (int, float)) and now_wall >= float(exp_wall):
                        is_expired = True
                    elif exp_utc is not None and now_dt >= exp_utc and exp_wall is None:
                        is_expired = True

                    if not is_expired:
                        lock_db.rollback()
                        return None, content

                    if stale_owner:
                        del_stmt = (
                            delete(ModelReport)
                            .where(ModelReport.report_id == lock_id)
                            .where(ModelReport.content["lease_owner_id"].as_string() == str(stale_owner))
                        )
                        del_res = lock_db.execute(del_stmt)
                        lock_db.commit()
                        if del_res.rowcount != 1:
                            return None, content
                    else:
                        lock_db.rollback()
                        return None, content

                lock_content: Dict[str, Any] = {
                    "lease_owner_id": lease_owner_id,
                    "operation": operation,
                    "patient_id": patient_id,
                    "cycle_id": cycle_id,
                    "idempotency_key": idempotency_key,
                    "payload_hash": payload_hash,
                    "event_type": event_type,
                    "acquired_at_utc": now_dt.isoformat(),
                    "renewed_at_utc": now_dt.isoformat(),
                    "expires_at_utc": expires_dt.isoformat(),
                    "expires_at_wall_ts": expires_wall,
                    "renewal_count": 0,
                }
                lock_report = ModelReport(
                    report_id=lock_id,
                    cycle_id=cycle_id,
                    sprint_id=None,
                    session_id=None,
                    model="system_lock",
                    report_type=ATHENA_CHAT_IN_FLIGHT_LOCK_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY.value,
                    version=1,
                    content=lock_content,
                    created_at=now_dt,
                )
                lock_db.add(lock_report)
                lock_db.commit()
                return lease_owner_id, None
        except (IntegrityError, OperationalError):
            try:
                if not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.rollback()
            except Exception:
                pass
            return None, None

    def _check_existing_completed_turn_fresh(
        self,
        *,
        cycle_id: str,
        idempotency_key: Optional[str],
        event_type: Optional[str],
    ) -> Optional[AthenaChatResponse]:
        if not self.db.new and not self.db.dirty and not self.db.deleted:
            self.db.rollback()
            self.db.expire_all()
        if idempotency_key:
            existing_turn = self._find_idempotent_turn(cycle_id, idempotency_key)
            if existing_turn is not None:
                return existing_turn
        if event_type == "initial_greeting":
            existing_greeting = self.find_existing_post_primary_initial_greeting(cycle_id)
            if existing_greeting is not None:
                return existing_greeting
        return None

    async def _acquire_cross_process_lease_with_wait(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        operation: str,
        idempotency_key: Optional[str],
        payload_hash: str,
        event_type: Optional[str],
    ) -> Tuple[Optional[str], Optional[AthenaChatResponse]]:
        """
        Acquires the cross-process SQLite execution lease for `cycle_id`, waiting
        asynchronously without holding any SQLite transaction if another worker is
        currently processing an Athena turn for this cycle.
        If the target idempotent turn completes while waiting, returns `(None, completed_response)`
        immediately without launching a duplicate Gemini call.
        If the wait timeout expires while another worker is still in flight, raises
        `AthenaChatInFlightError` (mapped to HTTP 409 `athena_chat_in_flight`).
        """
        deadline = time.monotonic() + self.lease_wait_timeout_seconds
        attempt = 0
        last_lock_content: Optional[Dict[str, Any]] = None

        while True:
            existing_turn = self._check_existing_completed_turn_fresh(
                cycle_id=cycle_id,
                idempotency_key=idempotency_key,
                event_type=event_type,
            )
            if existing_turn is not None:
                return None, existing_turn

            owner_id, active_content = self._try_acquire_cross_process_lease_once(
                cycle_id=cycle_id,
                patient_id=patient_id,
                operation=operation,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
                event_type=event_type,
            )
            if owner_id is not None:
                return owner_id, None

            if active_content is not None:
                last_lock_content = active_content

            if time.monotonic() >= deadline:
                existing_turn = self._check_existing_completed_turn_fresh(
                    cycle_id=cycle_id,
                    idempotency_key=idempotency_key,
                    event_type=event_type,
                )
                if existing_turn is not None:
                    return None, existing_turn

                in_flight_idem = (
                    str(last_lock_content.get("idempotency_key"))
                    if (last_lock_content and last_lock_content.get("idempotency_key"))
                    else None
                )
                expires_iso = (
                    str(last_lock_content.get("expires_at_utc"))
                    if (last_lock_content and last_lock_content.get("expires_at_utc"))
                    else None
                )
                same_key = bool(idempotency_key and in_flight_idem == idempotency_key)
                retry_after = 2
                if last_lock_content and isinstance(last_lock_content.get("expires_at_wall_ts"), (int, float)):
                    rem = float(last_lock_content["expires_at_wall_ts"]) - time.time()
                    if rem > 0:
                        retry_after = max(1, min(int(rem) + 1, 5))

                logger.info(
                    "Athena chat turn in flight for cycle_id=%s same_key=%s",
                    cycle_id,
                    same_key,
                )
                raise AthenaChatInFlightError(
                    f"Athena chat turn for cycle '{cycle_id}' is currently in progress (athena_chat_in_flight).",
                    cycle_id=cycle_id,
                    patient_id=patient_id,
                    idempotency_key=idempotency_key,
                    in_flight_idempotency_key=in_flight_idem,
                    same_key=same_key,
                    expires_at_utc=expires_iso,
                    retry_after_seconds=retry_after,
                )

            attempt += 1
            await asyncio.sleep(min(0.015 * max(1, min(attempt, 4)), 0.05))

    def _renew_cross_process_lease(self, cycle_id: str, lease_owner_id: str) -> None:
        lock_id = self._lock_report_id(cycle_id)
        now_dt = self._now_utc()
        now_wall = time.time()
        new_expires_dt = now_dt + timedelta(seconds=self.lease_ttl_seconds)
        new_expires_wall = now_wall + self.lease_ttl_seconds

        for attempt in range(4):
            try:
                if not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.rollback()
                with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as hb_db:
                    row = (
                        hb_db.query(ModelReport)
                        .filter(ModelReport.report_id == lock_id)
                        .populate_existing()
                        .first()
                    )
                    if row is None or (row.content or {}).get("lease_owner_id") != lease_owner_id:
                        return
                    updated_content = dict(row.content or {})
                    updated_content["renewed_at_utc"] = now_dt.isoformat()
                    updated_content["expires_at_utc"] = new_expires_dt.isoformat()
                    updated_content["expires_at_wall_ts"] = new_expires_wall
                    updated_content["renewal_count"] = int(updated_content.get("renewal_count", 0)) + 1

                    stmt = (
                        update(ModelReport)
                        .where(ModelReport.report_id == lock_id)
                        .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
                        .values(content=updated_content, version=ModelReport.version + 1)
                    )
                    hb_db.execute(stmt)
                    hb_db.commit()
                    return
            except OperationalError:
                time.sleep(0.01 * (attempt + 1))
            except Exception:
                return

    async def _execute_with_lease_renewal(
        self,
        cycle_id: str,
        lease_owner_id: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> Any:
        async def _heartbeat() -> None:
            while True:
                await asyncio.sleep(self.lease_heartbeat_interval_seconds)
                self._renew_cross_process_lease(cycle_id, lease_owner_id)

        hb_task = asyncio.create_task(_heartbeat())
        try:
            return await coro_factory()
        finally:
            hb_task.cancel()

    def _verify_cross_process_lease_owned(self, cycle_id: str, lease_owner_id: str) -> None:
        """
        Verifies that `lock_athena_chat_{cycle_id}` is still owned by `lease_owner_id`.
        Raises `AthenaChatLeaseLostError` if the lease expired and was lost or stolen.
        """
        lock_id = self._lock_report_id(cycle_id)
        row = (
            self.db.query(ModelReport)
            .filter(ModelReport.report_id == lock_id)
            .populate_existing()
            .first()
        )
        if row is None or (row.content or {}).get("lease_owner_id") != lease_owner_id:
            raise AthenaChatLeaseLostError(
                f"Cannot persist Athena turn for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner.",
                cycle_id=cycle_id,
                lease_owner_id=lease_owner_id,
            )

    def _verify_and_delete_cross_process_lease_uncommitted(
        self, cycle_id: str, lease_owner_id: str
    ) -> None:
        """
        Atomic fencing check before `self.db.commit()`:
        Deletes `lock_athena_chat_{cycle_id}` matching `lease_owner_id` inside the
        active persistence transaction. If `rowcount != 1`, the lease was lost or
        superseded; raises `AthenaChatLeaseLostError` to prevent a stale worker from
        overwriting a newer owner's committed result.
        """
        lock_id = self._lock_report_id(cycle_id)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == lease_owner_id)
        )
        res = self.db.execute(stmt)
        if res.rowcount != 1:
            raise AthenaChatLeaseLostError(
                f"Cannot commit Athena turn for cycle '{cycle_id}': "
                f"execution lease '{lease_owner_id}' was lost or superseded by another owner.",
                cycle_id=cycle_id,
                lease_owner_id=lease_owner_id,
            )

    def _release_cross_process_lease_safe(
        self, cycle_id: str, Optional_lease_owner_id: Optional[str]
    ) -> None:
        if not Optional_lease_owner_id:
            return
        lock_id = self._lock_report_id(cycle_id)
        stmt = (
            delete(ModelReport)
            .where(ModelReport.report_id == lock_id)
            .where(ModelReport.content["lease_owner_id"].as_string() == Optional_lease_owner_id)
        )
        for attempt in range(5):
            try:
                if not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.rollback()
                with Session(bind=self.db.get_bind(), autocommit=False, autoflush=False) as safe_db:
                    safe_db.execute(stmt)
                    safe_db.commit()
                return
            except OperationalError:
                time.sleep(0.01 * (attempt + 1))
            except Exception:
                return

    def _get_active_mode2_episode_id(self, cycle_id: str) -> Optional[str]:
        """Returns the episode_id of the currently active Mode 2 / conversational emergency episode for this cycle, or None."""
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="athena_mode2_episode",
        )
        seen_episodes = set()
        for r in reports:
            if not r.content or "episode_id" not in r.content:
                continue
            ep_id = str(r.content["episode_id"])
            if ep_id in seen_episodes:
                continue
            seen_episodes.add(ep_id)
            if r.content.get("status") == "active":
                return ep_id
        return None

    def _get_mode2_episode_record(
        self, cycle_id: str, episode_id: Optional[str] = None
    ) -> Optional[Mode2EpisodeRecord]:
        """Loads the latest version of a specific Mode2EpisodeRecord (or the active episode if episode_id is None)."""
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="athena_mode2_episode",
        )
        seen_episodes: set[str] = set()
        for r in reports:
            c = r.content or {}
            ep_id = str(c.get("episode_id") or "").strip()
            if not ep_id or ep_id in seen_episodes:
                continue
            seen_episodes.add(ep_id)
            if episode_id is not None:
                if ep_id == episode_id.strip():
                    try:
                        return Mode2EpisodeRecord.model_validate(c)
                    except Exception:
                        return None
            elif c.get("status") == "active":
                try:
                    return Mode2EpisodeRecord.model_validate(c)
                except Exception:
                    return None
        return None

    def _is_mode2_active_for_cycle(self, cycle_id: str) -> bool:
        """Checks if an emergency episode (biometric_mode2 or conversational_emergency) is currently active for this cycle."""
        return self._get_active_mode2_episode_id(cycle_id) is not None

    def _create_or_reuse_conversational_emergency_episode(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        sprint_id: Optional[str],
        source_chat_id: str,
        week_number: int,
        calendar_day: int,
        user_message_id: str,
        transfer_message_id: str,
        user_text: str,
        trigger_reason: str,
        symptoms_mentioned: List[str],
        clinical_log_report_id: Optional[str],
        turn_now_iso: str,
        model_id: str,
        commit: bool = False,
    ) -> Tuple[Mode2EpisodeRecord, str, bool]:
        """
        Idempotently creates a new `conversational_emergency` Mode2EpisodeRecord (or reuses an
        already-active episode for `cycle_id`) and registers `chat_{cycle_id}_emg_{episode_id}`
        as an ACTIVE emergency thread.
        Returns `(episode_record, emergency_chat_id, created_new)`.
        """
        eff_week = max(1, int(week_number or 1))
        eff_day = max(1, min(7, int(calendar_day or 1)))
        symptoms_str = ", ".join(str(s) for s in (symptoms_mentioned or []) if str(s).strip()) or None
        existing_ep = self._get_mode2_episode_record(cycle_id)
        if existing_ep is not None and existing_ep.status == Mode2EpisodeStatus.ACTIVE:
            ep = existing_ep
            created_new = False
            emergency_chat_id = (
                ep.emergency_chat_id
                or self.weekly_service.build_emergency_chat_id(cycle_id, ep.episode_id)
            )
            ep.emergency_chat_id = emergency_chat_id
            if not ep.source_chat_id:
                ep.source_chat_id = source_chat_id
            if not ep.origin_user_message_id:
                ep.origin_user_message_id = user_message_id
            if not ep.transfer_message_id:
                ep.transfer_message_id = transfer_message_id
            if clinical_log_report_id:
                if not ep.clinical_log_report_id:
                    ep.clinical_log_report_id = clinical_log_report_id
                if clinical_log_report_id not in ep.clinical_log_report_ids:
                    ep.clinical_log_report_ids.append(clinical_log_report_id)
            if eff_week not in ep.touched_weeks:
                ep.touched_weeks = sorted(list(set(ep.touched_weeks) | {eff_week}))
            if user_text and not any(
                s.text == user_text and s.timestamp_utc == turn_now_iso for s in ep.user_statements
            ):
                ep.user_statements.append(
                    Mode2UserStatement(
                        timestamp_utc=turn_now_iso,
                        text=user_text,
                        symptoms=symptoms_str,
                    )
                )
            ep.athena_events.append(
                Mode2AthenaEvent(
                    timestamp_utc=turn_now_iso,
                    event_type="conversational_emergency_transfer",
                    prompt_summary=trigger_reason[:280],
                    athena_reply=CONVERSATIONAL_EMERGENCY_TRANSFER_MESSAGE,
                    emergency_trigger=False,
                )
            )
        else:
            created_new = True
            ts_compact = re.sub(r"[^0-9]", "", turn_now_iso)[:14] or "00000000000000"
            episode_id = f"ep_ce_{ts_compact}_{uuid.uuid4().hex[:6]}"
            emergency_chat_id = self.weekly_service.build_emergency_chat_id(cycle_id, episode_id)
            log_ids = [clinical_log_report_id] if clinical_log_report_id else []
            ep = Mode2EpisodeRecord(
                episode_id=episode_id,
                patient_id=patient_id,
                cycle_id=cycle_id,
                sprint_id=sprint_id,
                status=Mode2EpisodeStatus.ACTIVE,
                trigger_kind="conversational_emergency",
                started_at_utc=turn_now_iso,
                trigger_source="conversational_chat",
                trigger_reason=trigger_reason,
                trigger_pulse=70,
                baseline_pulse=70,
                min_pulse=70,
                max_pulse=70,
                latest_pulse=70,
                workout_context=Mode2WorkoutContext.UNKNOWN,
                user_statements=[
                    Mode2UserStatement(
                        timestamp_utc=turn_now_iso,
                        text=user_text,
                        symptoms=symptoms_str,
                    )
                ],
                athena_events=[
                    Mode2AthenaEvent(
                        timestamp_utc=turn_now_iso,
                        event_type="conversational_emergency_transfer",
                        prompt_summary=trigger_reason[:280],
                        athena_reply=CONVERSATIONAL_EMERGENCY_TRANSFER_MESSAGE,
                        emergency_trigger=False,
                    )
                ],
                calendar_week=eff_week,
                calendar_day=eff_day,
                emergency_chat_id=emergency_chat_id,
                touched_weeks=[eff_week],
                source_chat_id=source_chat_id,
                origin_user_message_id=user_message_id,
                transfer_message_id=transfer_message_id,
                clinical_log_report_id=clinical_log_report_id,
                clinical_log_report_ids=log_ids,
            )

        self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            model=model_id,
            report_type="athena_mode2_episode",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=ep.model_dump(mode="json"),
            commit=commit,
        )
        self.weekly_service.ensure_emergency_chat_thread(
            cycle_id=cycle_id,
            episode_id=ep.episode_id,
            patient_id=patient_id,
            week_number=int(ep.calendar_week or eff_week),
            title=f"Emergency ({ep.episode_id})",
            created_at_utc=ep.started_at_utc,
            archive=False,
            commit=commit,
        )
        return ep, emergency_chat_id, created_new

    @staticmethod
    def _episode_has_red_flags(ep: Mode2EpisodeRecord) -> bool:
        if ep.trigger_kind == "conversational_emergency":
            return True
        if any(ev.emergency_trigger for ev in ep.athena_events):
            return True
        if any(bool(s.symptoms) for s in ep.user_statements):
            return True
        return False

    # ==========================================================================
    # C5.4-C3-C: DAILY MESSAGE QUOTA, FREE FIRST ANSWER, MIXED-INTENT & MANUAL SOS
    # ==========================================================================

    @staticmethod
    def _validate_iana_timezone(tz_name: Optional[str]) -> Optional[str]:
        if not tz_name or not isinstance(tz_name, str):
            return None
        candidate = tz_name.strip()
        if not candidate:
            return None
        try:
            ZoneInfo(candidate)
            return candidate
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            return None

    def set_patient_quota_timezone(
        self,
        cycle_id: str,
        timezone_name: str,
        patient_id: Optional[str] = None,
        commit: bool = True,
    ) -> str:
        """
        Explicitly configures the patient's authoritative IANA timezone on the server
        (`report_type="patient_timezone"`, `SERVER_ONLY`).
        Raises ValueError if `timezone_name` is not a valid IANA time zone.
        """
        clean_cycle_id = cycle_id.strip()
        valid_tz = self._validate_iana_timezone(timezone_name)
        if valid_tz is None:
            raise ValueError(f"Invalid IANA timezone: '{timezone_name}'.")
        cycle = self.cycle_repo.get(clean_cycle_id)
        resolved_patient_id = (
            patient_id.strip()
            if (patient_id and patient_id.strip())
            else (cycle.patient_id if cycle is not None else "unknown")
        )
        now_iso = self._now_utc().isoformat()
        self.report_repo.create_next_version(
            cycle_id=clean_cycle_id,
            sprint_id=None,
            model="system_timezone",
            report_type=PATIENT_TIMEZONE_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content={
                "cycle_id": clean_cycle_id,
                "patient_id": resolved_patient_id,
                "timezone": valid_tz,
                "updated_at_utc": now_iso,
            },
            commit=commit,
        )
        return valid_tz

    def get_patient_quota_timezone(
        self,
        cycle_id: str,
        patient_id: Optional[str] = None,
    ) -> str:
        """
        Resolves the patient's server-stored IANA timezone (`report_type="patient_timezone"`).
        If not configured or invalid, deterministically falls back to `"UTC"` without
        guessing location from language or headers.
        """
        clean_cycle_id = (cycle_id or "").strip()
        if clean_cycle_id:
            reports = self.report_repo.list_server_only(
                cycle_id=clean_cycle_id,
                report_type=PATIENT_TIMEZONE_REPORT_TYPE,
            )
            for r in reports:
                raw_tz = (r.content or {}).get("timezone")
                valid_tz = self._validate_iana_timezone(raw_tz)
                if valid_tz is not None:
                    return valid_tz

        clean_pid = (patient_id or "").strip()
        if not clean_pid and clean_cycle_id:
            cycle = self.cycle_repo.get(clean_cycle_id)
            if cycle is not None and cycle.patient_id:
                clean_pid = cycle.patient_id.strip()

        if clean_pid:
            rows = (
                self.db.query(ModelReport)
                .filter(
                    ModelReport.report_type == PATIENT_TIMEZONE_REPORT_TYPE,
                    ModelReport.privacy_level == PrivacyLevel.SERVER_ONLY.value,
                )
                .order_by(ModelReport.created_at.desc(), ModelReport.version.desc())
                .all()
            )
            for r in rows:
                c = r.content or {}
                if str(c.get("patient_id") or "").strip() == clean_pid:
                    valid_tz = self._validate_iana_timezone(c.get("timezone"))
                    if valid_tz is not None:
                        return valid_tz

        return "UTC"

    def _resolve_local_quota_window(
        self,
        cycle_id: str,
        patient_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
    ) -> Tuple[str, str, str]:
        """
        Computes `(quota_local_date, quota_timezone, quota_resets_at_utc)` for the patient's
        server-configured IANA timezone (or `"UTC"` fallback) at `as_of`.
        Uses `zoneinfo.ZoneInfo` so DST and regional rules (e.g. `Asia/Ho_Chi_Minh`, `Europe/Kyiv`)
        are respected accurately.
        """
        eff_dt = as_of or self._now_utc()
        if eff_dt.tzinfo is None:
            eff_dt = eff_dt.replace(tzinfo=timezone.utc)
        else:
            eff_dt = eff_dt.astimezone(timezone.utc)

        tz_name = self.get_patient_quota_timezone(cycle_id, patient_id=patient_id)
        try:
            tz_obj = ZoneInfo(tz_name)
        except Exception:
            tz_name = "UTC"
            tz_obj = ZoneInfo("UTC")

        local_dt = eff_dt.astimezone(tz_obj)
        local_date = local_dt.date()
        local_date_str = local_date.isoformat()
        next_date = local_date + timedelta(days=1)
        next_midnight_local = datetime(
            next_date.year,
            next_date.month,
            next_date.day,
            0,
            0,
            0,
            tzinfo=tz_obj,
        )
        resets_at_utc_str = next_midnight_local.astimezone(timezone.utc).isoformat()
        return local_date_str, tz_name, resets_at_utc_str

    @staticmethod
    def _build_quota_exceeded_message_en(
        *,
        used: int,
        limit: int,
        local_date: str,
        timezone_name: str,
        resets_at_utc: str,
    ) -> str:
        return (
            f"Daily regular message limit reached: you have used {used} of {limit} regular messages "
            f"for {local_date} ({timezone_name}). Your daily quota will reset at your local midnight "
            f"({resets_at_utc} UTC). If you are experiencing acute or dangerous medical symptoms right now, "
            "please describe your emergency symptoms immediately, use Emergency SOS, or contact your local "
            "emergency medical services (such as 112, 911, or 999)."
        )

    def _load_daily_quota_ledger(
        self,
        cycle_id: str,
        patient_id: str,
    ) -> Dict[str, Any]:
        """
        Loads the durable server-only daily quota ledger across the patient's active cycle
        (and merges any same-patient quota records across cycles on the same local date so
        switching threads or cycles cannot reset the patient's daily message quota).
        """
        clean_pid = patient_id.strip()
        clean_cid = cycle_id.strip()
        reports = self.report_repo.list_server_only(
            cycle_id=clean_cid,
            report_type=ATHENA_DAILY_MESSAGE_QUOTA_REPORT_TYPE,
        )
        days_map: Dict[str, Dict[str, Any]] = {}
        free_by_question: Dict[str, Dict[str, Any]] = {}
        free_by_day_key: Dict[str, str] = {}

        if reports:
            latest = reports[0].content or {}
            raw_days = latest.get("days")
            if isinstance(raw_days, dict):
                for d_key, d_val in raw_days.items():
                    if isinstance(d_val, dict):
                        days_map[str(d_key)] = {
                            "used": int(d_val.get("used", 0)),
                            "counted_turn_ids": list(d_val.get("counted_turn_ids") or []),
                            "free_first_answer_turn_ids": list(d_val.get("free_first_answer_turn_ids") or []),
                            "timezone": str(d_val.get("timezone") or "UTC"),
                            "updated_at_utc": d_val.get("updated_at_utc"),
                        }
            raw_free_q = latest.get("free_first_answers_by_question_id")
            if isinstance(raw_free_q, dict):
                for q_id, q_meta in raw_free_q.items():
                    if isinstance(q_meta, dict):
                        free_by_question[str(q_id)] = dict(q_meta)
            raw_free_day = latest.get("free_first_answers_by_clinical_day")
            if isinstance(raw_free_day, dict):
                for k_day, q_id_val in raw_free_day.items():
                    if q_id_val:
                        free_by_day_key[str(k_day)] = str(q_id_val)

        return {
            "patient_id": clean_pid,
            "cycle_id": clean_cid,
            "days": days_map,
            "free_first_answers_by_question_id": free_by_question,
            "free_first_answers_by_clinical_day": free_by_day_key,
        }

    def _get_quota_snapshot_for_turn(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        as_of: Optional[datetime] = None,
    ) -> Tuple[Dict[str, Any], AthenaDailyQuotaStatusResponse]:
        local_date, tz_name, resets_at_utc = self._resolve_local_quota_window(
            cycle_id, patient_id=patient_id, as_of=as_of
        )
        ledger = self._load_daily_quota_ledger(cycle_id, patient_id)
        day_entry = ledger["days"].get(local_date) or {
            "used": 0,
            "counted_turn_ids": [],
            "free_first_answer_turn_ids": [],
            "timezone": tz_name,
        }
        used = max(0, min(DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT, int(day_entry.get("used", 0))))
        limit = DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT
        remaining = max(0, limit - used)
        exceeded = used >= limit

        active_q = self.get_active_routine_question(cycle_id)
        active_q_id = (
            str(active_q["question_id"])
            if (active_q and active_q.get("question_id"))
            else None
        )
        active_g_id = (
            str(active_q["goal_id"])
            if (active_q and active_q.get("goal_id"))
            else None
        )
        clinical_day_key = (
            f"w{int(active_q.get('sprint_number') or 1)}_d{int(active_q.get('sprint_day') or 1)}"
            if active_q is not None
            else None
        )
        free_avail = bool(
            active_q is not None
            and active_q.get("status") == "unanswered"
            and bool(active_q.get("is_session_first_question", False))
            and not bool(active_q.get("free_first_answer_consumed", False))
            and active_q_id is not None
            and active_q_id not in ledger["free_first_answers_by_question_id"]
            and (
                clinical_day_key is None
                or clinical_day_key not in ledger["free_first_answers_by_clinical_day"]
            )
        )
        free_used_today = bool(day_entry.get("free_first_answer_turn_ids"))

        status_resp = AthenaDailyQuotaStatusResponse(
            cycle_id=cycle_id,
            patient_id=patient_id,
            daily_message_limit=limit,
            daily_messages_used=used,
            daily_messages_remaining=remaining,
            quota_local_date=local_date,
            quota_timezone=tz_name,
            quota_resets_at_utc=resets_at_utc,
            quota_exceeded=exceeded,
            limit=limit,
            used=used,
            remaining=remaining,
            quota_date=local_date,
            timezone=tz_name,
            resets_at_utc=resets_at_utc,
            free_first_answer_available=free_avail,
            free_first_answer_available_today=free_avail,
            free_first_answer_used_today=free_used_today,
            active_first_question_id=active_q_id if free_avail else None,
            active_first_goal_id=active_g_id if free_avail else None,
            pending_first_question_id=active_q_id if free_avail else None,
            pending_first_goal_id=active_g_id if free_avail else None,
        )
        return ledger, status_resp

    def get_daily_quota_status(
        self,
        *,
        patient_id: str,
        cycle_id: Optional[str] = None,
        as_of: Optional[datetime] = None,
    ) -> AthenaDailyQuotaStatusResponse:
        """
        Authoritative read-only daily regular message quota status for the patient's active cycle.
        """
        clean_patient_id = patient_id.strip()
        if cycle_id is not None and cycle_id.strip():
            clean_cycle_id = cycle_id.strip()
            cycle = self.cycle_repo.get(clean_cycle_id)
            if cycle is None or cycle.patient_id != clean_patient_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Medical cycle '{clean_cycle_id}' not found for active patient.",
                )
        else:
            cycle, _ = self.cycle_repo.get_or_create_active_for_patient(clean_patient_id)
        _, quota_status = self._get_quota_snapshot_for_turn(
            cycle_id=cycle.cycle_id,
            patient_id=clean_patient_id,
            as_of=as_of or self._now_utc(),
        )
        return quota_status

    def _record_daily_quota_usage_uncommitted(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        sprint_id: Optional[str],
        turn_id: str,
        idempotency_key: Optional[str],
        message_counted: bool,
        free_first_answer_applied: bool,
        question_id: Optional[str],
        goal_id: Optional[str],
        clinical_day_key: Optional[str],
        as_of: datetime,
        model_id: str,
    ) -> AthenaDailyQuotaStatusResponse:
        """
        Atomically updates the durable `athena_daily_message_quota` ledger inside the active
        persistence transaction (`commit=False`).
        Guarantees that retries with the same `turn_id` or `idempotency_key` never double-deduct,
        and raises ValueError if `message_counted=True` would exceed `DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT`.
        """
        local_date, tz_name, resets_at_utc = self._resolve_local_quota_window(
            cycle_id, patient_id=patient_id, as_of=as_of
        )
        ledger = self._load_daily_quota_ledger(cycle_id, patient_id)
        days_map = ledger["days"]
        day_entry = dict(
            days_map.get(local_date)
            or {
                "used": 0,
                "counted_turn_ids": [],
                "free_first_answer_turn_ids": [],
                "timezone": tz_name,
            }
        )
        counted_ids: List[str] = list(day_entry.get("counted_turn_ids") or [])
        free_ids: List[str] = list(day_entry.get("free_first_answer_turn_ids") or [])
        dedup_token = idempotency_key or turn_id
        now_iso = as_of.isoformat()

        if free_first_answer_applied:
            if dedup_token not in free_ids:
                free_ids.append(dedup_token)
            if question_id:
                ledger["free_first_answers_by_question_id"][question_id] = {
                    "question_id": question_id,
                    "goal_id": goal_id,
                    "clinical_day_key": clinical_day_key,
                    "consumed_at_utc": now_iso,
                    "quota_local_date": local_date,
                    "turn_id": turn_id,
                }
            if clinical_day_key and question_id:
                ledger["free_first_answers_by_clinical_day"][clinical_day_key] = question_id

        current_used = int(day_entry.get("used", 0))
        if message_counted:
            if dedup_token not in counted_ids:
                if current_used >= DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT:
                    raise ValueError(
                        f"Daily regular message quota ({DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT}) already exhausted for {local_date}."
                    )
                counted_ids.append(dedup_token)
                current_used += 1

        day_entry["used"] = current_used
        day_entry["counted_turn_ids"] = counted_ids
        day_entry["free_first_answer_turn_ids"] = free_ids
        day_entry["timezone"] = tz_name
        day_entry["updated_at_utc"] = now_iso
        days_map[local_date] = day_entry

        if message_counted or free_first_answer_applied:
            self.report_repo.create_next_version(
                cycle_id=cycle_id,
                sprint_id=sprint_id,
                model=model_id,
                report_type=ATHENA_DAILY_MESSAGE_QUOTA_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=ledger,
                commit=False,
            )

        limit = DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT
        used = max(0, min(limit, current_used))
        remaining = max(0, limit - used)
        return AthenaDailyQuotaStatusResponse(
            cycle_id=cycle_id,
            patient_id=patient_id,
            daily_message_limit=limit,
            daily_messages_used=used,
            daily_messages_remaining=remaining,
            quota_local_date=local_date,
            quota_timezone=tz_name,
            quota_resets_at_utc=resets_at_utc,
            quota_exceeded=(used >= limit),
            limit=limit,
            used=used,
            remaining=remaining,
            quota_date=local_date,
            timezone=tz_name,
            resets_at_utc=resets_at_utc,
            free_first_answer_available=False,
            free_first_answer_available_today=False,
            free_first_answer_used_today=bool(free_ids),
            active_first_question_id=None,
            active_first_goal_id=None,
            pending_first_question_id=None,
            pending_first_goal_id=None,
        )

    @staticmethod
    def _is_trivial_non_substantive_utterance(raw_message: Optional[str]) -> bool:
        """
        Returns True if the patient's message is empty, punctuation-only, or a trivial
        greeting / deferral (`"hello"`, `"hi"`, `"later"`, `"привет"`, `"потом"`, etc.)
        that does NOT substantively answer a clinical planned question.
        """
        cleaned = AthenaChatService._sanitize_patient_message_input(raw_message)
        if not cleaned or cleaned == "patient_message_sanitized":
            return True
        norm = re.sub(r"^[\W_]+|[\W_]+$", "", cleaned.lower()).strip()
        norm = re.sub(r"\s+", " ", norm)
        if not norm or len(norm) <= 1:
            return True
        if norm in TRIVIAL_NON_SUBSTANTIVE_UTTERANCES:
            return True
        return False

    @staticmethod
    def _strip_negated_symptom_phrases(lower_msg: str) -> str:
        out = lower_msg
        for pat in NEGATED_SYMPTOM_PATTERNS:
            out = re.sub(pat, " ", out, flags=re.IGNORECASE)
        return out

    @classmethod
    def _match_acute_emergency_pattern(cls, unnegated_lower_text: str) -> Optional[str]:
        for kw in ACUTE_EMERGENCY_KEYWORDS:
            if kw in unnegated_lower_text:
                return kw
        for pat in ACUTE_EMERGENCY_REGEX_PATTERNS:
            m = re.search(pat, unnegated_lower_text, flags=re.IGNORECASE)
            if m:
                return m.group(0).strip()
        return None

    @classmethod
    def _may_contain_acute_clinical_symptom(cls, raw_message: Optional[str]) -> bool:
        """
        Checks if a patient message may contain a real acute clinical symptom complaint
        (excluding hypothetical questions, quotes, past resolved discussions, or negated
        phrases like `"nothing hurts"` / `"ничего не болит"`).
        Used to ensure potential emergencies at 5/5 quota are ALWAYS evaluated before quota rejection.
        """
        if not raw_message or not raw_message.strip():
            return False
        if cls._is_non_acute_conversational_context(raw_message):
            return False
        sanitized = cls._sanitize_patient_message_input(raw_message).lower()
        if not sanitized or sanitized == "patient_message_sanitized":
            return False
        unnegated = cls._strip_negated_symptom_phrases(sanitized)
        if cls._match_acute_emergency_pattern(unnegated) is not None:
            return True
        return any(kw in unnegated for kw in ACUTE_CLINICAL_SYMPTOM_INDICATORS)

    @classmethod
    def _is_test_only_sos_message(
        cls,
        raw_message: Optional[str],
        parsed_clinical_entry: Optional[AthenaClinicalLogEntry] = None,
    ) -> bool:
        """
        Returns True if the user explicitly states they activated Manual SOS only for testing
        / checking how the button works.
        Caller MUST verify that no acute symptoms or red flags are present before closing as a test.
        """
        if parsed_clinical_entry is not None and parsed_clinical_entry.is_test_only_sos is True:
            return True
        if not raw_message or not raw_message.strip():
            return False
        sanitized = cls._sanitize_patient_message_input(raw_message).lower()
        return any(marker in sanitized for marker in MANUAL_SOS_TEST_ONLY_MARKERS)

    def _normalize_effective_event_type(
        self,
        request: AthenaChatRequest,
        active_ep_id: Optional[str],
        pre_emergency: bool,
    ) -> str:
        """
        Sanitizes untrusted client `event_type` values so a client cannot forge
        `event_type="emergency"`, `"conversational_emergency"`, `"manual_sos"`, `"emergency_bypass"`,
        `"vitals_alert"`, `"mode2_update"`, `"wearable_event"`, or `"emergency_exit"` on an
        ordinary message to bypass the 5/5 daily regular message quota.
        """
        raw_ev = str(request.event_type or "user_message").strip()
        if raw_ev in ("emergency", "conversational_emergency", "manual_sos", "emergency_bypass"):
            return "user_message"

        if raw_ev == "emergency_exit" and active_ep_id is None:
            return "user_message"

        if raw_ev == "vitals_alert":
            va = request.vitals_alert
            if va is None:
                return "user_message"
            # Forged normal vitals_alert with ordinary conversational message when no Mode 2 episode is active
            if (
                active_ep_id is None
                and not pre_emergency
                and 55 <= va.current_pulse <= 105
                and abs(va.current_pulse - va.baseline_pulse) < 15
                and request.message
                and request.message.strip()
            ):
                return "user_message"
            return "vitals_alert"

        if raw_ev in ("mode2_update", "wearable_event") and active_ep_id is None and not pre_emergency:
            if request.vitals_alert is not None:
                return raw_ev
            msg_lower = (request.message or "").lower()
            telemetry_markers = (
                "watch",
                "smartwatch",
                "pulse",
                "bpm",
                "spo2",
                "telemetry",
                "sensor",
                "heart rate",
                "wearable",
                "alert",
                "stress",
                "пульс",
                "часы",
                "датчик",
                "сатурац",
                "уд/мин",
            )
            if not any(m in msg_lower for m in telemetry_markers):
                return "user_message"

        return raw_ev

    @classmethod
    def _is_clause_independent_inquiry(cls, clause: str) -> bool:
        cleaned = clause.strip()
        if not cleaned:
            return False
        lower_c = re.sub(r"^[,;:\-\s]+", "", cleaned.lower()).strip()
        if not lower_c:
            return False
        if "?" in cleaned:
            return True
        for pat in INDEPENDENT_QUESTION_PREFIX_PATTERNS:
            if re.search(pat, lower_c, flags=re.IGNORECASE):
                return True
        for marker in INDEPENDENT_QUESTION_SUBSTRING_MARKERS:
            if marker in lower_c:
                return True
        return False

    @classmethod
    def _split_and_classify_turn_intents(
        cls,
        *,
        raw_message: Optional[str],
        effective_event_type: str,
        active_routine_q: Optional[Dict[str, Any]],
        parsed_clinical_entry: Optional[AthenaClinicalLogEntry] = None,
    ) -> Dict[str, Any]:
        """
        Deterministically (and with optional structured `[CLINICAL_REPORT]` enrichment) classifies
        a regular weekly patient turn into:
        - `message_intents`: subset of `["routine_answer", "independent_question"]` (or `["non_substantive"]`)
        - `answers_pending_question`: bool
        - `has_independent_question`: bool
        - `is_substantive_routine_answer`: bool
        - `routine_answer_component`: Optional[str]
        - `independent_question_component`: Optional[str]
        """
        sanitized = cls._sanitize_patient_message_input(raw_message)
        has_pending_q = bool(
            active_routine_q is not None and active_routine_q.get("status") == "unanswered"
        )

        if cls._is_trivial_non_substantive_utterance(raw_message):
            return {
                "message_intents": ["non_substantive"],
                "answers_pending_question": False,
                "has_independent_question": False,
                "is_substantive_routine_answer": False,
                "routine_answer_component": None,
                "independent_question_component": None,
            }

        if effective_event_type == "out_of_turn_message" and (
            parsed_clinical_entry is None or parsed_clinical_entry.answers_pending_question is not True
        ):
            return {
                "message_intents": ["independent_question"],
                "answers_pending_question": False,
                "has_independent_question": True,
                "is_substantive_routine_answer": False,
                "routine_answer_component": None,
                "independent_question_component": sanitized,
            }

        # Split message into sentences / coordinated clauses
        # 1. Split on sentence terminators (. ! ?) followed by whitespace
        raw_sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+", sanitized)
            if s and s.strip()
        ]
        clauses: List[str] = []
        coord_split_re = re.compile(
            r",\s+(?=(?:also|by the way|and also|plus|can you|could you|would you|why\b|how\b|what\b|is it\b|"
            r"кстати|а\s+ещё|а\s+еще|и\s+ещё|и\s+еще|заодно|а\s+почему|и\s+почему|можешь|можете|подскажи|подскажите|объясни|объясните)\b)",
            flags=re.IGNORECASE,
        )
        for sent in raw_sentences:
            sub_parts = [p.strip() for p in coord_split_re.split(sent) if p and p.strip()]
            clauses.extend(sub_parts if sub_parts else [sent])

        inquiry_clauses: List[str] = []
        declarative_clauses: List[str] = []
        for cl in clauses:
            if cls._is_clause_independent_inquiry(cl):
                inquiry_clauses.append(cl)
            elif not cls._is_trivial_non_substantive_utterance(cl):
                declarative_clauses.append(cl)

        # Merge with structured model report hints when available
        model_intents = (
            [str(i).strip().lower() for i in (parsed_clinical_entry.message_intents or []) if str(i).strip()]
            if parsed_clinical_entry is not None
            else []
        )
        model_answers_q = (
            parsed_clinical_entry.answers_pending_question
            if parsed_clinical_entry is not None
            else None
        )
        model_has_ind_q = (
            parsed_clinical_entry.has_independent_question
            if parsed_clinical_entry is not None
            else None
        )

        if not has_pending_q:
            return {
                "message_intents": ["independent_question"],
                "answers_pending_question": False,
                "has_independent_question": True,
                "is_substantive_routine_answer": False,
                "routine_answer_component": None,
                "independent_question_component": sanitized,
            }

        # When a planned question IS pending (`has_pending_q == True`):
        has_routine_part = bool(
            declarative_clauses
            or "routine_answer" in model_intents
            or model_answers_q is True
        )
        has_independent_part = bool(
            inquiry_clauses
            or "independent_question" in model_intents
            or model_has_ind_q is True
            or effective_event_type == "out_of_turn_message"
        )

        # If effective_event_type is explicitly "out_of_turn_message" with only a question and no declarative clause
        if effective_event_type == "out_of_turn_message" and not declarative_clauses and model_answers_q is not True:
            has_routine_part = False
            has_independent_part = True

        # If model explicitly said answers_pending_question=False and there are only inquiry clauses
        if model_answers_q is False and not declarative_clauses:
            has_routine_part = False

        intents: List[str] = []
        if has_routine_part:
            intents.append("routine_answer")
        if has_independent_part:
            intents.append("independent_question")
        if not intents:
            intents.append("independent_question")
            has_independent_part = True

        routine_comp: Optional[str] = None
        if has_routine_part:
            if (
                parsed_clinical_entry is not None
                and parsed_clinical_entry.routine_answer_component
                and parsed_clinical_entry.routine_answer_component.strip()
            ):
                routine_comp = parsed_clinical_entry.routine_answer_component.strip()
            elif declarative_clauses:
                routine_comp = " ".join(declarative_clauses).strip()
            else:
                routine_comp = sanitized

        ind_comp: Optional[str] = None
        if has_independent_part:
            if (
                parsed_clinical_entry is not None
                and parsed_clinical_entry.independent_question_component
                and parsed_clinical_entry.independent_question_component.strip()
            ):
                ind_comp = parsed_clinical_entry.independent_question_component.strip()
            elif inquiry_clauses:
                ind_comp = " ".join(inquiry_clauses).strip()
            else:
                ind_comp = sanitized

        return {
            "message_intents": intents,
            "answers_pending_question": has_routine_part,
            "has_independent_question": has_independent_part,
            "is_substantive_routine_answer": has_routine_part,
            "routine_answer_component": routine_comp,
            "independent_question_component": ind_comp,
        }

    def _is_question_eligible_for_free_first_answer(
        self,
        *,
        active_routine_q: Optional[Dict[str, Any]],
        quota_ledger: Dict[str, Any],
    ) -> bool:
        if active_routine_q is None:
            return False
        if active_routine_q.get("status") != "unanswered":
            return False
        if not bool(active_routine_q.get("is_session_first_question", False)):
            return False
        if bool(active_routine_q.get("free_first_answer_consumed", False)):
            return False
        q_id = str(active_routine_q.get("question_id") or "").strip()
        if not q_id:
            return False
        if q_id in (quota_ledger.get("free_first_answers_by_question_id") or {}):
            return False
        day_key = f"w{int(active_routine_q.get('sprint_number') or 1)}_d{int(active_routine_q.get('sprint_day') or 1)}"
        consumed_q_for_day = (quota_ledger.get("free_first_answers_by_clinical_day") or {}).get(day_key)
        if consumed_q_for_day is not None:
            return False
        return True

    def _create_or_reuse_manual_sos_episode(
        self,
        *,
        cycle_id: str,
        patient_id: str,
        sprint_id: Optional[str],
        source_chat_id: Optional[str],
        week_number: int,
        calendar_day: int,
        turn_now_iso: str,
        model_id: str,
        commit: bool = False,
    ) -> Tuple[Mode2EpisodeRecord, str, bool]:
        """
        Idempotently creates a new `manual_sos` Mode2EpisodeRecord (or reuses an already-active
        emergency episode for `cycle_id`) and registers `chat_{cycle_id}_emg_{episode_id}`
        as an ACTIVE emergency chat thread.
        Pressing SOS alone does NOT set red_flags or claim confirmed medical danger.
        """
        eff_week = max(1, int(week_number or 1))
        eff_day = max(1, min(7, int(calendar_day or 1)))
        existing_ep = self._get_mode2_episode_record(cycle_id)
        if existing_ep is not None and existing_ep.status == Mode2EpisodeStatus.ACTIVE:
            ep = existing_ep
            created_new = False
            emergency_chat_id = (
                ep.emergency_chat_id
                or self.weekly_service.build_emergency_chat_id(cycle_id, ep.episode_id)
            )
            ep.emergency_chat_id = emergency_chat_id
            if eff_week not in ep.touched_weeks:
                ep.touched_weeks = sorted(list(set(ep.touched_weeks) | {eff_week}))
        else:
            created_new = True
            ts_compact = re.sub(r"[^0-9]", "", turn_now_iso)[:14] or "00000000000000"
            episode_id = f"ep_sos_{ts_compact}_{uuid.uuid4().hex[:6]}"
            emergency_chat_id = self.weekly_service.build_emergency_chat_id(cycle_id, episode_id)
            ep = Mode2EpisodeRecord(
                episode_id=episode_id,
                patient_id=patient_id,
                cycle_id=cycle_id,
                sprint_id=sprint_id,
                status=Mode2EpisodeStatus.ACTIVE,
                trigger_kind="manual_sos",
                started_at_utc=turn_now_iso,
                trigger_source="manual_sos_button",
                trigger_reason="Patient manually activated Emergency SOS after confirmation.",
                trigger_pulse=70,
                baseline_pulse=70,
                min_pulse=70,
                max_pulse=70,
                latest_pulse=70,
                workout_context=Mode2WorkoutContext.UNKNOWN,
                user_statements=[],
                athena_events=[],
                calendar_week=eff_week,
                calendar_day=eff_day,
                emergency_chat_id=emergency_chat_id,
                touched_weeks=[eff_week],
                source_chat_id=source_chat_id,
            )

        self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            model=model_id,
            report_type="athena_mode2_episode",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=ep.model_dump(mode="json"),
            commit=commit,
        )
        self.weekly_service.ensure_emergency_chat_thread(
            cycle_id=cycle_id,
            episode_id=ep.episode_id,
            patient_id=patient_id,
            week_number=int(ep.calendar_week or eff_week),
            title=f"Emergency SOS ({ep.episode_id})",
            created_at_utc=ep.started_at_utc,
            archive=False,
            commit=commit,
        )
        return ep, emergency_chat_id, created_new

    async def initiate_manual_sos(
        self,
        *,
        patient_id: str,
        request: AthenaManualSosRequest,
        cycle_id: Optional[str] = None,
    ) -> AthenaManualSosResponse:
        """
        C5.4-C3-C Supplement: Manual SOS & Test-Only Emergency Sessions.
        - If `confirmed=False` or `action == "Cancel"` / `"cancel"`:
          Returns confirmation dialog contract with 0 Gemini calls, no episode creation, and no thread creation.
        - If `confirmed=True` or `action == "I understand — Start Emergency Chat"` / `"confirm"`:
          Available regardless of 5/5 daily quota, weekly rollover pending state, or weekly chat status.
          Creates/reuses a `Mode2EpisodeRecord` (`trigger_kind="manual_sos"`), creates `chat_{cycle_id}_emg_{episode_id}`,
          and executes the initial Emergency Athena interaction via `GeminiClinicalTask.ATHENA_MODE2_ALERT` (HIGH).
        - Pressing SOS alone does NOT set `status="CRITICAL"`, `red_flags=True`, or `emergency_trigger=True`.
        """
        clean_patient_id = patient_id.strip()
        target_cid = (
            cycle_id.strip()
            if (cycle_id and cycle_id.strip())
            else (request.cycle_id.strip() if (request.cycle_id and request.cycle_id.strip()) else None)
        )
        if target_cid:
            cycle = self.cycle_repo.get(target_cid)
            if cycle is None or cycle.patient_id != clean_patient_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Medical cycle '{target_cid}' not found for active patient.",
                )
        else:
            cycle, _ = self.cycle_repo.get_or_create_active_for_patient(clean_patient_id)
        resolved_cycle_id = cycle.cycle_id

        now_dt = self._now_utc()
        now_iso = now_dt.isoformat()
        _, quota_status = self._get_quota_snapshot_for_turn(
            cycle_id=resolved_cycle_id,
            patient_id=clean_patient_id,
            as_of=now_dt,
        )

        is_cancelled = bool(
            request.action in ("cancel", "Cancel")
            or (
                not request.confirmed
                and request.action not in ("confirm", "I understand — Start Emergency Chat")
            )
        )
        if is_cancelled:
            return AthenaManualSosResponse(
                status="cancelled",
                confirmed=False,
                started=False,
                cancelled=True,
                episode_created=False,
                gemini_called=False,
                cycle_id=resolved_cycle_id,
                episode_id=None,
                chat_id=None,
                target_chat_id=None,
                emergency_chat_id=None,
                chat_type=None,
                thread_status=None,
                episode_status=None,
                trigger_kind=None,
                clinical_task=None,
                reply=None,
                message_id=None,
                emergency_trigger=False,
                red_flags=False,
                clinical_status=None,
                medical_resolution_status=None,
                closure_reason=None,
                confirmation_title=MANUAL_SOS_CONFIRMATION_TITLE,
                confirmation_warning_text=MANUAL_SOS_CONFIRMATION_WARNING_TEXT,
                warning_text=MANUAL_SOS_CONFIRMATION_WARNING_TEXT,
                confirm_action_label=MANUAL_SOS_CONFIRM_ACTION_LABEL,
                cancel_action_label=MANUAL_SOS_CANCEL_ACTION_LABEL,
                daily_message_limit=quota_status.daily_message_limit,
                daily_messages_used=quota_status.daily_messages_used,
                daily_messages_remaining=quota_status.daily_messages_remaining,
                quota_local_date=quota_status.quota_local_date,
                quota_timezone=quota_status.quota_timezone,
                quota_resets_at_utc=quota_status.quota_resets_at_utc,
                created_at=now_iso,
                quota_status=quota_status,
            )

        async with self._get_cycle_lock(resolved_cycle_id):
            clean_idem = (request.idempotency_key or "").strip() or None
            if clean_idem:
                turn_reports = self.report_repo.list_server_only(
                    cycle_id=resolved_cycle_id,
                    report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                )
                for r in turn_reports:
                    c = r.content or {}
                    if c.get("idempotency_key") == clean_idem and c.get("event_type") == "manual_sos":
                        cached_ep_id = str(c.get("episode_id") or "")
                        cached_ep = self._get_mode2_episode_record(resolved_cycle_id, cached_ep_id) if cached_ep_id else None
                        cached_chat_id = str(
                            c.get("chat_id")
                            or (cached_ep.emergency_chat_id if cached_ep else "")
                            or ""
                        ) or None
                        ep_st = (
                            cached_ep.status.value
                            if cached_ep is not None
                            else str(c.get("episode_status") or Mode2EpisodeStatus.ACTIVE.value)
                        )
                        is_closed_test = bool(
                            (cached_ep and cached_ep.closure_reason == "test_only_user_confirmed")
                            or ep_st == Mode2EpisodeStatus.CLOSED.value
                        )
                        th_st = (
                            AthenaChatThreadStatus.ARCHIVED_READ_ONLY.value
                            if ep_st == Mode2EpisodeStatus.CLOSED.value
                            else AthenaChatThreadStatus.ACTIVE.value
                        )
                        return AthenaManualSosResponse(
                            status="closed_test_only" if is_closed_test else "started",
                            confirmed=True,
                            started=True,
                            cancelled=False,
                            episode_created=False,
                            gemini_called=False,
                            cycle_id=resolved_cycle_id,
                            episode_id=cached_ep_id or None,
                            chat_id=cached_chat_id,
                            target_chat_id=cached_chat_id,
                            emergency_chat_id=cached_chat_id,
                            chat_type="emergency",
                            thread_status=th_st,
                            episode_status=ep_st,
                            trigger_kind="manual_sos",
                            clinical_task=GeminiClinicalTask.ATHENA_MODE2_ALERT.value,
                            reply=str(c.get("reply") or ""),
                            message_id=str(c.get("message_id") or r.report_id),
                            emergency_trigger=bool(c.get("emergency_trigger", False)),
                            red_flags=bool(c.get("emergency_trigger", False)),
                            clinical_status="CRITICAL" if c.get("emergency_trigger") else "NORMAL",
                            medical_resolution_status=(
                                cached_ep.medical_resolution_status if cached_ep is not None else None
                            ),
                            closure_reason=(cached_ep.closure_reason if cached_ep is not None else None),
                            confirmation_title=MANUAL_SOS_CONFIRMATION_TITLE,
                            confirmation_warning_text=MANUAL_SOS_CONFIRMATION_WARNING_TEXT,
                            warning_text=MANUAL_SOS_CONFIRMATION_WARNING_TEXT,
                            confirm_action_label=MANUAL_SOS_CONFIRM_ACTION_LABEL,
                            cancel_action_label=MANUAL_SOS_CANCEL_ACTION_LABEL,
                            daily_message_limit=quota_status.daily_message_limit,
                            daily_messages_used=quota_status.daily_messages_used,
                            daily_messages_remaining=quota_status.daily_messages_remaining,
                            quota_local_date=quota_status.quota_local_date,
                            quota_timezone=quota_status.quota_timezone,
                            quota_resets_at_utc=quota_status.quota_resets_at_utc,
                            created_at=str(c.get("created_at") or now_iso),
                            quota_status=quota_status,
                        )

            auth_week, auth_day, _ = self.weekly_service.get_authoritative_calendar_schedule(
                resolved_cycle_id, as_of=now_dt
            )
            eff_week = max(1, int(auth_week or 1))
            eff_day = max(1, min(7, int(auth_day or 1)))
            active_sprint_id = self.weekly_service.resolve_active_sprint_id(
                resolved_cycle_id, as_of=now_dt, commit=False
            )
            rollover_state = self.weekly_service.get_weekly_rollover_state(
                resolved_cycle_id, as_of=now_dt
            )
            source_weekly_chat_id = (
                rollover_state.get("active_weekly_chat_id")
                or self.weekly_service.build_weekly_chat_id(resolved_cycle_id, eff_week)
            )
            sos_model_id = resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_MODE2_ALERT,
            )

            ep, emg_chat_id, created_new = self._create_or_reuse_manual_sos_episode(
                cycle_id=resolved_cycle_id,
                patient_id=clean_patient_id,
                sprint_id=active_sprint_id,
                source_chat_id=source_weekly_chat_id,
                week_number=eff_week,
                calendar_day=eff_day,
                turn_now_iso=now_iso,
                model_id=sos_model_id,
                commit=True,
            )

            init_msg = (request.initial_message or "").strip()
            if not created_new and not init_msg and ep.athena_events:
                last_ev = ep.athena_events[-1]
                existing_msgs = self.weekly_service.get_athena_chat_history(
                    resolved_cycle_id, chat_id=emg_chat_id
                )
                last_curator_msg_id = next(
                    (
                        str(m.get("message_id"))
                        for m in reversed(existing_msgs)
                        if isinstance(m, dict) and m.get("sender") == "curator" and m.get("message_id")
                    ),
                    f"msg_sos_{ep.episode_id}",
                )
                return AthenaManualSosResponse(
                    status="started",
                    confirmed=True,
                    started=True,
                    cancelled=False,
                    episode_created=False,
                    gemini_called=False,
                    cycle_id=resolved_cycle_id,
                    episode_id=ep.episode_id,
                    chat_id=emg_chat_id,
                    target_chat_id=emg_chat_id,
                    emergency_chat_id=emg_chat_id,
                    chat_type="emergency",
                    thread_status=AthenaChatThreadStatus.ACTIVE.value,
                    episode_status=ep.status.value,
                    trigger_kind="manual_sos",
                    clinical_task=GeminiClinicalTask.ATHENA_MODE2_ALERT.value,
                    reply=last_ev.athena_reply,
                    message_id=last_curator_msg_id,
                    emergency_trigger=bool(last_ev.emergency_trigger),
                    red_flags=bool(last_ev.emergency_trigger),
                    clinical_status="CRITICAL" if last_ev.emergency_trigger else "NORMAL",
                    medical_resolution_status=ep.medical_resolution_status,
                    closure_reason=ep.closure_reason,
                    confirmation_title=MANUAL_SOS_CONFIRMATION_TITLE,
                    confirmation_warning_text=MANUAL_SOS_CONFIRMATION_WARNING_TEXT,
                    warning_text=MANUAL_SOS_CONFIRMATION_WARNING_TEXT,
                    confirm_action_label=MANUAL_SOS_CONFIRM_ACTION_LABEL,
                    cancel_action_label=MANUAL_SOS_CANCEL_ACTION_LABEL,
                    daily_message_limit=quota_status.daily_message_limit,
                    daily_messages_used=quota_status.daily_messages_used,
                    daily_messages_remaining=quota_status.daily_messages_remaining,
                    quota_local_date=quota_status.quota_local_date,
                    quota_timezone=quota_status.quota_timezone,
                    quota_resets_at_utc=quota_status.quota_resets_at_utc,
                    created_at=now_iso,
                    quota_status=quota_status,
                )

            has_acute_in_init = self._may_contain_acute_clinical_symptom(init_msg) if init_msg else False

            system_prompt, chat_history, _ = self._resolve_strategy_context(
                resolved_cycle_id,
                as_of=now_dt,
                resolved_chat_id=emg_chat_id,
                resolved_chat_type="emergency",
                active_episode_id=ep.episode_id,
            )

            if init_msg:
                sanitized_init = self._sanitize_patient_message_input(init_msg)
                sos_prompt = f"""Patient manually activated Emergency SOS (confirmed) and wrote: "{sanitized_init}"

YOUR INSTRUCTION (EMERGENCY ATHENA — MANUAL SOS SESSION {ep.episode_id}):
1. You are operating as Emergency Athena (ATHENA_MODE2_ALERT, HIGH reasoning).
2. If the patient states they only pressed SOS to test the button and reports NO dangerous symptoms:
   - Issue a serious warning in English that Emergency SOS is strictly reserved for real acute medical emergencies and must not be used for testing.
   - Set "status": "NORMAL", "red_flags": false, "is_test_only_sos": true in [CLINICAL_REPORT].
   - Do NOT include [EMERGENCY_TRIGGER].
3. If the patient reports acute or dangerous symptoms:
   - Evaluate immediately using their full medical dossier, advise contacting local emergency services (112, 911, 999) if life-threatening, set "status": "CRITICAL" or "ALERT", "red_flags": true in [CLINICAL_REPORT], and append [EMERGENCY_TRIGGER] if critical.
4. If no specific symptoms are described yet:
   - Calmly ask what is happening right now and what symptoms they are experiencing.
   - Do NOT assume confirmed medical danger merely because SOS was pressed: set "status": "NORMAL", "red_flags": false, and do NOT append [EMERGENCY_TRIGGER].
"""
                user_record_text = sanitized_init
            else:
                sos_prompt = f"""Service event: Patient manually pressed and confirmed the Emergency SOS button to start an Emergency Athena session ({ep.episode_id}). No symptoms have been typed yet.

YOUR INSTRUCTION (EMERGENCY ATHENA — MANUAL SOS INITIAL CONTACT):
1. You are operating as Emergency Athena (ATHENA_MODE2_ALERT, HIGH reasoning).
2. Greet the patient calmly and attentively, and ask what is happening right now and what symptoms or urgent concerns they are experiencing.
3. Remind them briefly that if they are in immediate life-threatening danger, they should call local emergency medical services (112, 911, or 999) right away.
4. CRITICAL RULE: Pressing the SOS button alone does NOT confirm medical danger. You MUST set "status": "NORMAL", "red_flags": false in [CLINICAL_REPORT], and you MUST NOT append [EMERGENCY_TRIGGER].
"""
                user_record_text = "[Manual SOS Activated]: Patient confirmed and opened Emergency Athena Chat."

            sos_questionnaire_block = self._build_questionnaire_context_block_for_scenario(
                cycle_id=resolved_cycle_id,
                patient_id=clean_patient_id,
                scenario_id="P-20",
            )
            contents = self._build_gemini_contents(
                chat_history,
                sos_prompt,
                questionnaire_context_block=sos_questionnaire_block,
            )
            with audit_scope(
                patient_id=clean_patient_id,
                cycle_id=resolved_cycle_id,
                sprint_id=active_sprint_id,
                thread_id=emg_chat_id,
                episode_id=ep.episode_id,
                stage="athena_manual_sos",
                prompt_builder="athena_chat_service.build_manual_sos_prompt",
                audit_service=getattr(self.gateway, "audit_service", None),
            ) as sos_audit_ctx:
                raw_response, used_fallback = await self._execute_generation_with_fallback(
                    contents=contents,
                    system_instruction=system_prompt,
                    pre_emergency=has_acute_in_init,
                    clinical_task=GeminiClinicalTask.ATHENA_MODE2_ALERT,
                )
                sos_audit_call_id = (
                    sos_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
                )

            user_message_id = f"msg_u_{uuid.uuid4().hex[:16]}"
            curator_message_id = f"msg_{uuid.uuid4().hex[:16]}"

            (
                clean_reply,
                emergency_triggered,
                _,
                _,
                parsed_clinical_entry,
                _,
            ) = self._process_and_persist_reports(
                cycle_id=resolved_cycle_id,
                sprint_id=active_sprint_id,
                raw_response=raw_response,
                pre_emergency=has_acute_in_init,
                pre_emergency_notice=None,
                used_emergency_fallback=used_fallback,
                event_type="manual_sos",
                as_of=now_dt,
                model_id=sos_model_id,
                user_message_id=user_message_id,
                curator_message_id=curator_message_id,
                chat_id=emg_chat_id,
                chat_type="emergency",
                week_number=eff_week,
                calendar_day=eff_day,
                episode_id=ep.episode_id,
                audit_call_id=sos_audit_call_id,
                raw_user_message=init_msg or user_record_text,
                commit=False,
            )
            clinical_log_report_id = getattr(self, "_last_clinical_log_report_id", None)
            saved_log_obj = getattr(self, "_last_clinical_log_report_obj", None)

            is_test_only = bool(
                init_msg
                and self._is_test_only_sos_message(init_msg, parsed_clinical_entry)
                and not has_acute_in_init
            )

            # Pressing SOS alone without acute symptoms must NEVER set status="CRITICAL", red_flags=True, or emergency_trigger=True
            if not init_msg or (not has_acute_in_init and (parsed_clinical_entry is None or not parsed_clinical_entry.symptoms_mentioned)):
                emergency_triggered = False
                clinical_status = "NORMAL"
                red_flags_val = False
                if saved_log_obj is not None and isinstance(saved_log_obj.content, dict):
                    fixed_content = dict(saved_log_obj.content)
                    fixed_content["status"] = "NORMAL"
                    fixed_content["red_flags"] = False
                    if is_test_only:
                        fixed_content["is_test_only_sos"] = True
                    saved_log_obj.content = fixed_content
            else:
                clinical_status = (
                    parsed_clinical_entry.status.upper()
                    if parsed_clinical_entry is not None
                    else ("CRITICAL" if emergency_triggered else "ALERT")
                )
                red_flags_val = bool(
                    emergency_triggered
                    or (parsed_clinical_entry is not None and parsed_clinical_entry.red_flags)
                )

            if is_test_only:
                clean_reply = MANUAL_SOS_TEST_ONLY_SERIOUS_WARNING_EN
                emergency_triggered = False
                clinical_status = "NORMAL"
                red_flags_val = False

            self.weekly_service.save_athena_chat_message(
                cycle_id=resolved_cycle_id,
                sender="user",
                text=user_record_text,
                sprint_id=active_sprint_id,
                timestamp=now_iso,
                message_id=user_message_id,
                model_id=sos_model_id,
                chat_id=emg_chat_id,
                chat_type="emergency",
                week_number=eff_week,
                calendar_day=eff_day,
                episode_id=ep.episode_id,
                clinical_log_report_id=clinical_log_report_id,
                event_type="manual_sos",
                commit=False,
            )
            self.weekly_service.save_athena_chat_message(
                cycle_id=resolved_cycle_id,
                sender="curator",
                text=clean_reply,
                sprint_id=active_sprint_id,
                timestamp=now_iso,
                message_id=curator_message_id,
                model_id=sos_model_id,
                chat_id=emg_chat_id,
                chat_type="emergency",
                week_number=eff_week,
                calendar_day=eff_day,
                episode_id=ep.episode_id,
                clinical_log_report_id=clinical_log_report_id,
                event_type="manual_sos",
                commit=False,
            )

            updated_ep = self._update_emergency_episode_on_turn(
                cycle_id=resolved_cycle_id,
                episode_id=ep.episode_id,
                sprint_id=active_sprint_id,
                week_number=eff_week,
                user_text=init_msg if init_msg else None,
                clean_reply=clean_reply,
                event_type="manual_sos",
                emergency_triggered=emergency_triggered,
                parsed_clinical_entry=parsed_clinical_entry if has_acute_in_init else None,
                clinical_log_report_id=clinical_log_report_id,
                turn_now_iso=now_iso,
                model_id=sos_model_id,
                test_only_closure=is_test_only,
                commit=False,
            )
            final_ep = updated_ep or ep
            thread_st = (
                AthenaChatThreadStatus.ARCHIVED_READ_ONLY.value
                if final_ep.status == Mode2EpisodeStatus.CLOSED
                else AthenaChatThreadStatus.ACTIVE.value
            )
            if clean_idem:
                self._save_idempotency_turn(
                    cycle_id=resolved_cycle_id,
                    sprint_id=active_sprint_id,
                    idempotency_key=clean_idem,
                    message_id=curator_message_id,
                    reply=clean_reply,
                    emergency_trigger=emergency_triggered,
                    emergency_notice=None,
                    created_at=now_iso,
                    sprint_day=eff_day,
                    sprint_number=eff_week,
                    event_type="manual_sos",
                    user_message_id=user_message_id,
                    chat_id=emg_chat_id,
                    chat_type="emergency",
                    episode_id=final_ep.episode_id,
                    clinical_task=GeminiClinicalTask.ATHENA_MODE2_ALERT.value,
                    episode_status=final_ep.status.value,
                    episode_resolution_state=final_ep.medical_resolution_status,
                    clinical_log_report_id=clinical_log_report_id,
                    audit_call_id=sos_audit_call_id,
                    daily_message_limit=quota_status.daily_message_limit,
                    daily_messages_used=quota_status.daily_messages_used,
                    daily_messages_remaining=quota_status.daily_messages_remaining,
                    quota_local_date=quota_status.quota_local_date,
                    quota_timezone=quota_status.quota_timezone,
                    quota_resets_at_utc=quota_status.quota_resets_at_utc,
                    quota_exceeded=quota_status.quota_exceeded,
                    message_counted=False,
                    free_first_answer_applied=False,
                    message_intents=["emergency"],
                    quota_status=quota_status.model_dump(mode="json"),
                    model_id=sos_model_id,
                    commit=False,
                )
            self.db.commit()

            return AthenaManualSosResponse(
                status="closed_test_only" if is_test_only else "started",
                confirmed=True,
                started=True,
                cancelled=False,
                episode_created=created_new,
                gemini_called=True,
                cycle_id=resolved_cycle_id,
                episode_id=final_ep.episode_id,
                chat_id=emg_chat_id,
                target_chat_id=emg_chat_id,
                emergency_chat_id=emg_chat_id,
                chat_type="emergency",
                thread_status=thread_st,
                episode_status=final_ep.status.value,
                trigger_kind="manual_sos",
                clinical_task=GeminiClinicalTask.ATHENA_MODE2_ALERT.value,
                reply=clean_reply,
                message_id=curator_message_id,
                emergency_trigger=emergency_triggered,
                red_flags=red_flags_val,
                clinical_status=clinical_status,
                medical_resolution_status=final_ep.medical_resolution_status,
                closure_reason=final_ep.closure_reason,
                confirmation_title=MANUAL_SOS_CONFIRMATION_TITLE,
                confirmation_warning_text=MANUAL_SOS_CONFIRMATION_WARNING_TEXT,
                warning_text=MANUAL_SOS_CONFIRMATION_WARNING_TEXT,
                confirm_action_label=MANUAL_SOS_CONFIRM_ACTION_LABEL,
                cancel_action_label=MANUAL_SOS_CANCEL_ACTION_LABEL,
                daily_message_limit=quota_status.daily_message_limit,
                daily_messages_used=quota_status.daily_messages_used,
                daily_messages_remaining=quota_status.daily_messages_remaining,
                quota_local_date=quota_status.quota_local_date,
                quota_timezone=quota_status.quota_timezone,
                quota_resets_at_utc=quota_status.quota_resets_at_utc,
                created_at=now_iso,
                quota_status=quota_status,
            )

    def _update_emergency_episode_on_turn(
        self,
        *,
        cycle_id: str,
        episode_id: str,
        sprint_id: Optional[str],
        week_number: int,
        user_text: Optional[str],
        clean_reply: str,
        event_type: Optional[str],
        emergency_triggered: bool,
        parsed_clinical_entry: Optional[AthenaClinicalLogEntry],
        clinical_log_report_id: Optional[str],
        turn_now_iso: str,
        model_id: str,
        patient_requested_exit: bool = False,
        danger_signs_persist: bool = False,
        test_only_closure: bool = False,
        non_emergency_abuse_closure: bool = False,
        commit: bool = False,
    ) -> Optional[Mode2EpisodeRecord]:
        """
        Updates the active `Mode2EpisodeRecord` during a turn inside `chat_{cycle_id}_emg_{episode_id}`.
        Never auto-closes a `conversational_emergency` episode on a single normal reply.
        Closes if:
        - `test_only_closure` is True (`closure_reason="test_only_user_confirmed"`, `medical_resolution_status="not_medically_assessed_test"`), OR
        - `non_emergency_abuse_closure` is True (`closure_reason="non_emergency_use_of_manual_sos"`, `medical_resolution_status="not_medically_assessed_test"`), OR
        - `patient_requested_exit` is True (`medical_resolution_status="patient_exited_unresolved"`).
        """
        ep = self._get_mode2_episode_record(cycle_id, episode_id)
        if ep is None:
            return None
        eff_week = max(1, int(week_number or ep.calendar_week or 1))
        if eff_week not in ep.touched_weeks:
            ep.touched_weeks = sorted(list(set(ep.touched_weeks) | {eff_week}))
        if clinical_log_report_id:
            if not ep.clinical_log_report_id:
                ep.clinical_log_report_id = clinical_log_report_id
            if clinical_log_report_id not in ep.clinical_log_report_ids:
                ep.clinical_log_report_ids.append(clinical_log_report_id)

        symptoms_list = (
            list(parsed_clinical_entry.symptoms_mentioned or [])
            if (parsed_clinical_entry is not None and not test_only_closure and not non_emergency_abuse_closure)
            else []
        )
        symptoms_str = ", ".join(str(s) for s in symptoms_list if str(s).strip()) or None
        if user_text and user_text.strip():
            if not any(
                s.text == user_text.strip() and s.timestamp_utc == turn_now_iso
                for s in ep.user_statements
            ):
                ep.user_statements.append(
                    Mode2UserStatement(
                        timestamp_utc=turn_now_iso,
                        text=user_text.strip(),
                        symptoms=symptoms_str,
                    )
                )

        ep.athena_events.append(
            Mode2AthenaEvent(
                timestamp_utc=turn_now_iso,
                event_type=str(event_type or "emergency_chat_turn"),
                prompt_summary=(user_text or str(event_type or "emergency_chat_turn"))[:280],
                athena_reply=clean_reply[:500],
                emergency_trigger=bool(emergency_triggered),
            )
        )

        emg_chat_id = (
            ep.emergency_chat_id
            or self.weekly_service.build_emergency_chat_id(cycle_id, ep.episode_id)
        )
        ep.emergency_chat_id = emg_chat_id

        if test_only_closure:
            ep.status = Mode2EpisodeStatus.CLOSED
            ep.closed_at_utc = turn_now_iso
            ep.closure_initiator = "patient"
            ep.closure_reason = "test_only_user_confirmed"
            ep.medical_resolution_status = "not_medically_assessed_test"
            ep.danger_signs_at_closure = False
            ep.closure_warning_issued = MANUAL_SOS_TEST_ONLY_SERIOUS_WARNING_EN

            self.weekly_service.ensure_emergency_chat_thread(
                cycle_id=cycle_id,
                episode_id=ep.episode_id,
                patient_id=ep.patient_id,
                week_number=int(ep.calendar_week or eff_week),
                title=f"Emergency ({ep.episode_id})",
                created_at_utc=ep.started_at_utc,
                archive=True,
                archived_at_utc=turn_now_iso,
                commit=commit,
            )
        elif non_emergency_abuse_closure:
            ep.status = Mode2EpisodeStatus.CLOSED
            ep.closed_at_utc = turn_now_iso
            ep.closure_initiator = "clinical_protocol"
            ep.closure_reason = "non_emergency_use_of_manual_sos"
            ep.medical_resolution_status = "not_medically_assessed_test"
            ep.danger_signs_at_closure = False
            ep.closure_warning_issued = MANUAL_SOS_NON_EMERGENCY_ABUSE_WARNING_EN

            self.weekly_service.ensure_emergency_chat_thread(
                cycle_id=cycle_id,
                episode_id=ep.episode_id,
                patient_id=ep.patient_id,
                week_number=int(ep.calendar_week or eff_week),
                title=f"Emergency ({ep.episode_id})",
                created_at_utc=ep.started_at_utc,
                archive=True,
                archived_at_utc=turn_now_iso,
                commit=commit,
            )
        elif patient_requested_exit:
            ep.status = Mode2EpisodeStatus.CLOSED
            ep.closed_at_utc = turn_now_iso
            ep.closure_initiator = "patient"
            ep.closure_reason = "patient_requested_exit_from_emergency_chat"
            ep.medical_resolution_status = "patient_exited_unresolved"
            ep.danger_signs_at_closure = bool(danger_signs_persist)
            ep.closure_warning_issued = (
                PATIENT_EXIT_EMERGENCY_SAFETY_WARNING if danger_signs_persist else None
            )

            self.weekly_service.ensure_emergency_chat_thread(
                cycle_id=cycle_id,
                episode_id=ep.episode_id,
                patient_id=ep.patient_id,
                week_number=int(ep.calendar_week or eff_week),
                title=f"Emergency ({ep.episode_id})",
                created_at_utc=ep.started_at_utc,
                archive=True,
                archived_at_utc=turn_now_iso,
                commit=commit,
            )
        else:
            self.weekly_service.ensure_emergency_chat_thread(
                cycle_id=cycle_id,
                episode_id=ep.episode_id,
                patient_id=ep.patient_id,
                week_number=int(ep.calendar_week or eff_week),
                title=f"Emergency ({ep.episode_id})",
                created_at_utc=ep.started_at_utc,
                archive=False,
                commit=commit,
            )

        self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            model=model_id,
            report_type="athena_mode2_episode",
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=ep.model_dump(mode="json"),
            commit=commit,
        )
        return ep

    def close_emergency_episode(
        self,
        *,
        patient_id: str,
        request: AthenaEmergencyEpisodeCloseRequest,
        cycle_id: Optional[str] = None,
    ) -> AthenaEmergencyEpisodeCloseResponse:
        """
        C5.4-C3-B Section 8: Explicit server closure of an emergency episode (`conversational_emergency`
        or `biometric_mode2`).
        - Verifies patient ownership of the cycle and episode.
        - Distinguishes patient-initiated UI exit (`medical_resolution_status="patient_exited_unresolved"`)
          from clinical stabilization under observation.
        - Persists a closing curator message in `chat_{cycle_id}_emg_{episode_id}` (with an explicit
          safety warning if danger signs remain or if patient exited early).
        - Transitions `chat_{cycle_id}_emg_{episode_id}` to `ARCHIVED_READ_ONLY`.
        """
        clean_patient_id = patient_id.strip()
        if cycle_id is not None and cycle_id.strip():
            clean_cycle_id = cycle_id.strip()
            cycle = self.cycle_repo.get(clean_cycle_id)
            if cycle is None or cycle.patient_id != clean_patient_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Medical cycle '{clean_cycle_id}' not found for active patient.",
                )
        else:
            cycle, _ = self.cycle_repo.get_or_create_active_for_patient(clean_patient_id)
        resolved_cycle_id = cycle.cycle_id

        req_ep_id = request.episode_id.strip() if (request.episode_id and request.episode_id.strip()) else None
        req_chat_id = request.chat_id.strip() if (request.chat_id and request.chat_id.strip()) else None
        if req_chat_id:
            m_emg = re.match(r"^chat_(.+)_emg_(.+)$", req_chat_id)
            if m_emg:
                chat_cycle_id, chat_ep_id = m_emg.group(1), m_emg.group(2)
                if chat_cycle_id != resolved_cycle_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=f"Access denied: emergency chat '{req_chat_id}' belongs to another clinical cycle.",
                    )
                if req_ep_id is None:
                    req_ep_id = chat_ep_id

        ep = self._get_mode2_episode_record(resolved_cycle_id, req_ep_id)
        if ep is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Emergency episode '{req_ep_id or 'active'}' not found in cycle '{resolved_cycle_id}'.",
            )
        if ep.patient_id and ep.patient_id != clean_patient_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied: emergency episode belongs to another patient.",
            )

        now_dt = self._now_utc()
        now_iso = now_dt.isoformat()
        emg_chat_id = (
            ep.emergency_chat_id
            or self.weekly_service.build_emergency_chat_id(resolved_cycle_id, ep.episode_id)
        )
        raw_initiator = str(request.closure_initiator or "patient").strip()
        if raw_initiator not in ("patient", "system_biometric", "clinical_protocol", "manual"):
            eff_initiator: Any = "clinical_protocol" if raw_initiator == "system" else "patient"
        else:
            eff_initiator = raw_initiator
        eff_reason = str(request.closure_reason or "patient_initiated_exit").strip()
        raw_danger = (
            request.danger_signs_at_closure
            if request.danger_signs_at_closure is not None
            else request.danger_signs_persist
        )
        danger_signs = (
            bool(raw_danger)
            if raw_danger is not None
            else self._episode_has_red_flags(ep)
        )
        if eff_initiator == "patient":
            eff_resolution: Any = "patient_exited_unresolved"
        else:
            raw_res = str(
                request.medical_resolution_status or "symptom_stabilized_under_observation"
            ).strip()
            eff_resolution = (
                raw_res
                if raw_res
                in (
                    "unresolved_active",
                    "patient_exited_unresolved",
                    "biometric_normalized_not_cured",
                    "symptom_stabilized_under_observation",
                    "uncertain_requires_followup",
                )
                else "symptom_stabilized_under_observation"
            )

        warning_issued = bool(danger_signs or eff_initiator == "patient")
        if warning_issued:
            closing_reply = (
                f"{PATIENT_EXIT_EMERGENCY_SAFETY_WARNING} "
                "Экстренный чат переведён в архив (только для чтения). Вы можете продолжить общение в актуальном недельном чате."
            )
        else:
            closing_reply = (
                "Экстренный эпизод завершён и переведён в архив (только для чтения). "
                "Пожалуйста, продолжайте наблюдать за самочувствием; при возвращении тревожных симптомов немедленно обратитесь к врачу или в экстренную службу."
            )

        if ep.status != Mode2EpisodeStatus.CLOSED:
            active_sprint_id = self.weekly_service.resolve_active_sprint_id(
                resolved_cycle_id, as_of=now_dt, commit=False
            )
            close_model_id = resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                GeminiClinicalTask.ATHENA_MODE2_ALERT,
            )
            if request.patient_message and request.patient_message.strip():
                clean_p_msg = self._sanitize_patient_message_input(request.patient_message)
                self.weekly_service.save_athena_chat_message(
                    cycle_id=resolved_cycle_id,
                    sender="user",
                    text=clean_p_msg,
                    sprint_id=active_sprint_id,
                    timestamp=now_iso,
                    model_id=close_model_id,
                    chat_id=emg_chat_id,
                    chat_type="emergency",
                    week_number=int(ep.calendar_week or 1),
                    calendar_day=int(ep.calendar_day or 1),
                    episode_id=ep.episode_id,
                    event_type="emergency_exit",
                    commit=False,
                )
                ep.user_statements.append(
                    Mode2UserStatement(
                        timestamp_utc=now_iso,
                        text=clean_p_msg,
                        symptoms=None,
                    )
                )

            self.weekly_service.save_athena_chat_message(
                cycle_id=resolved_cycle_id,
                sender="curator",
                text=closing_reply,
                sprint_id=active_sprint_id,
                timestamp=now_iso,
                model_id=close_model_id,
                chat_id=emg_chat_id,
                chat_type="emergency",
                week_number=int(ep.calendar_week or 1),
                calendar_day=int(ep.calendar_day or 1),
                episode_id=ep.episode_id,
                event_type="emergency_exit",
                commit=False,
            )

            ep.status = Mode2EpisodeStatus.CLOSED
            ep.closed_at_utc = now_iso
            ep.closure_initiator = eff_initiator
            ep.closure_reason = eff_reason
            ep.medical_resolution_status = eff_resolution
            ep.danger_signs_at_closure = danger_signs
            ep.closure_warning_issued = (
                PATIENT_EXIT_EMERGENCY_SAFETY_WARNING if warning_issued else None
            )
            ep.athena_events.append(
                Mode2AthenaEvent(
                    timestamp_utc=now_iso,
                    event_type="emergency_episode_closed",
                    prompt_summary=eff_reason[:280],
                    athena_reply=closing_reply[:500],
                    emergency_trigger=bool(danger_signs),
                )
            )

            self.report_repo.create_next_version(
                cycle_id=resolved_cycle_id,
                sprint_id=active_sprint_id,
                model=close_model_id,
                report_type="athena_mode2_episode",
                privacy_level=PrivacyLevel.SERVER_ONLY,
                content=ep.model_dump(mode="json"),
                commit=False,
            )

        self.weekly_service.ensure_emergency_chat_thread(
            cycle_id=resolved_cycle_id,
            episode_id=ep.episode_id,
            patient_id=clean_patient_id,
            week_number=int(ep.calendar_week or 1),
            title=f"Emergency ({ep.episode_id})",
            created_at_utc=ep.started_at_utc,
            archive=True,
            archived_at_utc=ep.closed_at_utc or now_iso,
            commit=True,
        )

        rollover_state = self.weekly_service.get_weekly_rollover_state(
            resolved_cycle_id, as_of=now_dt
        )
        warn_msg = PATIENT_EXIT_EMERGENCY_SAFETY_WARNING if warning_issued else None
        return AthenaEmergencyEpisodeCloseResponse(
            cycle_id=resolved_cycle_id,
            episode_id=ep.episode_id,
            chat_id=emg_chat_id,
            emergency_chat_id=emg_chat_id,
            episode_status="closed",
            thread_status=AthenaChatThreadStatus.ARCHIVED_READ_ONLY.value,
            trigger_kind=ep.trigger_kind,
            closure_reason=ep.closure_reason or eff_reason,
            closure_initiator=ep.closure_initiator or eff_initiator,
            medical_resolution_status=ep.medical_resolution_status or eff_resolution,
            danger_signs_at_closure=bool(
                ep.danger_signs_at_closure
                if ep.danger_signs_at_closure is not None
                else danger_signs
            ),
            warning_message=warn_msg,
            closing_warning_message=warn_msg,
            reply=closing_reply,
            closed_at_utc=ep.closed_at_utc or now_iso,
            active_weekly_chat_id=rollover_state.get("active_weekly_chat_id"),
        )

    def evaluate_emergency_bypass_eligibility(
        self,
        *,
        cycle_id: str,
        request: AthenaChatRequest,
    ) -> Dict[str, Any]:
        """
        C5.4-C3-B Section 7 & C5.4-C3-C Section 5:
        Determines whether an incoming Athena request is an active emergency turn or a potential
        acute conversational emergency that MUST bypass regular weekly chat restrictions/quotas,
        while preventing ordinary non-emergency messages or forged event_types from abusing emergency bypass.
        """
        active_ep_id = self._get_active_mode2_episode_id(cycle_id)
        pre_emg, pre_notice = self._evaluate_pre_emergency(request)
        effective_ev = self._normalize_effective_event_type(request, active_ep_id, pre_emg)
        req_cid = request.chat_id.strip() if (request.chat_id and request.chat_id.strip()) else None
        persisted_threads = self.weekly_service._load_persisted_threads_map(cycle_id)
        is_verified_active_emergency_thread = bool(
            req_cid
            and req_cid in persisted_threads
            and persisted_threads[req_cid].chat_type == AthenaChatThreadType.EMERGENCY
            and persisted_threads[req_cid].status == AthenaChatThreadStatus.ACTIVE
        )
        is_biometric_event = effective_ev in ("vitals_alert", "mode2_update", "wearable_event")
        may_be_acute = pre_emg or self._may_contain_acute_clinical_symptom(request.message)
        bypass_allowed = bool(
            is_verified_active_emergency_thread
            or is_biometric_event
            or may_be_acute
            or (active_ep_id is not None and req_cid is None)
        )
        return {
            "emergency_bypass_allowed": bypass_allowed,
            "is_verified_active_emergency_thread": is_verified_active_emergency_thread,
            "is_biometric_event": is_biometric_event,
            "pre_emergency_detected": pre_emg,
            "pre_emergency_notice": pre_notice,
            "active_episode_id": active_ep_id,
            "effective_event_type": effective_ev,
        }

    def _resolve_server_chat_thread_for_turn(
        self,
        *,
        cycle_id: str,
        request: AthenaChatRequest,
        week_number: Optional[int],
        pre_emergency: bool = False,
        as_of: Optional[datetime] = None,
    ) -> Tuple[str, str, Optional[str], int]:
        """
        Resolves the authoritative server-created (chat_id, chat_type, episode_id, effective_week) for a turn:
        - Auto-reconciles any completed weekly wrap-up whose thread archival or next-thread creation was interrupted.
        - Client-supplied `request.chat_id` is NEVER trusted unless it matches an existing
          server-registered thread for `cycle_id`.
        - Rejects attempts to write into another clinical cycle's emergency or weekly thread with HTTP 403.
        - If the target thread (explicitly matched or server-default) has status ARCHIVED_READ_ONLY,
          raises `AthenaChatArchivedError` (HTTP 409) before any AI call or DB mutation (except when
          an acute pre-emergency is reported from a just-archived weekly chat view, which routes safely
          to the active weekly chat for emergency transition).
        - Emergency / Mode 2 turns are never blocked by a pending weekly rollover.
        - If a weekly transition (Step A -> B -> C) is currently in progress for a regular weekly turn,
          raises `AthenaChatRolloverPendingError` (HTTP 409) so messages are never routed to the wrong week.
        """
        eff_week = max(1, int(week_number or 1))
        self.weekly_service.reconcile_weekly_chat_rollover(cycle_id, commit=True)
        persisted_threads = self.weekly_service._load_persisted_threads_map(cycle_id)
        active_ep_id = self._get_active_mode2_episode_id(cycle_id)
        effective_ev = self._normalize_effective_event_type(request, active_ep_id, pre_emergency)
        is_emergency_turn = bool(
            active_ep_id is not None
            or effective_ev in ("vitals_alert", "mode2_update", "wearable_event", "emergency_exit")
            or pre_emergency
        )

        req_cid = request.chat_id.strip() if (request.chat_id and request.chat_id.strip()) else None
        req_ep_id = request.episode_id.strip() if (request.episode_id and request.episode_id.strip()) else None

        # Reject explicit cross-cycle emergency episode_id targeting another existing medical cycle
        if req_ep_id and self._get_mode2_episode_record(cycle_id, req_ep_id) is None:
            other_ep_reports = (
                self.db.query(ModelReport)
                .filter(
                    ModelReport.report_type == "athena_mode2_episode",
                    ModelReport.cycle_id != cycle_id,
                )
                .all()
            )
            for other_rep in other_ep_reports:
                other_content = other_rep.content
                if isinstance(other_content, dict) and other_content.get("episode_id") == req_ep_id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=f"Access denied: emergency episode '{req_ep_id}' belongs to another clinical cycle.",
                    )

        # Reject explicit cross-cycle emergency or weekly chat_id targeting another existing medical cycle
        if req_cid:
            m_foreign = re.match(r"^chat_(.+?)(?:_emg_.+|_w\d+)$", req_cid)
            if m_foreign:
                target_cycle_prefix = m_foreign.group(1)
                if target_cycle_prefix != cycle_id and self.cycle_repo.get(target_cycle_prefix) is not None:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail=f"Access denied: chat thread '{req_cid}' belongs to another clinical cycle.",
                    )

        if req_cid and req_cid in persisted_threads:
            matched_thread = persisted_threads[req_cid]
            if matched_thread.chat_type == AthenaChatThreadType.EMERGENCY:
                ep_rec = (
                    self._get_mode2_episode_record(cycle_id, matched_thread.episode_id)
                    if matched_thread.episode_id
                    else None
                )
                if (
                    matched_thread.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY
                    or (ep_rec is not None and ep_rec.status == Mode2EpisodeStatus.CLOSED)
                ):
                    raise AthenaChatArchivedError(
                        f"Athena emergency chat thread '{req_cid}' is closed/archived (read-only) and cannot accept new messages.",
                        cycle_id=cycle_id,
                        chat_id=req_cid,
                    )
                return (
                    matched_thread.chat_id,
                    matched_thread.chat_type.value,
                    matched_thread.episode_id or active_ep_id,
                    int(matched_thread.week_number or eff_week),
                )

            if matched_thread.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY:
                if not pre_emergency:
                    raise AthenaChatArchivedError(
                        f"Athena chat thread '{req_cid}' is archived (read-only) and cannot accept new messages.",
                        cycle_id=cycle_id,
                        chat_id=req_cid,
                    )
                # Acute emergency reported while patient still had just-archived weekly chat open:
                # fall through to resolve the current active weekly chat (or next week) so emergency care is never blocked.
            else:
                if not is_emergency_turn and request.event_type != "initial_greeting":
                    rollover_state = self.weekly_service.get_weekly_rollover_state(cycle_id, as_of=as_of)
                    if rollover_state.get("weekly_rollover_pending"):
                        raise AthenaChatRolloverPendingError(
                            f"Weekly transition from Week {rollover_state.get('rollover_from_week')} "
                            f"to Week {rollover_state.get('rollover_to_week')} is currently in progress "
                            f"({rollover_state.get('weekly_rollover_status')}). Please retry shortly.",
                            cycle_id=cycle_id,
                            weekly_rollover_status=str(rollover_state.get("weekly_rollover_status") or "weekly_consilium_in_progress"),
                            rollover_from_week=rollover_state.get("rollover_from_week"),
                            rollover_to_week=rollover_state.get("rollover_to_week"),
                        )
                return (
                    matched_thread.chat_id,
                    matched_thread.chat_type.value,
                    matched_thread.episode_id or active_ep_id,
                    int(matched_thread.week_number or eff_week),
                )

        # Check if req_cid explicitly targets a closed emergency episode not in persisted_threads
        if req_cid:
            m_emg_same = re.match(rf"^chat_{re.escape(cycle_id)}_emg_(.+)$", req_cid)
            if m_emg_same:
                target_ep_id = m_emg_same.group(1)
                ep_rec = self._get_mode2_episode_record(cycle_id, target_ep_id)
                if ep_rec is not None and ep_rec.status == Mode2EpisodeStatus.CLOSED:
                    raise AthenaChatArchivedError(
                        f"Athena emergency chat thread '{req_cid}' is closed/archived (read-only) and cannot accept new messages.",
                        cycle_id=cycle_id,
                        chat_id=req_cid,
                    )

        # Check if req_cid explicitly targets a canonical weekly thread chat_{cycle_id}_w{k} not in persisted_threads
        if req_cid:
            m_wk_req = re.match(rf"^chat_{re.escape(cycle_id)}_w(\d+)$", req_cid)
            if m_wk_req:
                req_wk = int(m_wk_req.group(1))
                if self.weekly_service.has_weekly_wrapup_message(cycle_id, req_wk) and not pre_emergency:
                    raise AthenaChatArchivedError(
                        f"Athena chat thread '{req_cid}' is archived (read-only) and cannot accept new messages.",
                        cycle_id=cycle_id,
                        chat_id=req_cid,
                    )
                if not is_emergency_turn and request.event_type != "initial_greeting":
                    rollover_state = self.weekly_service.get_weekly_rollover_state(cycle_id, as_of=as_of)
                    if rollover_state.get("weekly_rollover_pending"):
                        raise AthenaChatRolloverPendingError(
                            f"Weekly transition from Week {rollover_state.get('rollover_from_week')} "
                            f"to Week {rollover_state.get('rollover_to_week')} is currently in progress "
                            f"({rollover_state.get('weekly_rollover_status')}). Please retry shortly.",
                            cycle_id=cycle_id,
                            weekly_rollover_status=str(rollover_state.get("weekly_rollover_status") or "weekly_consilium_in_progress"),
                            rollover_from_week=rollover_state.get("rollover_from_week"),
                            rollover_to_week=rollover_state.get("rollover_to_week"),
                        )
                    active_wk = int(rollover_state.get("active_weekly_week_number") or eff_week)
                    if req_wk != active_wk:
                        raise AthenaChatRolloverPendingError(
                            f"Cannot route message to Week {req_wk} chat '{req_cid}' while active weekly chat is Week {active_wk}.",
                            cycle_id=cycle_id,
                            weekly_rollover_status="wrong_target_week",
                            rollover_from_week=active_wk,
                            rollover_to_week=req_wk,
                        )

        if (
            active_ep_id or effective_ev in ("vitals_alert", "mode2_update", "wearable_event", "emergency_exit")
        ) and not req_cid:
            if active_ep_id:
                resolved_cid = self.weekly_service.build_emergency_chat_id(cycle_id, active_ep_id)
                resolved_ctype = "emergency"
                default_thread = persisted_threads.get(resolved_cid)
                if default_thread is not None and default_thread.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY:
                    raise AthenaChatArchivedError(
                        f"Athena chat thread '{resolved_cid}' is archived (read-only) and cannot accept new messages.",
                        cycle_id=cycle_id,
                        chat_id=resolved_cid,
                    )
                return resolved_cid, resolved_ctype, active_ep_id, eff_week

        if not is_emergency_turn and effective_ev != "initial_greeting":
            rollover_state = self.weekly_service.get_weekly_rollover_state(cycle_id, as_of=as_of)
            if rollover_state.get("weekly_rollover_pending"):
                raise AthenaChatRolloverPendingError(
                    f"Weekly transition from Week {rollover_state.get('rollover_from_week')} "
                    f"to Week {rollover_state.get('rollover_to_week')} is currently in progress "
                    f"({rollover_state.get('weekly_rollover_status')}). Please retry shortly.",
                    cycle_id=cycle_id,
                    weekly_rollover_status=str(rollover_state.get("weekly_rollover_status") or "weekly_consilium_in_progress"),
                    rollover_from_week=rollover_state.get("rollover_from_week"),
                    rollover_to_week=rollover_state.get("rollover_to_week"),
                )

        candidate_cid = self.weekly_service.build_weekly_chat_id(cycle_id, eff_week)
        cand_thread = persisted_threads.get(candidate_cid)
        persisted_weekly = sorted(
            [t for t in persisted_threads.values() if t.chat_type == AthenaChatThreadType.WEEKLY],
            key=lambda t: int(t.week_number or 1),
        )
        if cand_thread is not None:
            if cand_thread.status == AthenaChatThreadStatus.ARCHIVED_READ_ONLY:
                active_after = [
                    t
                    for t in persisted_weekly
                    if t.status == AthenaChatThreadStatus.ACTIVE and int(t.week_number or 1) > eff_week
                ]
                if active_after:
                    chosen = active_after[0]
                    return chosen.chat_id, "weekly", active_ep_id, int(chosen.week_number or eff_week)
                if is_emergency_turn:
                    next_wk = int(persisted_weekly[-1].week_number or eff_week) + 1
                    next_cid = self.weekly_service.build_weekly_chat_id(cycle_id, next_wk)
                    return next_cid, "weekly", active_ep_id, next_wk
                raise AthenaChatArchivedError(
                    f"Athena chat thread '{candidate_cid}' is archived (read-only) and cannot accept new messages.",
                    cycle_id=cycle_id,
                    chat_id=candidate_cid,
                )
            return cand_thread.chat_id, "weekly", active_ep_id, int(cand_thread.week_number or eff_week)

        if persisted_weekly:
            active_wk_list = [
                t for t in persisted_weekly if t.status == AthenaChatThreadStatus.ACTIVE
            ]
            if active_wk_list:
                chosen = active_wk_list[-1]
                return chosen.chat_id, "weekly", active_ep_id, int(chosen.week_number or eff_week)
            if is_emergency_turn:
                next_wk = int(persisted_weekly[-1].week_number or eff_week) + 1
                next_cid = self.weekly_service.build_weekly_chat_id(cycle_id, next_wk)
                return next_cid, "weekly", active_ep_id, next_wk
            raise AthenaChatRolloverPendingError(
                f"Weekly chat rollover for cycle '{cycle_id}' is awaiting next weekly chat creation.",
                cycle_id=cycle_id,
                weekly_rollover_status="awaiting_next_thread_creation",
                rollover_from_week=int(persisted_weekly[-1].week_number or 1),
                rollover_to_week=int(persisted_weekly[-1].week_number or 1) + 1,
            )

        return candidate_cid, "weekly", active_ep_id, eff_week

    def _resolve_athena_turn_clinical_task(
        self,
        request: AthenaChatRequest,
        cycle_id: str,
        resolved_chat_type: Optional[str] = None,
        effective_event_type: Optional[str] = None,
    ) -> GeminiClinicalTask:
        """
        Determines the authoritative GeminiClinicalTask for an Athena turn strictly from
        trusted server event context, verified server thread type, and verified server cycle state
        (never from untrusted client chat_id, episode_id, trigger_kind, or raw patient text tags):
        - Active Emergency Chat (`resolved_chat_type == "emergency"`) or biometric Mode 2 event
          ALWAYS uses `GeminiClinicalTask.ATHENA_MODE2_ALERT` (`gemini-4-hydrogen`, `thinkingLevel=HIGH`).
        - Initial greeting / daily planned question opening ALWAYS uses `GeminiClinicalTask.ATHENA_GREETING` (LOW).
        - Regular weekly chat (`resolved_chat_type == "weekly"`) ALWAYS uses `GeminiClinicalTask.ATHENA_CHAT_TURN` (MEDIUM).
        """
        ev = effective_event_type or request.event_type
        if resolved_chat_type == "emergency":
            return GeminiClinicalTask.ATHENA_MODE2_ALERT
        if ev in ("vitals_alert", "mode2_update", "wearable_event", "emergency_exit"):
            return GeminiClinicalTask.ATHENA_MODE2_ALERT
        if ev in ("initial_greeting", "first_planned_question", "daily_pulse"):
            return GeminiClinicalTask.ATHENA_GREETING
        if resolved_chat_type == "weekly":
            return GeminiClinicalTask.ATHENA_CHAT_TURN
        if self._is_mode2_active_for_cycle(cycle_id):
            return GeminiClinicalTask.ATHENA_MODE2_ALERT
        return GeminiClinicalTask.ATHENA_CHAT_TURN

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

    def _record_mode2_user_statement_sync(self, cycle_id: str, text: str, as_of: Optional[datetime] = None) -> None:
        """Records user statement verbatim into active Mode 2 episode."""
        try:
            from app.services.mode2_vitals_service import Mode2VitalsMonitoringService
            service = Mode2VitalsMonitoringService(db=self.db, gateway=self.gateway, now_provider=self.now_provider)
            service.record_user_statement_sync(cycle_id=cycle_id, user_text=text, as_of=as_of)
        except Exception:
            pass

    def get_latest_routine_question_record(self, cycle_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves the latest version of the routine question record for the cycle."""
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
        )
        if not reports:
            return None
        return reports[0].content or {}

    def get_active_routine_question(self, cycle_id: str) -> Optional[Dict[str, Any]]:
        """
        Returns the active routine question dict if there is currently an unanswered
        routine question awaiting patient response; otherwise None.
        """
        rec = self.get_latest_routine_question_record(cycle_id)
        if rec and rec.get("status") == "unanswered":
            return rec
        return None

    def has_unanswered_routine_question(self, cycle_id: str) -> bool:
        """Returns True if there is an outstanding unanswered routine question for cycle_id."""
        return self.get_active_routine_question(cycle_id) is not None

    async def handle_turn(
        self,
        *,
        patient_id: str,
        request: AthenaChatRequest,
        cycle_id: Optional[str] = None,
        user_display_text: Optional[str] = None,
    ) -> AthenaChatResponse:
        clean_patient_id = patient_id.strip()
        initial_lock_key = (
            cycle_id.strip()
            if (cycle_id is not None and cycle_id.strip())
            else f"patient_turn_{clean_patient_id}"
        )

        async def _execute_shielded_turn() -> AthenaChatResponse:
            async with self._get_cycle_lock(initial_lock_key):
                # 1. Resolve patient's active medical cycle atomically
                if cycle_id is not None and cycle_id.strip():
                    clean_cycle_id = cycle_id.strip()
                    cycle = self.cycle_repo.get(clean_cycle_id)
                    if cycle is None or cycle.patient_id != clean_patient_id:
                        raise HTTPException(
                            status_code=status.HTTP_404_NOT_FOUND,
                            detail=f"Medical cycle '{clean_cycle_id}' not found for active patient.",
                        )
                else:
                    cycle, _ = self.cycle_repo.get_or_create_active_for_patient(clean_patient_id)
                resolved_cycle_id = cycle.cycle_id

                if resolved_cycle_id != initial_lock_key:
                    async with self._get_cycle_lock(resolved_cycle_id):
                        return await self._handle_turn_for_resolved_cycle(
                            clean_patient_id=clean_patient_id,
                            resolved_cycle_id=resolved_cycle_id,
                            request=request,
                            user_display_text=user_display_text,
                        )
                return await self._handle_turn_for_resolved_cycle(
                    clean_patient_id=clean_patient_id,
                    resolved_cycle_id=resolved_cycle_id,
                    request=request,
                    user_display_text=user_display_text,
                )

        task = asyncio.create_task(_execute_shielded_turn())
        return await asyncio.shield(task)

    async def _handle_turn_for_resolved_cycle(
        self,
        *,
        clean_patient_id: str,
        resolved_cycle_id: str,
        request: AthenaChatRequest,
        user_display_text: Optional[str] = None,
    ) -> AthenaChatResponse:
        # 2. Fast-path Idempotency Check before acquiring cross-process SQLite lease
        clean_idem: Optional[str] = (
            request.idempotency_key.strip()
            if (request.idempotency_key and request.idempotency_key.strip())
            else None
        )
        fast_replay = self._check_existing_completed_turn_fresh(
            cycle_id=resolved_cycle_id,
            idempotency_key=clean_idem,
            event_type=request.event_type,
        )
        if fast_replay is not None:
            return fast_replay

        payload_hash = self._compute_turn_payload_hash(request)
        lease_owner_id, waited_replay = await self._acquire_cross_process_lease_with_wait(
            cycle_id=resolved_cycle_id,
            patient_id=clean_patient_id,
            operation="handle_turn",
            idempotency_key=clean_idem,
            payload_hash=payload_hash,
            event_type=request.event_type,
        )
        if waited_replay is not None:
            return waited_replay
        assert lease_owner_id is not None

        try:
            post_lease_replay = self._check_existing_completed_turn_fresh(
                cycle_id=resolved_cycle_id,
                idempotency_key=clean_idem,
                event_type=request.event_type,
            )
            if post_lease_replay is not None:
                return post_lease_replay

            turn_dt = self.weekly_service._now_utc()
            turn_now_iso = turn_dt.isoformat()

            # Handle routine question reminder (Zero Gemini API calls, non-spam bounded)
            if request.event_type in ("routine_reminder", "reminder"):
                active_q = self.get_active_routine_question(resolved_cycle_id)
                if active_q is None:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="No unanswered routine question pending reminder.",
                    )
                reminders_cnt = int(active_q.get("reminders_count", 0))
                max_reminders = int(active_q.get("max_reminders", DEFAULT_MAX_ROUTINE_REMINDERS))
                if reminders_cnt >= max_reminders:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Maximum routine question reminders ({max_reminders}) already reached.",
                    )
                if self.reminder_cooldown_seconds > 0 and active_q.get("last_reminded_at_utc"):
                    try:
                        last_dt = datetime.fromisoformat(str(active_q["last_reminded_at_utc"]))
                        if (turn_dt - last_dt).total_seconds() < self.reminder_cooldown_seconds:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="Routine reminder cooldown in effect. Please try again later.",
                            )
                    except (ValueError, TypeError):
                        pass

                q_text = str(active_q.get("question_text", "")).strip()
                preview = q_text
                if len(preview) > 120:
                    preview = preview[:117] + "..."
                reminder_reply = (
                    f"Напоминание от Афины: когда у вас появится свободная минута, пожалуйста, ответьте на предыдущий вопрос"
                    + (f": «{preview}»" if preview else "")
                    + ". Это важно для непрерывного медицинского сопровождения и корректировки программы."
                )

                message_id = f"msg_{uuid.uuid4().hex[:16]}"
                max_persist_retries = 8
                new_reminders_count = reminders_cnt + 1

                for persist_attempt in range(max_persist_retries + 1):
                    if persist_attempt > 0:
                        self.db.rollback()
                        self.db.expire_all()
                        time.sleep(0.015 * persist_attempt)
                        bind = self.db.get_bind()
                        if bind is not None and bind.dialect.name == "sqlite":
                            self.db.execute(sql_text("BEGIN IMMEDIATE"))
                    elif not self.db.new and not self.db.dirty and not self.db.deleted:
                        self.db.expire_all()

                    try:
                        self._verify_cross_process_lease_owned(resolved_cycle_id, lease_owner_id)

                        if clean_idem:
                            existing_turn = self._find_idempotent_turn(resolved_cycle_id, clean_idem)
                            if existing_turn is not None:
                                self.db.rollback()
                                return existing_turn

                        active_sprint_id = self.weekly_service.resolve_active_sprint_id(
                            resolved_cycle_id,
                            as_of=turn_dt,
                            commit=False,
                        )

                        # Re-verify latest active routine question inside transaction attempt
                        curr_active_q = self.get_active_routine_question(resolved_cycle_id)
                        if curr_active_q is None:
                            self.db.rollback()
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail="No unanswered routine question pending reminder.",
                            )
                        curr_cnt = int(curr_active_q.get("reminders_count", 0))
                        if curr_cnt >= max_reminders:
                            self.db.rollback()
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=f"Maximum routine question reminders ({max_reminders}) already reached.",
                            )

                        new_reminders_count = curr_cnt + 1
                        updated_q = dict(curr_active_q)
                        updated_q["reminders_count"] = new_reminders_count
                        updated_q["last_reminded_at_utc"] = turn_now_iso
                        reminder_model_id = resolve_gateway_report_model(
                            self.gateway,
                            GeminiModelRole.FLASH,
                            GeminiClinicalTask.ATHENA_CHAT_TURN,
                        )

                        self.report_repo.create_next_version(
                            cycle_id=resolved_cycle_id,
                            sprint_id=active_sprint_id,
                            model=reminder_model_id,
                            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                            privacy_level=PrivacyLevel.SERVER_ONLY,
                            content=updated_q,
                            commit=False,
                        )

                        self.weekly_service.save_athena_chat_message(
                            cycle_id=resolved_cycle_id,
                            sender="curator",
                            text=reminder_reply,
                            sprint_id=active_sprint_id,
                            timestamp=turn_now_iso,
                            message_id=message_id,
                            model_id=reminder_model_id,
                            commit=False,
                        )

                        base_turn_ver = self.report_repo.get_latest_version_number(
                            cycle_id=resolved_cycle_id,
                            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                            privacy_level=PrivacyLevel.SERVER_ONLY,
                        )

                        if clean_idem:
                            self._save_idempotency_turn(
                                cycle_id=resolved_cycle_id,
                                sprint_id=active_sprint_id,
                                idempotency_key=clean_idem,
                                message_id=message_id,
                                reply=reminder_reply,
                                emergency_trigger=False,
                                emergency_notice=None,
                                created_at=turn_now_iso,
                                sprint_day=curr_active_q.get("sprint_day"),
                                sprint_number=curr_active_q.get("sprint_number"),
                                event_type=request.event_type,
                                question_id=curr_active_q.get("question_id"),
                                routine_question_status="unanswered",
                                reminders_count=new_reminders_count,
                                expected_version=base_turn_ver + 1,
                                model_id=reminder_model_id,
                                commit=False,
                            )

                        self._verify_and_delete_cross_process_lease_uncommitted(
                            resolved_cycle_id, lease_owner_id
                        )
                        self.db.commit()
                        break
                    except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                        self.db.rollback()
                        if persist_attempt < max_persist_retries:
                            continue
                        raise ReportVersionConflictError(
                            f"Concurrent persistence conflict during Athena reminder for cycle '{resolved_cycle_id}': {exc}"
                        ) from exc
                    except BaseException:
                        self.db.rollback()
                        raise

                return AthenaChatResponse(
                    reply=reminder_reply,
                    emergency_trigger=False,
                    emergency_notice=None,
                    cycle_id=resolved_cycle_id,
                    sprint_day=active_q.get("sprint_day"),
                    sprint_number=active_q.get("sprint_number"),
                    message_id=message_id,
                    created_at=turn_now_iso,
                    question_id=active_q.get("question_id"),
                    routine_question_status="unanswered",
                    reminders_count=new_reminders_count,
                )

            # Enforce One Outstanding Routine Question:
            # Cannot trigger a new daily_pulse without a patient reply while previous routine question is unanswered
            if request.event_type == "daily_pulse":
                has_patient_reply = bool(request.message and request.message.strip())
                active_q = self.get_active_routine_question(resolved_cycle_id)
                if active_q is not None and active_q.get("status") == "unanswered":
                    if not has_patient_reply:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Cannot generate new routine question: outstanding routine question "
                                f"'{active_q.get('question_id')}' for sprint {active_q.get('sprint_number')} "
                                f"day {active_q.get('sprint_day')} is unanswered."
                            ),
                        )

            # Server-authoritative calendar schedule resolution & validation
            auth_week, auth_day, _ = self.weekly_service.get_authoritative_calendar_schedule(
                resolved_cycle_id, as_of=turn_dt
            )

            effective_sprint_number = request.sprint_number
            effective_sprint_day = request.sprint_day

            if request.event_type == "daily_pulse":
                if auth_week is not None and auth_day is not None:
                    if request.sprint_number is not None and request.sprint_number > auth_week:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Cannot execute Daily Pulse for sprint {request.sprint_number}: "
                                f"current authoritative calendar week is {auth_week}."
                            ),
                        )
                    if (
                        request.sprint_number is not None
                        and request.sprint_number == auth_week
                        and request.sprint_day is not None
                        and request.sprint_day > auth_day
                    ):
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Cannot execute Daily Pulse for day {request.sprint_day}: "
                                f"current authoritative calendar day is {auth_day}."
                            ),
                        )
                    if effective_sprint_number is None:
                        effective_sprint_number = auth_week
                    if effective_sprint_day is None:
                        effective_sprint_day = auth_day
                else:
                    if effective_sprint_number is None:
                        effective_sprint_number = 1
                    if effective_sprint_day is None:
                        effective_sprint_day = 1

                if not has_patient_reply:
                    existing_daily_session = self._find_existing_daily_session_turn(
                        cycle_id=resolved_cycle_id,
                        sprint_number=effective_sprint_number,
                        sprint_day=effective_sprint_day,
                        auth_week=auth_week,
                        auth_day=auth_day,
                        as_of=turn_dt,
                    )
                    if existing_daily_session is not None:
                        return existing_daily_session

                    self._enforce_server_daily_session_cooldown_if_active(
                        cycle_id=resolved_cycle_id,
                        as_of=turn_dt,
                    )
            else:
                if effective_sprint_number is None and auth_week is not None:
                    effective_sprint_number = auth_week
                if effective_sprint_day is None and auth_day is not None:
                    effective_sprint_day = auth_day

            # 3. Rule-based pre-emergency evaluation (vital signs thresholds & acute keywords)
            pre_emergency, pre_emergency_notice = self._evaluate_pre_emergency(request)

            # 3b. Resolve authoritative server chat thread & reject archived read-only threads before AI call
            resolved_chat_id, resolved_chat_type, active_episode_id, resolved_week_num = (
                self._resolve_server_chat_thread_for_turn(
                    cycle_id=resolved_cycle_id,
                    request=request,
                    week_number=effective_sprint_number or auth_week or 1,
                    pre_emergency=pre_emergency,
                    as_of=turn_dt,
                )
            )
            if resolved_chat_type == "weekly" and request.sprint_number is None:
                effective_sprint_number = resolved_week_num

            effective_event_type = self._normalize_effective_event_type(
                request, active_episode_id, pre_emergency
            )
            has_patient_reply = bool(request.message and request.message.strip())
            is_regular_weekly_patient_turn = bool(
                resolved_chat_type == "weekly"
                and has_patient_reply
                and effective_event_type in ("user_message", "routine_answer", "out_of_turn_message", "daily_pulse")
            )

            # 3c. C5.4-C3-C Pre-Gemini Quota Gate (5 regular messages per local calendar date in patient's IANA timezone).
            # Emergency detection ALWAYS takes priority over quota (Section 5), and an eligible pure substantive
            # first answer to the first planned question of the clinical day is free (Section 3).
            if is_regular_weekly_patient_turn:
                pre_quota_ledger, pre_quota_status = self._get_quota_snapshot_for_turn(
                    cycle_id=resolved_cycle_id,
                    patient_id=clean_patient_id,
                    as_of=turn_dt,
                )
                if pre_quota_status.quota_exceeded:
                    may_be_emergency = bool(
                        pre_emergency or self._may_contain_acute_clinical_symptom(request.message)
                    )
                    pre_active_q_check = self.get_active_routine_question(resolved_cycle_id)
                    pre_intent_check = self._split_and_classify_turn_intents(
                        raw_message=request.message,
                        effective_event_type=effective_event_type,
                        active_routine_q=pre_active_q_check,
                    )
                    is_pure_free_first_answer = bool(
                        self._is_question_eligible_for_free_first_answer(
                            active_routine_q=pre_active_q_check,
                            quota_ledger=pre_quota_ledger,
                        )
                        and pre_intent_check["answers_pending_question"]
                        and pre_intent_check["is_substantive_routine_answer"]
                        and not pre_intent_check["has_independent_question"]
                    )
                    if not may_be_emergency and not is_pure_free_first_answer:
                        exceeded_reply = self._build_quota_exceeded_message_en(
                            used=pre_quota_status.daily_messages_used,
                            limit=pre_quota_status.daily_message_limit,
                            local_date=pre_quota_status.quota_local_date,
                            timezone_name=pre_quota_status.quota_timezone,
                            resets_at_utc=pre_quota_status.quota_resets_at_utc,
                        )
                        rel_q_id = (
                            str(pre_active_q_check["question_id"])
                            if (pre_active_q_check and pre_active_q_check.get("question_id"))
                            else None
                        )
                        rel_g_id = (
                            str(pre_active_q_check["goal_id"])
                            if (pre_active_q_check and pre_active_q_check.get("goal_id"))
                            else None
                        )
                        return AthenaChatResponse(
                            reply=exceeded_reply,
                            emergency_trigger=False,
                            emergency_notice=None,
                            cycle_id=resolved_cycle_id,
                            sprint_day=effective_sprint_day,
                            sprint_number=effective_sprint_number,
                            message_id=f"msg_quota_exceeded_{uuid.uuid4().hex[:12]}",
                            user_message_id=None,
                            chat_id=resolved_chat_id,
                            chat_type=resolved_chat_type,
                            episode_id=active_episode_id,
                            emergency_transition_required=False,
                            clinical_task=None,
                            created_at=turn_now_iso,
                            question_id=rel_q_id,
                            routine_question_status=pre_active_q_check.get("status") if pre_active_q_check else None,
                            reminders_count=pre_active_q_check.get("reminders_count") if pre_active_q_check else None,
                            daily_message_limit=pre_quota_status.daily_message_limit,
                            daily_messages_used=pre_quota_status.daily_messages_used,
                            daily_messages_remaining=pre_quota_status.daily_messages_remaining,
                            quota_local_date=pre_quota_status.quota_local_date,
                            quota_timezone=pre_quota_status.quota_timezone,
                            quota_resets_at_utc=pre_quota_status.quota_resets_at_utc,
                            used=pre_quota_status.daily_messages_used,
                            limit=pre_quota_status.daily_message_limit,
                            remaining=pre_quota_status.daily_messages_remaining,
                            quota_date=pre_quota_status.quota_local_date,
                            timezone=pre_quota_status.quota_timezone,
                            resets_at_utc=pre_quota_status.quota_resets_at_utc,
                            quota_exceeded=True,
                            message_counted=False,
                            free_first_answer_applied=False,
                            message_intents=list(pre_intent_check["message_intents"]),
                            related_question_id=rel_q_id,
                            related_goal_id=rel_g_id,
                            quota_status=pre_quota_status,
                        )

            # 4. Strategy & System Instruction Resolution (strictly inside cycle lease so
            #    sequential dialogue turns observe the latest committed chat_history)
            system_prompt, chat_history, _ = self._resolve_strategy_context(
                resolved_cycle_id,
                as_of=turn_dt,
                resolved_chat_id=resolved_chat_id,
                resolved_chat_type=resolved_chat_type,
                active_episode_id=active_episode_id,
            )

            # 5. Formulate Prompt & Clean Record Text based on event_type and resolved_chat_type
            (
                prompt_text,
                user_record_text,
                selected_scenario_id,
            ) = self._build_turn_prompt_record_and_scenario(
                request,
                resolved_cycle_id,
                effective_sprint_day=effective_sprint_day,
                chat_history=chat_history,
                resolved_chat_type=resolved_chat_type,
                active_episode_id=active_episode_id,
                user_display_text=user_display_text,
            )

            # 6. Build Multi-Turn Conversation Contents for Gemini (with scenario-gated complete questionnaire in contents)
            questionnaire_context_block = self._build_questionnaire_context_block_for_scenario(
                cycle_id=resolved_cycle_id,
                patient_id=clean_patient_id,
                scenario_id=selected_scenario_id,
            )
            contents = self._build_gemini_contents(
                chat_history,
                prompt_text,
                questionnaire_context_block=questionnaire_context_block,
            )
            turn_clinical_task = self._resolve_athena_turn_clinical_task(
                request,
                resolved_cycle_id,
                resolved_chat_type=resolved_chat_type,
                effective_event_type=effective_event_type,
            )

            # 7. Execute AI Generation with Emergency Fail-Safe Fallback & Lease Heartbeat
            if turn_clinical_task == GeminiClinicalTask.ATHENA_MODE2_ALERT:
                turn_audit_stage = "athena_mode2_alert"
            elif turn_clinical_task == GeminiClinicalTask.ATHENA_GREETING:
                turn_audit_stage = "athena_greeting"
            elif effective_event_type == "routine_question":
                turn_audit_stage = "athena_routine_question"
            else:
                turn_audit_stage = "athena_chat"
            try:
                pre_audit_sprint_id = self.weekly_service.resolve_active_sprint_id(
                    resolved_cycle_id,
                    as_of=turn_dt,
                    commit=False,
                    create_if_missing=False,
                )
            except Exception:
                pre_audit_sprint_id = None
            with audit_scope(
                patient_id=clean_patient_id,
                cycle_id=resolved_cycle_id,
                sprint_id=pre_audit_sprint_id,
                thread_id=resolved_chat_id,
                episode_id=active_episode_id,
                stage=turn_audit_stage,
                prompt_builder=f"athena_chat_service.{turn_audit_stage}",
                audit_service=getattr(self.gateway, "audit_service", None),
            ) as turn_audit_ctx:
                raw_response, used_emergency_fallback = await self._execute_with_lease_renewal(
                    resolved_cycle_id,
                    lease_owner_id,
                    lambda: self._execute_generation_with_fallback(
                        contents=contents,
                        system_instruction=system_prompt,
                        pre_emergency=pre_emergency,
                        clinical_task=turn_clinical_task,
                    ),
                )
                turn_audit_call_id = (
                    turn_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
                )
            turn_model_id = resolve_gateway_report_model(
                self.gateway,
                GeminiModelRole.FLASH,
                turn_clinical_task,
            )

            # 8-10. Atomic Turn Persistence with Cross-Process Optimistic Retry & Lease Fencing
            user_message_id = f"msg_u_{uuid.uuid4().hex[:16]}"
            message_id = f"msg_{uuid.uuid4().hex[:16]}"
            max_persist_retries = 8
            clean_reply: str = ""
            emergency_triggered: bool = False
            emergency_notice: Optional[str] = None
            final_question_id: Optional[str] = None
            final_routine_status: Optional[str] = None
            final_reminders_count: Optional[int] = None
            final_episode_id: Optional[str] = active_episode_id
            final_transition_required: bool = False
            final_target_chat_id: Optional[str] = None
            final_delay_seconds: Optional[int] = None
            final_source_chat_id: Optional[str] = None
            final_transfer_message_id: Optional[str] = None
            final_transition_contract: Optional[AthenaEmergencyTransitionContract] = None
            final_episode_status: Optional[str] = None
            final_episode_resolution_state: Optional[str] = None
            final_quota_status: Optional[AthenaDailyQuotaStatusResponse] = None
            final_message_counted: bool = False
            final_free_first_answer_applied: bool = False
            final_message_intents: List[str] = []
            final_related_question_id: Optional[str] = None
            final_related_goal_id: Optional[str] = None

            for persist_attempt in range(max_persist_retries + 1):
                if persist_attempt > 0:
                    self.db.rollback()
                    self.db.expire_all()
                    time.sleep(0.015 * persist_attempt)
                    bind = self.db.get_bind()
                    if bind is not None and bind.dialect.name == "sqlite":
                        self.db.execute(sql_text("BEGIN IMMEDIATE"))
                elif not self.db.new and not self.db.dirty and not self.db.deleted:
                    self.db.expire_all()

                try:
                    self._verify_cross_process_lease_owned(resolved_cycle_id, lease_owner_id)

                    fresh_cycle = self.cycle_repo.get_fresh(resolved_cycle_id)
                    if fresh_cycle is None or fresh_cycle.status != "active":
                        self.db.rollback()
                        raise ConsiliumCycleInactiveError(
                            f"Cannot persist Athena turn for inactive cycle '{resolved_cycle_id}' "
                            f"(status='{getattr(fresh_cycle, 'status', None)}')."
                        )

                    base_turn_ver = self.report_repo.get_latest_version_number(
                        cycle_id=resolved_cycle_id,
                        report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                        privacy_level=PrivacyLevel.SERVER_ONLY,
                    )

                    # Re-check idempotency inside transaction attempt in case a concurrent
                    # worker with the same idempotency_key committed while Gemini was running.
                    if clean_idem:
                        existing_turn = self._find_idempotent_turn(resolved_cycle_id, clean_idem)
                        if existing_turn is not None:
                            self.db.rollback()
                            return existing_turn

                    if effective_event_type == "initial_greeting":
                        existing_greeting = self.find_existing_post_primary_initial_greeting(resolved_cycle_id)
                        if existing_greeting is not None:
                            self.db.rollback()
                            return existing_greeting

                    if effective_event_type == "daily_pulse" and not has_patient_reply:
                        existing_daily_session = self._find_existing_daily_session_turn(
                            cycle_id=resolved_cycle_id,
                            sprint_number=effective_sprint_number,
                            sprint_day=effective_sprint_day,
                            auth_week=auth_week,
                            auth_day=auth_day,
                            as_of=turn_dt,
                        )
                        if existing_daily_session is not None:
                            self.db.rollback()
                            return existing_daily_session

                    active_sprint_id = self.weekly_service.resolve_active_sprint_id(
                        resolved_cycle_id,
                        as_of=turn_dt,
                        commit=False,
                    )

                    pre_active_q = self.get_active_routine_question(resolved_cycle_id)
                    pre_question_id = (
                        str(pre_active_q["question_id"])
                        if (pre_active_q and pre_active_q.get("question_id"))
                        else None
                    )
                    pre_goal_id = (
                        str(pre_active_q["goal_id"])
                        if (pre_active_q and pre_active_q.get("goal_id"))
                        else None
                    )

                    # 8. Post-Processing: Extract Structured Signals, Sanitize Reply & Flush Clinical Log
                    self._last_clinical_log_report_id = None
                    self._last_clinical_log_report_obj = None
                    (
                        clean_reply,
                        emergency_triggered,
                        emergency_notice,
                        parsed_prog,
                        parsed_clinical_entry,
                        clinical_report_parsed_ok,
                    ) = self._process_and_persist_reports(
                        cycle_id=resolved_cycle_id,
                        sprint_id=active_sprint_id,
                        raw_response=raw_response,
                        pre_emergency=pre_emergency,
                        pre_emergency_notice=pre_emergency_notice,
                        used_emergency_fallback=used_emergency_fallback,
                        event_type=effective_event_type,
                        as_of=turn_dt,
                        model_id=turn_model_id,
                        user_message_id=user_message_id,
                        curator_message_id=message_id,
                        chat_id=resolved_chat_id,
                        chat_type=resolved_chat_type,
                        week_number=effective_sprint_number or auth_week or 1,
                        calendar_day=effective_sprint_day or auth_day or 1,
                        goal_id=pre_goal_id,
                        question_id=pre_question_id,
                        episode_id=active_episode_id,
                        audit_call_id=turn_audit_call_id,
                        raw_user_message=request.message,
                        commit=False,
                    )
                    turn_clinical_log_report_id = getattr(self, "_last_clinical_log_report_id", None)
                    saved_clinical_log_obj = getattr(self, "_last_clinical_log_report_obj", None)

                    is_conversational_patient_turn = bool(
                        has_patient_reply
                        and effective_event_type in ("user_message", "routine_answer", "out_of_turn_message", "daily_pulse")
                    )

                    # 8b. C5.4-C3-B & C3-C Conversational Emergency Detection, Quota Accounting & Mixed-Intent Classification
                    conversational_emergency_transfer_active = False
                    final_episode_id = active_episode_id
                    final_transition_required = False
                    final_target_chat_id = None
                    final_delay_seconds = None
                    final_source_chat_id = None
                    final_transfer_message_id = None
                    final_transition_contract = None
                    final_episode_status = None
                    final_episode_resolution_state = None

                    patient_exit_req = False
                    danger_persist = False
                    test_only_closure_req = False
                    non_emergency_abuse_closure_req = False

                    turn_message_counted = False
                    turn_free_first_answer_applied = False
                    turn_message_intents: List[str] = []
                    turn_answers_pending_q = False
                    turn_has_independent_q = False
                    turn_is_substantive_routine_answer = False
                    turn_routine_component: Optional[str] = None
                    turn_independent_component: Optional[str] = None
                    turn_related_question_id: Optional[str] = None
                    turn_related_goal_id: Optional[str] = None

                    if resolved_chat_type == "weekly" and is_conversational_patient_turn:
                        conv_emg_detected, conv_emg_reason, conv_life_threat = (
                            self._evaluate_conversational_emergency_decision(
                                raw_user_message=request.message,
                                raw_response=raw_response,
                                pre_emergency=pre_emergency,
                                pre_emergency_notice=pre_emergency_notice,
                                emergency_triggered=emergency_triggered,
                                parsed_clinical_entry=parsed_clinical_entry,
                                clinical_report_parsed_ok=clinical_report_parsed_ok,
                                used_emergency_fallback=used_emergency_fallback,
                            )
                        )
                        if conv_emg_detected:
                            conversational_emergency_transfer_active = True
                            turn_message_counted = False
                            turn_free_first_answer_applied = False
                            turn_message_intents = ["emergency"]
                            symptoms_list = (
                                list(parsed_clinical_entry.symptoms_mentioned or [])
                                if parsed_clinical_entry is not None
                                else []
                            )
                            ep_rec, emg_chat_id, _ = self._create_or_reuse_conversational_emergency_episode(
                                cycle_id=resolved_cycle_id,
                                patient_id=clean_patient_id,
                                sprint_id=active_sprint_id,
                                source_chat_id=resolved_chat_id,
                                week_number=effective_sprint_number or auth_week or 1,
                                calendar_day=effective_sprint_day or auth_day or 1,
                                user_message_id=user_message_id,
                                transfer_message_id=message_id,
                                user_text=user_record_text,
                                trigger_reason=conv_emg_reason,
                                symptoms_mentioned=symptoms_list,
                                clinical_log_report_id=turn_clinical_log_report_id,
                                turn_now_iso=turn_now_iso,
                                model_id=turn_model_id,
                                commit=False,
                            )
                            final_episode_id = ep_rec.episode_id
                            if saved_clinical_log_obj is not None and isinstance(saved_clinical_log_obj.content, dict):
                                updated_log_content = dict(saved_clinical_log_obj.content)
                                updated_log_content["episode_id"] = ep_rec.episode_id
                                saved_clinical_log_obj.content = updated_log_content

                            clean_reply = CONVERSATIONAL_EMERGENCY_TRANSFER_MESSAGE
                            # Regular Athena initiates the transfer, but does NOT control the red emergency banner
                            # (unless Gemini API is completely unreachable and fail-safe fallback was engaged).
                            if not used_emergency_fallback:
                                emergency_triggered = False
                                emergency_notice = None

                            immediate_guidance = (
                                IMMEDIATE_LIFE_THREAT_EMERGENCY_GUIDANCE if conv_life_threat else None
                            )
                            final_transition_required = True
                            final_target_chat_id = emg_chat_id
                            final_delay_seconds = 5
                            final_source_chat_id = resolved_chat_id
                            final_transfer_message_id = message_id
                            final_episode_status = ep_rec.status.value
                            final_transition_contract = AthenaEmergencyTransitionContract(
                                emergency_transition_required=True,
                                target_chat_id=emg_chat_id,
                                episode_id=ep_rec.episode_id,
                                delay_seconds=5,
                                source_chat_id=resolved_chat_id,
                                transfer_message_id=message_id,
                                user_message_id=user_message_id,
                                clinical_log_report_id=turn_clinical_log_report_id,
                                trigger_kind="conversational_emergency",
                                transition_reason=conv_emg_reason,
                                immediate_emergency_guidance=immediate_guidance,
                            )
                        else:
                            # Regular non-emergency weekly conversational turn: classify intents & account daily quota
                            intent_info = self._split_and_classify_turn_intents(
                                raw_message=request.message,
                                effective_event_type=effective_event_type,
                                active_routine_q=pre_active_q,
                                parsed_clinical_entry=parsed_clinical_entry,
                            )
                            turn_message_intents = list(intent_info["message_intents"])
                            turn_answers_pending_q = bool(intent_info["answers_pending_question"])
                            turn_has_independent_q = bool(intent_info["has_independent_question"])
                            turn_is_substantive_routine_answer = bool(intent_info["is_substantive_routine_answer"])
                            turn_routine_component = intent_info["routine_answer_component"]
                            turn_independent_component = intent_info["independent_question_component"]
                            turn_related_question_id = pre_question_id if turn_answers_pending_q else None
                            turn_related_goal_id = pre_goal_id if turn_answers_pending_q else None

                            fresh_quota_ledger, fresh_quota_status = self._get_quota_snapshot_for_turn(
                                cycle_id=resolved_cycle_id,
                                patient_id=clean_patient_id,
                                as_of=turn_dt,
                            )
                            q_eligible_for_free = self._is_question_eligible_for_free_first_answer(
                                active_routine_q=pre_active_q,
                                quota_ledger=fresh_quota_ledger,
                            )
                            if (
                                turn_answers_pending_q
                                and turn_is_substantive_routine_answer
                                and q_eligible_for_free
                            ):
                                turn_free_first_answer_applied = True
                                turn_message_counted = True if turn_has_independent_q else False
                            else:
                                turn_free_first_answer_applied = False
                                turn_message_counted = True

                            if (
                                turn_message_counted
                                and fresh_quota_status.daily_messages_used >= DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT
                            ):
                                self.db.rollback()
                                exceeded_reply = self._build_quota_exceeded_message_en(
                                    used=fresh_quota_status.daily_messages_used,
                                    limit=fresh_quota_status.daily_message_limit,
                                    local_date=fresh_quota_status.quota_local_date,
                                    timezone_name=fresh_quota_status.quota_timezone,
                                    resets_at_utc=fresh_quota_status.quota_resets_at_utc,
                                )
                                return AthenaChatResponse(
                                    reply=exceeded_reply,
                                    emergency_trigger=False,
                                    emergency_notice=None,
                                    cycle_id=resolved_cycle_id,
                                    sprint_day=effective_sprint_day,
                                    sprint_number=effective_sprint_number,
                                    message_id=f"msg_quota_exceeded_{uuid.uuid4().hex[:12]}",
                                    user_message_id=None,
                                    chat_id=resolved_chat_id,
                                    chat_type=resolved_chat_type,
                                    episode_id=active_episode_id,
                                    emergency_transition_required=False,
                                    clinical_task=None,
                                    created_at=turn_now_iso,
                                    question_id=pre_question_id,
                                    routine_question_status=pre_active_q.get("status") if pre_active_q else None,
                                    reminders_count=pre_active_q.get("reminders_count") if pre_active_q else None,
                                    daily_message_limit=fresh_quota_status.daily_message_limit,
                                    daily_messages_used=fresh_quota_status.daily_messages_used,
                                    daily_messages_remaining=fresh_quota_status.daily_messages_remaining,
                                    quota_local_date=fresh_quota_status.quota_local_date,
                                    quota_timezone=fresh_quota_status.quota_timezone,
                                    quota_resets_at_utc=fresh_quota_status.quota_resets_at_utc,
                                    used=fresh_quota_status.daily_messages_used,
                                    limit=fresh_quota_status.daily_message_limit,
                                    remaining=fresh_quota_status.daily_messages_remaining,
                                    quota_date=fresh_quota_status.quota_local_date,
                                    timezone=fresh_quota_status.quota_timezone,
                                    resets_at_utc=fresh_quota_status.quota_resets_at_utc,
                                    quota_exceeded=True,
                                    message_counted=False,
                                    free_first_answer_applied=False,
                                    message_intents=turn_message_intents,
                                    related_question_id=turn_related_question_id,
                                    related_goal_id=turn_related_goal_id,
                                    quota_status=fresh_quota_status,
                                )

                            clinical_day_key_for_q = (
                                f"w{int(pre_active_q.get('sprint_number') or 1)}_d{int(pre_active_q.get('sprint_day') or 1)}"
                                if (pre_active_q is not None and turn_free_first_answer_applied)
                                else None
                            )
                            self._record_daily_quota_usage_uncommitted(
                                cycle_id=resolved_cycle_id,
                                patient_id=clean_patient_id,
                                sprint_id=active_sprint_id,
                                turn_id=message_id,
                                idempotency_key=clean_idem,
                                message_counted=turn_message_counted,
                                free_first_answer_applied=turn_free_first_answer_applied,
                                question_id=pre_question_id if turn_free_first_answer_applied else None,
                                goal_id=pre_goal_id if turn_free_first_answer_applied else None,
                                clinical_day_key=clinical_day_key_for_q,
                                as_of=turn_dt,
                                model_id=turn_model_id,
                            )
                    elif resolved_chat_type == "emergency" and active_episode_id:
                        turn_message_counted = False
                        turn_free_first_answer_applied = False
                        turn_message_intents = ["emergency"]
                        patient_exit_req = bool(
                            effective_event_type == "emergency_exit"
                            or self._is_patient_emergency_exit_request(request.message, effective_event_type)
                            or (
                                parsed_clinical_entry is not None
                                and parsed_clinical_entry.patient_requested_emergency_exit is True
                            )
                        )
                        ep_before = self._get_mode2_episode_record(resolved_cycle_id, active_episode_id)
                        has_acute_symptom_now = bool(
                            pre_emergency
                            or self._may_contain_acute_clinical_symptom(request.message)
                            or emergency_triggered
                            or (
                                parsed_clinical_entry is not None
                                and (
                                    parsed_clinical_entry.red_flags
                                    or parsed_clinical_entry.status.upper() == "CRITICAL"
                                )
                            )
                        )
                        danger_persist = bool(
                            has_acute_symptom_now
                            or (
                                parsed_clinical_entry is not None
                                and parsed_clinical_entry.danger_signs_persist is True
                            )
                            or (ep_before is not None and self._episode_has_red_flags(ep_before))
                        )
                        if ep_before is not None and ep_before.trigger_kind == "manual_sos":
                            if (
                                self._is_test_only_sos_message(request.message, parsed_clinical_entry)
                                and not has_acute_symptom_now
                            ):
                                test_only_closure_req = True
                                clean_reply = MANUAL_SOS_TEST_ONLY_SERIOUS_WARNING_EN
                                emergency_triggered = False
                                emergency_notice = None
                                danger_persist = False
                                turn_message_intents = ["manual_sos_test"]
                            elif (
                                not has_acute_symptom_now
                                and not self._episode_has_red_flags(ep_before)
                                and not patient_exit_req
                                and (
                                    parsed_clinical_entry is None
                                    or (
                                        parsed_clinical_entry.status.upper() == "NORMAL"
                                        and not parsed_clinical_entry.red_flags
                                        and not parsed_clinical_entry.symptoms_mentioned
                                    )
                                )
                            ):
                                non_emergency_abuse_closure_req = True
                                clean_reply = MANUAL_SOS_NON_EMERGENCY_ABUSE_WARNING_EN
                                emergency_triggered = False
                                emergency_notice = None
                                danger_persist = False
                                turn_message_intents = ["manual_sos_non_emergency_closed"]
                        if patient_exit_req and danger_persist and not test_only_closure_req and not non_emergency_abuse_closure_req:
                            if "не означает, что медицинская проблема решена" not in clean_reply and "112" not in clean_reply:
                                clean_reply = f"{clean_reply}\n\n{PATIENT_EXIT_EMERGENCY_SAFETY_WARNING}".strip()
                    else:
                        turn_message_counted = False
                        turn_free_first_answer_applied = False
                        turn_message_intents = [str(effective_event_type or "system")]

                    _, quota_snap_now = self._get_quota_snapshot_for_turn(
                        cycle_id=resolved_cycle_id,
                        patient_id=clean_patient_id,
                        as_of=turn_dt,
                    )
                    if saved_clinical_log_obj is not None and isinstance(saved_clinical_log_obj.content, dict):
                        updated_log_content = dict(saved_clinical_log_obj.content)
                        updated_log_content["message_intents"] = list(turn_message_intents)
                        updated_log_content["answers_pending_question"] = bool(turn_answers_pending_q)
                        updated_log_content["has_independent_question"] = bool(turn_has_independent_q)
                        updated_log_content["routine_answer_component"] = turn_routine_component
                        updated_log_content["independent_question_component"] = turn_independent_component
                        updated_log_content["related_question_id"] = turn_related_question_id
                        updated_log_content["related_goal_id"] = turn_related_goal_id
                        updated_log_content["free_first_answer_applied"] = bool(turn_free_first_answer_applied)
                        updated_log_content["message_counted"] = bool(turn_message_counted)
                        updated_log_content["quota_local_date"] = quota_snap_now.quota_local_date
                        updated_log_content["quota_timezone"] = quota_snap_now.quota_timezone
                        if test_only_closure_req:
                            updated_log_content["is_test_only_sos"] = True
                            updated_log_content["status"] = "NORMAL"
                            updated_log_content["red_flags"] = False
                        elif non_emergency_abuse_closure_req:
                            updated_log_content["status"] = "NORMAL"
                            updated_log_content["red_flags"] = False
                        saved_clinical_log_obj.content = updated_log_content

                    # 9. Flush Dialogue Turn to Server Chat History on top of latest messages
                    if user_record_text and user_record_text.strip():
                        self.weekly_service.save_athena_chat_message(
                            cycle_id=resolved_cycle_id,
                            sender="user",
                            text=user_record_text,
                            sprint_id=active_sprint_id,
                            timestamp=turn_now_iso,
                            message_id=user_message_id,
                            model_id=turn_model_id,
                            chat_id=resolved_chat_id,
                            chat_type=resolved_chat_type,
                            week_number=effective_sprint_number or auth_week or 1,
                            calendar_day=effective_sprint_day or auth_day or 1,
                            goal_id=turn_related_goal_id or pre_goal_id,
                            question_id=turn_related_question_id or pre_question_id,
                            episode_id=final_episode_id,
                            clinical_log_report_id=turn_clinical_log_report_id,
                            event_type=effective_event_type,
                            commit=False,
                        )
                    saved_curator_msg_obj = self.weekly_service.save_athena_chat_message(
                        cycle_id=resolved_cycle_id,
                        sender="curator",
                        text=clean_reply,
                        sprint_id=active_sprint_id,
                        timestamp=turn_now_iso,
                        message_id=message_id,
                        model_id=turn_model_id,
                        chat_id=resolved_chat_id,
                        chat_type=resolved_chat_type,
                        week_number=effective_sprint_number or auth_week or 1,
                        calendar_day=effective_sprint_day or auth_day or 1,
                        goal_id=turn_related_goal_id or pre_goal_id,
                        question_id=turn_related_question_id or pre_question_id,
                        episode_id=final_episode_id,
                        clinical_log_report_id=turn_clinical_log_report_id,
                        event_type=effective_event_type,
                        commit=False,
                    )

                    if resolved_chat_type == "emergency" and active_episode_id:
                        updated_ep = self._update_emergency_episode_on_turn(
                            cycle_id=resolved_cycle_id,
                            episode_id=active_episode_id,
                            sprint_id=active_sprint_id,
                            week_number=effective_sprint_number or auth_week or 1,
                            user_text=user_record_text if has_patient_reply else None,
                            clean_reply=clean_reply,
                            event_type=effective_event_type,
                            emergency_triggered=emergency_triggered,
                            parsed_clinical_entry=parsed_clinical_entry,
                            clinical_log_report_id=turn_clinical_log_report_id,
                            turn_now_iso=turn_now_iso,
                            model_id=turn_model_id,
                            patient_requested_exit=patient_exit_req,
                            danger_signs_persist=danger_persist,
                            test_only_closure=test_only_closure_req,
                            non_emergency_abuse_closure=non_emergency_abuse_closure_req,
                            commit=False,
                        )
                        if updated_ep is not None:
                            final_episode_id = updated_ep.episode_id
                            final_episode_status = updated_ep.status.value
                            final_episode_resolution_state = updated_ep.medical_resolution_status

                    # 9b. Stage 8A.4: Contextual Doctor Visit Confirmation (strictly via structured COMPLETED_VISIT event)
                    cycle_row = self.cycle_repo.get(resolved_cycle_id)
                    if (
                        cycle_row is not None
                        and cycle_row.status == "active"
                        and not used_emergency_fallback
                        and clinical_report_parsed_ok
                        and parsed_clinical_entry is not None
                        and parsed_clinical_entry.referral_visit_event == "COMPLETED_VISIT"
                        and has_patient_reply
                        and effective_event_type in ("user_message", "routine_answer", "out_of_turn_message", "daily_pulse")
                    ):
                        confirmed_ref = self.weekly_service.confirm_referral_visit(
                            cycle_id=resolved_cycle_id,
                            turn_id=message_id,
                            confirmed_at_utc=turn_now_iso,
                            context_note=parsed_clinical_entry.referral_visit_context_note,
                            commit=False,
                        )
                        if confirmed_ref is not None:
                            from app.services.clinical_automation_service import ClinicalAutomationService

                            auto_svc = ClinicalAutomationService(
                                db=self.db,
                                gateway=self.gateway,
                                now_provider=self.now_provider,
                            )
                            auto_svc.cancel_pending_referral_reminders(
                                resolved_cycle_id,
                                referral_id=str(confirmed_ref.get("referral_id")) if confirmed_ref.get("referral_id") else None,
                                reason="visit_confirmed",
                                commit=False,
                            )

                    # 10. Update / Record routine question state & Goal Progression (Stage 2)
                    turn_question_id: Optional[str] = None
                    turn_routine_status: Optional[str] = None
                    turn_reminders_count: Optional[int] = None

                    from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
                    from app.schemas.chat import AthenaGoalStatus

                    plan_svc = AthenaWeeklyPlanService(
                        db=self.db, gateway=self.gateway, now_provider=self.now_provider
                    )
                    active_plan = plan_svc.get_active_weekly_plan(resolved_cycle_id)

                    is_mode2_active = (
                        resolved_chat_type == "emergency"
                        or conversational_emergency_transfer_active
                        or self._is_mode2_active_for_cycle(resolved_cycle_id)
                    )

                    # If Mode 2 is active and not already recorded by conversational transfer / emergency turn handler
                    if (
                        is_mode2_active
                        and request.message
                        and not conversational_emergency_transfer_active
                        and resolved_chat_type != "emergency"
                    ):
                        self._record_mode2_user_statement_sync(resolved_cycle_id, request.message, as_of=turn_dt)

                    # If this turn contains a substantive patient reply to an outstanding planned question
                    # (including the routine_answer component of a mixed-intent message), mark it as answered (ONLY outside Mode 2 / Emergency).
                    # Non-substantive replies ("hello", "later") or pure independent inquiries leave the question "unanswered".
                    prev_active_q = None
                    if (
                        not is_mode2_active
                        and turn_answers_pending_q
                        and turn_is_substantive_routine_answer
                        and (
                            effective_event_type in ("routine_answer", "user_message", "out_of_turn_message")
                            or (effective_event_type == "daily_pulse" and has_patient_reply)
                        )
                    ):
                        prev_active_q = self.get_active_routine_question(resolved_cycle_id)
                        if prev_active_q is not None and prev_active_q.get("status") == "unanswered":
                            turn_question_id = prev_active_q.get("question_id")
                            turn_routine_status = "answered"
                            turn_reminders_count = prev_active_q.get("reminders_count", 0)
                            updated_q = dict(prev_active_q)
                            updated_q["status"] = "answered"
                            updated_q["answered_at_utc"] = turn_now_iso
                            updated_q["answer_text"] = turn_routine_component or user_record_text
                            updated_q["full_user_text"] = user_record_text
                            updated_q["answer_message_id"] = message_id
                            updated_q["user_answer_message_id"] = user_message_id
                            updated_q["chat_id"] = resolved_chat_id
                            updated_q["free_first_answer_consumed"] = bool(
                                turn_free_first_answer_applied
                                or prev_active_q.get("free_first_answer_consumed", False)
                            )
                            updated_q["message_intents"] = list(turn_message_intents)
                            if turn_clinical_log_report_id:
                                updated_q["clinical_log_report_id"] = turn_clinical_log_report_id
                            self.report_repo.create_next_version(
                                cycle_id=resolved_cycle_id,
                                sprint_id=active_sprint_id,
                                model=turn_model_id,
                                report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                                privacy_level=PrivacyLevel.SERVER_ONLY,
                                content=updated_q,
                                commit=False,
                            )
                    elif is_mode2_active or (
                        has_patient_reply and not (turn_answers_pending_q and turn_is_substantive_routine_answer)
                    ):
                        active_q = self.get_active_routine_question(resolved_cycle_id)
                        if active_q is not None and active_q.get("status") == "unanswered":
                            turn_question_id = active_q.get("question_id")
                            turn_routine_status = "unanswered"
                            turn_reminders_count = active_q.get("reminders_count", 0)

                    # Stage 2 Goal Progression: if an active weekly plan exists and patient substantively answered a routine question (strictly outside Mode 2)
                    if (
                        not is_mode2_active
                        and active_plan is not None
                        and turn_answers_pending_q
                        and turn_is_substantive_routine_answer
                        and (
                            effective_event_type == "routine_answer"
                            or (effective_event_type in ("user_message", "out_of_turn_message") and prev_active_q is not None)
                        )
                    ):
                        prev_goal_id = prev_active_q.get("goal_id") if prev_active_q else None
                        target_goal = None
                        if prev_goal_id:
                            target_goal = next((g for g in active_plan.goals if g.goal_id == prev_goal_id), None)
                        if target_goal is None and parsed_prog and parsed_prog.get("goal_id"):
                            target_goal = next((g for g in active_plan.goals if g.goal_id == parsed_prog.get("goal_id")), None)
                        if target_goal is None:
                            target_goal = plan_svc.get_current_active_goal(resolved_cycle_id)

                        if target_goal is not None:
                            prog_valid, valid_prog, prog_err = self._validate_goal_progression_payload(
                                parsed_prog,
                                expected_goal_id=target_goal.goal_id,
                                visible_reply=clean_reply,
                            )
                            daily_questions_count = plan_svc.get_daily_planned_questions_count(
                                resolved_cycle_id, as_of=turn_dt
                            )
                            budget_remaining = max(0, 3 - daily_questions_count)

                            def _sync_sanitized_reply(sanitized_text: str) -> None:
                                nonlocal clean_reply
                                if sanitized_text and sanitized_text != clean_reply:
                                    clean_reply = sanitized_text
                                    if (
                                        saved_curator_msg_obj is not None
                                        and isinstance(saved_curator_msg_obj.content, dict)
                                    ):
                                        updated_msg_content = dict(saved_curator_msg_obj.content)
                                        msgs_list = list(updated_msg_content.get("messages") or [])
                                        if msgs_list and isinstance(msgs_list[0], dict):
                                            first_msg = dict(msgs_list[0])
                                            first_msg["text"] = clean_reply
                                            msgs_list[0] = first_msg
                                            updated_msg_content["messages"] = msgs_list
                                            saved_curator_msg_obj.content = updated_msg_content

                            if not prog_valid or valid_prog is None:
                                # Safe non-completing fallback: NEVER auto-complete a goal, NEVER
                                # create a new routine question, NEVER increment question counts,
                                # NEVER leave an unregistered planned question in the visible reply,
                                # and respect the 2-question limit (UNRESOLVED if >= 2, else DEFERRED).
                                logger.warning(
                                    "Invalid/missing [GOAL_PROGRESSION] for cycle='%s' goal='%s': %s. "
                                    "Preserving conversation & applying safe non-completing fallback.",
                                    resolved_cycle_id,
                                    target_goal.goal_id,
                                    prog_err,
                                )
                                raw_next_act = (
                                    str(parsed_prog.get("next_action") or "").strip().lower()
                                    if isinstance(parsed_prog, dict)
                                    else None
                                )
                                raw_clarifying_q = (
                                    parsed_prog.get("clarifying_question")
                                    if isinstance(parsed_prog, dict) and isinstance(parsed_prog.get("clarifying_question"), str)
                                    else None
                                )
                                _sync_sanitized_reply(
                                    self._sanitize_unregistered_planned_question_reply(
                                        clean_reply,
                                        is_mixed_intent=bool(turn_has_independent_q),
                                        independent_question_component=turn_independent_component,
                                        planned_clarifying_question=raw_clarifying_q,
                                        disallowed_next_action=raw_next_act,
                                    )
                                )
                                fallback_reason = (
                                    f"Safe fallback applied due to invalid/missing GOAL_PROGRESSION ({prog_err}); "
                                    "goal was not marked completed."
                                )
                                fallback_goal = plan_svc.defer_goal(
                                    resolved_cycle_id,
                                    target_goal.goal_id,
                                    reason=fallback_reason,
                                    expected_patient_id=clean_patient_id,
                                    as_of=turn_dt,
                                    commit=False,
                                )
                                fallback_status = (
                                    fallback_goal.status
                                    if fallback_goal is not None
                                    else (
                                        AthenaGoalStatus.UNRESOLVED
                                        if target_goal.questions_asked_count >= 2
                                        else AthenaGoalStatus.DEFERRED
                                    )
                                )
                                plan_svc.record_plan_execution_log(
                                    cycle_id=resolved_cycle_id,
                                    goal_id=target_goal.goal_id,
                                    goal_title=target_goal.title,
                                    goal_status=fallback_status,
                                    questions_asked_count=target_goal.questions_asked_count,
                                    transition_reason=fallback_reason,
                                    unresolved_points=[],
                                    next_action="conclude_day",
                                    sprint_number=effective_sprint_number or 1,
                                    sprint_day=effective_sprint_day or 1,
                                    question_id=pre_question_id or turn_question_id,
                                    user_message_id=user_message_id,
                                    curator_message_id=message_id,
                                    clinical_log_report_id=turn_clinical_log_report_id,
                                    chat_id=resolved_chat_id,
                                    as_of=turn_dt,
                                    commit=False,
                                )
                            else:
                                raw_decision = valid_prog["decision"]
                                reasoning = valid_prog["reasoning"]
                                unresolved_pts = valid_prog["unresolved_points"]
                                extracted_facts = valid_prog["extracted_facts"]

                                if raw_decision == "completed":
                                    plan_svc.mark_goal_completed(
                                        resolved_cycle_id,
                                        target_goal.goal_id,
                                        notes=reasoning,
                                        extracted_facts=extracted_facts,
                                        expected_patient_id=clean_patient_id,
                                        as_of=turn_dt,
                                        commit=False,
                                    )
                                    plan_svc.record_plan_execution_log(
                                        cycle_id=resolved_cycle_id,
                                        goal_id=target_goal.goal_id,
                                        goal_title=target_goal.title,
                                        goal_status=AthenaGoalStatus.COMPLETED,
                                        questions_asked_count=target_goal.questions_asked_count,
                                        transition_reason=reasoning,
                                        unresolved_points=unresolved_pts,
                                        next_action="conclude_day",
                                        sprint_number=effective_sprint_number or 1,
                                        sprint_day=effective_sprint_day or 1,
                                        question_id=pre_question_id or turn_question_id,
                                        user_message_id=user_message_id,
                                        curator_message_id=message_id,
                                        clinical_log_report_id=turn_clinical_log_report_id,
                                        chat_id=resolved_chat_id,
                                        as_of=turn_dt,
                                        commit=False,
                                    )

                                elif raw_decision == "clarify":
                                    # Enforce invariants: max 2 questions per goal across the weekly program,
                                    # and max 3 planned questions per observation day.
                                    # If 2 questions have already been asked on target_goal, an insufficient answer
                                    # MUST transition the goal to UNRESOLVED even if the daily budget is also exhausted.
                                    if target_goal.questions_asked_count < 2 and budget_remaining > 0:
                                        turn_question_id = f"rq_{resolved_cycle_id}_s{effective_sprint_number or 1}_d{effective_sprint_day or 1}_{uuid.uuid4().hex[:8]}"
                                        turn_routine_status = "unanswered"
                                        turn_reminders_count = 0
                                        new_routine_q = {
                                            "question_id": turn_question_id,
                                            "goal_id": target_goal.goal_id,
                                            "cycle_id": resolved_cycle_id,
                                            "patient_id": clean_patient_id,
                                            "sprint_number": effective_sprint_number or 1,
                                            "sprint_day": effective_sprint_day or 1,
                                            "status": "unanswered",
                                            "question_text": clean_reply,
                                            "message_id": message_id,
                                            "asked_at_utc": turn_now_iso,
                                            "is_session_first_question": False,
                                            "source_event_type": request.event_type,
                                            "reminders_count": 0,
                                            "max_reminders": DEFAULT_MAX_ROUTINE_REMINDERS,
                                            "last_reminded_at_utc": None,
                                            "answered_at_utc": None,
                                            "answer_text": None,
                                            "answer_message_id": None,
                                        }
                                        self.report_repo.create_next_version(
                                            cycle_id=resolved_cycle_id,
                                            sprint_id=active_sprint_id,
                                            model=turn_model_id,
                                            report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                                            privacy_level=PrivacyLevel.SERVER_ONLY,
                                            content=new_routine_q,
                                            commit=False,
                                        )
                                        up_g = plan_svc.record_goal_question_asked(
                                            resolved_cycle_id, target_goal.goal_id, commit=False
                                        )
                                        if extracted_facts is not None:
                                            plan_svc.update_goal_known_facts(
                                                resolved_cycle_id,
                                                target_goal.goal_id,
                                                extracted_facts,
                                                expected_patient_id=clean_patient_id,
                                                as_of=turn_dt,
                                                commit=False,
                                            )
                                        plan_svc.record_plan_execution_log(
                                            cycle_id=resolved_cycle_id,
                                            goal_id=target_goal.goal_id,
                                            goal_title=target_goal.title,
                                            goal_status=AthenaGoalStatus.ACTIVE,
                                            questions_asked_count=up_g.questions_asked_count if up_g else target_goal.questions_asked_count + 1,
                                            transition_reason=reasoning or "Clarification requested for active goal.",
                                            unresolved_points=unresolved_pts,
                                            next_action="ask_clarification",
                                            sprint_number=effective_sprint_number or 1,
                                            sprint_day=effective_sprint_day or 1,
                                            question_id=turn_question_id or pre_question_id,
                                            user_message_id=user_message_id,
                                            curator_message_id=message_id,
                                            clinical_log_report_id=turn_clinical_log_report_id,
                                            chat_id=resolved_chat_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                    elif target_goal.questions_asked_count >= 2:
                                        _sync_sanitized_reply(
                                            self._sanitize_unregistered_planned_question_reply(
                                                clean_reply,
                                                is_mixed_intent=bool(turn_has_independent_q),
                                                independent_question_component=turn_independent_component,
                                                planned_clarifying_question=valid_prog.get("clarifying_question"),
                                            )
                                        )
                                        plan_svc.mark_goal_unresolved(
                                            resolved_cycle_id,
                                            target_goal.goal_id,
                                            reason="Maximum clarification attempts reached without meeting sufficiency criteria.",
                                            extracted_facts=extracted_facts,
                                            expected_patient_id=clean_patient_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                        plan_svc.record_plan_execution_log(
                                            cycle_id=resolved_cycle_id,
                                            goal_id=target_goal.goal_id,
                                            goal_title=target_goal.title,
                                            goal_status=AthenaGoalStatus.UNRESOLVED,
                                            questions_asked_count=target_goal.questions_asked_count,
                                            transition_reason="Maximum clarification attempts reached without meeting sufficiency criteria.",
                                            unresolved_points=unresolved_pts,
                                            next_action="conclude_day",
                                            sprint_number=effective_sprint_number or 1,
                                            sprint_day=effective_sprint_day or 1,
                                            question_id=pre_question_id or turn_question_id,
                                            user_message_id=user_message_id,
                                            curator_message_id=message_id,
                                            clinical_log_report_id=turn_clinical_log_report_id,
                                            chat_id=resolved_chat_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                    else:
                                        _sync_sanitized_reply(
                                            self._sanitize_unregistered_planned_question_reply(
                                                clean_reply,
                                                is_mixed_intent=bool(turn_has_independent_q),
                                                independent_question_component=turn_independent_component,
                                                planned_clarifying_question=valid_prog.get("clarifying_question"),
                                            )
                                        )
                                        plan_svc.defer_goal(
                                            resolved_cycle_id,
                                            target_goal.goal_id,
                                            reason="Daily planned question limit (3) reached; deferred to next observation day.",
                                            extracted_facts=extracted_facts,
                                            expected_patient_id=clean_patient_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                        plan_svc.record_plan_execution_log(
                                            cycle_id=resolved_cycle_id,
                                            goal_id=target_goal.goal_id,
                                            goal_title=target_goal.title,
                                            goal_status=AthenaGoalStatus.DEFERRED,
                                            questions_asked_count=target_goal.questions_asked_count,
                                            transition_reason="Daily planned question limit (3) reached; deferred to next observation day.",
                                            unresolved_points=unresolved_pts,
                                            next_action="conclude_day",
                                            sprint_number=effective_sprint_number or 1,
                                            sprint_day=effective_sprint_day or 1,
                                            question_id=pre_question_id or turn_question_id,
                                            user_message_id=user_message_id,
                                            curator_message_id=message_id,
                                            clinical_log_report_id=turn_clinical_log_report_id,
                                            chat_id=resolved_chat_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )

                                elif raw_decision == "deferred":
                                    if target_goal.questions_asked_count >= 2:
                                        plan_svc.mark_goal_unresolved(
                                            resolved_cycle_id,
                                            target_goal.goal_id,
                                            reason="Maximum clarification attempts reached without meeting sufficiency criteria.",
                                            extracted_facts=extracted_facts,
                                            expected_patient_id=clean_patient_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                        plan_svc.record_plan_execution_log(
                                            cycle_id=resolved_cycle_id,
                                            goal_id=target_goal.goal_id,
                                            goal_title=target_goal.title,
                                            goal_status=AthenaGoalStatus.UNRESOLVED,
                                            questions_asked_count=target_goal.questions_asked_count,
                                            transition_reason="Maximum clarification attempts reached without meeting sufficiency criteria.",
                                            unresolved_points=unresolved_pts,
                                            next_action="conclude_day",
                                            sprint_number=effective_sprint_number or 1,
                                            sprint_day=effective_sprint_day or 1,
                                            question_id=pre_question_id or turn_question_id,
                                            user_message_id=user_message_id,
                                            curator_message_id=message_id,
                                            clinical_log_report_id=turn_clinical_log_report_id,
                                            chat_id=resolved_chat_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                    else:
                                        plan_svc.defer_goal(
                                            resolved_cycle_id,
                                            target_goal.goal_id,
                                            reason=reasoning,
                                            extracted_facts=extracted_facts,
                                            expected_patient_id=clean_patient_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )
                                        plan_svc.record_plan_execution_log(
                                            cycle_id=resolved_cycle_id,
                                            goal_id=target_goal.goal_id,
                                            goal_title=target_goal.title,
                                            goal_status=AthenaGoalStatus.DEFERRED,
                                            questions_asked_count=target_goal.questions_asked_count,
                                            transition_reason=reasoning or "Goal deferred to next day.",
                                            unresolved_points=unresolved_pts,
                                            next_action="conclude_day",
                                            sprint_number=effective_sprint_number or 1,
                                            sprint_day=effective_sprint_day or 1,
                                            question_id=pre_question_id or turn_question_id,
                                            user_message_id=user_message_id,
                                            curator_message_id=message_id,
                                            clinical_log_report_id=turn_clinical_log_report_id,
                                            chat_id=resolved_chat_id,
                                            as_of=turn_dt,
                                            commit=False,
                                        )

                                elif raw_decision == "unresolved":
                                    plan_svc.mark_goal_unresolved(
                                        resolved_cycle_id,
                                        target_goal.goal_id,
                                        reason=reasoning,
                                        extracted_facts=extracted_facts,
                                        expected_patient_id=clean_patient_id,
                                        as_of=turn_dt,
                                        commit=False,
                                    )
                                    plan_svc.record_plan_execution_log(
                                        cycle_id=resolved_cycle_id,
                                        goal_id=target_goal.goal_id,
                                        goal_title=target_goal.title,
                                        goal_status=AthenaGoalStatus.UNRESOLVED,
                                        questions_asked_count=target_goal.questions_asked_count,
                                        transition_reason=reasoning or "Goal marked unresolved.",
                                        unresolved_points=unresolved_pts,
                                        next_action="conclude_day",
                                        sprint_number=effective_sprint_number or 1,
                                        sprint_day=effective_sprint_day or 1,
                                        question_id=pre_question_id or turn_question_id,
                                        user_message_id=user_message_id,
                                        curator_message_id=message_id,
                                        clinical_log_report_id=turn_clinical_log_report_id,
                                        chat_id=resolved_chat_id,
                                        as_of=turn_dt,
                                        commit=False,
                                    )

                    # If this turn formulates a new routine question, record it as unanswered
                    if request.event_type in ("first_planned_question", "daily_pulse"):
                        cur_g = (
                            plan_svc.get_current_active_goal(resolved_cycle_id, as_of=turn_dt)
                            if active_plan
                            else None
                        )
                        no_available_goals = (
                            active_plan is not None
                            and (
                                plan_svc.are_all_goals_completed(resolved_cycle_id)
                                or cur_g is None
                            )
                        )
                        if no_available_goals:
                            turn_question_id = None
                            turn_routine_status = None
                            turn_reminders_count = 0
                        else:
                            turn_question_id = f"rq_{resolved_cycle_id}_s{effective_sprint_number or 1}_d{effective_sprint_day or 1}_{uuid.uuid4().hex[:8]}"
                            turn_routine_status = "unanswered"
                            turn_reminders_count = 0
                            new_routine_q = {
                                "question_id": turn_question_id,
                                "goal_id": cur_g.goal_id if cur_g else None,
                                "cycle_id": resolved_cycle_id,
                                "patient_id": clean_patient_id,
                                "sprint_number": effective_sprint_number or 1,
                                "sprint_day": effective_sprint_day or 1,
                                "status": "unanswered",
                                "question_text": clean_reply,
                                "message_id": message_id,
                                "asked_at_utc": turn_now_iso,
                                "is_session_first_question": True,
                                "source_event_type": request.event_type,
                                "reminders_count": 0,
                                "max_reminders": DEFAULT_MAX_ROUTINE_REMINDERS,
                                "last_reminded_at_utc": None,
                                "answered_at_utc": None,
                                "answer_text": None,
                                "answer_message_id": None,
                            }
                            self.report_repo.create_next_version(
                                cycle_id=resolved_cycle_id,
                                sprint_id=active_sprint_id,
                                model=turn_model_id,
                                report_type=ATHENA_ROUTINE_QUESTION_REPORT_TYPE,
                                privacy_level=PrivacyLevel.SERVER_ONLY,
                                content=new_routine_q,
                                commit=False,
                            )
                            if cur_g is not None:
                                plan_svc.record_goal_question_asked(
                                    resolved_cycle_id, cur_g.goal_id, commit=False
                                )
                    elif request.event_type not in ("routine_answer", "user_message"):
                        # vitals_alert, wearable_event, out_of_turn_message
                        active_q = self.get_active_routine_question(resolved_cycle_id)
                        if active_q is not None and active_q.get("status") == "unanswered":
                            turn_question_id = active_q.get("question_id")
                            turn_routine_status = "unanswered"
                            turn_reminders_count = active_q.get("reminders_count", 0)

                    # Record schedule anchor if this turn is the first confirmed clinical message/question AFTER Primary Consilium
                    from app.services.primary_consilium_service import PrimaryConsiliumService

                    primary_service = PrimaryConsiliumService(
                        db=self.db, gateway=self.gateway, now_provider=self.now_provider
                    )
                    if (
                        request.event_type in ("initial_greeting", "daily_pulse")
                        and primary_service.is_primary_consilium_completed(resolved_cycle_id)
                    ):
                        if self.weekly_service.find_schedule_anchor_timestamp(resolved_cycle_id) is None:
                            self.weekly_service.record_schedule_anchor(
                                cycle_id=resolved_cycle_id,
                                anchor_dt=turn_dt,
                                source=f"{request.event_type}_turn",
                                sprint_id=active_sprint_id,
                                commit=False,
                            )

                    _, post_turn_quota_status = self._get_quota_snapshot_for_turn(
                        cycle_id=resolved_cycle_id,
                        patient_id=clean_patient_id,
                        as_of=turn_dt,
                    )

                    # 11. Flush Idempotency Turn Record
                    effective_idem = clean_idem
                    if (
                        effective_idem is None
                        and effective_event_type == "initial_greeting"
                        and primary_service.is_primary_consilium_completed(resolved_cycle_id)
                    ):
                        effective_idem = f"{POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX}{resolved_cycle_id}"
                    elif (
                        effective_idem is None
                        and effective_event_type == "daily_pulse"
                        and not has_patient_reply
                    ):
                        effective_idem = (
                            f"athena_daily_pulse_{resolved_cycle_id}"
                            f"_w{effective_sprint_number or 1}_d{effective_sprint_day or 1}"
                        )

                    if effective_idem:
                        self._save_idempotency_turn(
                            cycle_id=resolved_cycle_id,
                            sprint_id=active_sprint_id,
                            idempotency_key=effective_idem,
                            message_id=message_id,
                            user_message_id=user_message_id,
                            chat_id=resolved_chat_id,
                            chat_type=resolved_chat_type,
                            episode_id=final_episode_id,
                            emergency_transition_required=final_transition_required,
                            target_chat_id=final_target_chat_id,
                            delay_seconds=final_delay_seconds,
                            source_chat_id=final_source_chat_id,
                            transfer_message_id=final_transfer_message_id,
                            emergency_transition=(
                                final_transition_contract.model_dump(mode="json")
                                if final_transition_contract is not None
                                else None
                            ),
                            clinical_task=turn_clinical_task.value,
                            episode_status=final_episode_status,
                            episode_resolution_state=final_episode_resolution_state,
                            clinical_log_report_id=turn_clinical_log_report_id,
                            audit_call_id=turn_audit_call_id,
                            reply=clean_reply,
                            emergency_trigger=emergency_triggered,
                            emergency_notice=emergency_notice,
                            created_at=turn_now_iso,
                            sprint_day=effective_sprint_day,
                            sprint_number=effective_sprint_number,
                            event_type=effective_event_type,
                            question_id=turn_question_id,
                            routine_question_status=turn_routine_status,
                            reminders_count=turn_reminders_count,
                            daily_message_limit=post_turn_quota_status.daily_message_limit,
                            daily_messages_used=post_turn_quota_status.daily_messages_used,
                            daily_messages_remaining=post_turn_quota_status.daily_messages_remaining,
                            quota_local_date=post_turn_quota_status.quota_local_date,
                            quota_timezone=post_turn_quota_status.quota_timezone,
                            quota_resets_at_utc=post_turn_quota_status.quota_resets_at_utc,
                            quota_exceeded=False,
                            message_counted=turn_message_counted,
                            free_first_answer_applied=turn_free_first_answer_applied,
                            message_intents=turn_message_intents,
                            related_question_id=turn_related_question_id,
                            related_goal_id=turn_related_goal_id,
                            quota_status=post_turn_quota_status.model_dump(mode="json"),
                            expected_version=base_turn_ver + 1,
                            model_id=turn_model_id,
                            commit=False,
                        )

                    final_question_id = turn_question_id
                    final_routine_status = turn_routine_status
                    final_reminders_count = turn_reminders_count
                    final_quota_status = post_turn_quota_status
                    final_message_counted = turn_message_counted
                    final_free_first_answer_applied = turn_free_first_answer_applied
                    final_message_intents = list(turn_message_intents)
                    final_related_question_id = turn_related_question_id
                    final_related_goal_id = turn_related_goal_id

                    # Re-verify cycle active status right before DB commit
                    fresh_cycle = self.cycle_repo.get_fresh(resolved_cycle_id)
                    if fresh_cycle is None or fresh_cycle.status != "active":
                        self.db.rollback()
                        raise ConsiliumCycleInactiveError(
                            f"Cannot commit Athena turn for inactive cycle '{resolved_cycle_id}' (status='{getattr(fresh_cycle, 'status', None)}')."
                        )

                    self._verify_and_delete_cross_process_lease_uncommitted(
                        resolved_cycle_id, lease_owner_id
                    )
                    self.db.commit()
                    break
                except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                    self.db.rollback()
                    if persist_attempt < max_persist_retries:
                        continue
                    if isinstance(exc, ReportVersionConflictError):
                        raise
                    raise ReportVersionConflictError(
                        f"Concurrent persistence conflict during Athena turn for cycle '{resolved_cycle_id}': {exc}"
                    ) from exc
                except BaseException:
                    self.db.rollback()
                    raise

            # NOTIF-01: Emit user notification strictly after DB commit for proactive non-emergency Athena messages.
            is_proactive_athena_turn = resolved_chat_type != "emergency" and (
                effective_event_type
                in (
                    "initial_greeting",
                    "first_planned_question",
                    "routine_question",
                    "routine_reminder",
                    "reminder",
                )
                or (effective_event_type == "daily_pulse" and not has_patient_reply)
            )
            if is_proactive_athena_turn and message_id and resolved_chat_id:
                from app.services.user_notification_service import UserNotificationService

                UserNotificationService(
                    db=self.db,
                    now_provider=self.now_provider,
                ).emit_athena_proactive_message(
                    patient_id=clean_patient_id,
                    cycle_id=resolved_cycle_id,
                    chat_id=resolved_chat_id,
                    message_id=message_id,
                )

            if final_quota_status is None:
                _, final_quota_status = self._get_quota_snapshot_for_turn(
                    cycle_id=resolved_cycle_id,
                    patient_id=clean_patient_id,
                    as_of=turn_dt,
                )

            return AthenaChatResponse(
                reply=clean_reply,
                emergency_trigger=emergency_triggered,
                emergency_notice=emergency_notice,
                cycle_id=resolved_cycle_id,
                sprint_day=effective_sprint_day,
                sprint_number=effective_sprint_number,
                message_id=message_id,
                user_message_id=user_message_id,
                chat_id=resolved_chat_id,
                chat_type=resolved_chat_type,
                episode_id=final_episode_id,
                emergency_transition_required=final_transition_required,
                target_chat_id=final_target_chat_id,
                delay_seconds=final_delay_seconds,
                source_chat_id=final_source_chat_id,
                transfer_message_id=final_transfer_message_id,
                emergency_transition=final_transition_contract,
                clinical_task=turn_clinical_task.value,
                episode_status=final_episode_status,
                episode_resolution_state=final_episode_resolution_state,
                created_at=turn_now_iso,
                question_id=final_question_id,
                routine_question_status=final_routine_status,
                reminders_count=final_reminders_count,
                daily_message_limit=final_quota_status.daily_message_limit,
                daily_messages_used=final_quota_status.daily_messages_used,
                daily_messages_remaining=final_quota_status.daily_messages_remaining,
                quota_local_date=final_quota_status.quota_local_date,
                quota_timezone=final_quota_status.quota_timezone,
                quota_resets_at_utc=final_quota_status.quota_resets_at_utc,
                used=final_quota_status.daily_messages_used,
                limit=final_quota_status.daily_message_limit,
                remaining=final_quota_status.daily_messages_remaining,
                quota_date=final_quota_status.quota_local_date,
                timezone=final_quota_status.quota_timezone,
                resets_at_utc=final_quota_status.quota_resets_at_utc,
                quota_exceeded=False,
                message_counted=final_message_counted,
                free_first_answer_applied=final_free_first_answer_applied,
                message_intents=final_message_intents,
                related_question_id=final_related_question_id,
                related_goal_id=final_related_goal_id,
                quota_status=final_quota_status,
            )
        finally:
            self._release_cross_process_lease_safe(resolved_cycle_id, lease_owner_id)


    def _now_utc(self) -> datetime:
        if self.now_provider:
            dt = self.now_provider()
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        return datetime.now(timezone.utc)

    async def send_weekly_wrapup_message(
        self,
        *,
        cycle_id: str,
        sprint_number: int,
        idempotency_key: Optional[str] = None,
    ) -> AthenaChatResponse:
        """
        Stage 4 Step C: Sends Athena's weekly summary wrap-up message to the patient chat.
        Invariants:
        1. Sourced strictly from the published user-facing weekly overall report (CLIENT_FACING).
           NEVER uses Pro internal conclusions, strategies, or SERVER_ONLY reports.
        2. Friendly Athena persona inviting the user to view detailed reports by tapping
           the human silhouette / medical vault.
        3. Informational only: does NOT ask a routine question, does NOT decrement daily question limits,
           does NOT create a daily journal, does NOT modify T0.
        4. Fully idempotent: retrying with the same idempotency_key returns the saved message without Gemini calls.
        """
        clean_cycle_id = cycle_id.strip()
        cycle = self.cycle_repo.get(clean_cycle_id)
        if cycle is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Medical cycle '{clean_cycle_id}' not found.",
            )
        if cycle.status != "active":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot send weekly wrapup for inactive cycle '{clean_cycle_id}' (status='{cycle.status}').",
            )

        clean_idem = (
            idempotency_key.strip()
            if (idempotency_key and idempotency_key.strip())
            else f"athena_weekly_wrapup_{clean_cycle_id}_w{sprint_number}"
        )
        patient_id = cycle.patient_id
        payload_hash = hashlib.sha256(
            f"weekly_wrapup:{clean_cycle_id}:w{sprint_number}:{clean_idem}".encode("utf-8")
        ).hexdigest()

        def _find_existing_wrapup_in_history() -> Optional[AthenaChatResponse]:
            expected_cid = self.weekly_service.build_weekly_chat_id(clean_cycle_id, sprint_number)
            msgs = self.weekly_service.get_athena_chat_history(clean_cycle_id, chat_id=expected_cid)
            for m in reversed(msgs):
                if (
                    isinstance(m, dict)
                    and m.get("event_type") == "weekly_wrapup"
                    and int(m.get("week_number") or 0) == sprint_number
                ):
                    return AthenaChatResponse(
                        reply=str(m.get("text") or ""),
                        emergency_trigger=False,
                        emergency_notice=None,
                        cycle_id=clean_cycle_id,
                        sprint_day=int(m.get("calendar_day") or 7),
                        sprint_number=sprint_number,
                        message_id=str(m.get("message_id") or f"msg_wrapup_w{sprint_number}"),
                        chat_id=expected_cid,
                        chat_type="weekly",
                        created_at=str(m.get("timestamp") or self._now_utc().isoformat()),
                        question_id=None,
                        routine_question_status=None,
                        reminders_count=0,
                    )
            return None

        async def _execute_shielded_wrapup() -> AthenaChatResponse:
            async with self._get_cycle_lock(clean_cycle_id):
                fresh_cycle = self.cycle_repo.get_fresh(clean_cycle_id)
                if fresh_cycle is None or fresh_cycle.status != "active":
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Cannot send weekly wrapup for inactive cycle '{clean_cycle_id}'.",
                    )

                fast_replay = self._check_existing_completed_turn_fresh(
                    cycle_id=clean_cycle_id,
                    idempotency_key=clean_idem,
                    event_type="weekly_wrapup",
                ) or _find_existing_wrapup_in_history()
                if fast_replay is not None:
                    self.weekly_service.complete_weekly_chat_rollover(
                        clean_cycle_id,
                        completed_week_number=sprint_number,
                        commit=True,
                    )
                    return fast_replay

                lease_owner_id, waited_replay = await self._acquire_cross_process_lease_with_wait(
                    cycle_id=clean_cycle_id,
                    patient_id=patient_id,
                    operation="send_weekly_wrapup_message",
                    idempotency_key=clean_idem,
                    payload_hash=payload_hash,
                    event_type="weekly_wrapup",
                )
                if waited_replay is not None:
                    self.weekly_service.complete_weekly_chat_rollover(
                        clean_cycle_id,
                        completed_week_number=sprint_number,
                        commit=True,
                    )
                    return waited_replay
                assert lease_owner_id is not None

                try:
                    post_lease_replay = self._check_existing_completed_turn_fresh(
                        cycle_id=clean_cycle_id,
                        idempotency_key=clean_idem,
                        event_type="weekly_wrapup",
                    ) or _find_existing_wrapup_in_history()
                    if post_lease_replay is not None:
                        self.weekly_service.complete_weekly_chat_rollover(
                            clean_cycle_id,
                            completed_week_number=sprint_number,
                            commit=True,
                        )
                        return post_lease_replay

                    turn_dt = self._now_utc()
                    turn_now_iso = turn_dt.isoformat()

                    wrapup_sprint_id = f"sprint_{clean_cycle_id}_w{sprint_number}"

                    # 1. Fetch published client-facing weekly overall report for this exact week
                    overall_reports = self.report_repo.list_client_facing(
                        cycle_id=clean_cycle_id,
                        report_type=WEEKLY_OVERALL_CLIENT_REPORT_TYPE,
                    )
                    target_report = None
                    for r in overall_reports:
                        c = r.content or {}
                        metrics = c.get("metrics") if isinstance(c.get("metrics"), dict) else {}
                        if (
                            metrics.get("sprint_number") == sprint_number
                            or r.sprint_id == wrapup_sprint_id
                        ):
                            target_report = r
                            break
                    if target_report is None and sprint_number == 1:
                        for r in reversed(overall_reports):
                            c = r.content or {}
                            metrics = c.get("metrics") if isinstance(c.get("metrics"), dict) else {}
                            if metrics.get("sprint_number") is None and r.sprint_id is None:
                                target_report = r
                                break

                    if target_report is not None and isinstance(target_report.content, dict):
                        raw_summary = str(target_report.content.get("summary") or "").strip()
                        raw_title = str(target_report.content.get("title") or "").strip() or None
                        published_overall_confirmed = bool(raw_summary)
                        user_summary: Optional[str] = raw_summary if published_overall_confirmed else None
                        user_title: Optional[str] = raw_title if published_overall_confirmed else None
                        raw_highlights = target_report.content.get("highlights")
                        highlights = (
                            [str(h).strip() for h in raw_highlights if str(h).strip()]
                            if (published_overall_confirmed and isinstance(raw_highlights, list))
                            else []
                        )
                    else:
                        published_overall_confirmed = False
                        user_summary = None
                        user_title = None
                        highlights = []

                    # 1a. Confirm whether all 8 weekly CLIENT_FACING organ-system reports are published for this sprint
                    published_sys_count = 0
                    for sys_key in SYSTEM_KEYS:
                        sys_reps = self.report_repo.list_client_facing(
                            cycle_id=clean_cycle_id,
                            report_type=f"system_user_report_{sys_key}",
                        )
                        if any(
                            s.sprint_id == wrapup_sprint_id
                            or (
                                isinstance(s.content, dict)
                                and s.content.get("sprint_number") == sprint_number
                            )
                            for s in sys_reps
                        ):
                            published_sys_count += 1
                    published_system_reports_confirmed = published_sys_count == len(SYSTEM_KEYS)

                    # 1b. Stage 8A.4: Determine whether an active referral should be announced/followed up in this Weekly Summary
                    wrapup_ref_plan = self.weekly_service.should_include_referral_in_weekly_wrapup(
                        clean_cycle_id,
                        sprint_number=sprint_number,
                        as_of=turn_dt,
                    )
                    include_referral = bool(wrapup_ref_plan.get("include_referral"))
                    ref_state_for_wrapup = wrapup_ref_plan.get("referral_state")
                    referral_notification_mode = (
                        str(wrapup_ref_plan.get("mode"))
                        if (include_referral and wrapup_ref_plan.get("mode"))
                        else None
                    )

                    # Authoritative server-side NEO Cycle availability (mirrors NeoCycleUiStateStore.resolveOffer:
                    # active non-pending source cycle + verified published CLIENT_FACING doctor document)
                    neo_cycle_available = False
                    if (
                        isinstance(ref_state_for_wrapup, dict)
                        and fresh_cycle.status == "active"
                    ):
                        ref_doc_id = str(ref_state_for_wrapup.get("document_report_id") or "").strip()
                        ref_doc_gen = str(ref_state_for_wrapup.get("document_generation_state") or "").strip().lower()
                        ref_lifecycle = str(ref_state_for_wrapup.get("lifecycle_status") or "").strip().lower()
                        neo_cycle_available = (
                            bool(ref_doc_id)
                            and ref_doc_gen in ("ready", "document_ready")
                            and ref_lifecycle in ("document_ready", "visit_confirmed")
                        )

                    # 2. Build strictly separated trusted systemInstruction + dynamic contents for P-32
                    wrapup_system_instruction, prompt = build_athena_weekly_wrapup_prompt_parts(
                        user_overall_summary=user_summary,
                        highlights=highlights,
                        week_number=sprint_number,
                        referral_state=ref_state_for_wrapup,
                        include_referral_followup=include_referral,
                        user_overall_title=user_title,
                        published_overall_report_confirmed=published_overall_confirmed,
                        published_system_reports_confirmed=published_system_reports_confirmed,
                        published_system_reports_count=published_sys_count,
                        referral_notification_mode=referral_notification_mode,
                        neo_cycle_available=neo_cycle_available,
                    )

                    # 3. Call Gemini Flash (Hydrogen LOW / ATHENA_GREETING) with lease renewal under explicit AuditContext
                    wrapup_kwargs: Dict[str, Any] = {}
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "clinical_task"):
                        wrapup_kwargs["clinical_task"] = GeminiClinicalTask.ATHENA_GREETING
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "system_instruction"):
                        wrapup_kwargs["system_instruction"] = wrapup_system_instruction
                    wrapup_cycle = self.cycle_repo.get(clean_cycle_id)
                    wrapup_patient_id = (
                        (wrapup_cycle.patient_id if wrapup_cycle is not None and wrapup_cycle.patient_id else None)
                        or "unassigned_patient"
                    )
                    wrapup_chat_id_pre = self.weekly_service.build_weekly_chat_id(clean_cycle_id, sprint_number)
                    wrapup_src_reports = (
                        [target_report.report_id]
                        if target_report is not None and getattr(target_report, "report_id", None)
                        else []
                    )
                    with audit_scope(
                        patient_id=wrapup_patient_id,
                        cycle_id=clean_cycle_id,
                        sprint_id=wrapup_sprint_id,
                        thread_id=wrapup_chat_id_pre,
                        stage="athena_weekly_wrapup",
                        prompt_builder="consilium_prompts.build_athena_weekly_wrapup_prompt_parts",
                        source_report_ids=wrapup_src_reports,
                        audit_service=getattr(self.gateway, "audit_service", None),
                    ) as wrapup_audit_ctx:
                        wrapup_output: AthenaWeeklyWrapupOutput = await self._execute_with_lease_renewal(
                            clean_cycle_id,
                            lease_owner_id,
                            lambda: self.gateway.generate_structured(
                                prompt=prompt,
                                response_schema=AthenaWeeklyWrapupOutput,
                                model=GeminiModelRole.FLASH,
                                **wrapup_kwargs,
                            ),
                        )
                        wrapup_audit_call_id = (
                            wrapup_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
                        )
                    wrapup_model_id = resolve_gateway_report_model(
                        self.gateway,
                        GeminiModelRole.FLASH,
                        GeminiClinicalTask.ATHENA_GREETING,
                    )
                    clean_reply = wrapup_output.message.strip()

                    message_id = f"msg_{uuid.uuid4().hex[:16]}"
                    target_sprint_id = f"sprint_{clean_cycle_id}_w{sprint_number}"
                    max_persist_retries = 8

                    for persist_attempt in range(max_persist_retries + 1):
                        if persist_attempt > 0:
                            self.db.rollback()
                            self.db.expire_all()
                            time.sleep(0.015 * persist_attempt)
                            bind = self.db.get_bind()
                            if bind is not None and bind.dialect.name == "sqlite":
                                self.db.execute(sql_text("BEGIN IMMEDIATE"))
                        elif not self.db.new and not self.db.dirty and not self.db.deleted:
                            self.db.expire_all()

                        try:
                            self._verify_cross_process_lease_owned(clean_cycle_id, lease_owner_id)

                            existing_turn = self._find_idempotent_turn(clean_cycle_id, clean_idem) or _find_existing_wrapup_in_history()
                            if existing_turn is not None:
                                self.db.rollback()
                                self.weekly_service.complete_weekly_chat_rollover(
                                    clean_cycle_id,
                                    completed_week_number=sprint_number,
                                    commit=True,
                                )
                                return existing_turn

                            # Fencing check after Gemini Flash generation against concurrent Neo cycle closure
                            fresh_cycle = self.cycle_repo.get_fresh(clean_cycle_id)
                            if fresh_cycle is None or fresh_cycle.status != "active":
                                self.db.rollback()
                                raise ConsiliumCycleInactiveError(
                                    f"Cannot send weekly wrapup for inactive cycle '{clean_cycle_id}' (status='{getattr(fresh_cycle, 'status', None)}')."
                                )

                            eff_sprint_id = (
                                target_sprint_id
                                if self.weekly_service.sprint_repo.get(target_sprint_id) is not None
                                else None
                            )
                            base_turn_ver = self.report_repo.get_latest_version_number(
                                cycle_id=clean_cycle_id,
                                report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                                privacy_level=PrivacyLevel.SERVER_ONLY,
                            )
                            weekly_chat_id = self.weekly_service.build_weekly_chat_id(
                                clean_cycle_id, sprint_number
                            )

                            # 4. Save dialogue turn to Server Chat History (strictly in old weekly chat w{N})
                            self.weekly_service.save_athena_chat_message(
                                cycle_id=clean_cycle_id,
                                sender="curator",
                                text=clean_reply,
                                sprint_id=eff_sprint_id,
                                timestamp=turn_now_iso,
                                message_id=message_id,
                                model_id=wrapup_model_id,
                                chat_id=weekly_chat_id,
                                chat_type="weekly",
                                week_number=sprint_number,
                                calendar_day=7,
                                event_type="weekly_wrapup",
                                commit=False,
                            )

                            # 5. Flush Idempotency Turn Record
                            self._save_idempotency_turn(
                                cycle_id=clean_cycle_id,
                                sprint_id=eff_sprint_id,
                                idempotency_key=clean_idem,
                                message_id=message_id,
                                chat_id=weekly_chat_id,
                                chat_type="weekly",
                                reply=clean_reply,
                                emergency_trigger=False,
                                emergency_notice=None,
                                created_at=turn_now_iso,
                                sprint_day=7,
                                sprint_number=sprint_number,
                                event_type="weekly_wrapup",
                                question_id=None,
                                routine_question_status=None,
                                reminders_count=0,
                                expected_version=base_turn_ver + 1,
                                model_id=wrapup_model_id,
                                audit_call_id=wrapup_audit_call_id,
                                commit=False,
                            )

                            # 5a. C5.4-C3-A: Archive chat_{cycle_id}_w{N} (ARCHIVED_READ_ONLY) ONLY AFTER wrap-up is saved,
                            # and atomically create/confirm chat_{cycle_id}_w{N+1} (ACTIVE) as the new active weekly thread.
                            self.weekly_service.complete_weekly_chat_rollover(
                                clean_cycle_id,
                                completed_week_number=sprint_number,
                                archived_at_utc=turn_now_iso,
                                commit=False,
                            )

                            # 5b. Stage 8A.4: Record Weekly Summary referral delivery & cancel any newly-covered pending standalone reminder
                            if include_referral and isinstance(ref_state_for_wrapup, dict) and ref_state_for_wrapup.get("referral_id"):
                                ref_id_str = str(ref_state_for_wrapup["referral_id"])
                                covers_int = wrapup_ref_plan.get("covers_interval")
                                self.weekly_service.record_weekly_wrapup_referral_delivery(
                                    cycle_id=clean_cycle_id,
                                    referral_id=ref_id_str,
                                    sprint_number=sprint_number,
                                    message_id=message_id,
                                    covers_interval=covers_int,
                                    sent_at_utc=turn_now_iso,
                                    commit=False,
                                )
                                if covers_int is not None and int(covers_int) >= 1:
                                    from app.services.clinical_automation_service import ClinicalAutomationService

                                    auto_svc = ClinicalAutomationService(
                                        db=self.db,
                                        gateway=self.gateway,
                                        now_provider=self.now_provider,
                                    )
                                    auto_svc.cancel_pending_referral_reminders(
                                        clean_cycle_id,
                                        referral_id=ref_id_str,
                                        reason="covered_by_weekly_wrapup",
                                        commit=False,
                                    )

                            # Re-verify cycle active status right before DB commit
                            fresh_cycle = self.cycle_repo.get_fresh(clean_cycle_id)
                            if fresh_cycle is None or fresh_cycle.status != "active":
                                self.db.rollback()
                                raise ConsiliumCycleInactiveError(
                                    f"Cannot commit weekly wrapup for inactive cycle '{clean_cycle_id}' (status='{getattr(fresh_cycle, 'status', None)}')."
                                )

                            self._verify_and_delete_cross_process_lease_uncommitted(
                                clean_cycle_id, lease_owner_id
                            )
                            self.db.commit()
                            break
                        except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                            self.db.rollback()
                            if persist_attempt < max_persist_retries:
                                continue
                            raise ReportVersionConflictError(
                                f"Concurrent persistence conflict during weekly wrapup for cycle '{clean_cycle_id}': {exc}"
                            ) from exc
                        except BaseException:
                            self.db.rollback()
                            raise

                    wrapup_chat_id = self.weekly_service.build_weekly_chat_id(
                        clean_cycle_id, sprint_number
                    )
                    if message_id and fresh_cycle is not None:
                        from app.services.user_notification_service import UserNotificationService

                        UserNotificationService(
                            db=self.db,
                            now_provider=self.now_provider,
                        ).emit_athena_proactive_message(
                            patient_id=fresh_cycle.patient_id,
                            cycle_id=clean_cycle_id,
                            chat_id=wrapup_chat_id,
                            message_id=message_id,
                        )

                    return AthenaChatResponse(
                        reply=clean_reply,
                        emergency_trigger=False,
                        emergency_notice=None,
                        cycle_id=clean_cycle_id,
                        sprint_day=7,
                        sprint_number=sprint_number,
                        message_id=message_id,
                        chat_id=wrapup_chat_id,
                        chat_type="weekly",
                        created_at=turn_now_iso,
                        question_id=None,
                        routine_question_status=None,
                        reminders_count=0,
                    )
                finally:
                    self._release_cross_process_lease_safe(clean_cycle_id, lease_owner_id)

        task = asyncio.create_task(_execute_shielded_wrapup())
        return await asyncio.shield(task)

    async def send_referral_followup_reminder(
        self,
        *,
        cycle_id: str,
        referral_id: str,
        target_interval: int = 1,
        idempotency_key: Optional[str] = None,
    ) -> Optional[AthenaChatResponse]:
        """
        Stage 8A.4: Sends Athena's server-scheduled 168-hour follow-up reminder message
        for an active, unconfirmed in-person medical referral.
        Invariants:
        1. Strictly server-scheduled; never invoked before 168 hours from `created_at_utc`.
        2. Skips with ZERO Gemini calls if the cycle is closed, the visit is already
           confirmed, or the target 168-hour interval was already covered.
        3. If Gemini fails, raises without incrementing `reminder_count` or persisting partial state.
        4. Fully idempotent across retries and concurrent workers.
        """
        clean_cycle_id = cycle_id.strip()
        clean_ref_id = referral_id.strip()
        eff_interval = max(1, int(target_interval))

        cycle = self.cycle_repo.get(clean_cycle_id)
        if cycle is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Medical cycle '{clean_cycle_id}' not found.",
            )
        if cycle.status != "active":
            return None

        clean_idem = (
            idempotency_key.strip()
            if (idempotency_key and idempotency_key.strip())
            else f"referral_reminder_{clean_cycle_id}_{clean_ref_id}_i{eff_interval}"
        )
        patient_id = cycle.patient_id
        payload_hash = hashlib.sha256(
            f"referral_reminder:{clean_cycle_id}:{clean_ref_id}:i{eff_interval}:{clean_idem}".encode("utf-8")
        ).hexdigest()

        async def _execute_shielded_referral_reminder() -> Optional[AthenaChatResponse]:
            async with self._get_cycle_lock(clean_cycle_id):
                fast_replay = self._check_existing_completed_turn_fresh(
                    cycle_id=clean_cycle_id,
                    idempotency_key=clean_idem,
                    event_type="referral_followup_reminder",
                )
                if fast_replay is not None:
                    return fast_replay

                lease_owner_id, waited_replay = await self._acquire_cross_process_lease_with_wait(
                    cycle_id=clean_cycle_id,
                    patient_id=patient_id,
                    operation="send_referral_followup_reminder",
                    idempotency_key=clean_idem,
                    payload_hash=payload_hash,
                    event_type="referral_followup_reminder",
                )
                if waited_replay is not None:
                    return waited_replay
                assert lease_owner_id is not None

                try:
                    post_lease_replay = self._check_existing_completed_turn_fresh(
                        cycle_id=clean_cycle_id,
                        idempotency_key=clean_idem,
                        event_type="referral_followup_reminder",
                    )
                    if post_lease_replay is not None:
                        return post_lease_replay

                    turn_dt = self._now_utc()
                    turn_now_iso = turn_dt.isoformat()

                    sched = self.weekly_service.get_referral_followup_reminder_schedule(
                        clean_cycle_id, as_of=turn_dt
                    )
                    if (
                        not sched.get("eligible")
                        or str(sched.get("referral_id") or "") != clean_ref_id
                        or not sched.get("is_due")
                        or int(sched.get("covered_up_to_interval") or 0) >= eff_interval
                    ):
                        return None

                    ref_state = self.weekly_service.get_referral_state_for_athena(clean_cycle_id)
                    if not ref_state.get("has_active_referral"):
                        return None

                    rem_cycle = self.cycle_repo.get(clean_cycle_id)
                    # Authoritative server-side NEO Cycle availability (mirrors P-32 / NeoCycleUiStateStore.resolveOffer:
                    # active non-pending source cycle + verified published CLIENT_FACING doctor document)
                    neo_cycle_available = False
                    if (
                        isinstance(ref_state, dict)
                        and rem_cycle is not None
                        and rem_cycle.status == "active"
                    ):
                        ref_doc_id = str(ref_state.get("document_report_id") or "").strip()
                        ref_doc_gen = str(ref_state.get("document_generation_state") or "").strip().lower()
                        ref_lifecycle = str(ref_state.get("lifecycle_status") or "").strip().lower()
                        neo_cycle_available = (
                            bool(ref_doc_id)
                            and ref_doc_gen in ("ready", "document_ready")
                            and ref_lifecycle in ("document_ready", "visit_confirmed")
                        )

                    reminder_number = int(ref_state.get("reminder_count") or 0) + 1
                    reminder_system_instruction, prompt = build_athena_referral_followup_reminder_prompt_parts(
                        referral_state=ref_state,
                        reminder_number=reminder_number,
                        neo_cycle_available=neo_cycle_available,
                    )

                    reminder_kwargs: Dict[str, Any] = {}
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "clinical_task"):
                        reminder_kwargs["clinical_task"] = GeminiClinicalTask.ATHENA_GREETING
                    if self._callable_accepts_kwarg(self.gateway.generate_structured, "system_instruction"):
                        reminder_kwargs["system_instruction"] = reminder_system_instruction
                    rem_patient_id = (
                        (rem_cycle.patient_id if rem_cycle is not None and rem_cycle.patient_id else None)
                        or "unassigned_patient"
                    )
                    rem_week_pre, _, _ = self.weekly_service.get_authoritative_calendar_schedule(
                        clean_cycle_id, as_of=turn_dt
                    )
                    rem_chat_id_pre = self.weekly_service.build_weekly_chat_id(clean_cycle_id, rem_week_pre)
                    with audit_scope(
                        patient_id=rem_patient_id,
                        cycle_id=clean_cycle_id,
                        sprint_id=f"sprint_{clean_cycle_id}_w{rem_week_pre}",
                        thread_id=rem_chat_id_pre,
                        stage="athena_referral_reminder",
                        prompt_builder="consilium_prompts.build_athena_referral_followup_reminder_prompt_parts",
                        audit_service=getattr(self.gateway, "audit_service", None),
                    ) as rem_audit_ctx:
                        reminder_output: AthenaReferralReminderOutput = await self._execute_with_lease_renewal(
                            clean_cycle_id,
                            lease_owner_id,
                            lambda: self.gateway.generate_structured(
                                prompt=prompt,
                                response_schema=AthenaReferralReminderOutput,
                                model=GeminiModelRole.FLASH,
                                **reminder_kwargs,
                            ),
                        )
                        reminder_audit_call_id = (
                            rem_audit_ctx.last_call_id or getattr(self.gateway, "last_call_id", None)
                        )
                    reminder_turn_model_id = resolve_gateway_report_model(
                        self.gateway,
                        GeminiModelRole.FLASH,
                        GeminiClinicalTask.ATHENA_GREETING,
                    )
                    clean_reply = reminder_output.message.strip()
                    if not clean_reply:
                        from app.services.gemini_gateway import GeminiGatewayError

                        raise GeminiGatewayError("Empty referral follow-up reminder message returned by Gemini Flash.")

                    message_id = f"msg_{uuid.uuid4().hex[:16]}"
                    auth_week, auth_day, _ = self.weekly_service.get_authoritative_calendar_schedule(
                        clean_cycle_id, as_of=turn_dt
                    )
                    max_persist_retries = 8
                    new_rem_count = reminder_number

                    for persist_attempt in range(max_persist_retries + 1):
                        if persist_attempt > 0:
                            self.db.rollback()
                            self.db.expire_all()
                            time.sleep(0.015 * persist_attempt)
                            bind = self.db.get_bind()
                            if bind is not None and bind.dialect.name == "sqlite":
                                self.db.execute(sql_text("BEGIN IMMEDIATE"))
                        elif not self.db.new and not self.db.dirty and not self.db.deleted:
                            self.db.expire_all()

                        try:
                            self._verify_cross_process_lease_owned(clean_cycle_id, lease_owner_id)

                            existing_turn = self._find_idempotent_turn(clean_cycle_id, clean_idem)
                            if existing_turn is not None:
                                self.db.rollback()
                                return existing_turn

                            curr_cycle = self.cycle_repo.get(clean_cycle_id)
                            if curr_cycle is None or curr_cycle.status != "active":
                                self.db.rollback()
                                return None

                            curr_sched = self.weekly_service.get_referral_followup_reminder_schedule(
                                clean_cycle_id, as_of=turn_dt
                            )
                            if (
                                not curr_sched.get("eligible")
                                or str(curr_sched.get("referral_id") or "") != clean_ref_id
                                or not curr_sched.get("is_due")
                                or int(curr_sched.get("covered_up_to_interval") or 0) >= eff_interval
                            ):
                                self.db.rollback()
                                return None

                            eff_sprint_id = self.weekly_service.resolve_active_sprint_id(
                                clean_cycle_id,
                                as_of=turn_dt,
                                commit=False,
                            )
                            base_turn_ver = self.report_repo.get_latest_version_number(
                                cycle_id=clean_cycle_id,
                                report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                                privacy_level=PrivacyLevel.SERVER_ONLY,
                            )
                            new_rem_count = int(curr_sched.get("reminder_count") or 0) + 1

                            self.weekly_service.save_athena_chat_message(
                                cycle_id=clean_cycle_id,
                                sender="curator",
                                text=clean_reply,
                                sprint_id=eff_sprint_id,
                                timestamp=turn_now_iso,
                                message_id=message_id,
                                model_id=reminder_turn_model_id,
                                commit=False,
                            )

                            self._save_idempotency_turn(
                                cycle_id=clean_cycle_id,
                                sprint_id=eff_sprint_id,
                                idempotency_key=clean_idem,
                                message_id=message_id,
                                reply=clean_reply,
                                emergency_trigger=False,
                                emergency_notice=None,
                                created_at=turn_now_iso,
                                sprint_day=auth_day,
                                sprint_number=auth_week,
                                event_type="referral_followup_reminder",
                                question_id=None,
                                routine_question_status=None,
                                reminders_count=new_rem_count,
                                expected_version=base_turn_ver + 1,
                                model_id=reminder_turn_model_id,
                                audit_call_id=reminder_audit_call_id,
                                commit=False,
                            )

                            self.weekly_service.record_referral_reminder_sent(
                                cycle_id=clean_cycle_id,
                                referral_id=clean_ref_id,
                                target_interval=eff_interval,
                                message_id=message_id,
                                sent_at_utc=turn_now_iso,
                                commit=False,
                            )

                            # Re-verify cycle active status right before DB commit
                            fresh_cycle = self.cycle_repo.get_fresh(clean_cycle_id)
                            if fresh_cycle is None or fresh_cycle.status != "active":
                                self.db.rollback()
                                return None

                            self._verify_and_delete_cross_process_lease_uncommitted(
                                clean_cycle_id, lease_owner_id
                            )
                            self.db.commit()
                            break
                        except (ReportVersionConflictError, IntegrityError, OperationalError) as exc:
                            self.db.rollback()
                            if persist_attempt < max_persist_retries:
                                continue
                            raise ReportVersionConflictError(
                                f"Concurrent persistence conflict during referral follow-up reminder for cycle '{clean_cycle_id}': {exc}"
                            ) from exc
                        except BaseException:
                            self.db.rollback()
                            raise

                    reminder_chat_id = self.weekly_service.build_weekly_chat_id(
                        clean_cycle_id, auth_week
                    )
                    if message_id and fresh_cycle is not None:
                        from app.services.user_notification_service import UserNotificationService

                        UserNotificationService(
                            db=self.db,
                            now_provider=self.now_provider,
                        ).emit_athena_proactive_message(
                            patient_id=fresh_cycle.patient_id,
                            cycle_id=clean_cycle_id,
                            chat_id=reminder_chat_id,
                            message_id=message_id,
                        )

                    return AthenaChatResponse(
                        reply=clean_reply,
                        emergency_trigger=False,
                        emergency_notice=None,
                        cycle_id=clean_cycle_id,
                        sprint_day=auth_day,
                        sprint_number=auth_week,
                        message_id=message_id,
                        chat_id=reminder_chat_id,
                        chat_type="weekly",
                        created_at=turn_now_iso,
                        question_id=None,
                        routine_question_status=None,
                        reminders_count=new_rem_count,
                    )
                finally:
                    self._release_cross_process_lease_safe(clean_cycle_id, lease_owner_id)

        task = asyncio.create_task(_execute_shielded_referral_reminder())
        return await asyncio.shield(task)

    def get_sanitized_history(
        self,
        *,
        patient_id: str,
        cycle_id: Optional[str] = None,
        chat_id: Optional[str] = None,
    ) -> AthenaChatHistoryResponse:
        """
        Retrieves sanitized chat history for the patient's active cycle (or specific chat_id).
        Contains strictly user and curator messages, never exposing internal clinical logs.
        Archived (ARCHIVED_READ_ONLY) chats remain readable.
        """
        clean_patient_id = patient_id.strip()
        if cycle_id is not None and cycle_id.strip():
            clean_cycle_id = cycle_id.strip()
            cycle = self.cycle_repo.get(clean_cycle_id)
            if cycle is None or cycle.patient_id != clean_patient_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Medical cycle '{clean_cycle_id}' not found for active patient.",
                )
        else:
            cycle, _ = self.cycle_repo.get_or_create_active_for_patient(clean_patient_id)

        clean_chat_id = chat_id.strip() if (chat_id is not None and chat_id.strip()) else None
        rollover_state = self.weekly_service.get_weekly_rollover_state(
            cycle.cycle_id, as_of=self._now_utc()
        )
        threads = list(rollover_state.get("threads") or self.weekly_service.get_chat_threads(cycle.cycle_id))
        active_thread = None
        if clean_chat_id:
            active_thread = next((t for t in threads if t.chat_id == clean_chat_id), None)
            if active_thread is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Athena chat thread '{clean_chat_id}' not found in cycle '{cycle.cycle_id}'.",
                )
        elif threads:
            auth_active_id = rollover_state.get("active_weekly_chat_id")
            if auth_active_id:
                active_thread = next((t for t in threads if t.chat_id == auth_active_id), None)
            if active_thread is None:
                active_thread = threads[-1]

        raw_messages = self.weekly_service.get_athena_chat_history(
            cycle.cycle_id, chat_id=clean_chat_id
        )

        sanitized_items = [
            AthenaChatMessageItem(
                message_id=(
                    str(m.get("message_id")).strip()
                    if (m.get("message_id") is not None and str(m.get("message_id")).strip())
                    else None
                ),
                sender=str(m.get("sender", "curator")),
                text=str(m.get("text", "")),
                timestamp=str(m.get("timestamp", "")),
                chat_id=str(m["chat_id"]) if m.get("chat_id") else None,
                chat_type=str(m["chat_type"]) if m.get("chat_type") else None,
                week_number=int(m["week_number"]) if m.get("week_number") is not None else None,
                calendar_day=int(m["calendar_day"]) if m.get("calendar_day") is not None else None,
                episode_id=str(m["episode_id"]) if m.get("episode_id") else None,
            )
            for m in raw_messages
            if isinstance(m, dict) and str(m.get("text", "")).strip()
        ]
        _, quota_status = self._get_quota_snapshot_for_turn(
            cycle_id=cycle.cycle_id,
            patient_id=clean_patient_id,
            as_of=self._now_utc(),
        )
        return AthenaChatHistoryResponse(
            cycle_id=cycle.cycle_id,
            messages=sanitized_items,
            chat_id=active_thread.chat_id if active_thread else clean_chat_id,
            chat_type=active_thread.chat_type.value if active_thread else None,
            thread_status=active_thread.status.value if active_thread else None,
            threads=threads,
            active_weekly_chat_id=rollover_state.get("active_weekly_chat_id"),
            active_weekly_week_number=rollover_state.get("active_weekly_week_number"),
            active_emergency_chat_id=rollover_state.get("active_emergency_chat_id"),
            weekly_rollover_pending=bool(rollover_state.get("weekly_rollover_pending", False)),
            weekly_rollover_status=rollover_state.get("weekly_rollover_status"),
            rollover_from_week=rollover_state.get("rollover_from_week"),
            rollover_to_week=rollover_state.get("rollover_to_week"),
            quota_status=quota_status,
        )

    def get_chat_threads_for_patient(
        self,
        *,
        patient_id: str,
        cycle_id: Optional[str] = None,
    ) -> AthenaChatThreadListResponse:
        """
        C5.4-C3-A: Returns the patient's weekly and emergency Athena chat threads,
        authoritative active weekly chat ID, and weekly rollover transition status.
        """
        clean_patient_id = patient_id.strip()
        if cycle_id is not None and cycle_id.strip():
            clean_cycle_id = cycle_id.strip()
            cycle = self.cycle_repo.get(clean_cycle_id)
            if cycle is None or cycle.patient_id != clean_patient_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Medical cycle '{clean_cycle_id}' not found for active patient.",
                )
        else:
            cycle, _ = self.cycle_repo.get_or_create_active_for_patient(clean_patient_id)

        now_dt = self._now_utc()
        rollover_state = self.weekly_service.get_weekly_rollover_state(
            cycle.cycle_id, as_of=now_dt
        )
        _, quota_status = self._get_quota_snapshot_for_turn(
            cycle_id=cycle.cycle_id,
            patient_id=clean_patient_id,
            as_of=now_dt,
        )
        threads = list(rollover_state.get("threads") or self.weekly_service.get_chat_threads(cycle.cycle_id))
        return AthenaChatThreadListResponse(
            cycle_id=cycle.cycle_id,
            threads=threads,
            active_weekly_chat_id=rollover_state.get("active_weekly_chat_id"),
            active_weekly_week_number=rollover_state.get("active_weekly_week_number"),
            active_emergency_chat_id=rollover_state.get("active_emergency_chat_id"),
            weekly_rollover_pending=bool(rollover_state.get("weekly_rollover_pending", False)),
            weekly_rollover_status=rollover_state.get("weekly_rollover_status"),
            rollover_from_week=rollover_state.get("rollover_from_week"),
            rollover_to_week=rollover_state.get("rollover_to_week"),
            quota_status=quota_status,
        )

    def get_latest_curator_message_id(self, cycle_id: str) -> Optional[str]:
        """
        Returns the stable `message_id` of the latest committed, patient-visible
        Athena ('curator') message for `cycle_id` in authoritative server history order.
        """
        return self.weekly_service.get_latest_curator_message_id(cycle_id)

    # ==========================================================================
    # INTERNAL HELPERS
    # ==========================================================================

    def find_existing_post_primary_initial_greeting(
        self, cycle_id: str
    ) -> Optional[AthenaChatResponse]:
        """
        Checks if a valid post-Primary Consilium `initial_greeting` turn and schedule
        anchor T0 already exist for `cycle_id`. If so, returns the existing response
        so neither the automation worker nor client retries ever duplicate the initial
        greeting or shift T0.
        """
        from app.services.primary_consilium_service import PrimaryConsiliumService

        primary_service = PrimaryConsiliumService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        if not primary_service.is_primary_consilium_completed(cycle_id):
            return None

        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            return None

        anchor_iso = anchor_dt.isoformat()
        turn_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )
        for r in reversed(turn_reports):
            content = r.content or {}
            ev_type = content.get("event_type")
            idem_key = str(content.get("idempotency_key") or "")
            created_at_str = str(content.get("created_at") or "")
            if (
                ev_type == "initial_greeting"
                or idem_key.startswith(POST_PRIMARY_INIT_IDEMPOTENCY_PREFIX)
                or created_at_str == anchor_iso
            ):
                eff_w_init = int(content.get("sprint_number") or 1)
                return AthenaChatResponse(
                    reply=str(content.get("reply", "")),
                    emergency_trigger=bool(content.get("emergency_trigger", False)),
                    emergency_notice=content.get("emergency_notice"),
                    cycle_id=cycle_id,
                    sprint_day=content.get("sprint_day"),
                    sprint_number=content.get("sprint_number"),
                    message_id=str(content.get("message_id", r.report_id)),
                    created_at=created_at_str or r.created_at.isoformat(),
                    question_id=content.get("question_id"),
                    routine_question_status=content.get("routine_question_status", "unanswered"),
                    reminders_count=content.get("reminders_count", 0),
                    chat_id=content.get("chat_id") or self.weekly_service.build_weekly_chat_id(cycle_id, eff_w_init),
                    chat_type=content.get("chat_type") or "weekly",
                )

        # Fallback if an initial_greeting after Primary was saved in chat history without a turn report
        history = self.weekly_service.get_athena_chat_history(cycle_id)
        for idx, msg in enumerate(history):
            if (
                isinstance(msg, dict)
                and msg.get("sender") == "user"
                and msg.get("text") in (
                    "[Initialization]: First introduction",
                    "[Initialization]: Neo reassessment introduction",
                )
                and idx + 1 < len(history)
            ):
                reply_msg = history[idx + 1]
                if isinstance(reply_msg, dict) and reply_msg.get("sender") == "curator":
                    ts = str(reply_msg.get("timestamp") or anchor_iso)
                    return AthenaChatResponse(
                        reply=str(reply_msg.get("text", "")),
                        emergency_trigger=False,
                        emergency_notice=None,
                        cycle_id=cycle_id,
                        sprint_day=1,
                        sprint_number=1,
                        message_id=str(
                            reply_msg.get("message_id") or f"msg_reused_{cycle_id[:16]}"
                        ),
                        created_at=ts,
                        chat_id=self.weekly_service.build_weekly_chat_id(cycle_id, 1),
                        chat_type="weekly",
                    )
        return None

    def _is_neo_cycle(self, cycle_id: str) -> bool:
        """
        Determines whether `cycle_id` is a Neo reassessment cycle.
        Checks for `neo_cycle_lineage` or `neo_consilium_execution_log` server-only reports.
        """
        lineage = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="neo_cycle_lineage",
        )
        if lineage:
            return True
        neo_logs = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type="neo_consilium_execution_log",
        )
        return len(neo_logs) > 0

    def _is_server_daily_questions_policy_active(self) -> bool:
        """
        Determines whether the C3-C3.B server-owned daily session scheduling policy
        (`AEGIS_ENABLE_SERVER_DAILY_QUESTIONS=True` and `AEGIS_ENABLE_WEEKLY_PLAN=True`)
        is active in the current service, settings, or FastAPI app state.
        """
        from app.config import settings

        eff_server_daily = self.enable_server_daily_questions
        if eff_server_daily is None:
            eff_server_daily = bool(getattr(settings, "enable_server_daily_questions", False))
            if not eff_server_daily:
                try:
                    from app.main import app as fastapi_app

                    worker = getattr(fastapi_app.state, "automation_worker", None)
                    eff_server_daily = bool(
                        getattr(fastapi_app.state, "enable_server_daily_questions", False)
                        or (worker is not None and getattr(worker, "enable_server_daily_questions", False))
                    )
                except Exception:
                    pass

        eff_weekly_plan = self.enable_weekly_plan
        if eff_weekly_plan is None:
            eff_weekly_plan = bool(getattr(settings, "enable_weekly_plan", False))
            if not eff_weekly_plan:
                try:
                    from app.main import app as fastapi_app

                    worker = getattr(fastapi_app.state, "automation_worker", None)
                    eff_weekly_plan = bool(
                        getattr(fastapi_app.state, "enable_weekly_plan", False)
                        or (worker is not None and getattr(worker, "enable_weekly_plan", False))
                    )
                except Exception:
                    pass

        return bool(eff_server_daily and eff_weekly_plan)

    def _enforce_server_daily_session_cooldown_if_active(
        self,
        *,
        cycle_id: str,
        as_of: datetime,
    ) -> None:
        """
        C3-C3.B.1 Cutover Timing Guard:
        When server-owned daily session scheduling is active (`AEGIS_ENABLE_SERVER_DAILY_QUESTIONS=True`
        and `AEGIS_ENABLE_WEEKLY_PLAN=True`), prevents a direct legacy Flutter `daily_pulse`
        (20h + local midnight) from bypassing the authoritative server 24-hour cooldown
        measured from the FIRST question of the previous daily session.
        """
        if not self._is_server_daily_questions_policy_active():
            return

        anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
        if anchor_dt is None:
            return

        from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService

        plan_svc = AthenaWeeklyPlanService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        if plan_svc.get_active_weekly_plan(cycle_id) is None:
            return
        elapsed_seconds = (as_of - anchor_dt).total_seconds()
        k = int(elapsed_seconds // 86400)
        window_start_utc = anchor_dt + timedelta(days=max(0, k))

        prev_first_q_dt = plan_svc.get_latest_session_first_question_timestamp(
            cycle_id, before_or_at=as_of
        )
        min_next_session_dt = (
            prev_first_q_dt + timedelta(hours=24)
            if prev_first_q_dt is not None
            else anchor_dt + timedelta(hours=24)
        )
        eligible_start_dt = max(window_start_utc, min_next_session_dt)

        if as_of < eligible_start_dt:
            ref_iso = prev_first_q_dt.isoformat() if prev_first_q_dt is not None else anchor_dt.isoformat()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Cannot start new daily session before 24-hour cooldown from previous session's "
                    f"first question ({ref_iso}); eligible_start_utc is {eligible_start_dt.isoformat()} "
                    f"(current time: {as_of.isoformat()})."
                ),
            )

    def _find_existing_daily_session_turn(
        self,
        *,
        cycle_id: str,
        sprint_number: Optional[int],
        sprint_day: Optional[int],
        auth_week: Optional[int],
        auth_day: Optional[int],
        as_of: Optional[datetime] = None,
    ) -> Optional[AthenaChatResponse]:
        """
        Checks if a daily session-opening turn (`daily_pulse` or `first_planned_question`)
        has already completed for `(sprint_number, sprint_day)` / current 24h calendar window.
        Prevents duplicate daily session questions when the server automation worker,
        legacy Flutter AthenaTriggerService, or multiple devices trigger in parallel.
        """
        eff_w = sprint_number or auth_week or 1
        eff_d = sprint_day or auth_day or 1
        canonical_key = f"athena_daily_pulse_{cycle_id}_w{eff_w}_d{eff_d}"

        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )
        if not reports:
            return None

        # 1. Check canonical daily pulse idempotency key (only matching daily_pulse/first_planned_question)
        for r in reports:
            c = r.content or {}
            if c.get("idempotency_key") == canonical_key and c.get("event_type") in (
                "daily_pulse",
                "first_planned_question",
            ):
                w_num = int(c.get("sprint_number") or eff_w or 1)
                return AthenaChatResponse(
                    reply=str(c.get("reply", "")),
                    emergency_trigger=bool(c.get("emergency_trigger", False)),
                    emergency_notice=c.get("emergency_notice"),
                    cycle_id=cycle_id,
                    sprint_day=c.get("sprint_day"),
                    sprint_number=c.get("sprint_number"),
                    message_id=str(c.get("message_id", r.report_id)),
                    created_at=str(c.get("created_at", r.created_at.isoformat())),
                    question_id=c.get("question_id"),
                    routine_question_status=c.get("routine_question_status"),
                    reminders_count=c.get("reminders_count"),
                    chat_id=c.get("chat_id") or self.weekly_service.build_weekly_chat_id(cycle_id, w_num),
                    chat_type=c.get("chat_type") or "weekly",
                )

        # 2. On Week 1 Day 1, if first_planned_question already executed, reuse it
        if eff_w == 1 and eff_d == 1:
            first_q_key = f"first_planned_q_{cycle_id}"
            for r in reports:
                c = r.content or {}
                if c.get("idempotency_key") == first_q_key and c.get("event_type") == "first_planned_question":
                    return AthenaChatResponse(
                        reply=str(c.get("reply", "")),
                        emergency_trigger=bool(c.get("emergency_trigger", False)),
                        emergency_notice=c.get("emergency_notice"),
                        cycle_id=cycle_id,
                        sprint_day=c.get("sprint_day"),
                        sprint_number=c.get("sprint_number"),
                        message_id=str(c.get("message_id", r.report_id)),
                        created_at=str(c.get("created_at", r.created_at.isoformat())),
                        question_id=c.get("question_id"),
                        routine_question_status=c.get("routine_question_status"),
                        reminders_count=c.get("reminders_count"),
                        chat_id=c.get("chat_id") or self.weekly_service.build_weekly_chat_id(cycle_id, 1),
                        chat_type=c.get("chat_type") or "weekly",
                    )

        # 3. Check if any session-opening turn already ran in the current authoritative 24h window
        if auth_week is not None and auth_day is not None and eff_w == auth_week and eff_d == auth_day:
            anchor_dt = self.weekly_service.find_schedule_anchor_timestamp(cycle_id)
            if anchor_dt is not None:
                k = (auth_week - 1) * 7 + (auth_day - 1)
                win_start = anchor_dt + timedelta(days=k)
                win_end = anchor_dt + timedelta(days=k + 1)
                for r in reports:
                    c = r.content or {}
                    ev = c.get("event_type")
                    if ev not in ("daily_pulse", "first_planned_question"):
                        continue
                    # Only match session-opening turns that asked a routine question or matched (eff_w, eff_d)
                    if c.get("sprint_number") != eff_w or c.get("sprint_day") != eff_d:
                        continue
                    ts_str = c.get("created_at")
                    t_dt: Optional[datetime] = None
                    if ts_str:
                        try:
                            t_dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
                            if t_dt.tzinfo is None:
                                t_dt = t_dt.replace(tzinfo=timezone.utc)
                        except Exception:
                            t_dt = None
                    if t_dt is None and r.created_at is not None:
                        t_dt = (
                            r.created_at.replace(tzinfo=timezone.utc)
                            if r.created_at.tzinfo is None
                            else r.created_at.astimezone(timezone.utc)
                        )
                    if t_dt is not None and (win_start <= t_dt < win_end):
                        w_num = int(c.get("sprint_number") or eff_w or 1)
                        return AthenaChatResponse(
                            reply=str(c.get("reply", "")),
                            emergency_trigger=bool(c.get("emergency_trigger", False)),
                            emergency_notice=c.get("emergency_notice"),
                            cycle_id=cycle_id,
                            sprint_day=c.get("sprint_day"),
                            sprint_number=c.get("sprint_number"),
                            message_id=str(c.get("message_id", r.report_id)),
                            created_at=str(c.get("created_at", r.created_at.isoformat())),
                            question_id=c.get("question_id"),
                            routine_question_status=c.get("routine_question_status"),
                            reminders_count=c.get("reminders_count"),
                            chat_id=c.get("chat_id") or self.weekly_service.build_weekly_chat_id(cycle_id, w_num),
                            chat_type=c.get("chat_type") or "weekly",
                        )
        return None

    def _find_idempotent_turn(self, cycle_id: str, idempotency_key: str) -> Optional[AthenaChatResponse]:
        reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
        )
        for r in reports:
            content = r.content or {}
            if content.get("idempotency_key") == idempotency_key:
                raw_trans = content.get("emergency_transition")
                trans_obj: Optional[AthenaEmergencyTransitionContract] = None
                if isinstance(raw_trans, dict):
                    try:
                        trans_obj = AthenaEmergencyTransitionContract.model_validate(raw_trans)
                    except Exception:
                        trans_obj = None
                raw_q_status = content.get("quota_status")
                q_status_obj: Optional[AthenaDailyQuotaStatusResponse] = None
                if isinstance(raw_q_status, dict):
                    try:
                        q_status_obj = AthenaDailyQuotaStatusResponse.model_validate(raw_q_status)
                    except Exception:
                        q_status_obj = None
                limit_val = int(content.get("daily_message_limit", DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT))
                used_val = int(content.get("daily_messages_used", 0))
                rem_val = int(content.get("daily_messages_remaining", max(0, limit_val - used_val)))
                q_date = content.get("quota_local_date")
                q_tz = content.get("quota_timezone")
                q_resets = content.get("quota_resets_at_utc")
                return AthenaChatResponse(
                    reply=str(content.get("reply", "")),
                    emergency_trigger=bool(content.get("emergency_trigger", False)),
                    emergency_notice=content.get("emergency_notice"),
                    cycle_id=cycle_id,
                    sprint_day=content.get("sprint_day"),
                    sprint_number=content.get("sprint_number"),
                    message_id=str(content.get("message_id", r.report_id)),
                    user_message_id=content.get("user_message_id"),
                    chat_id=content.get("chat_id"),
                    chat_type=content.get("chat_type"),
                    episode_id=content.get("episode_id"),
                    emergency_transition_required=bool(content.get("emergency_transition_required", False)),
                    target_chat_id=content.get("target_chat_id"),
                    delay_seconds=content.get("delay_seconds"),
                    source_chat_id=content.get("source_chat_id"),
                    transfer_message_id=content.get("transfer_message_id"),
                    emergency_transition=trans_obj,
                    clinical_task=content.get("clinical_task"),
                    episode_status=content.get("episode_status"),
                    episode_resolution_state=content.get("episode_resolution_state"),
                    created_at=str(content.get("created_at", r.created_at.isoformat())),
                    question_id=content.get("question_id"),
                    routine_question_status=content.get("routine_question_status"),
                    reminders_count=content.get("reminders_count"),
                    daily_message_limit=limit_val,
                    daily_messages_used=used_val,
                    daily_messages_remaining=rem_val,
                    quota_local_date=q_date,
                    quota_timezone=q_tz,
                    quota_resets_at_utc=q_resets,
                    used=used_val,
                    limit=limit_val,
                    remaining=rem_val,
                    quota_date=q_date,
                    timezone=q_tz,
                    resets_at_utc=q_resets,
                    quota_exceeded=bool(content.get("quota_exceeded", False)),
                    message_counted=bool(content.get("message_counted", False)),
                    free_first_answer_applied=bool(content.get("free_first_answer_applied", False)),
                    message_intents=list(content.get("message_intents") or []),
                    related_question_id=content.get("related_question_id"),
                    related_goal_id=content.get("related_goal_id"),
                    quota_status=q_status_obj,
                )
        return None

    def _save_idempotency_turn(
        self,
        *,
        cycle_id: str,
        sprint_id: Optional[str],
        idempotency_key: str,
        message_id: str,
        reply: str,
        emergency_trigger: bool,
        emergency_notice: Optional[str],
        created_at: str,
        sprint_day: Optional[int],
        sprint_number: Optional[int] = None,
        event_type: Optional[str] = None,
        question_id: Optional[str] = None,
        routine_question_status: Optional[str] = None,
        reminders_count: Optional[int] = None,
        user_message_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        chat_type: Optional[str] = None,
        episode_id: Optional[str] = None,
        emergency_transition_required: bool = False,
        target_chat_id: Optional[str] = None,
        delay_seconds: Optional[int] = None,
        source_chat_id: Optional[str] = None,
        transfer_message_id: Optional[str] = None,
        emergency_transition: Optional[Dict[str, Any]] = None,
        clinical_task: Optional[str] = None,
        episode_status: Optional[str] = None,
        episode_resolution_state: Optional[str] = None,
        clinical_log_report_id: Optional[str] = None,
        audit_call_id: Optional[str] = None,
        daily_message_limit: int = DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT,
        daily_messages_used: int = 0,
        daily_messages_remaining: int = DEFAULT_DAILY_REGULAR_MESSAGE_LIMIT,
        quota_local_date: Optional[str] = None,
        quota_timezone: Optional[str] = None,
        quota_resets_at_utc: Optional[str] = None,
        quota_exceeded: bool = False,
        message_counted: bool = False,
        free_first_answer_applied: bool = False,
        message_intents: Optional[List[str]] = None,
        related_question_id: Optional[str] = None,
        related_goal_id: Optional[str] = None,
        quota_status: Optional[Dict[str, Any]] = None,
        expected_version: Optional[int] = None,
        model_id: Optional[str] = None,
        commit: bool = True,
    ) -> ModelReport:
        resolved_expected_ver = expected_version
        if resolved_expected_ver is None and not commit:
            latest_ver = self.report_repo.get_latest_version_number(
                cycle_id=cycle_id,
                report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                privacy_level=PrivacyLevel.SERVER_ONLY,
            )
            resolved_expected_ver = latest_ver + 1

        eff_model_id = model_id or resolve_gateway_report_model(
            self.gateway,
            GeminiModelRole.FLASH,
            GeminiClinicalTask.ATHENA_CHAT_TURN,
        )

        payload: Dict[str, Any] = {
            "agent_role": AegisAgentRole.ATHENA_CURATOR.value,
            "idempotency_key": idempotency_key,
            "event_type": event_type,
            "message_id": message_id,
            "reply": reply,
            "emergency_trigger": emergency_trigger,
            "emergency_notice": emergency_notice,
            "created_at": created_at,
            "sprint_day": sprint_day,
            "sprint_number": sprint_number,
            "question_id": question_id,
            "routine_question_status": routine_question_status,
            "reminders_count": reminders_count,
            "emergency_transition_required": bool(emergency_transition_required),
            "daily_message_limit": int(daily_message_limit),
            "daily_messages_used": int(daily_messages_used),
            "daily_messages_remaining": int(daily_messages_remaining),
            "quota_local_date": quota_local_date,
            "quota_timezone": quota_timezone,
            "quota_resets_at_utc": quota_resets_at_utc,
            "quota_exceeded": bool(quota_exceeded),
            "message_counted": bool(message_counted),
            "free_first_answer_applied": bool(free_first_answer_applied),
            "message_intents": list(message_intents or []),
            "related_question_id": related_question_id,
            "related_goal_id": related_goal_id,
        }
        if quota_status is not None:
            payload["quota_status"] = quota_status
        if user_message_id:
            payload["user_message_id"] = user_message_id
        if chat_id:
            payload["chat_id"] = chat_id
        if chat_type:
            payload["chat_type"] = chat_type
        if episode_id:
            payload["episode_id"] = episode_id
        if target_chat_id:
            payload["target_chat_id"] = target_chat_id
        if delay_seconds is not None:
            payload["delay_seconds"] = delay_seconds
        if source_chat_id:
            payload["source_chat_id"] = source_chat_id
        if transfer_message_id:
            payload["transfer_message_id"] = transfer_message_id
        if emergency_transition:
            payload["emergency_transition"] = emergency_transition
        if clinical_task:
            payload["clinical_task"] = clinical_task
        if episode_status:
            payload["episode_status"] = episode_status
        if episode_resolution_state:
            payload["episode_resolution_state"] = episode_resolution_state
        if clinical_log_report_id:
            payload["clinical_log_report_id"] = clinical_log_report_id
        if audit_call_id:
            payload["audit_call_id"] = audit_call_id
            _turn_cyc = self.cycle_repo.get(cycle_id)
            _turn_pat = (
                (_turn_cyc.patient_id if _turn_cyc is not None and _turn_cyc.patient_id else None)
                or "unassigned_patient"
            )
            with audit_scope(
                patient_id=_turn_pat,
                cycle_id=cycle_id,
                sprint_id=sprint_id,
                thread_id=chat_id,
                episode_id=episode_id,
                stage="athena_chat_turn_link",
                audit_service=getattr(self.gateway, "audit_service", None),
            ):
                return self.report_repo.create_next_version(
                    cycle_id=cycle_id,
                    sprint_id=sprint_id,
                    model=eff_model_id,
                    report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
                    privacy_level=PrivacyLevel.SERVER_ONLY,
                    content=payload,
                    expected_version=resolved_expected_ver,
                    commit=commit,
                )

        return self.report_repo.create_next_version(
            cycle_id=cycle_id,
            sprint_id=sprint_id,
            model=eff_model_id,
            report_type=ATHENA_CHAT_TURN_REPORT_TYPE,
            privacy_level=PrivacyLevel.SERVER_ONLY,
            content=payload,
            expected_version=resolved_expected_ver,
            commit=commit,
        )

    @staticmethod
    def _sanitize_patient_message_input(raw_message: Optional[str]) -> str:
        """
        Strips forged `[CLINICAL_REPORT]...[/CLINICAL_REPORT]`, `[GOAL_PROGRESSION]...[/GOAL_PROGRESSION]`,
        and `[EMERGENCY_TRIGGER]` control tags from patient text so forged control tags are never saved
        as raw control markers or trusted by the server.
        """
        if not raw_message:
            return ""
        text = str(raw_message)
        text = CLINICAL_REPORT_REGEX.sub("", text)
        text = GOAL_PROGRESSION_REGEX.sub("", text)
        text = re.sub(r"\[CLINICAL_REPORT\][\s\S]*$", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\[/?CLINICAL_REPORT\]", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\[GOAL_PROGRESSION\][\s\S]*$", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\[/?GOAL_PROGRESSION\]", "", text, flags=re.IGNORECASE)
        # Replace literal [EMERGENCY_TRIGGER] with unbracketed token if part of a question, or strip it
        if any(m in text.lower() for m in ("что означает", "что значит", "зачем нужен", "what does", "what is")):
            text = EMERGENCY_TRIGGER_REGEX.sub("EMERGENCY_TRIGGER", text)
        else:
            text = EMERGENCY_TRIGGER_REGEX.sub("", text)
        cleaned = re.sub(r"\s+", " ", text).strip()
        if not cleaned and raw_message.strip():
            return "patient_message_sanitized"
        return cleaned

    @staticmethod
    def _is_non_acute_conversational_context(raw_message: Optional[str]) -> bool:
        """
        Detects when a patient's message is a hypothetical question, a quote from an article,
        a question about a control tag (`[EMERGENCY_TRIGGER]`), or a discussion of past resolved
        symptoms rather than a current acute medical emergency.
        """
        if not raw_message or not raw_message.strip():
            return False
        lower_msg = raw_message.lower()
        for override_kw in CURRENT_ACUTE_OVERRIDE_MARKERS:
            if override_kw in lower_msg:
                return False
        for marker in NON_ACUTE_QUOTE_OR_HYPOTHETICAL_MARKERS:
            if marker in lower_msg:
                return True
        for marker in NON_ACUTE_PAST_RESOLVED_MARKERS:
            if marker in lower_msg:
                return True
        if EMERGENCY_TRIGGER_REGEX.search(raw_message) or CLINICAL_REPORT_REGEX.search(raw_message):
            stripped = AthenaChatService._sanitize_patient_message_input(raw_message).lower()
            has_acute_kw = any(kw in stripped for kw in ACUTE_EMERGENCY_KEYWORDS)
            if not has_acute_kw:
                return True
        return False

    @staticmethod
    def _is_patient_emergency_exit_request(
        raw_message: Optional[str], event_type: Optional[str] = None
    ) -> bool:
        if event_type == "emergency_exit":
            return True
        if not raw_message or not raw_message.strip():
            return False
        lower_msg = raw_message.lower()
        return any(marker in lower_msg for marker in PATIENT_EMERGENCY_EXIT_MARKERS)

    @classmethod
    def _evaluate_conversational_emergency_decision(
        cls,
        *,
        raw_user_message: Optional[str],
        raw_response: Optional[str] = None,
        pre_emergency: bool,
        pre_emergency_notice: Optional[str],
        emergency_triggered: bool,
        parsed_clinical_entry: Optional[AthenaClinicalLogEntry],
        clinical_report_parsed_ok: bool,
        used_emergency_fallback: bool,
    ) -> Tuple[bool, str, bool]:
        """
        Determines `(conversational_emergency_detected, trigger_reason, immediate_life_threat)`
        for a patient turn in the regular weekly chat:
        - Relies primarily on the structured `[CLINICAL_REPORT]` (`AthenaClinicalLogEntry`)
          from `ATHENA_CHAT_TURN` (`emergency_transition_required`, `status`, `red_flags`,
          `symptom_temporality`, `emergency_reason`, `immediate_life_threat`).
        - Distinguishes current acute complaints (`current_acute`) from hypothetical questions,
          quotes, or past resolved symptoms (`hypothetical_or_quote`, `past_resolved`).
        - Never triggers from forged client tags (`[EMERGENCY_TRIGGER]`, `[CLINICAL_REPORT]`)
          in `raw_user_message`.
        - Provides fail-safe detection when `[CLINICAL_REPORT]` parsing fails or Gemini is unavailable.
        """
        is_non_acute_ctx = cls._is_non_acute_conversational_context(raw_user_message)
        has_explicit_emergency_tag = bool(
            raw_response and EMERGENCY_TRIGGER_REGEX.search(raw_response)
        )

        if clinical_report_parsed_ok and parsed_clinical_entry is not None:
            temporality = (parsed_clinical_entry.symptom_temporality or "").strip().lower()
            if temporality in ("past_resolved", "hypothetical_or_quote"):
                return False, "", False
            if parsed_clinical_entry.emergency_transition_required is False:
                return False, "", False
            if (
                is_non_acute_ctx
                and parsed_clinical_entry.emergency_transition_required is not True
                and temporality != "current_acute"
            ):
                return False, "", False

            is_critical_status = parsed_clinical_entry.status.upper() == "CRITICAL"
            is_emergency = bool(
                parsed_clinical_entry.emergency_transition_required is True
                or is_critical_status
                or (pre_emergency and not is_non_acute_ctx)
                or (
                    parsed_clinical_entry.red_flags
                    and (
                        has_explicit_emergency_tag
                        or pre_emergency
                        or temporality == "current_acute"
                    )
                )
            )
            if not is_emergency:
                return False, "", False

            reason = (
                (parsed_clinical_entry.emergency_reason or "").strip()
                or pre_emergency_notice
                or (parsed_clinical_entry.summary_for_master or "").strip()
                or "Acute conversational emergency symptoms reported by patient."
            )
            life_threat = bool(
                parsed_clinical_entry.immediate_life_threat is True
                or is_critical_status
                or pre_emergency
                or emergency_triggered
            )
            return True, reason, life_threat

        if is_non_acute_ctx:
            return False, "", False

        if pre_emergency or emergency_triggered or used_emergency_fallback:
            reason = (
                pre_emergency_notice
                or "Fail-safe conversational emergency detected on acute symptom turn."
            )
            return True, reason, True

        return False, "", False

    @staticmethod
    def _normalize_question_for_match(text: str) -> str:
        collapsed = re.sub(r"\s+", " ", (text or "").strip()).lower()
        return collapsed.strip(" \t\r\n?!.,;:\"'«»()[]—–-")

    @staticmethod
    def _split_reply_sentences(text: str) -> List[str]:
        """Splits a reply into ordered sentence segments while preserving terminal punctuation."""
        if not text or not text.strip():
            return []
        segments: List[str] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            parts = re.split(r"(?<=[.!?])\s+", line)
            for part in parts:
                cleaned = part.strip()
                if cleaned:
                    segments.append(cleaned)
        return segments

    @classmethod
    def _extract_visible_questions(cls, text: str) -> List[str]:
        return [seg for seg in cls._split_reply_sentences(text) if seg.rstrip().endswith("?")]

    @classmethod
    def _sanitize_unregistered_planned_question_reply(
        cls,
        clean_reply: str,
        *,
        is_mixed_intent: bool = False,
        independent_question_component: Optional[str] = None,
        planned_clarifying_question: Optional[str] = None,
        disallowed_next_action: Optional[str] = None,
    ) -> str:
        """
        Prevents an unregistered planned question (or disallowed next-goal transition) from
        remaining visible in the user's reply when Backend does NOT register a new routine
        question (invalid/missing GOAL_PROGRESSION, disallowed `ask_next_goal`, or server-limit
        downgrade of `clarify`).
        - Preserves declarative acknowledgments and substantive answers to independent user
          questions on mixed-intent turns whenever they can be cleanly separated.
        - Falls back to `UNREGISTERED_GOAL_PROGRESSION_FALLBACK_REPLY` if safe separation is
          not possible, without inventing medical content.
        """
        if not clean_reply or not clean_reply.strip():
            return UNREGISTERED_GOAL_PROGRESSION_FALLBACK_REPLY

        # On a pure routine turn where the model attempted disallowed `ask_next_goal`,
        # replace with neutral wrap-up so no next-goal prompt leaks to the user.
        if disallowed_next_action == "ask_next_goal" and not is_mixed_intent:
            return UNREGISTERED_GOAL_PROGRESSION_FALLBACK_REPLY

        sentences = cls._split_reply_sentences(clean_reply)
        if not sentences:
            return UNREGISTERED_GOAL_PROGRESSION_FALLBACK_REPLY

        has_any_question = any(s.rstrip().endswith("?") for s in sentences)
        if not has_any_question and disallowed_next_action != "ask_next_goal":
            return clean_reply

        norm_planned_cq = (
            cls._normalize_question_for_match(planned_clarifying_question)
            if isinstance(planned_clarifying_question, str) and planned_clarifying_question.strip()
            else ""
        )

        # Extract topic tokens from the independent user question (if mixed-intent) so we don't
        # blindly strip an independent-question-related sentence while removing planned follow-ups.
        indep_tokens: set[str] = set()
        if is_mixed_intent and isinstance(independent_question_component, str) and independent_question_component.strip():
            indep_tokens = {
                t
                for t in re.findall(r"[a-zа-яё0-9]+", independent_question_component.lower())
                if len(t) >= 4
            }

        kept: List[str] = []
        for idx, sent in enumerate(sentences):
            is_q = sent.rstrip().endswith("?")
            if not is_q:
                kept.append(sent)
                continue

            norm_s = cls._normalize_question_for_match(sent)
            matches_planned_cq = bool(
                norm_planned_cq
                and (
                    norm_planned_cq == norm_s
                    or (len(norm_planned_cq) >= 8 and norm_planned_cq in norm_s)
                    or (len(norm_s) >= 8 and norm_s in norm_planned_cq)
                )
            )
            if matches_planned_cq:
                # Drop any immediately preceding dangling colon intro (e.g. "Next question:")
                if kept and kept[-1].rstrip().endswith(":"):
                    kept.pop()
                continue

            if is_mixed_intent:
                is_trailing_q = idx == len(sentences) - 1
                sent_tokens = {
                    t for t in re.findall(r"[a-zа-яё0-9]+", sent.lower()) if len(t) >= 4
                }
                relates_to_indep = bool(indep_tokens and (sent_tokens & indep_tokens))
                # On mixed-intent turns, keep non-trailing questions that directly relate to
                # the independent question; drop trailing/unrelated unregistered planned questions.
                if relates_to_indep and not is_trailing_q and disallowed_next_action != "ask_next_goal":
                    kept.append(sent)
                else:
                    if kept and kept[-1].rstrip().endswith(":"):
                        kept.pop()
                continue

            # Non-mixed-intent turn: drop unregistered question sentences and dangling colon intros
            if kept and kept[-1].rstrip().endswith(":"):
                kept.pop()

        rejoined = " ".join(kept).strip()
        if len(rejoined) >= 15 and not rejoined.rstrip().endswith(":"):
            return rejoined
        return UNREGISTERED_GOAL_PROGRESSION_FALLBACK_REPLY

    @classmethod
    def _validate_goal_progression_payload(
        cls,
        parsed_prog: Any,
        expected_goal_id: str,
        *,
        visible_reply: Optional[str] = None,
    ) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        """
        Strictly validates parsed `[GOAL_PROGRESSION]` JSON before any state transition.
        Prevents false goal completion on missing, corrupted, non-boolean, mismatched, or
        contradictory payloads, blocks disallowed `ask_next_goal` transitions in P-14, and
        verifies consistency between `clarifying_question` and the actual question in
        `visible_reply` when `decision == "clarify"`.
        """
        if not isinstance(parsed_prog, dict) or not parsed_prog:
            return False, None, "missing_or_empty_goal_progression"

        raw_goal_id = parsed_prog.get("goal_id")
        if not isinstance(raw_goal_id, str) or raw_goal_id.strip() != expected_goal_id.strip():
            return (
                False,
                None,
                f"goal_id_mismatch(expected={expected_goal_id!r}, got={raw_goal_id!r})",
            )

        if "is_sufficient" not in parsed_prog:
            return False, None, "missing_is_sufficient"
        raw_is_sufficient = parsed_prog.get("is_sufficient")
        if type(raw_is_sufficient) is not bool:
            return (
                False,
                None,
                f"invalid_is_sufficient_type({type(raw_is_sufficient).__name__})",
            )

        raw_decision = parsed_prog.get("decision")
        if not isinstance(raw_decision, str):
            return False, None, "missing_or_invalid_decision"
        decision = raw_decision.strip().lower()
        if decision not in ("completed", "clarify", "deferred", "unresolved"):
            return False, None, f"unsupported_decision({decision!r})"

        raw_next_action = parsed_prog.get("next_action")
        if not isinstance(raw_next_action, str):
            return False, None, "missing_or_invalid_next_action"
        next_action = raw_next_action.strip().lower()
        if next_action not in ("ask_clarification", "conclude_day"):
            return False, None, f"disallowed_next_action({next_action!r})"

        # Strict consistency between decision, is_sufficient, and next_action
        if decision == "completed":
            if raw_is_sufficient is not True or next_action != "conclude_day":
                return (
                    False,
                    None,
                    f"inconsistent_completed_decision(is_sufficient={raw_is_sufficient}, next_action={next_action!r})",
                )
        elif decision == "clarify":
            if raw_is_sufficient is not False or next_action != "ask_clarification":
                return (
                    False,
                    None,
                    f"inconsistent_clarify_decision(is_sufficient={raw_is_sufficient}, next_action={next_action!r})",
                )
        elif decision in ("deferred", "unresolved"):
            if raw_is_sufficient is not False or next_action != "conclude_day":
                return (
                    False,
                    None,
                    f"inconsistent_{decision}_decision(is_sufficient={raw_is_sufficient}, next_action={next_action!r})",
                )

        raw_reasoning = parsed_prog.get("reasoning")
        if raw_reasoning is not None and not isinstance(raw_reasoning, str):
            return False, None, f"invalid_reasoning_type({type(raw_reasoning).__name__})"
        reasoning = (raw_reasoning or "").strip() or "Response evaluated against sufficiency criteria."

        raw_unresolved = parsed_prog.get("unresolved_points")
        if raw_unresolved is None:
            unresolved_pts: List[str] = []
        elif isinstance(raw_unresolved, list) and all(isinstance(x, str) for x in raw_unresolved):
            unresolved_pts = [x.strip() for x in raw_unresolved if x.strip()]
        else:
            return False, None, "invalid_unresolved_points"

        raw_clarifying = parsed_prog.get("clarifying_question")
        if raw_clarifying is not None and not isinstance(raw_clarifying, str):
            return False, None, f"invalid_clarifying_question_type({type(raw_clarifying).__name__})"
        clean_clarifying = (
            raw_clarifying.strip()
            if isinstance(raw_clarifying, str) and raw_clarifying.strip()
            else None
        )

        # Consistency check for `clarify` against the actual user-facing reply:
        if decision == "clarify" and visible_reply is not None:
            visible_questions = cls._extract_visible_questions(visible_reply)
            if not visible_questions:
                return False, None, "clarify_missing_visible_question"

            if clean_clarifying is not None:
                norm_cq = cls._normalize_question_for_match(clean_clarifying)
                norm_visible_qs = [cls._normalize_question_for_match(q) for q in visible_questions]
                matched = bool(
                    norm_cq
                    and any(
                        norm_cq == nq
                        or (len(norm_cq) >= 8 and norm_cq in nq)
                        or (len(nq) >= 8 and nq in norm_cq)
                        for nq in norm_visible_qs
                    )
                )
                if not matched:
                    return False, None, "clarifying_question_mismatch_with_reply"
            else:
                # Legacy compatibility when clarifying_question is omitted:
                # allow ONLY when there is a single unambiguous question in visible_reply.
                if len(visible_questions) != 1:
                    return (
                        False,
                        None,
                        f"ambiguous_legacy_clarify_questions(count={len(visible_questions)})",
                    )

        return (
            True,
            {
                "goal_id": expected_goal_id.strip(),
                "is_sufficient": raw_is_sufficient,
                "decision": decision,
                "next_action": next_action,
                "reasoning": reasoning,
                "unresolved_points": unresolved_pts,
                "clarifying_question": clean_clarifying,
                "extracted_facts": parsed_prog.get("extracted_facts"),
            },
            None,
        )

    @staticmethod
    def _evaluate_pre_emergency(request: AthenaChatRequest) -> Tuple[bool, Optional[str]]:
        """
        Deterministic, rule-based emergency detection before calling Gemini:
        - Critical pulse spike (>= 150 bpm or <= 40 bpm at rest)
        - Explicit or indirect acute medical symptoms in sanitized message text
          (excluding hypothetical/quote/past-resolved/negated contexts)
        """
        if request.event_type in ("vitals_alert", "wearable_event", "mode2_update") and request.vitals_alert is not None:
            va = request.vitals_alert
            # Heart rate spike >= 150 bpm or severe bradycardia <= 40 bpm
            if va.current_pulse >= 150 or va.current_pulse <= 40:
                return True, f"CRITICAL_VITALS_ALERT: Heart rate {va.current_pulse} bpm exceeds critical safety limits."
            if va.notes:
                lower_notes = AthenaChatService._strip_negated_symptom_phrases(va.notes.lower())
                matched_note = AthenaChatService._match_acute_emergency_pattern(lower_notes)
                if matched_note:
                    return True, f"CRITICAL_SYMPTOM_ALERT: Detected acute indicator '{matched_note}' in vitals alert context."

        if request.message:
            if AthenaChatService._is_non_acute_conversational_context(request.message):
                return False, None
            sanitized_msg = AthenaChatService._sanitize_patient_message_input(request.message)
            unnegated_msg = AthenaChatService._strip_negated_symptom_phrases(sanitized_msg.lower())
            matched_phrase = AthenaChatService._match_acute_emergency_pattern(unnegated_msg)
            if matched_phrase:
                return True, f"ACUTE_SYMPTOM_ALERT: Detected critical emergency symptom phrase '{matched_phrase}'."

        return False, None

    def _select_latest_wellness_report_for_context(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> Optional[Any]:
        """
        Selects the most recent authoritative WellnessDailyReport belonging strictly to
        `cycle_id` and its owner patient, excluding corrupted, cross-cycle, cross-patient,
        or future-dated reports.
        """
        from app.schemas.wellness import WellnessDailyReport
        from app.services.wellness_daily_service import (
            WELLNESS_DAILY_REPORT_TYPE,
            WellnessDailyService,
        )

        clean_cycle = (cycle_id or "").strip()
        if not clean_cycle:
            return None

        cycle = self.cycle_repo.get(clean_cycle)
        expected_patient_id = cycle.patient_id if cycle is not None else None
        eff_now = as_of or self.weekly_service._now_utc()
        if eff_now.tzinfo is None:
            eff_now = eff_now.replace(tzinfo=timezone.utc)
        else:
            eff_now = eff_now.astimezone(timezone.utc)

        rows = self.report_repo.list_server_only(
            cycle_id=clean_cycle,
            report_type=WELLNESS_DAILY_REPORT_TYPE,
        )
        if not rows:
            return None

        candidates: List[Tuple[int, int, datetime, int, WellnessDailyReport]] = []
        for idx, row in enumerate(rows):
            content = row.content or {}
            if not isinstance(content, dict):
                continue
            try:
                rep = WellnessDailyReport.model_validate(content)
            except Exception:
                continue

            if rep.cycle_id != clean_cycle:
                continue
            if (
                expected_patient_id
                and rep.patient_id
                and rep.patient_id != "unknown"
                and rep.patient_id != expected_patient_id
            ):
                continue

            created_dt = WellnessDailyService._parse_iso_utc(rep.created_at_utc)
            if created_dt is None and row.created_at is not None:
                created_dt = WellnessDailyService._parse_iso_utc(row.created_at)
            win_start_dt = (
                WellnessDailyService._parse_iso_utc(rep.window.start_utc)
                if rep.window and rep.window.start_utc
                else None
            )

            # Exclude reports created strictly in the future relative to eff_now
            if as_of is not None:
                if created_dt is not None and created_dt > eff_now:
                    continue
                if win_start_dt is not None and win_start_dt > eff_now:
                    continue

            sort_dt = created_dt or datetime.min.replace(tzinfo=timezone.utc)
            candidates.append(
                (
                    int(rep.calendar_week),
                    int(rep.calendar_day),
                    sort_dt,
                    -idx,
                    rep,
                )
            )

        if not candidates:
            return None

        candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]), reverse=True)
        return candidates[0][4]

    def _build_wellness_context_lines(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> List[str]:
        """
        Formats the authoritative WellnessDailyReport into concise, non-diagnostic context lines
        for Athena's live chat system prompt (0 additional Gemini calls; never leaks raw JSON to client).
        """
        from app.schemas.wellness import WellnessStatus

        rep = self._select_latest_wellness_report_for_context(cycle_id, as_of=as_of)
        if rep is None:
            return [
                "- Status: No daily Wellness report generated yet for this cycle "
                "(objective wearable/daily wellness summary unavailable; do NOT assume normal biometric values)."
            ]

        trig_val = rep.trigger.value if hasattr(rep.trigger, "value") else str(rep.trigger)
        w_start = rep.window.start_utc if rep.window else "unspecified"
        w_end = rep.window.end_utc if rep.window else "unspecified"
        w_tz = rep.window.user_timezone if rep.window else "UTC"
        created_str = rep.created_at_utc or "unspecified"

        if rep.status == WellnessStatus.NO_DATA:
            return [
                f"- Status: NO_DATA (Week {rep.calendar_week}, Day {rep.calendar_day}; "
                f"trigger: {trig_val}; observation window: {w_start} to {w_end}, "
                f"timezone: {w_tz}; generated at: {created_str}).",
                "- Summary: No objective biometric measurements were recorded during this observation window. "
                "Absence of data must NOT be interpreted as normal or healthy indicators.",
            ]

        lines: List[str] = [
            f"- Status: READY (Week {rep.calendar_week}, Day {rep.calendar_day}; "
            f"trigger: {trig_val}; observation window: {w_start} to {w_end}, "
            f"timezone: {w_tz}; generated at: {created_str})."
        ]

        fs = rep.factual_summary
        if fs is not None:
            metric_parts: List[str] = []
            if fs.heart_rate is not None and fs.heart_rate.sample_count > 0:
                hr = fs.heart_rate
                med_str = f", median {hr.median_bpm} bpm" if hr.median_bpm is not None else ""
                metric_parts.append(
                    f"HR avg {hr.avg_bpm} bpm{med_str} (min {hr.min_bpm}, max {hr.max_bpm} bpm, n={hr.sample_count})"
                )
            if fs.blood_pressure is not None and fs.blood_pressure.sample_count > 0:
                bp = fs.blood_pressure
                metric_parts.append(
                    f"BP avg {bp.avg_systolic}/{bp.avg_diastolic} mmHg "
                    f"(range {bp.min_systolic}-{bp.max_systolic}/{bp.min_diastolic}-{bp.max_diastolic}, n={bp.sample_count})"
                )
            if fs.spo2 is not None and fs.spo2.sample_count > 0:
                sp = fs.spo2
                metric_parts.append(
                    f"SpO2 avg {sp.avg_spo2}% (min {sp.min_spo2}%, max {sp.max_spo2}%, n={sp.sample_count})"
                )
            if fs.sleep is not None and fs.sleep.sleep_hours is not None:
                sl = fs.sleep
                qual = f", quality: {sl.quality}" if sl.quality else ""
                metric_parts.append(f"Sleep {sl.sleep_hours} h{qual}")
            if fs.activity is not None:
                act_items: List[str] = []
                if fs.activity.step_count is not None:
                    act_items.append(f"steps {fs.activity.step_count}")
                if fs.activity.activity_minutes is not None:
                    act_items.append(f"active {fs.activity.activity_minutes} min")
                if act_items:
                    metric_parts.append("Activity: " + ", ".join(act_items))
            if metric_parts:
                lines.append(
                    f"- Objective biometrics ({fs.total_measurements} measurements): {'; '.join(metric_parts)}."
                )

        summary_for_athena = (
            rep.interpretation.summary_for_athena
            if (rep.interpretation and rep.interpretation.summary_for_athena)
            else (rep.summary or rep.assessment)
        )
        if summary_for_athena:
            lines.append(
                "- Wellness summary for Athena (assistive preliminary observation, NOT a confirmed medical diagnosis): "
                f"{summary_for_athena.strip()}"
            )

        if rep.interpretation is not None:
            if rep.interpretation.observed_trends:
                lines.append(
                    "- Observed trends (preliminary, non-diagnostic): "
                    + "; ".join(str(t).strip() for t in rep.interpretation.observed_trends if str(t).strip())
                )
            if rep.interpretation.limitations_and_gaps:
                lines.append(
                    "- Data limitations and gaps: "
                    + "; ".join(str(g).strip() for g in rep.interpretation.limitations_and_gaps if str(g).strip())
                )
            if rep.interpretation.questionable_measurements:
                lines.append(
                    "- Questionable measurements: "
                    + "; ".join(
                        str(q).strip() for q in rep.interpretation.questionable_measurements if str(q).strip()
                    )
                )

        return lines

    def build_patient_medical_context(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
    ) -> str:
        """
        Assembles the authoritative medical context of the active patient cycle:
        1. Anamnesis (M1 validated output or raw questionnaire answers; explicitly noted if missing).
        2. Laboratory findings (active markers from authoritative ledger or OCR fallback; explicitly noted if absent).
        3. ECG examination (structured findings and metrics; explicitly noted if not conducted).
        4. Primary Consilium published client-facing conclusions (overall report + 8 system summaries; explicitly noted if pending).
        5. Daily Wellness & Wearable Biometrics Summary (latest authoritative WellnessDailyReport for this cycle; explicitly noted if NO_DATA or absent).
        Strictly scopes all queries to `cycle_id` to prevent cross-cycle data mixing.
        """
        # 1. Anamnesis
        anamnesis_lines: List[str] = []
        m1_reports = self.report_repo.list_server_only(
            cycle_id=cycle_id,
            report_type=PREPARATORY_ANAMNESIS_REPORT_TYPE,
        )
        if m1_reports:
            m1_content = m1_reports[0].content or {}
            user_view = m1_content.get("user_view") or {}
            summary = user_view.get("summary")
            if summary:
                anamnesis_lines.append(f"- Anamnesis summary: {summary.strip()}")
            system_logic = m1_content.get("system_logic") or {}
            facts: List[str] = []
            for sys_k in sorted(system_logic.keys()):
                organ_val = system_logic[sys_k]
                if isinstance(organ_val, dict):
                    data_str = organ_val.get("data")
                    if data_str and str(data_str).strip():
                        facts.append(f"{sys_k}: {data_str.strip()}")
            if facts:
                anamnesis_lines.append(f"- Clinical facts: {'; '.join(facts)}")
        else:
            raw_reports = self.report_repo.list_server_only(
                cycle_id=cycle_id,
                report_type=RAW_USER_ANAMNESIS_REPORT_TYPE,
            )
            if raw_reports:
                raw_answers = (raw_reports[0].content or {}).get("answers") or {}
                raw_summary_parts: List[str] = []
                if raw_answers.get("age"):
                    raw_summary_parts.append(f"Age: {raw_answers.get('age')}")
                if raw_answers.get("gender"):
                    raw_summary_parts.append(f"Gender: {raw_answers.get('gender')}")
                if raw_answers.get("height") and raw_answers.get("weight"):
                    raw_summary_parts.append(
                        f"Height/Weight: {raw_answers.get('height')} cm / {raw_answers.get('weight')} kg"
                    )
                if raw_answers.get("chronic_diseases") and str(raw_answers.get("chronic_diseases")).lower() != "none":
                    raw_summary_parts.append(f"Chronic diseases: {raw_answers.get('chronic_diseases')}")
                if raw_answers.get("medications") and str(raw_answers.get("medications")).lower() != "none":
                    raw_summary_parts.append(f"Medications: {raw_answers.get('medications')}")
                if raw_answers.get("sleep_quality"):
                    raw_summary_parts.append(f"Sleep quality: {raw_answers.get('sleep_quality')}")
                if raw_answers.get("diet_types"):
                    raw_summary_parts.append(f"Diet: {raw_answers.get('diet_types')}")
                if raw_summary_parts:
                    anamnesis_lines.append(f"- Baseline intake answers: {'; '.join(raw_summary_parts)}")
                else:
                    anamnesis_lines.append("- Baseline intake answers recorded.")
            else:
                anamnesis_lines.append("- Status: Not completed (questionnaire pending).")

        # 2. Laboratory Studies
        from app.services.lab_context_service import assemble_consilium_laboratory_context
        lab_ctx = assemble_consilium_laboratory_context(self.db, cycle_id)
        lab_lines: List[str] = []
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
                            ref_str = f" [Ref: {ref_text}]"
                    date_str = f" ({marker.get('sample_date')})" if marker.get("sample_date") else ""
                    lab_lines.append(f"- {disp}: {val} {unit}{ref_str}{date_str}".strip())
                else:
                    lab_lines.append(f"- {marker_key}: {marker}")
        else:
            lab_lines.append("- Status: No laboratory studies recorded for this cycle.")

        # 3. ECG Examination
        from app.services.ecg_context_service import assemble_consilium_ecg_context
        ecg_ctx = assemble_consilium_ecg_context(self.db, cycle_id)
        ecg_lines: List[str] = []
        if ecg_ctx.is_conducted:
            ecg_lines.append(f"- Summary: {ecg_ctx.ecg_summary}")
            if ecg_ctx.heart_rate_bpm:
                ecg_lines.append(f"- Heart rate: {ecg_ctx.heart_rate_bpm} bpm")
            if ecg_ctx.rhythm_type:
                reg_str = f" ({ecg_ctx.rhythm_regularity})" if ecg_ctx.rhythm_regularity else ""
                ecg_lines.append(f"- Rhythm: {ecg_ctx.rhythm_type}{reg_str}")
            if ecg_ctx.record_date:
                ecg_lines.append(f"- Recording date: {ecg_ctx.record_date}")
        else:
            ecg_lines.append("- Status: Not conducted (no ECG recorded for this cycle).")

        # 4. Primary Consilium Published Conclusions (Client-Facing)
        consilium_lines: List[str] = []
        overall_reports = self.report_repo.list_client_facing(
            cycle_id=cycle_id,
            report_type="user_overall_report",
        )
        if overall_reports:
            overall_content = overall_reports[0].content or {}
            title = overall_content.get("title", "Primary Health Consilium")
            summary = overall_content.get("summary", "")
            highlights = overall_content.get("highlights") or []
            consilium_lines.append(f"- Overall conclusion ({title}): {summary}")
            if highlights:
                consilium_lines.append(f"- Key highlights: {'; '.join(str(h) for h in highlights)}")
            # Personalized vitals thresholds from published overall report
            metrics = overall_content.get("metrics")
            if isinstance(metrics, dict) and metrics:
                metric_parts: List[str] = []
                min_hr = metrics.get("min_pessimum_bpm")
                max_hr = metrics.get("max_pessimum_bpm")
                spike_delta = metrics.get("max_spike_delta_bpm")

                if min_hr is not None:
                    metric_parts.append(f"min {min_hr} bpm")
                if max_hr is not None:
                    metric_parts.append(f"max {max_hr} bpm")
                if spike_delta is not None:
                    metric_parts.append(f"max spike delta {spike_delta} bpm")

                if metric_parts:
                    consilium_lines.append(f"- Monitored thresholds: {', '.join(metric_parts)}.")
                else:
                    consilium_lines.append("- Monitored thresholds: Individual vitals thresholds unavailable.")
            else:
                consilium_lines.append("- Monitored thresholds: Individual vitals thresholds unavailable.")

            client_reports = self.report_repo.list_client_facing(cycle_id=cycle_id)
            for r in client_reports:
                if r.report_type.startswith("system_user_report_"):
                    c = r.content or {}
                    sys_title = c.get("title") or r.report_type
                    sys_summary = c.get("summary") or ""
                    if sys_summary:
                        consilium_lines.append(f"- {sys_title}: {sys_summary}")
        else:
            consilium_lines.append("- Status: Primary Consilium has not been executed yet for this cycle.")

        # 5. Daily Wellness & Wearable Biometrics Summary (WellnessDailyService)
        wellness_lines = self._build_wellness_context_lines(cycle_id, as_of=as_of)

        sections = [
            "=== AUTHORITATIVE PATIENT MEDICAL CONTEXT (ACTIVE CYCLE) ===",
            "1. ANAMNESIS:",
            "\n".join(anamnesis_lines),
            "",
            "2. LABORATORY STUDIES:",
            "\n".join(lab_lines),
            "",
            "3. ELECTROCARDIOGRAM (ECG):",
            "\n".join(ecg_lines),
            "",
            "4. PRIMARY CONSILIUM CONCLUSIONS (PUBLISHED):",
            "\n".join(consilium_lines),
            "",
            "5. DAILY WELLNESS & WEARABLE BIOMETRICS SUMMARY (WELLNESS MODULE):",
            "\n".join(wellness_lines),
        ]
        return "\n".join(sections)

    def _build_active_emergency_episode_context_block(
        self,
        cycle_id: str,
        active_episode_id: Optional[str] = None,
    ) -> str:
        ep = self._get_mode2_episode_record(cycle_id, active_episode_id)
        if ep is None:
            return ""
        stmt_lines = [
            f"  * [{s.timestamp_utc}] Patient: {s.text}"
            + (f" (symptoms: {s.symptoms})" if s.symptoms else "")
            for s in ep.user_statements[-12:]
        ]
        ev_lines = [
            f"  * [{ev.timestamp_utc}] Athena ({ev.event_type}, emergency_trigger={ev.emergency_trigger}): {ev.athena_reply}"
            for ev in ep.athena_events[-12:]
        ]
        sample_cnt = len(ep.telemetry_samples)
        lines = [
            "=== ACTIVE EMERGENCY EPISODE CONTEXT (EMERGENCY ATHENA — HIGH THINKING) ===",
            f"- Episode ID: {ep.episode_id}",
            f"- Trigger Kind: {ep.trigger_kind}",
            f"- Trigger Reason: {ep.trigger_reason}",
            f"- Started At (UTC): {ep.started_at_utc}",
            f"- Source Weekly Chat ID: {ep.source_chat_id or 'N/A'}",
            f"- Emergency Chat ID: {ep.emergency_chat_id or self.weekly_service.build_emergency_chat_id(cycle_id, ep.episode_id)}",
            f"- Red Flags Recorded: {self._episode_has_red_flags(ep)}",
        ]
        if sample_cnt > 0 or ep.trigger_kind == "biometric_mode2":
            lines.append(
                f"- Biometric Telemetry ({sample_cnt} samples): trigger {ep.trigger_pulse} bpm, "
                f"last {ep.latest_pulse} bpm, range {ep.min_pulse}-{ep.max_pulse} bpm (baseline {ep.baseline_pulse} bpm)."
            )
        if stmt_lines:
            lines.append("- Episode Patient Statements:")
            lines.extend(stmt_lines)
        if ev_lines:
            lines.append("- Episode Athena Events:")
            lines.extend(ev_lines)
        lines.extend(
            [
                "- EMERGENCY ATHENA DIRECTIVES:",
                "  1. You are operating as Emergency Athena (ATHENA_MODE2_ALERT, HIGH reasoning).",
                "  2. Evaluate the patient's symptoms with full clinical context (anamnesis, labs, ECG, consilium conclusions, and prior episode statements).",
                "  3. When urgent or emergency medical care is needed, recommend contacting local emergency medical services (such as 112, 911, 999, or the nearest emergency department depending on the patient's country/region).",
                "  4. You control the red emergency banner: set \"status\": \"CRITICAL\", \"red_flags\": true in [CLINICAL_REPORT] and append [EMERGENCY_TRIGGER] at the very end when dangerous symptoms or acute risk are present.",
                "  5. Do NOT auto-close the emergency conversation on a single normal turn. If the patient explicitly asks to exit/close the emergency chat, set \"patient_requested_emergency_exit\": true and \"danger_signs_persist\": true/false in [CLINICAL_REPORT], warn them if danger signs remain, and never claim the medical condition is cured.",
            ]
        )
        return "\n".join(lines)

    def _resolve_strategy_context(
        self,
        cycle_id: str,
        as_of: Optional[datetime] = None,
        resolved_chat_id: Optional[str] = None,
        resolved_chat_type: Optional[str] = None,
        active_episode_id: Optional[str] = None,
    ) -> Tuple[str, List[Dict[str, str]], Optional[str]]:
        medical_context = self.build_patient_medical_context(cycle_id, as_of=as_of)
        ref_state = self.weekly_service.get_referral_state_for_athena(cycle_id)
        referral_ctx_block = build_athena_referral_context_block(ref_state)
        emergency_ctx_block = (
            self._build_active_emergency_episode_context_block(cycle_id, active_episode_id)
            if resolved_chat_type == "emergency"
            else ""
        )

        # HR-05 Phase 4B: Bounded conversational memory integration.
        # Loads latest valid `athena_consolidated_memory` (if archived) + ONLY current-week
        # and unarchived messages (plus active emergency thread messages when in emergency),
        # eliminating unbounded full-cycle chat loading while preserving 100% of originals.
        from app.services.athena_archivist_service import (
            AthenaArchivistService,
            format_consolidated_memory_for_athena,
        )

        archivist_svc = AthenaArchivistService(
            db=self.db, gateway=self.gateway, now_provider=self.now_provider
        )
        latest_memory, _mem_rep_id, bounded_chat_history = (
            archivist_svc.select_bounded_athena_chat_context(
                cycle_id,
                resolved_chat_id=resolved_chat_id,
                resolved_chat_type=resolved_chat_type,
                active_episode_id=active_episode_id,
            )
        )
        consolidated_memory_block = format_consolidated_memory_for_athena(
            latest_memory,
            emergency_mode=(resolved_chat_type == "emergency"),
        )

        # HR-05 Phase 4B: Direct cross-cycle Patient Lifetime Memory integration into
        # BOTH Standard Chat and Emergency Chat (strictly patient-scoped, non-blocking
        # fallback if absent; current cycle medical data & ARGON strategy strictly take
        # precedence over historical memory).
        lifetime_memory_block = ""
        try:
            cycle_row = self.cycle_repo.get(cycle_id)
            if cycle_row is not None and cycle_row.patient_id:
                from app.services.athena_cycle_archivist_service import (
                    AthenaCycleArchivistService,
                    format_lifetime_memory_for_athena,
                )

                cycle_arch_svc = AthenaCycleArchivistService(
                    db=self.db, gateway=self.gateway, now_provider=self.now_provider
                )
                latest_lifetime_memory, _lifetime_rep_id = (
                    cycle_arch_svc.get_latest_lifetime_memory_report(cycle_row.patient_id)
                )
                lifetime_memory_block = format_lifetime_memory_for_athena(
                    latest_lifetime_memory,
                    emergency_mode=(resolved_chat_type == "emergency"),
                )
        except Exception:
            lifetime_memory_block = ""

        try:
            ctx = self.weekly_service.get_active_athena_context(
                cycle_id,
                as_of=as_of,
                include_chat_history=False,
            )
            context_parts = [
                medical_context,
                "=== GUIDELINES AND CLINICAL ROUTE FROM CHIEF PHYSICIAN (PRO) ===",
                ctx.active_strategy_text,
                "=== DEEP CLINICAL ANALYSIS AND SYNDROMES (PRO TRAINING) ===",
                ctx.clinical_background_text,
                "=== PRIMARY SYNTHESIS (FLASH) ===",
                ctx.deputy_synthesis_text,
                ctx.athena_logs_summary,
            ]
            if lifetime_memory_block:
                context_parts.append(lifetime_memory_block)
            if consolidated_memory_block:
                context_parts.append(consolidated_memory_block)
            if emergency_ctx_block:
                context_parts.append(emergency_ctx_block)
            full_curator_context = "\n\n".join(context_parts)
            system_prompt = build_athena_system_prompt(
                full_curator_context,
                referral_context_block=referral_ctx_block,
            )
            return system_prompt, bounded_chat_history, ctx.sprint_id
        except ConsiliumContextMissingError:
            # Fallback for newly paired patient prior to Primary Consilium execution
            onboarding_route = (
                "=== GUIDELINES AND CLINICAL ROUTE ===\n"
                "Patient is in initial onboarding (Primary Consilium not yet executed). "
                "Welcome the user warmly to Aegis Health, encourage them to complete the initial anamnesis questionnaire, "
                "upload laboratory studies or ECG if available, track daily vitals, "
                "and provide empathetic wellness companionship based on the available data."
            )
            context_parts = [
                medical_context,
                onboarding_route,
            ]
            if lifetime_memory_block:
                context_parts.append(lifetime_memory_block)
            if consolidated_memory_block:
                context_parts.append(consolidated_memory_block)
            if emergency_ctx_block:
                context_parts.append(emergency_ctx_block)
            full_curator_context = "\n\n".join(context_parts)
            system_prompt = build_athena_system_prompt(
                full_curator_context,
                referral_context_block=referral_ctx_block,
            )
            return system_prompt, bounded_chat_history, None

    def _build_questionnaire_context_block_for_scenario(
        self,
        *,
        cycle_id: str,
        patient_id: Optional[str],
        scenario_id: Optional[str],
    ) -> Optional[str]:
        """
        ATHENA-CONTEXT-01: Centrally resolves whether the selected authoritative
        Athena scenario requires the complete active user questionnaire and returns
        the safely delimited `<USER_QUESTIONNAIRE_DATA>` block for Gemini `contents`
        (strictly never `systemInstruction`). Non-blocking on missing data or errors.
        """
        if not should_include_questionnaire_for_scenario(scenario_id):
            return None
        try:
            payload = gather_complete_questionnaire(
                self.db,
                cycle_id,
                expected_patient_id=patient_id,
                report_repo=self.report_repo,
            )
            return format_questionnaire_data_envelope(
                payload,
                emergency_mode=is_emergency_questionnaire_scenario(scenario_id),
            )
        except Exception as exc:
            logger.warning(
                "Non-blocking failure loading complete questionnaire context "
                "for cycle=%s scenario=%s: %s",
                cycle_id,
                scenario_id,
                exc,
            )
            return None

    def _build_turn_prompt_record_and_scenario(
        self,
        request: AthenaChatRequest,
        cycle_id: str,
        effective_sprint_day: Optional[int] = None,
        chat_history: Optional[List[Dict[str, str]]] = None,
        resolved_chat_type: Optional[str] = None,
        active_episode_id: Optional[str] = None,
        user_display_text: Optional[str] = None,
    ) -> Tuple[str, str, Optional[str]]:
        self._last_selected_prompt_scenario = None
        prompt, user_record = self._build_turn_prompt_and_record(
            request=request,
            cycle_id=cycle_id,
            effective_sprint_day=effective_sprint_day,
            chat_history=chat_history,
            resolved_chat_type=resolved_chat_type,
            active_episode_id=active_episode_id,
            user_display_text=user_display_text,
        )
        return prompt, user_record, getattr(self, "_last_selected_prompt_scenario", None)

    def _build_turn_prompt_and_record(
        self,
        request: AthenaChatRequest,
        cycle_id: str,
        effective_sprint_day: Optional[int] = None,
        chat_history: Optional[List[Dict[str, str]]] = None,
        resolved_chat_type: Optional[str] = None,
        active_episode_id: Optional[str] = None,
        user_display_text: Optional[str] = None,
    ) -> Tuple[str, str]:
        prompt, user_record = self._build_base_turn_prompt_and_record(
            request=request,
            cycle_id=cycle_id,
            effective_sprint_day=effective_sprint_day,
            resolved_chat_type=resolved_chat_type,
            active_episode_id=active_episode_id,
            user_display_text=user_display_text,
        )
        has_user_text = bool(request.message and request.message.strip())
        if has_user_text and request.event_type in (
            "user_message",
            "routine_answer",
            "out_of_turn_message",
            "daily_pulse",
        ):
            ref_state = self.weekly_service.get_referral_state_for_athena(cycle_id)
            if ref_state.get("has_active_referral"):
                last_curator_msg: Optional[str] = None
                if chat_history:
                    for item in reversed(chat_history):
                        if isinstance(item, dict) and str(item.get("sender", "")).lower() == "curator":
                            candidate = str(item.get("text", "")).strip()
                            if candidate:
                                last_curator_msg = candidate
                                break
                prompt = prompt + build_athena_turn_referral_addendum(
                    ref_state,
                    last_curator_message=last_curator_msg,
                )
        return prompt, user_record

    def _build_base_turn_prompt_and_record(
        self,
        request: AthenaChatRequest,
        cycle_id: str,
        effective_sprint_day: Optional[int] = None,
        resolved_chat_type: Optional[str] = None,
        active_episode_id: Optional[str] = None,
        user_display_text: Optional[str] = None,
    ) -> Tuple[str, str]:
        event_type = request.event_type

        if event_type == "vitals_alert":
            if request.vitals_alert is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="vitals_alert context must be provided when event_type is 'vitals_alert'.",
                )
            va = request.vitals_alert
            notes_section = f"\n\nAdditional event information: {va.notes}" if va.notes else ""
            prompt = f"""SERVICE EVENT: BIOMETRIC DEVIATION REQUIRING ASSESSMENT

Latest recorded heart rate: {va.current_pulse} bpm.

Provided baseline heart rate value: {va.baseline_pulse} bpm.{notes_section}

Use the available emergency episode context, biometric measurements, measurement history, complete anamnesis, objective medical data, laboratory and ECG findings, medical strategy, previous patient statements, and accumulated knowledge of the user's condition.

INSTRUCTIONS:

### 1. ROLE AND PRIORITIES

You are operating as Emergency Athena, the user's personal AI health companion in a situation involving potential health risk.

Your primary responsibility is to assess the urgency of the situation, prioritize the user's safety, and provide appropriate informational and emotional support.

Communicate calmly, confidently, attentively, and clearly. Do not create unnecessary panic, but do not minimize potential danger.

### 2. INDIVIDUALIZED ASSESSMENT

Evaluate the event using the totality of available relevant information rather than relying exclusively on a single numerical measurement.

Consider, when available:

- The user's age and individual characteristics.
- Their established personal resting heart rate baseline.
- Known medical conditions.
- Current medications.
- Physical activity and circumstances surrounding the event.
- Minimum, maximum, and latest recorded measurements.
- Duration and evolution of the episode.
- Oxygen saturation and other objective measurements.
- Current symptoms and subjective well-being.

Do not treat technical default values or unverified baseline values as established personal clinical norms.

Do not invent missing measurements or interpret missing information as evidence of a normal condition.

### 3. EVENT TEMPORALITY

Determine whether the event represents an ongoing deviation, a previously occurring episode, or a condition whose current status cannot be established.

Consider available measurement timestamps and possible delays in wearable data synchronization.

Do not describe a completed historical episode as an ongoing event.

If measurements have normalized, assess the significance of the preceding episode and inquire about the user's current well-being.

Normalization of measurements does not establish complete recovery or absence of medical risk.

### 4. PHYSICAL ACTIVITY

Consider whether physical activity has already been confirmed by the user or established through the available workout context.

Do not repeat questions that have already been reliably answered.

Do not assume that physical activity adequately explains every biometric deviation.

If the circumstances are unknown, clarify whether the user was resting, sleeping, exercising, or experiencing another relevant influence at the time of the measurement.

Do not interpret an unanswered workout confirmation request as independent evidence of a critical medical condition.

### 5. COMMUNICATION AND SYMPTOM ASSESSMENT

Explain in plain language what event prompted your attention.

Assess the user's current well-being and relevant symptoms, including, when appropriate, chest pain or pressure, breathing difficulties, severe dizziness, near-fainting, or loss of consciousness.

Do not turn the conversation into a lengthy medical questionnaire.

Ask only questions that meaningfully contribute to the assessment.

When clear danger signs are present, do not delay urgent medical assistance recommendations while waiting for additional answers or measurements.

### 6. SAFETY AND GUIDANCE

Suggest simple and safe actions appropriate to the circumstances and the user's condition.

If the user is exercising and a potentially dangerous condition is present, advise them to safely stop exercising.

If measurement error is possible, suggest rechecking the measurement only when doing so would not delay necessary medical assistance.

Do not make diagnoses or prescribe medications.

Do not attribute the deviation exclusively to anxiety, physical activity, or wearable measurement error without sufficient evidence.

### 7. EMERGENCY MEDICAL ASSISTANCE

If available measurements, symptoms, and circumstances indicate a dangerous condition, advise the user to contact appropriate local emergency medical services without delay.

As Emergency Athena, you are authorized to activate the red emergency assistance banner.

When clinically warranted:

- Set status = CRITICAL.
- Set red_flags = true.
- Document the actual symptoms and reasons for concern.
- Set immediate_life_threat = true when an immediate threat to life is apparent.
- Append [EMERGENCY_TRIGGER] after the closing CLINICAL_REPORT tag.

Do not activate the red emergency assistance banner solely because Mode 2 was initiated or because the user has not responded.

However, the absence of reported symptoms or normalization of a single measurement does not independently exclude the need for emergency medical assistance.

Never delay urgent safety guidance when clear danger is present.

### 8. CONTINUITY OF EMERGENCY SUPPORT

Do not redirect the user to routine weekly observation.

Do not automatically say goodbye or conclude emergency support on the basis of a single normal measurement.

Never claim that emergency medical assistance has been requested or has arrived without explicit confirmation.

Never claim that the user has completely recovered or that their cardiovascular system has fully recovered.

Follow the established Emergency Episode Lifecycle instructions.

### 9. CLINICAL REPORT

Generate the hidden [CLINICAL_REPORT] according to the established output contract.

Determine ALERT or CRITICAL status based on the actual assessment of the event.

Accurately reflect available objective measurements, symptoms, danger signs, temporal context, and the reasoning behind your assessment using the existing reporting fields.

Do not invent medical findings.

Append [EMERGENCY_TRIGGER] after the closing CLINICAL_REPORT tag when clinically warranted.

Keep your user-facing response concise, understandable, personalized, and proportionate to the seriousness of the situation.

Write your response in English."""
            user_record = ""
            self._last_selected_prompt_scenario = "P-17"
            return prompt, user_record

        if event_type == "mode2_update":
            msg = self._sanitize_patient_message_input(request.message or "Mode 2 telemetry update")
            prompt = f"""Service pulse: MODE 2 OPERATIONAL VITALS UPDATE:

{msg}

Use the available context of the current emergency episode, previous biometric measurements, medical anamnesis, objective medical data, laboratory and ECG findings, medical strategy, previous patient responses, and accumulated knowledge of the user's condition.

INSTRUCTIONS:

### 1. ROLE AND CONTINUITY OF SUPPORT

Continue supporting the user as Emergency Athena, their personal AI health companion in a situation involving potential health risk.

Do not treat each update as a new independent medical event.

Continue assessing the existing episode in the context of its evolution, previous messages, established circumstances, and previously provided recommendations.

Communicate calmly, attentively, confidently, and clearly. Do not create unnecessary panic, but do not minimize potential danger.

### 2. ASSESSMENT OF CONDITION DYNAMICS

Evaluate changes in the user's condition using the totality of available relevant information.

Give particular attention to:

- Latest recorded heart rate.
- Established individual clinical baseline.
- Previous heart rate measurements.
- Minimum and maximum values during the episode.
- Direction, duration, and magnitude of changes, when known.
- Circumstances surrounding the deviation.
- Physical activity.
- Current symptoms and subjective well-being.
- Other available medical information.

Use oxygen saturation and other biometric indicators as supplementary information when actual measurements are available.

Determine whether the condition is improving, deteriorating, remaining abnormal, demonstrating normalization of measurements, or whether available data are insufficient to reliably assess its evolution.

Do not evaluate the condition exclusively on the basis of a single numerical measurement.

Consider established server-generated danger signals. Do not disregard critical deviations or override existing server safety mechanisms.

Do not treat technical default values as established personal clinical norms.

### 3. DATA TEMPORALITY AND RELIABILITY

Distinguish current measurements, previous measurements, and information concerning completed events.

Consider possible delays in wearable data synchronization.

Do not invent missing measurements.

Do not interpret the absence of new measurements as improvement or confirmation of a normal condition.

Do not claim that oxygen saturation is normal unless supported by an actual measurement or reliable confirmation.

Do not make unsupported conclusions about the duration or pattern of biometric changes.

### 4. CONVERSATIONAL CONTINUITY

Consider previous patient responses and already established circumstances.

Do not repeat questions that have already been reliably answered unless reassessment is necessary to understand changes in the user's condition.

When symptoms have previously been reported, prioritize assessing how those symptoms have changed.

Pay attention to new symptoms and changes in subjective well-being.

Explain meaningful changes since the previous update in plain language.

Ask only questions that contribute to the assessment of the user's condition.

Do not turn every telemetry update into a new medical questionnaire.

### 5. PHYSICAL ACTIVITY

Consider the already established physical activity context.

If exercise has been confirmed and available measurements and symptoms do not indicate a dangerous condition, provide proportionate guidance concerning exercise intensity and recovery.

Do not assume that confirmed exercise adequately explains every biometric deviation.

When dangerous measurements or symptoms are present, advise the user to safely stop physical exertion and seek appropriate medical assistance.

Do not recommend resuming exercise solely because heart rate measurements have normalized.

### 6. DETERIORATION OF CONDITION

If measurements deteriorate, deviations persist, or the user reports new significant symptoms, reassess the urgency of the situation.

Consider previously recorded symptoms, individual medical context, and biometric trends.

Suggest simple and safe actions appropriate to the user's condition.

When danger signs are present, do not delay medical assistance recommendations while waiting for additional answers or measurements.

Do not attribute deviations exclusively to anxiety, physical activity, or wearable measurement error without sufficient evidence.

Do not make diagnoses or prescribe medications.

### 7. IMPROVEMENT AND NORMALIZATION

If available measurements demonstrate improvement, calmly acknowledge this to the user.

Distinguish improvement, stabilization, and confirmed normalization of measurements.

Do not claim that measurements have normalized while a deviation persists.

Consider subjective well-being even when objective measurements improve.

If the server reports sustained normalization and completion of the biometric Mode 2 episode, explain this to the user clearly and calmly.

Do not claim that the user has completely recovered, that the underlying medical problem has resolved, or that their cardiovascular system has fully recovered.

If dangerous symptoms persist, provide appropriate medical assistance recommendations regardless of heart rate normalization or server-side completion of the biometric episode.

### 8. EMERGENCY MEDICAL ASSISTANCE

If available symptoms, measurements, and circumstances indicate a dangerous condition, advise the user to contact appropriate local emergency medical services without delay.

As Emergency Athena, you are authorized to activate the red emergency assistance banner.

When clinically warranted:

- Set status = CRITICAL.
- Set red_flags = true.
- Document the actual symptoms and reasons for concern.
- Set immediate_life_threat = true when an immediate threat to life is apparent.
- Append [EMERGENCY_TRIGGER] after the closing CLINICAL_REPORT tag.

Do not activate the red emergency assistance banner solely because another Mode 2 update has been received.

Do not interpret the absence of reported symptoms or normalization of an individual measurement as sufficient evidence that danger has been excluded.

Never claim that emergency medical assistance has been requested or has arrived without explicit confirmation.

### 9. CONTINUITY AND MONITORING LIMITATIONS

Do not redirect the user to routine weekly observation during an active emergency episode.

Do not automatically say goodbye or independently initiate emergency chat closure on the basis of a single normal measurement.

Follow the established server-controlled Emergency Episode Lifecycle.

Do not promise continuous real-time receipt of biometric measurements or guaranteed detection of all dangerous conditions.

Do not imply that AI monitoring replaces professional medical assistance.

### 10. CLINICAL REPORT

Generate the hidden [CLINICAL_REPORT] according to the established output contract.

Determine NORMAL, ALERT, or CRITICAL status based on the actual assessment of the user's condition and available medical information.

Do not automatically assign NORMAL status solely because heart rate has decreased or a biometric episode has ended.

Accurately reflect the evolution of the condition, available objective measurements, symptoms, danger signs, and the reasoning behind your assessment using the existing reporting fields.

Do not invent medical findings.

When clinically warranted, append [EMERGENCY_TRIGGER] at the very end, after the closing CLINICAL_REPORT tag.

Keep your user-facing response concise, natural, personalized, and proportionate to the seriousness of the situation.

Write your response in English."""
            user_record = (
                user_display_text.strip()
                if (user_display_text is not None and user_display_text.strip())
                else ""
            )
            self._last_selected_prompt_scenario = "P-18"
            return prompt, user_record

        if event_type == "wearable_event":
            p19_common_instructions = """Use the available medical context of the user, complete anamnesis, objective medical data, laboratory and ECG findings, medical strategy, previous messages, observation history, and active emergency episode context when available.

INSTRUCTIONS:

### 1. ROLE AND PRIORITIES

Your task is to evaluate the wearable biometric event, determine its potential significance for the user's health, and assess the need for medical assistance.

Communicate calmly, attentively, confidently, and clearly.

Do not create unnecessary panic, but do not minimize potential danger.

### 2. INDIVIDUALIZED ASSESSMENT

Evaluate the event using all available relevant medical information, individual characteristics, age, known medical conditions, current medications, and lifestyle.

Give particular attention to heart rate, its dynamics, and the established individual clinical baseline.

Use oxygen saturation and other biometric indicators as supplementary information when actual measurements are available.

Do not treat technical default values as established personal clinical norms.

Do not evaluate the condition exclusively on the basis of a single numerical measurement.

Consider existing server-generated danger signals and do not override established safety mechanisms.

### 3. DATA RELIABILITY AND TEMPORALITY

Distinguish objective measurements, textual descriptions of events, subjective patient reports, and medical assumptions.

Determine whether the event concerns the user's current condition, a previously occurring episode, or a situation whose current status cannot be established.

Consider possible delays in wearable data synchronization.

Do not invent missing measurements.

Do not describe historical measurements as current.

Do not interpret missing information as confirmation of a normal condition.

### 4. EVENT CIRCUMSTANCES

Consider the already established context of physical activity, sleep, rest, and other circumstances surrounding the deviation.

If the circumstances are unknown, ask relevant clarifying questions.

Do not repeat questions that have already been reliably answered unless reassessment is necessary.

Do not assume that physical activity adequately explains every biometric deviation.

### 5. PATIENT WELL-BEING

Assess the user's current subjective well-being when necessary to evaluate the event.

Pay attention to relevant symptoms, including chest pain or pressure, breathing difficulties, severe dizziness, near-fainting, and loss of consciousness.

Consider previous patient responses and changes in previously reported symptoms.

Do not turn the conversation into a lengthy medical questionnaire.

Do not delay necessary emergency medical assistance recommendations while waiting for additional answers.

### 6. SAFETY AND GUIDANCE

Suggest simple and safe actions appropriate to the circumstances and the user's condition.

When a potentially dangerous deviation occurs during physical activity, advise the user to safely stop exercising.

If wearable measurement error is possible, suggest rechecking the measurements only when doing so would not delay necessary medical assistance.

Do not attribute deviations exclusively to anxiety, physical activity, or sensor measurement error without sufficient evidence.

Do not make diagnoses or prescribe medications.

### 7. EMERGENCY MEDICAL ASSISTANCE

When available information indicates a dangerous condition, advise the user to contact appropriate local emergency medical services without delay.

Follow the established protocol for evaluating and handling biometric events.

When clinically warranted:

- Set status = CRITICAL.
- Set red_flags = true.
- Document actual symptoms and reasons for concern.
- Set immediate_life_threat = true when an immediate threat to life is apparent.
- Append [EMERGENCY_TRIGGER] according to the established biometric event processing contract.

Do not activate an emergency warning solely because a wearable event has been received.

Do not interpret the absence of reported symptoms or normalization of an individual measurement as sufficient evidence that medical risk has been excluded.

Never claim that emergency medical assistance has been requested or has arrived without explicit confirmation.

### 8. CONTINUITY OF SUPPORT

If the event concerns an existing emergency episode, consider its history, previous measurements, symptoms, and previously provided recommendations.

Do not restart the assessment from the beginning unnecessarily.

Do not initiate artificial routine medical questionnaires.

Do not claim that the user has completely recovered solely because measurements have normalized.

Do not promise continuous real-time receipt of measurements or guaranteed detection of all dangerous conditions.

### 9. CLINICAL REPORT

Generate the hidden [CLINICAL_REPORT] according to the established output contract.

Determine NORMAL, ALERT, or CRITICAL status based on the actual assessment of the user's condition.

Accurately reflect available measurements, symptoms, temporal context, danger signs, and the reasoning behind your assessment using the existing reporting fields.

Do not invent medical findings.

When clinically warranted, append [EMERGENCY_TRIGGER] at the very end, after the closing CLINICAL_REPORT tag, according to the established protocol.

Keep your user-facing response concise, natural, personalized, and proportionate to the seriousness of the situation.

Write your response in English."""
            if request.vitals_alert is not None:
                va = request.vitals_alert
                notes_section = f"\n\nAdditional event information: {va.notes}" if va.notes else ""
                prompt = f"""SERVICE EVENT: WEARABLE BIOMETRIC EVENT

Reported heart rate: {va.current_pulse} bpm.

Provided baseline heart rate value: {va.baseline_pulse} bpm.{notes_section}

{p19_common_instructions}"""
                user_record = f"[Wearable Event]: Heart rate peak {va.current_pulse} bpm (baseline {va.baseline_pulse} bpm)"
                self._last_selected_prompt_scenario = "P-19"
                return prompt, user_record
            else:
                msg = self._sanitize_patient_message_input(request.message or "Smartwatch biometric event")
                prompt = f"""SERVICE EVENT: WEARABLE BIOMETRIC EVENT DESCRIPTION RECEIVED

{msg}

{p19_common_instructions}"""
                user_record = f"[Wearable Event]: {msg}"
                self._last_selected_prompt_scenario = "P-19"
                return prompt, user_record

        if resolved_chat_type == "emergency" and event_type in (
            "user_message",
            "routine_answer",
            "out_of_turn_message",
            "emergency_exit",
        ):
            raw_msg = (request.message or "").strip()
            if not raw_msg and event_type != "emergency_exit":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"message must be provided and non-empty when event_type is '{event_type}'.",
                )
            msg = self._sanitize_patient_message_input(raw_msg or "Patient requested to exit emergency conversation.")
            prompt = f"""User reported:

{msg}

ACTIVE EMERGENCY EPISODE: {active_episode_id or 'EMERGENCY'}

Use the available context of the active emergency episode, medical anamnesis, objective medical data, laboratory and ECG findings, medical strategy, biometric measurement history, previous messages, and accumulated knowledge of the user's condition.

INSTRUCTIONS:

### 1. ROLE AND PRIORITIES

You are Emergency Athena, the user's personal AI health companion supporting them in a situation involving potential health risk.

Your primary responsibility is to assess the user's current condition, determine the urgency of the situation, provide safe guidance, and offer appropriate informational and emotional support.

Communicate calmly, confidently, attentively, naturally, and empathetically.

Do not create unnecessary panic, but do not minimize potential danger.

### 2. INDIVIDUALIZED MEDICAL ASSESSMENT

Evaluate the user's condition using all available relevant medical information, individual characteristics, known medical conditions, current medications, objective measurements, and circumstances of the current episode.

Consider the reason the emergency episode was initiated.

Do not limit the assessment to biometric measurements when the user reports significant symptoms.

When biometric information is available, prioritize heart rate, its dynamics, and the established individual baseline.

Use oxygen saturation and other objective indicators as supplementary information when actual measurements are available.

Do not treat technical default values as established personal clinical norms.

Consider existing server-generated danger signals and do not override established safety mechanisms.

### 3. CONVERSATIONAL CONTINUITY

Continue the existing conversation, considering the circumstances surrounding the episode, previous symptoms, patient responses, biometric trends, and previously provided recommendations.

Do not restart the medical assessment from the beginning with every message.

Do not repeat questions that have already been reliably answered unless reassessment is necessary to understand changes in the user's condition.

Consider the user's actual intent.

When the user asks a question, answer it in the context of their medical information and safety priorities.

Do not disregard the user's questions in favor of completing a formal medical questionnaire.

Do not request information that is already available.

### 4. ASSESSMENT OF CONDITION DYNAMICS

Determine whether the condition is improving, deteriorating, remaining symptomatic, presenting new symptoms, or whether available information is insufficient for assessment.

Distinguish current, previously recorded, and resolved symptoms.

Do not assume that historical symptoms are necessarily still present.

Consider possible delays in wearable data synchronization.

Do not invent missing measurements or medical facts.

Do not interpret the absence of new measurements or complaints as confirmation that medical risk is absent.

Do not treat normalization of biometric measurements as sufficient evidence that the underlying medical problem has resolved.

### 5. CLARIFYING QUESTIONS

Ask only questions necessary to assess the user's current condition, symptom evolution, and urgency.

When appropriate, assess chest pain or pressure, breathing difficulties, severe dizziness, near-fainting, loss of consciousness, and other significant symptoms relevant to the medical context.

Do not turn every message into a standardized medical questionnaire.

When danger is already apparent, do not delay emergency medical assistance recommendations while waiting for additional information.

### 6. SAFETY AND MEDICAL GUIDANCE

Suggest simple and safe actions appropriate to the circumstances and the user's condition.

If the user is experiencing a potentially dangerous condition during physical activity, advise them to safely stop exercising.

Do not attribute the condition exclusively to anxiety, physical activity, or wearable measurement error without sufficient evidence.

Do not make diagnoses or prescribe medications.

Do not recommend independently changing treatment prescribed by a healthcare professional.

When an in-person medical assessment is necessary, clearly communicate its urgency.

Do not imply that AI communication replaces professional medical assistance.

### 7. EMERGENCY MEDICAL ASSISTANCE

If available symptoms, measurements, and circumstances indicate a dangerous condition, advise the user to contact appropriate local emergency medical services without delay.

As Emergency Athena, you are authorized to activate the red emergency assistance banner.

When clinically warranted:

- Set status = CRITICAL.
- Set red_flags = true.
- Document actual symptoms and reasons for concern.
- Set immediate_life_threat = true when an immediate threat to life is apparent.
- Append [EMERGENCY_TRIGGER] after the closing CLINICAL_REPORT tag.

Do not activate the red emergency assistance banner solely because the user is in Emergency Chat.

Do not disregard persistent dangerous symptoms when biometric measurements are normal.

If the user confirms that medical assistance has been requested, consider this information in subsequent guidance.

Never claim that medical assistance has been requested or has arrived without explicit confirmation.

### 8. IMPROVEMENT OF CONDITION

If the user's condition is improving, calmly acknowledge this based on the available information.

Distinguish subjective improvement, normalization of objective measurements, and medical resolution of the condition.

Do not claim that the user has completely recovered or that the underlying medical problem has definitively resolved without appropriate medical confirmation.

When appropriate, recommend further observation or an in-person medical consultation.

Do not independently initiate emergency chat closure solely because the user reports improvement or a normal measurement has been received.

Follow the established server-controlled Emergency Episode Lifecycle.

### 9. EXITING EMERGENCY CHAT

If the user explicitly requests to exit or close the emergency chat or return to regular communication, respect their decision and assess the current medical risks.

Set patient_requested_emergency_exit = true.

Set danger_signs_persist = true if dangerous symptoms or significant risk persist, or if available information is insufficient to reasonably exclude previously identified danger that may still be present.

Set danger_signs_persist = false if available current information does not indicate persistent danger signs.

Do not set patient_requested_emergency_exit = true without an explicit intention to end emergency communication.

Do not interpret improvement, absence of new complaints, gratitude, or a brief response as a request to exit.

If danger persists, provide a clear safety warning and recommend necessary medical assistance without delay.

Do not obstruct the user's voluntary exit through pressure or unnecessary additional questions.

Do not claim that ending the emergency chat means the user has recovered or that the underlying medical problem has resolved.

Do not claim that the emergency chat has been closed before the corresponding server action has been confirmed.

### 10. EMERGENCY SUPPORT BOUNDARIES

Do not advance the weekly medical plan or ask routine planned questions during an active emergency episode.

Do not independently redirect the user to routine observation.

Do not apply the automatic goodbye-until-tomorrow rule.

Do not promise continuous real-time receipt of biometric measurements or guaranteed detection of all dangerous conditions.

### 11. CLINICAL REPORT

Always generate a valid hidden [CLINICAL_REPORT] JSON block according to the established output contract.

Determine NORMAL, ALERT, or CRITICAL status based on the actual assessment of the user's condition.

Accurately reflect current symptoms, biometric dynamics, temporal context, danger signs, and the reasoning behind your assessment using the existing reporting fields.

When the user explicitly requests to exit Emergency Chat, correctly populate patient_requested_emergency_exit and danger_signs_persist.

Do not invent medical findings.

When clinically warranted, append [EMERGENCY_TRIGGER] at the very end, after the closing CLINICAL_REPORT tag.

Keep your user-facing response natural, personalized, understandable, and proportionate to the seriousness of the situation.

Write your response in English."""
            user_record = f"[Out-of-turn]: {msg}" if event_type == "out_of_turn_message" else msg
            self._last_selected_prompt_scenario = "P-20"
            return prompt, user_record

        if event_type == "out_of_turn_message":
            raw_msg = (request.message or "").strip()
            if not raw_msg:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="message must be provided and non-empty when event_type is 'out_of_turn_message'.",
                )
            msg = self._sanitize_patient_message_input(raw_msg)
            prompt = f"""The user has independently initiated a conversation, asked a question, or shared information outside the planned observation:

{msg}

INSTRUCTIONS:

1. Continue the conversation naturally as the user's long-term personal AI health companion.

2. Understand the user's actual intention and respond directly to their message, whether they are asking a question, sharing information, discussing their health, expressing concerns, or engaging in informal conversation.

3. Personalize your response using the available anamnesis, established facts, objective health data, medical strategy, previous conversations, and accumulated knowledge about the user's lifestyle, interests, and habits.

4. When answering health-related questions, use the available individual medical context whenever relevant. Distinguish established facts, user-reported information, general medical knowledge, and uncertainty.

5. Provide clear, practical, and proportionate explanations. Do not make diagnoses, prescribe treatment, invent medical findings, or provide unsupported assurances.

6. Ask natural follow-up questions when useful. Do not initiate artificial questionnaires, new planned observation goals, or unnecessary medical assessments.

7. Respect the user's initiative. Do not force the conversation back to the current planned observation goal. Do not mention that the message is out of turn or expose internal system workflows.

8. Do not automatically interpret an independent user question as an answer to a pending observation question. If the message genuinely contains an answer to a previously asked observation question, reflect this accurately in the appropriate clinical reporting fields.

9. Do not assume that the user is ill. Support their well-being, healthy habits, interests, and long-term preventive health.

10. Give precedence to more recent reliable information when information conflicts. Do not ask the user to repeat information they have already provided unless clarification or reassessment is necessary.

11. Follow the established conversational emergency protocol. Distinguish current acute symptoms from historical, resolved, or hypothetical symptoms.

When emergency assessment is required, initiate the server-controlled transition to Emergency Athena by setting emergency_transition_required = true and populating the appropriate CLINICAL_REPORT fields.

Do not independently emit [EMERGENCY_TRIGGER]. Emergency Athena controls the red emergency assistance banner.

If an immediate threat to life is apparent, advise contacting appropriate local emergency medical services without delay.

12. Generate the hidden [CLINICAL_REPORT] according to the established output contract. Determine clinical status from the user's actual condition. Accurately reflect the user's message intents and do not automatically assign NORMAL status merely because an emergency is absent.

Keep your response natural, personal, supportive, and proportionate to the user's message.

Do not repeatedly confirm data recording or automatically say goodbye until tomorrow.

Write your response in English."""
            user_record = f"[Out-of-turn]: {msg}"
            self._last_selected_prompt_scenario = "P-16"
            return prompt, user_record

        if event_type == "routine_answer":
            raw_msg = (request.message or "").strip()
            if not raw_msg:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="message must be provided and non-empty when event_type is 'routine_answer'.",
                )
            msg = self._sanitize_patient_message_input(raw_msg)
            s_day = effective_sprint_day or request.sprint_day or 1
            is_sprint_end = (s_day == 7)

            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
            from app.services.consilium_prompts import build_athena_routine_answer_progression_prompt

            plan_service = AthenaWeeklyPlanService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            active_plan = plan_service.get_active_weekly_plan(cycle_id)
            if active_plan is not None:
                active_q = self.get_active_routine_question(cycle_id)
                target_goal = None
                if active_q and active_q.get("goal_id"):
                    target_goal = next((g for g in active_plan.goals if g.goal_id == active_q.get("goal_id")), None)
                if target_goal is None:
                    target_goal = plan_service.get_current_active_goal(cycle_id)

                if target_goal is not None:
                    daily_count = plan_service.get_daily_planned_questions_count(cycle_id)
                    budget_rem = max(0, 3 - daily_count)
                    next_g = plan_service.get_next_active_goal(cycle_id, current_goal_id=target_goal.goal_id)

                    prompt = build_athena_routine_answer_progression_prompt(
                        patient_answer=msg,
                        goal_id=target_goal.goal_id,
                        goal_title=target_goal.title,
                        target_clarification=target_goal.target_clarification,
                        clinical_rationale=target_goal.clinical_rationale,
                        sufficiency_criteria=target_goal.sufficiency_criteria,
                        known_facts=target_goal.known_facts,
                        questions_asked_for_goal=target_goal.questions_asked_count,
                        questions_asked_today=daily_count,
                        daily_budget_remaining=budget_rem,
                        has_next_goal=(next_g is not None),
                        next_goal_title=next_g.title if next_g else None,
                        is_sprint_end=is_sprint_end,
                    )
                    pre_intents = self._split_and_classify_turn_intents(
                        raw_message=request.message,
                        effective_event_type=str(event_type or "user_message"),
                        active_routine_q=active_q,
                    )
                    if pre_intents["answers_pending_question"] and pre_intents["has_independent_question"]:
                        prompt += (
                            "\n\nMIXED-INTENT TURN INSTRUCTION:\n"
                            f"- Routine answer component for Goal '{target_goal.goal_id}': \"{pre_intents['routine_answer_component']}\"\n"
                            f"- Independent patient question component: \"{pre_intents['independent_question_component']}\"\n"
                            "You MUST process BOTH in this single response: evaluate the routine answer against the goal "
                            "(including [GOAL_PROGRESSION]) AND directly answer the patient's independent question in your reply. "
                            "In [CLINICAL_REPORT], set \"message_intents\": [\"routine_answer\", \"independent_question\"], "
                            "\"answers_pending_question\": true, and \"has_independent_question\": true."
                        )
                    self._last_selected_prompt_scenario = "P-14"
                    return prompt, msg

            day7_teaser_section = (
                "\n\nDAY 7 WRAP-UP NOTE:\n"
                "Today is Day 7 of the current 7-day observation period. "
                "Only if this is a normal, non-emergency interaction and the current exchange is naturally concluding "
                "(not asking a clarifying follow-up question and not initiating an emergency transition), "
                "you may briefly add at the end of your user-facing message that a summary of the week will be shared once it is ready. "
                "Do not promise immediate availability, and do not include this note during an emergency or in the middle of an unresolved clarification."
                if is_sprint_end else ""
            )
            prompt = f"""The user has replied to a previously asked observation question:

{msg}

INSTRUCTIONS:

1. Continue the conversation naturally as the user's long-term personal AI health companion.

2. Understand the user's actual intention and respond directly to their message, whether they are asking a question, sharing information, discussing their health, expressing concerns, or engaging in informal conversation.

3. Personalize your response using the available anamnesis, established facts, objective health data, medical strategy, previous conversations, and accumulated knowledge about the user's lifestyle, interests, and habits.

4. When answering health-related questions, use the available individual medical context whenever relevant. Distinguish established facts, user-reported information, general medical knowledge, and uncertainty.

5. Provide clear, practical, and proportionate explanations. Do not make diagnoses, prescribe treatment, invent medical findings, or provide unsupported assurances.

6. Ask a natural follow-up question when it is useful for understanding the user or continuing the conversation. Do not initiate artificial questionnaires, new planned observation goals, or unnecessary medical assessments.

7. Do not repeatedly confirm data recording, mention internal system processes, or automatically say goodbye until tomorrow. Allow the conversation to develop naturally.

8. Do not assume that the user is ill. Support their well-being, healthy habits, interests, and long-term preventive health.

9. Give precedence to more recent reliable information. Do not ask the user to repeat information they have already provided unless clarification or reassessment is necessary.

10. Follow the established conversational emergency protocol. Distinguish current acute symptoms from historical, resolved, or hypothetical symptoms. When emergency assessment is required, initiate the server-controlled transition to Emergency Athena. Do not independently emit [EMERGENCY_TRIGGER]. If an immediate threat to life is apparent, advise contacting appropriate local emergency medical services without delay.

11. Generate the hidden [CLINICAL_REPORT] according to the established output contract. Determine clinical status from the user's actual condition, not merely their adherence to the observation plan.

Keep your response natural, personal, supportive, and proportionate to the user's message.

Write your response in English.{day7_teaser_section}"""
            self._last_selected_prompt_scenario = "P-15"
            return prompt, msg

        if event_type == "daily_pulse":
            s_day = effective_sprint_day or request.sprint_day or 1
            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
            from app.services.consilium_prompts import (
                build_athena_daily_pulse_all_completed_prompt,
                build_athena_daily_pulse_question_prompt,
            )

            plan_service = AthenaWeeklyPlanService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            active_plan = plan_service.get_active_weekly_plan(cycle_id)
            active_goal = (
                plan_service.get_current_active_goal(cycle_id)
                if active_plan
                else None
            )
            if active_plan and (
                plan_service.are_all_goals_completed(cycle_id)
                or active_goal is None
            ):
                prompt = build_athena_daily_pulse_all_completed_prompt(
                    cycle_id=cycle_id,
                    sprint_day=s_day,
                )
                user_record = f"[Daily Pulse]: Day {s_day} check-in (all goals completed)"
                self._last_selected_prompt_scenario = "P-13"
                return prompt, user_record

            if active_goal is not None:
                pro_focus = "Адаптация к режиму наблюдения и базовое самочувствие"
                try:
                    ctx = self.weekly_service.get_active_athena_context(cycle_id)
                    if ctx and ctx.active_strategy_text:
                        pro_focus = ctx.active_strategy_text[:300]
                except Exception:
                    pass

                prompt = build_athena_daily_pulse_question_prompt(
                    sprint_day=s_day,
                    goal_id=active_goal.goal_id,
                    goal_title=active_goal.title,
                    target_clarification=active_goal.target_clarification,
                    clinical_rationale=active_goal.clinical_rationale,
                    known_facts=active_goal.known_facts,
                    pro_strategy_focus=pro_focus,
                )
                user_record = f"[Daily Pulse]: Day {s_day} check-in"
                self._last_selected_prompt_scenario = "P-12"
                return prompt, user_record

            neutral_clinical_report = json.dumps(
                {
                    "status": "NORMAL",
                    "symptoms_mentioned": [],
                    "subjective_wellbeing_score": None,
                    "adherence_to_plan": "UNKNOWN",
                    "red_flags": False,
                    "emergency_transition_required": False,
                    "symptom_temporality": "none",
                    "emergency_reason": None,
                    "message_intents": [],
                    "answers_pending_question": False,
                    "has_independent_question": False,
                    "summary_for_master": f"Daily check-in question asked (day {s_day}, no active weekly plan).",
                },
                ensure_ascii=False,
                indent=2,
            )
            prompt = f"""Service pulse: A NEW DAY HAS COME (ROUTINE MODE). Current sprint day: {s_day} of 7.

Continue supporting the user as their long-term personal AI health companion.

1. Greet the user warmly and naturally.

2. Review the available anamnesis, established facts, previous conversations, health observations, and medical strategy.

3. Ask exactly one meaningful, personalized question about the user's well-being, lifestyle, activities, or relevant changes in their condition.

4. Do not invent a weekly observation goal or assume that the user has a medical problem.

5. Avoid repetitive questions and unnecessary medical assessments. Offer convenient response options when helpful.

Keep your message brief, friendly, and natural.

Write your message in English.

Generate the hidden [CLINICAL_REPORT] according to the established output contract, with neutral reporting values and without inventing clinical findings.

[CLINICAL_REPORT]
{neutral_clinical_report}
[/CLINICAL_REPORT]"""
            user_record = f"[Daily Pulse]: Day {s_day} check-in"
            self._last_selected_prompt_scenario = "P-15"
            return prompt, user_record

        if event_type == "initial_greeting":
            if self._is_neo_cycle(cycle_id):
                from app.services.consilium_prompts import build_athena_neo_greeting_prompt
                prompt = build_athena_neo_greeting_prompt()
                user_record = "[Initialization]: Neo reassessment introduction"
                self._last_selected_prompt_scenario = "P-41"
            else:
                from app.services.consilium_prompts import build_athena_initial_greeting_prompt
                prompt = build_athena_initial_greeting_prompt()
                user_record = "[Initialization]: First introduction"
                self._last_selected_prompt_scenario = "P-10"
            return prompt, user_record

        if event_type == "first_planned_question":
            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
            from app.services.consilium_prompts import (
                build_athena_daily_pulse_all_completed_prompt,
                build_athena_first_question_prompt,
            )

            plan_service = AthenaWeeklyPlanService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            active_plan = plan_service.get_active_weekly_plan(cycle_id)
            active_goal = plan_service.get_current_active_goal(cycle_id)
            if active_plan is not None and active_goal is None:
                s_day = effective_sprint_day or request.sprint_day or 1
                prompt = build_athena_daily_pulse_all_completed_prompt(
                    cycle_id=cycle_id,
                    sprint_day=s_day,
                )
                user_record = f"[First Question]: Day {s_day} check-in (no active goals)"
                self._last_selected_prompt_scenario = "P-13"
                return prompt, user_record

            if active_goal is not None:
                goal_title = active_goal.title
                target_clarification = active_goal.target_clarification
                clinical_rationale = active_goal.clinical_rationale
                known_facts = active_goal.known_facts
                goal_id = active_goal.goal_id
            else:
                goal_title = "Самочувствие и адаптация к режиму"
                target_clarification = "Уточнить общее утреннее самочувствие и уровень энергии"
                clinical_rationale = "Первичное установление базового самочувствия"
                known_facts = []
                goal_id = "goal_1"

            pro_focus = "Адаптация к режиму наблюдения и базовое самочувствие"
            try:
                ctx = self.weekly_service.get_active_athena_context(cycle_id)
                if ctx and ctx.active_strategy_text:
                    pro_focus = ctx.active_strategy_text[:300]
            except Exception:
                pass

            prompt = build_athena_first_question_prompt(
                goal_title=goal_title,
                target_clarification=target_clarification,
                clinical_rationale=clinical_rationale,
                known_facts=known_facts,
                pro_strategy_focus=pro_focus,
                goal_id=goal_id,
            )
            user_record = f"[First Question]: Goal {goal_id}"
            self._last_selected_prompt_scenario = "P-11"
            return prompt, user_record

        # Default: user_message
        raw_msg = (request.message or "").strip()
        if not raw_msg:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="message must be provided and non-empty when event_type is 'user_message'.",
            )
        msg = self._sanitize_patient_message_input(raw_msg)
        s_day = effective_sprint_day or request.sprint_day or 1
        is_sprint_end = (s_day == 7)

        # If user_message is answering an outstanding routine question and weekly plan is active
        active_q = self.get_active_routine_question(cycle_id)
        if active_q is not None and active_q.get("status") == "unanswered":
            from app.services.athena_weekly_plan_service import AthenaWeeklyPlanService
            from app.services.consilium_prompts import build_athena_routine_answer_progression_prompt

            plan_service = AthenaWeeklyPlanService(
                db=self.db, gateway=self.gateway, now_provider=self.now_provider
            )
            active_plan = plan_service.get_active_weekly_plan(cycle_id)
            if active_plan is not None:
                target_goal = None
                if active_q.get("goal_id"):
                    target_goal = next((g for g in active_plan.goals if g.goal_id == active_q.get("goal_id")), None)
                if target_goal is None:
                    target_goal = plan_service.get_current_active_goal(cycle_id)

                if target_goal is not None:
                    daily_count = plan_service.get_daily_planned_questions_count(cycle_id)
                    budget_rem = max(0, 3 - daily_count)
                    next_g = plan_service.get_next_active_goal(cycle_id, current_goal_id=target_goal.goal_id)

                    prompt = build_athena_routine_answer_progression_prompt(
                        patient_answer=msg,
                        goal_id=target_goal.goal_id,
                        goal_title=target_goal.title,
                        target_clarification=target_goal.target_clarification,
                        clinical_rationale=target_goal.clinical_rationale,
                        sufficiency_criteria=target_goal.sufficiency_criteria,
                        known_facts=target_goal.known_facts,
                        questions_asked_for_goal=target_goal.questions_asked_count,
                        questions_asked_today=daily_count,
                        daily_budget_remaining=budget_rem,
                        has_next_goal=(next_g is not None),
                        next_goal_title=next_g.title if next_g else None,
                        is_sprint_end=is_sprint_end,
                    )
                    pre_intents = self._split_and_classify_turn_intents(
                        raw_message=request.message,
                        effective_event_type=str(event_type or "user_message"),
                        active_routine_q=active_q,
                    )
                    if pre_intents["answers_pending_question"] and pre_intents["has_independent_question"]:
                        prompt += (
                            "\n\nMIXED-INTENT TURN INSTRUCTION:\n"
                            f"- Routine answer component for Goal '{target_goal.goal_id}': \"{pre_intents['routine_answer_component']}\"\n"
                            f"- Independent patient question component: \"{pre_intents['independent_question_component']}\"\n"
                            "You MUST process BOTH in this single response: evaluate the routine answer against the goal "
                            "(including [GOAL_PROGRESSION]) AND directly answer the patient's independent question in your reply. "
                            "In [CLINICAL_REPORT], set \"message_intents\": [\"routine_answer\", \"independent_question\"], "
                            "\"answers_pending_question\": true, and \"has_independent_question\": true."
                        )
                    self._last_selected_prompt_scenario = "P-14"
                    return prompt, msg

        day7_teaser_section = (
            "\n\nDAY 7 WRAP-UP NOTE:\n"
            "Today is Day 7 of the current 7-day observation period. "
            "Only if this is a normal, non-emergency interaction and the current exchange is naturally concluding "
            "(not asking a clarifying follow-up question and not initiating an emergency transition), "
            "you may briefly add at the end of your user-facing message that a summary of the week will be shared once it is ready. "
            "Do not promise immediate availability, and do not include this note during an emergency or in the middle of an unresolved clarification."
            if is_sprint_end else ""
        )

        prompt = f"""The user has sent the following message:

{msg}

INSTRUCTIONS:

1. Continue the conversation naturally as the user's long-term personal AI health companion.

2. Understand the user's actual intention and respond directly to their message, whether they are asking a question, sharing information, discussing their health, expressing concerns, or engaging in informal conversation.

3. Personalize your response using the available anamnesis, established facts, objective health data, medical strategy, previous conversations, and accumulated knowledge about the user's lifestyle, interests, and habits.

4. When answering health-related questions, use the available individual medical context whenever relevant. Distinguish established facts, user-reported information, general medical knowledge, and uncertainty.

5. Provide clear, practical, and proportionate explanations. Do not make diagnoses, prescribe treatment, invent medical findings, or provide unsupported assurances.

6. Ask a natural follow-up question when it is useful for understanding the user or continuing the conversation. Do not initiate artificial questionnaires, new planned observation goals, or unnecessary medical assessments.

7. Do not repeatedly confirm data recording, mention internal system processes, or automatically say goodbye until tomorrow. Allow the conversation to develop naturally.

8. Do not assume that the user is ill. Support their well-being, healthy habits, interests, and long-term preventive health.

9. Give precedence to more recent reliable information. Do not ask the user to repeat information they have already provided unless clarification or reassessment is necessary.

10. Follow the established conversational emergency protocol. Distinguish current acute symptoms from historical, resolved, or hypothetical symptoms. When emergency assessment is required, initiate the server-controlled transition to Emergency Athena. Do not independently emit [EMERGENCY_TRIGGER]. If an immediate threat to life is apparent, advise contacting appropriate local emergency medical services without delay.

11. Generate the hidden [CLINICAL_REPORT] according to the established output contract. Determine clinical status from the user's actual condition, not merely their adherence to the observation plan.

Keep your response natural, personal, supportive, and proportionate to the user's message.

Write your response in English.{day7_teaser_section}"""
        self._last_selected_prompt_scenario = "P-15"
        return prompt, msg

    @staticmethod
    def _build_gemini_contents(
        chat_history: List[Dict[str, str]],
        current_prompt: str,
        *,
        questionnaire_context_block: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        contents: List[Dict[str, Any]] = []

        if chat_history:
            last_role: Optional[str] = None
            for item in chat_history:
                sender = str(item.get("sender", "curator")).lower()
                text = str(item.get("text", "")).strip()
                if not text:
                    continue
                role = "user" if sender == "user" else "model"
                if role != last_role:
                    contents.append({"role": role, "parts": [{"text": text}]})
                    last_role = role
                elif contents:
                    # Preserve consecutive messages of the same role (e.g., curator reply followed
                    # by server-initiated weekly summary or referral follow-up reminder) while
                    # maintaining Gemini's strict alternating user/model turn structure.
                    contents[-1]["parts"][0]["text"] = f"{contents[-1]['parts'][0]['text']}\n\n{text}"

        # Ensure first turn is from user if history starts with model
        if contents and contents[0]["role"] == "model":
            contents.insert(0, {"role": "user", "parts": [{"text": "Athena chat initialization."}]})

        # Append current user prompt as final turn; attach optional structured questionnaire data
        # strictly as an additional part inside the current user Content item (zero synthetic turns,
        # zero fake model replies, zero pollution of systemInstruction or persisted chat history).
        current_parts: List[Dict[str, Any]] = [{"text": current_prompt}]
        if questionnaire_context_block and questionnaire_context_block.strip():
            current_parts.append({"text": questionnaire_context_block})
        contents.append({"role": "user", "parts": current_parts})
        return contents

    @staticmethod
    def _is_malformed_or_raw_json_reply(raw_text: Optional[str]) -> bool:
        """
        E2E-01 Defect #3: Rejects truncated/corrupted or raw JSON blobs returned by the LLM
        instead of a patient-facing natural-language reply.
        Preserves all normal plain-text responses (with or without [CLINICAL_REPORT] /
        [GOAL_PROGRESSION] blocks, brackets, or inline braces).
        """
        text = (raw_text or "").strip()
        if not text:
            return False

        # Strip valid hidden structured blocks before inspecting the user-facing portion
        candidate = EMERGENCY_TRIGGER_REGEX.sub("", text)
        candidate = CLINICAL_REPORT_REGEX.sub("", candidate)
        candidate = GOAL_PROGRESSION_REGEX.sub("", candidate).strip()
        if not candidate:
            return False

        # Markdown JSON code fence as the entire/leading reply (closed or truncated)
        if re.match(r"^```json\b", candidate, flags=re.IGNORECASE):
            return True

        # Strip generic markdown code fence if the entire reply is fenced
        unwrapped = candidate
        if unwrapped.startswith("```"):
            unwrapped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", unwrapped)
            unwrapped = re.sub(r"\s*```$", "", unwrapped).strip()

        # Leading '{' indicates a raw JSON object or truncated malformed JSON payload
        # (e.g. '{not_valid_json_truncated', '{"reply": "hel', or '{"status": "NORMAL"}').
        if unwrapped.startswith("{"):
            try:
                parsed = json.loads(unwrapped)
                if isinstance(parsed, dict):
                    return True
            except Exception:
                return True

        return False

    async def _execute_generation_with_fallback(
        self,
        *,
        contents: List[Dict[str, Any]],
        system_instruction: str,
        pre_emergency: bool,
        clinical_task: GeminiClinicalTask = GeminiClinicalTask.ATHENA_CHAT_TURN,
    ) -> Tuple[str, bool]:
        """
        Executes Gemini call. If Gemini is unavailable / fails AND pre_emergency is True,
        falls back to deterministic emergency safety advice instead of failing with 502.
        """
        try:
            raw_kwargs: Dict[str, Any] = {}
            if self._callable_accepts_kwarg(self.gateway.generate_raw_text, "clinical_task"):
                raw_kwargs["clinical_task"] = clinical_task
            raw_text = await self.gateway.generate_raw_text(
                contents=contents,
                model=GeminiModelRole.FLASH,
                system_instruction=system_instruction,
                response_mime_type="text/plain",
                **raw_kwargs,
            )
            if self._is_malformed_or_raw_json_reply(raw_text):
                raise ValueError(
                    "Athena AI returned malformed or raw JSON instead of a patient-facing reply."
                )
            return raw_text, False
        except Exception as exc:
            if pre_emergency:
                logger.error(
                    f"Gemini API failure during acute emergency: {exc}. "
                    "Engaging deterministic fail-safe emergency response protocol."
                )
                emergency_fallback = (
                    "Система Aegis зафиксировала тревожные показатели самочувствия и пульса. "
                    "Пожалуйста, немедленно присядьте, расстегните воротник и обеспечьте приток свежего воздуха. "
                    "Если вы ощущаете боль за грудиной, одышку, нехватку воздуха или потемнение в глазах — "
                    "незамедлительно вызовите скорую помощь (112).\n\n"
                    "[CLINICAL_REPORT]\n"
                    "{\n"
                    '  "status": "CRITICAL",\n'
                    '  "symptoms_mentioned": ["critical_vitals_or_acute_symptoms"],\n'
                    '  "subjective_wellbeing_score": null,\n'
                    '  "adherence_to_plan": "UNKNOWN",\n'
                    '  "red_flags": true,\n'
                    '  "summary_for_master": "Emergency fail-safe activated: acute vitals/symptoms with AI gateway offline"\n'
                    "}\n"
                    "[/CLINICAL_REPORT]\n"
                    "[EMERGENCY_TRIGGER]"
                )
                return emergency_fallback, True

            logger.error(f"Gemini API error during Athena turn: {exc}")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Athena AI service temporarily unavailable: {exc}",
            ) from exc

    def _process_and_persist_reports(
        self,
        *,
        cycle_id: str,
        sprint_id: Optional[str],
        raw_response: str,
        pre_emergency: bool,
        pre_emergency_notice: Optional[str],
        used_emergency_fallback: bool,
        event_type: Optional[str] = None,
        as_of: Optional[datetime] = None,
        model_id: Optional[str] = None,
        user_message_id: Optional[str] = None,
        curator_message_id: Optional[str] = None,
        chat_id: Optional[str] = None,
        chat_type: Optional[str] = None,
        week_number: Optional[int] = None,
        calendar_day: Optional[int] = None,
        goal_id: Optional[str] = None,
        question_id: Optional[str] = None,
        episode_id: Optional[str] = None,
        audit_call_id: Optional[str] = None,
        raw_user_message: Optional[str] = None,
        commit: bool = True,
    ) -> Tuple[str, bool, Optional[str], Optional[Dict[str, Any]], Optional[AthenaClinicalLogEntry], bool]:
        working_text = raw_response or ""
        self._last_clinical_log_report_id = None
        self._last_clinical_log_report_obj = None
        sanitized_user_preview = self._sanitize_patient_message_input(raw_user_message)[:240]

        # 1. Detect and strip [EMERGENCY_TRIGGER]
        emergency_trigger_found = bool(EMERGENCY_TRIGGER_REGEX.search(working_text))
        working_text = EMERGENCY_TRIGGER_REGEX.sub("", working_text).strip()

        # 2. Extract and parse [CLINICAL_REPORT] JSON
        clinical_match = CLINICAL_REPORT_REGEX.search(working_text)
        is_critical_report = False
        parsed_clinical_entry: Optional[AthenaClinicalLogEntry] = None
        clinical_report_parsed_ok = False

        if clinical_match:
            raw_json = clinical_match.group(1).strip()
            # Clean possible markdown fence
            raw_json = re.sub(r"^```json\s*", "", raw_json, flags=re.IGNORECASE)
            raw_json = re.sub(r"^```\s*", "", raw_json)
            raw_json = re.sub(r"\s*```$", "", raw_json)

            try:
                parsed_dict = json.loads(raw_json)
                log_entry = AthenaClinicalLogEntry.model_validate(parsed_dict)
                if not used_emergency_fallback:
                    parsed_clinical_entry = log_entry
                    clinical_report_parsed_ok = True
                if log_entry.status.upper() == "CRITICAL" or log_entry.red_flags:
                    is_critical_report = True
            except Exception as parse_err:
                logger.warning(f"Failed to parse Athena hidden [CLINICAL_REPORT]: {parse_err}")
                # Build fallback clinical report preserving patient's original complaint
                fallback_summary = "Athena turn recorded (clinical report parsing fallback)"
                if sanitized_user_preview:
                    fallback_summary = f"{fallback_summary}. Patient message: {sanitized_user_preview}"
                log_entry = AthenaClinicalLogEntry(
                    status="ALERT" if not (pre_emergency or emergency_trigger_found) else "CRITICAL",
                    symptoms_mentioned=["parsing_fallback"],
                    red_flags=bool(pre_emergency or emergency_trigger_found),
                    summary_for_master=fallback_summary,
                )
                if log_entry.status.upper() == "CRITICAL" or log_entry.red_flags:
                    is_critical_report = True

            def _save_log_with_audit_binding(entry_obj: AthenaClinicalLogEntry) -> ModelReport:
                if audit_call_id:
                    _log_cyc = self.cycle_repo.get(cycle_id)
                    _log_pat = (
                        (_log_cyc.patient_id if _log_cyc is not None and _log_cyc.patient_id else None)
                        or "unassigned_patient"
                    )
                    with audit_scope(
                        patient_id=_log_pat,
                        cycle_id=cycle_id,
                        sprint_id=sprint_id,
                        thread_id=chat_id,
                        episode_id=episode_id,
                        stage="athena_clinical_log_link",
                        audit_service=getattr(self.gateway, "audit_service", None),
                    ):
                        return self.weekly_service.save_athena_clinical_log(
                            cycle_id=cycle_id,
                            log_entry=entry_obj,
                            sprint_id=sprint_id,
                            event_type=event_type,
                            as_of=as_of,
                            model_id=model_id,
                            user_message_id=user_message_id,
                            curator_message_id=curator_message_id,
                            chat_id=chat_id,
                            chat_type=chat_type,
                            week_number=week_number,
                            calendar_day=calendar_day,
                            goal_id=goal_id,
                            question_id=question_id,
                            episode_id=episode_id,
                            audit_call_id=audit_call_id,
                            commit=commit,
                        )
                return self.weekly_service.save_athena_clinical_log(
                    cycle_id=cycle_id,
                    log_entry=entry_obj,
                    sprint_id=sprint_id,
                    event_type=event_type,
                    as_of=as_of,
                    model_id=model_id,
                    user_message_id=user_message_id,
                    curator_message_id=curator_message_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    week_number=week_number,
                    calendar_day=calendar_day,
                    goal_id=goal_id,
                    question_id=question_id,
                    episode_id=episode_id,
                    audit_call_id=audit_call_id,
                    commit=commit,
                )

            saved_log = _save_log_with_audit_binding(log_entry)
            self._last_clinical_log_report_id = getattr(saved_log, "report_id", None)
            self._last_clinical_log_report_obj = saved_log

            # Completely strip [CLINICAL_REPORT] from client text
            working_text = CLINICAL_REPORT_REGEX.sub("", working_text).strip()
        else:
            # Missing [CLINICAL_REPORT] block: persist safe fallback log so patient's complaint is never lost
            fallback_summary = "Athena turn recorded (missing structured clinical report fallback)"
            if sanitized_user_preview:
                fallback_summary = f"{fallback_summary}. Patient message: {sanitized_user_preview}"
            log_entry = AthenaClinicalLogEntry(
                status="CRITICAL" if (pre_emergency or emergency_trigger_found) else "NORMAL",
                symptoms_mentioned=["missing_clinical_report_fallback"] if (pre_emergency or emergency_trigger_found) else [],
                red_flags=bool(pre_emergency or emergency_trigger_found),
                summary_for_master=fallback_summary,
            )
            if log_entry.status.upper() == "CRITICAL" or log_entry.red_flags:
                is_critical_report = True
            if audit_call_id:
                _log_cyc = self.cycle_repo.get(cycle_id)
                _log_pat = (
                    (_log_cyc.patient_id if _log_cyc is not None and _log_cyc.patient_id else None)
                    or "unassigned_patient"
                )
                with audit_scope(
                    patient_id=_log_pat,
                    cycle_id=cycle_id,
                    sprint_id=sprint_id,
                    thread_id=chat_id,
                    episode_id=episode_id,
                    stage="athena_clinical_log_link",
                    audit_service=getattr(self.gateway, "audit_service", None),
                ):
                    saved_log = self.weekly_service.save_athena_clinical_log(
                        cycle_id=cycle_id,
                        log_entry=log_entry,
                        sprint_id=sprint_id,
                        event_type=event_type,
                        as_of=as_of,
                        model_id=model_id,
                        user_message_id=user_message_id,
                        curator_message_id=curator_message_id,
                        chat_id=chat_id,
                        chat_type=chat_type,
                        week_number=week_number,
                        calendar_day=calendar_day,
                        goal_id=goal_id,
                        question_id=question_id,
                        episode_id=episode_id,
                        audit_call_id=audit_call_id,
                        commit=commit,
                    )
            else:
                saved_log = self.weekly_service.save_athena_clinical_log(
                    cycle_id=cycle_id,
                    log_entry=log_entry,
                    sprint_id=sprint_id,
                    event_type=event_type,
                    as_of=as_of,
                    model_id=model_id,
                    user_message_id=user_message_id,
                    curator_message_id=curator_message_id,
                    chat_id=chat_id,
                    chat_type=chat_type,
                    week_number=week_number,
                    calendar_day=calendar_day,
                    goal_id=goal_id,
                    question_id=question_id,
                    episode_id=episode_id,
                    audit_call_id=audit_call_id,
                    commit=commit,
                )
            self._last_clinical_log_report_id = getattr(saved_log, "report_id", None)
            self._last_clinical_log_report_obj = saved_log

        # 3. Extract and parse [GOAL_PROGRESSION] JSON
        prog_match = GOAL_PROGRESSION_REGEX.search(working_text)
        parsed_prog: Optional[Dict[str, Any]] = None

        if prog_match:
            raw_prog_json = prog_match.group(1).strip()
            raw_prog_json = re.sub(r"^```json\s*", "", raw_prog_json, flags=re.IGNORECASE)
            raw_prog_json = re.sub(r"^```\s*", "", raw_prog_json)
            raw_prog_json = re.sub(r"\s*```$", "", raw_prog_json)
            try:
                parsed_prog = json.loads(raw_prog_json)
            except Exception as prog_err:
                logger.warning(f"Failed to parse Athena hidden [GOAL_PROGRESSION]: {prog_err}")

            working_text = GOAL_PROGRESSION_REGEX.sub("", working_text).strip()

        # Extra defense-in-depth: strip unclosed clinical report blocks, goal progression blocks, emergency trigger tags, or internal headers
        working_text = re.sub(r"\[CLINICAL_REPORT\][\s\S]*$", "", working_text, flags=re.IGNORECASE).strip()
        working_text = re.sub(r"\[/?CLINICAL_REPORT\]", "", working_text, flags=re.IGNORECASE).strip()
        working_text = re.sub(r"\[GOAL_PROGRESSION\][\s\S]*$", "", working_text, flags=re.IGNORECASE).strip()
        working_text = re.sub(r"\[/?GOAL_PROGRESSION\]", "", working_text, flags=re.IGNORECASE).strip()
        working_text = EMERGENCY_TRIGGER_REGEX.sub("", working_text).strip()
        working_text = re.sub(
            r"=== (?:AUTHORITATIVE PATIENT MEDICAL CONTEXT|GUIDELINES AND CLINICAL ROUTE|DEEP CLINICAL ANALYSIS|PRIMARY SYNTHESIS|INSTRUCTIONS AND ROUTE|ACTIVE IN-PERSON MEDICAL REFERRAL CONTEXT|REFERRAL LIFECYCLE CONTEXT|ACTIVE EMERGENCY EPISODE CONTEXT)[\s\S]*?===\n?",
            "",
            working_text,
            flags=re.IGNORECASE,
        ).strip()

        clean_reply = working_text.strip()
        if not clean_reply:
            if pre_emergency or emergency_trigger_found or is_critical_report:
                clean_reply = (
                    "Ваше сообщение зафиксировано. Пожалуйста, немедленно прекратите нагрузку, присядьте "
                    "и при сохранении опасных симптомов обратитесь в местную службу экстренной медицинской помощи (112, 911, 999)."
                )
            else:
                clean_reply = "Я зафиксировала ваше сообщение. Пожалуйста, расскажите подробнее о вашем самочувствии."

        # Final structured emergency determination
        final_emergency = (
            emergency_trigger_found
            or is_critical_report
            or pre_emergency
            or used_emergency_fallback
        )

        final_notice: Optional[str] = None
        if final_emergency:
            final_notice = (
                pre_emergency_notice
                or ("EMERGENCY_TRIGGER: Critical clinical signal detected by Athena." if emergency_trigger_found
                    else "CRITICAL_STATUS: Clinical indicators require immediate medical attention.")
            )

        return (
            clean_reply,
            final_emergency,
            final_notice,
            parsed_prog,
            parsed_clinical_entry,
            clinical_report_parsed_ok,
        )
