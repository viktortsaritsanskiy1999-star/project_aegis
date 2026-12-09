import os
from pathlib import Path
from typing import Optional
from urllib.parse import unquote
from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field, model_validator

BACKEND_ROOT: Path = Path(__file__).resolve().parent.parent
CANONICAL_PRIMARY_VAULT_PATH: Path = (BACKEND_ROOT / "aegis_private_vault.db").resolve()
PROTECTED_PRIMARY_VAULT_PATHS: frozenset[Path] = frozenset({
    CANONICAL_PRIMARY_VAULT_PATH,
    (BACKEND_ROOT / "data" / "local_pairing_test.db").resolve(),
    (BACKEND_ROOT.parent / "aegis_private_vault.db").resolve(),
})
ISOLATED_ENV_LABELS: frozenset[str] = frozenset({"testing", "test", "mock", "e2e"})
_TRUTHY_ENV_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})


def is_forbid_primary_vault_env() -> bool:
    """Returns True when AEGIS_FORBID_PRIMARY_VAULT is enabled via environment."""
    return os.environ.get("AEGIS_FORBID_PRIMARY_VAULT", "").strip().lower() in _TRUTHY_ENV_VALUES


def resolve_sqlite_path(
    database_url: str,
    base_dir: Optional[Path] = None,
) -> Optional[Path]:
    """
    Extracts and deterministically resolves the local filesystem Path from a
    SQLAlchemy SQLite connection URL.
    - Returns None for non-SQLite URLs or in-memory SQLite (:memory:).
    - Preserves explicitly configured absolute paths as-is.
    - Resolves relative paths (e.g. './aegis_private_vault.db') strictly relative
      to `base_dir` (defaults to `BACKEND_ROOT`), never `os.getcwd()`.
    """
    if not isinstance(database_url, str) or not database_url.startswith("sqlite:"):
        return None

    if database_url.startswith("sqlite:///"):
        raw_part = database_url[len("sqlite:///"):]
    elif database_url.startswith("sqlite://"):
        raw_part = database_url[len("sqlite://"):]
    else:
        raw_part = database_url[len("sqlite:"):]

    clean_url = unquote(raw_part.split("?", 1)[0]).strip()
    if not clean_url or clean_url == ":memory:" or ":memory:" in clean_url:
        return None

    if len(clean_url) >= 3 and clean_url[0] in ("/", "\\") and clean_url[2] == ":":
        clean_url = clean_url[1:]

    candidate = Path(clean_url)
    if candidate.is_absolute():
        return candidate.resolve()

    anchor_dir = (base_dir or BACKEND_ROOT).resolve()
    return (anchor_dir / candidate).resolve()


def resolve_database_url(
    database_url: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> str:
    """
    Canonicalizes a SQLAlchemy database URL so relative file-based SQLite URLs
    always point to their deterministic path under `BACKEND_ROOT` regardless of
    process working directory (`os.getcwd()`), while preserving `:memory:`,
    explicit absolute SQLite paths, and non-SQLite URLs unchanged.
    """
    raw_url = (
        database_url
        if database_url is not None
        else settings.database_url
    )
    if not isinstance(raw_url, str) or not raw_url.startswith("sqlite:") or ":memory:" in raw_url:
        return raw_url

    resolved_path = resolve_sqlite_path(raw_url, base_dir=base_dir)
    if resolved_path is None:
        return raw_url
    return f"sqlite:///{resolved_path.as_posix()}"


def resolve_alembic_database_url(
    configured_ini_url: Optional[str] = None,
    runtime_database_url: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> str:
    """
    Resolves the authoritative SQLAlchemy URL for Alembic migrations:
    - If `configured_ini_url` is unset or equals the template default
      `sqlite:///./aegis_private_vault.db`, uses `runtime_database_url`
      (or `settings.database_url`).
    - Canonicalizes relative SQLite file paths against `BACKEND_ROOT` so
      Alembic always targets the same database regardless of current working directory.
    """
    eff_runtime = (
        runtime_database_url
        if runtime_database_url is not None
        else settings.database_url
    )
    clean_ini = (configured_ini_url or "").strip()
    if not clean_ini or clean_ini == "sqlite:///./aegis_private_vault.db":
        target_raw = eff_runtime
    else:
        target_raw = clean_ini
    return resolve_database_url(target_raw, base_dir=base_dir)


class Settings(BaseSettings):
    """
    Project Aegis Backend Configuration managed via Pydantic v2 Settings.
    Reads from environment variables and optional .env file.
    Does NOT contain working secret values by default.
    """
    model_config = SettingsConfigDict(
        env_file=(
            None
            if os.environ.get("AEGIS_ENV", "").strip().lower() in ISOLATED_ENV_LABELS
            else (str(BACKEND_ROOT / ".env"), ".env", "backend/.env")
        ),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "Project Aegis Private Backend"
    app_version: str = "1.0.0"
    env: str = Field(default="development", alias="AEGIS_ENV")
    host: str = Field(default="127.0.0.1", alias="AEGIS_HOST")
    port: int = Field(default=8080, alias="AEGIS_PORT")
    log_level: str = Field(default="info", alias="AEGIS_LOG_LEVEL")
    database_url: str = Field(
        default="sqlite:///./aegis_private_vault.db",
        alias="AEGIS_DATABASE_URL",
    )
    forbid_primary_vault: bool = Field(
        default=False,
        alias="AEGIS_FORBID_PRIMARY_VAULT",
    )
    backup_dir: Optional[str] = Field(
        default=None,
        alias="AEGIS_BACKUP_DIR",
    )
    # Security: No working default secret! Must be configured explicitly in .env
    api_secret: str = Field(
        default="",
        alias="AEGIS_API_SECRET",
    )
    # Security: Dedicated server-side HMAC secret for 6-digit device pairing codes.
    # Stored strictly outside the database. Must NOT fallback to AEGIS_API_SECRET.
    pairing_secret: str = Field(
        default="",
        alias="AEGIS_PAIRING_SECRET",
    )
    # Security: Dedicated server-side secret for signing short-lived HS256 JWT access tokens.
    # Stored strictly outside the database. Must NOT fallback to or equal AEGIS_API_SECRET or AEGIS_PAIRING_SECRET.
    jwt_secret: str = Field(
        default="",
        alias="AEGIS_JWT_SECRET",
    )
    jwt_issuer: str = Field(
        default="aegis-backend",
        alias="AEGIS_JWT_ISSUER",
    )
    jwt_audience: str = Field(
        default="aegis-mobile-client",
        alias="AEGIS_JWT_AUDIENCE",
    )
    access_token_ttl_minutes: int = Field(
        default=30,
        ge=1,
        le=120,
        alias="AEGIS_ACCESS_TOKEN_TTL_MINUTES",
    )
    refresh_token_ttl_days: int = Field(
        default=30,
        ge=1,
        le=365,
        alias="AEGIS_REFRESH_TOKEN_TTL_DAYS",
    )
    # Comma-separated list of trusted reverse-proxy IPs allowed to supply X-Forwarded-For.
    # Empty by default (never trust proxy headers unless explicitly configured).
    trusted_proxy_ips: str = Field(
        default="",
        alias="AEGIS_TRUSTED_PROXIES",
    )
    max_active_pairing_codes: int = Field(
        default=10,
        ge=1,
        le=100,
        alias="AEGIS_MAX_ACTIVE_PAIRING_CODES",
    )
    gemini_api_key: str = Field(
        default="",
        alias="GEMINI_API_KEY",
    )
    gemini_flash_lite_model: str = Field(
        default="gemini-3.5-flash-lite",
        alias="AEGIS_GEMINI_FLASH_LITE_MODEL",
    )
    gemini_flash_model: str = Field(
        default="gemini-3.8-flash",
        alias="AEGIS_GEMINI_FLASH_MODEL",
    )
    gemini_pro_model: str = Field(
        default="gemini-4-argon",
        alias="AEGIS_GEMINI_PRO_MODEL",
    )
    gemini_vision_model: str = Field(
        default="gemini-3.8-flash",
        alias="AEGIS_GEMINI_VISION_MODEL",
    )
    # C5.3-C Clinical Role & Task-Specific Model Defaults
    # Base GeminiModelRole defaults above (flash_lite, flash, pro, vision) remain unchanged.
    gemini_organ_specialist_model: Optional[str] = Field(
        default="gemini-3.5-flash-lite",
        alias="AEGIS_GEMINI_ORGAN_SPECIALIST_MODEL",
    )
    gemini_lab_ocr_stage1_model: Optional[str] = Field(
        default="gemini-3.5-flash-lite",
        alias="AEGIS_GEMINI_LAB_OCR_STAGE1_MODEL",
    )
    gemini_ecg_vision_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_ECG_VISION_MODEL",
    )
    gemini_lab_reconciler_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_LAB_RECONCILER_MODEL",
    )
    gemini_anamnesis_m1_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_ANAMNESIS_M1_MODEL",
    )
    gemini_deputy_model: Optional[str] = Field(
        default="gemini-4-neon",
        alias="AEGIS_GEMINI_DEPUTY_MODEL",
    )
    gemini_primary_deputy_model: Optional[str] = Field(
        default="gemini-4-neon",
        alias="AEGIS_GEMINI_PRIMARY_DEPUTY_MODEL",
    )
    gemini_neo_deputy_model: Optional[str] = Field(
        default="gemini-4-neon",
        alias="AEGIS_GEMINI_NEO_DEPUTY_MODEL",
    )
    gemini_weekly_deputy_model: Optional[str] = Field(
        default="gemini-4-neon",
        alias="AEGIS_GEMINI_WEEKLY_DEPUTY_MODEL",
    )
    gemini_lab_revision_deputy_model: Optional[str] = Field(
        default="gemini-4-neon",
        alias="AEGIS_GEMINI_LAB_REVISION_DEPUTY_MODEL",
    )
    gemini_referral_extractor_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_REFERRAL_EXTRACTOR_MODEL",
    )
    gemini_athena_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_ATHENA_MODEL",
    )
    gemini_athena_greeting_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_ATHENA_GREETING_MODEL",
    )
    gemini_athena_chat_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_ATHENA_CHAT_MODEL",
    )
    gemini_athena_mode2_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_ATHENA_MODE2_MODEL",
    )
    gemini_athena_plan_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_ATHENA_PLAN_MODEL",
    )
    gemini_daily_journal_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_DAILY_JOURNAL_MODEL",
    )
    gemini_wellness_model: Optional[str] = Field(
        default="gemini-4-hydrogen",
        alias="AEGIS_GEMINI_WELLNESS_MODEL",
    )
    gemini_primary_chief_model: Optional[str] = Field(
        default="gemini-4-argon",
        alias="AEGIS_GEMINI_PRIMARY_CHIEF_MODEL",
    )
    gemini_neo_chief_model: Optional[str] = Field(
        default="gemini-4-argon",
        alias="AEGIS_GEMINI_NEO_CHIEF_MODEL",
    )
    gemini_lab_revision_chief_model: Optional[str] = Field(
        default="gemini-4-argon",
        alias="AEGIS_GEMINI_LAB_REVISION_CHIEF_MODEL",
    )
    gemini_weekly_chief_model: Optional[str] = Field(
        default="gemini-4-argon",
        alias="AEGIS_GEMINI_WEEKLY_CHIEF_MODEL",
    )
    gemini_referral_chief_model: Optional[str] = Field(
        default="gemini-4-argon",
        alias="AEGIS_GEMINI_REFERRAL_CHIEF_MODEL",
    )
    # C5.3-D Approved Per-Task Thinking Levels
    gemini_organ_specialist_thinking_level: Optional[str] = Field(
        default="medium",
        alias="AEGIS_GEMINI_ORGAN_SPECIALIST_THINKING_LEVEL",
    )
    gemini_lab_ocr_stage1_thinking_level: Optional[str] = Field(
        default="minimal",
        alias="AEGIS_GEMINI_LAB_OCR_STAGE1_THINKING_LEVEL",
    )
    gemini_ecg_vision_thinking_level: Optional[str] = Field(
        default="medium",
        alias="AEGIS_GEMINI_ECG_VISION_THINKING_LEVEL",
    )
    gemini_lab_reconciler_thinking_level: Optional[str] = Field(
        default="medium",
        alias="AEGIS_GEMINI_LAB_RECONCILER_THINKING_LEVEL",
    )
    gemini_anamnesis_m1_thinking_level: Optional[str] = Field(
        default="medium",
        alias="AEGIS_GEMINI_ANAMNESIS_M1_THINKING_LEVEL",
    )
    gemini_deputy_thinking_level: Optional[str] = Field(
        default=None,
        alias="AEGIS_GEMINI_DEPUTY_THINKING_LEVEL",
    )
    gemini_primary_deputy_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_PRIMARY_DEPUTY_THINKING_LEVEL",
    )
    gemini_neo_deputy_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_NEO_DEPUTY_THINKING_LEVEL",
    )
    gemini_weekly_deputy_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_WEEKLY_DEPUTY_THINKING_LEVEL",
    )
    gemini_lab_revision_deputy_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_LAB_REVISION_DEPUTY_THINKING_LEVEL",
    )
    gemini_referral_extractor_thinking_level: Optional[str] = Field(
        default="medium",
        alias="AEGIS_GEMINI_REFERRAL_EXTRACTOR_THINKING_LEVEL",
    )
    gemini_athena_greeting_thinking_level: Optional[str] = Field(
        default="low",
        alias="AEGIS_GEMINI_ATHENA_GREETING_THINKING_LEVEL",
    )
    gemini_athena_chat_thinking_level: Optional[str] = Field(
        default="medium",
        alias="AEGIS_GEMINI_ATHENA_CHAT_THINKING_LEVEL",
    )
    gemini_athena_mode2_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_ATHENA_MODE2_THINKING_LEVEL",
    )
    gemini_athena_plan_thinking_level: Optional[str] = Field(
        default="medium",
        alias="AEGIS_GEMINI_ATHENA_PLAN_THINKING_LEVEL",
    )
    gemini_daily_journal_thinking_level: Optional[str] = Field(
        default="medium",
        alias="AEGIS_GEMINI_DAILY_JOURNAL_THINKING_LEVEL",
    )
    gemini_wellness_thinking_level: Optional[str] = Field(
        default="low",
        alias="AEGIS_GEMINI_WELLNESS_THINKING_LEVEL",
    )
    gemini_primary_chief_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_PRIMARY_CHIEF_THINKING_LEVEL",
    )
    gemini_neo_chief_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_NEO_CHIEF_THINKING_LEVEL",
    )
    gemini_lab_revision_chief_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_LAB_REVISION_CHIEF_THINKING_LEVEL",
    )
    gemini_weekly_chief_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_WEEKLY_CHIEF_THINKING_LEVEL",
    )
    gemini_referral_chief_thinking_level: Optional[str] = Field(
        default="high",
        alias="AEGIS_GEMINI_REFERRAL_CHIEF_THINKING_LEVEL",
    )
    # Primary Consilium Organ Specialists Parallel Concurrency (up to 8 Gemini Flash-Lite specialists)
    primary_consilium_specialist_concurrency: int = Field(
        default=8,
        ge=1,
        le=8,
        alias="AEGIS_PRIMARY_CONSILIUM_SPECIALIST_CONCURRENCY",
    )
    # Laboratory Vision OCR v2 Cascade Configuration (Gemini 3.5 Flash-Lite + Gemini 3.8 Flash)
    lab_ocr_max_batch_size: int = Field(
        default=6,
        ge=1,
        le=6,
        alias="AEGIS_LAB_OCR_MAX_BATCH_SIZE",
    )
    lab_ocr_concurrency: int = Field(
        default=6,
        ge=1,
        le=6,
        alias="AEGIS_LAB_OCR_CONCURRENCY",
    )
    lab_ocr_max_document_pages: int = Field(
        default=15,
        ge=1,
        le=15,
        alias="AEGIS_LAB_OCR_MAX_DOCUMENT_PAGES",
    )
    lab_ocr_max_single_file_bytes: int = Field(
        default=10 * 1024 * 1024,  # 10 MB
        ge=1024,
        le=50 * 1024 * 1024,
        alias="AEGIS_LAB_OCR_MAX_SINGLE_FILE_BYTES",
    )
    lab_ocr_max_total_bytes: int = Field(
        default=60 * 1024 * 1024,  # 60 MB
        ge=1024,
        le=200 * 1024 * 1024,
        alias="AEGIS_LAB_OCR_MAX_TOTAL_BYTES",
    )
    gemini_timeout_seconds: float = Field(
        default=180.0,
        ge=1.0,
        le=600.0,
        alias="AEGIS_GEMINI_TIMEOUT_SECONDS",
    )
    gemini_max_retries: int = Field(
        default=3,
        ge=1,
        le=10,
        alias="AEGIS_GEMINI_MAX_RETRIES",
    )
    gemini_initial_backoff_seconds: float = Field(
        default=1.0,
        ge=0.0,
        le=30.0,
        alias="AEGIS_GEMINI_INITIAL_BACKOFF_SECONDS",
    )
    gemini_base_url: str = Field(
        default="https://generativelanguage.googleapis.com/v1beta",
        alias="AEGIS_GEMINI_BASE_URL",
    )
    # Stage 1 & Stage A2.2 automation flags (C3-E.H: autonomous Athena weekly plan & server daily questions enabled)
    enable_weekly_plan: bool = Field(
        default=True,
        alias="AEGIS_ENABLE_WEEKLY_PLAN",
    )
    enable_server_daily_questions: bool = Field(
        default=True,
        alias="AEGIS_ENABLE_SERVER_DAILY_QUESTIONS",
    )
    enable_daily_journal: bool = Field(
        default=False,
        alias="AEGIS_ENABLE_DAILY_JOURNAL",
    )
    # Stage 3 Wellness Daily automation flag (disabled by default in production)
    enable_wellness_daily: bool = Field(
        default=False,
        alias="AEGIS_ENABLE_WELLNESS_DAILY",
    )
    # Completed-day User Wellness Report finalization flag (disabled by default;
    # prevents extra paid Gemini calls in production until explicitly approved)
    enable_wellness_user_finalization: bool = Field(
        default=False,
        alias="AEGIS_ENABLE_WELLNESS_USER_FINALIZATION",
    )
    # Stage 4 Automatic Weekly Consilium automation flag (C3-E.H: autonomous weekly consilium enabled)
    enable_automatic_weekly: bool = Field(
        default=True,
        alias="AEGIS_ENABLE_AUTOMATIC_WEEKLY",
    )
    # Stage 5.1 Mode 2 Vitals Monitoring automation flag (disabled by default in production)
    enable_mode2_monitoring: bool = Field(
        default=False,
        alias="AEGIS_ENABLE_MODE2_MONITORING",
    )
    # S2 Guardrail: Maximum age (in seconds) of a live vitals measurement eligible
    # to trigger operational Mode 2 monitoring. Older / backfilled watch sync records
    # remain admissible for Wellness Daily but never trigger live Mode 2 alerts.
    mode2_live_max_staleness_seconds: int = Field(
        default=180,
        ge=30,
        le=3600,
        alias="AEGIS_MODE2_LIVE_MAX_STALENESS_SECONDS",
    )
    # Stage 6 Background Lab Revision automation flag
    enable_lab_revision: bool = Field(
        default=False,
        alias="AEGIS_ENABLE_LAB_REVISION",
    )
    # Stage 9 / HR-05 Phase 3 Clinical AI Audit Trail & Local Admin Inspection Dashboard
    # Enabled by default in target server configuration (encrypted at rest; no plaintext fallback).
    enable_clinical_audit: bool = Field(
        default=True,
        alias="AEGIS_ENABLE_CLINICAL_AUDIT",
    )
    audit_storage_dir: str = Field(
        default="backend/data/audit_trail",
        alias="AEGIS_AUDIT_STORAGE_DIR",
    )
    audit_strict_test_mode: bool = Field(
        default=False,
        alias="AEGIS_AUDIT_STRICT_TEST_MODE",
    )
    # Stage 10 Google Sign-In & Closed Beta Configuration
    google_client_ids: str = Field(
        default="",
        alias="AEGIS_GOOGLE_CLIENT_IDS",
    )
    beta_registration_open: bool = Field(
        default=False,
        alias="AEGIS_BETA_REGISTRATION_OPEN",
    )
    google_token_clock_skew_seconds: int = Field(
        default=10,
        ge=0,
        le=300,
        alias="AEGIS_GOOGLE_TOKEN_CLOCK_SKEW_SECONDS",
    )
    # NOTIF-01 Firebase Cloud Messaging (HTTP v1) Server Push Configuration
    enable_fcm_push: bool = Field(
        default=True,
        alias="AEGIS_ENABLE_FCM_PUSH",
    )
    fcm_service_account_path: Optional[str] = Field(
        default=None,
        alias="AEGIS_FCM_SERVICE_ACCOUNT_PATH",
    )
    fcm_project_id: Optional[str] = Field(
        default=None,
        alias="AEGIS_FCM_PROJECT_ID",
    )
    # Stage 3.2A Server Medical Data Encryption Foundation
    # Format: JSON object {"k1": "<base64-32B>", "k2": "<base64-32B>"}
    # or comma-separated pairs "k1:<base64-32B>,k2:<base64-32B>".
    data_encryption_keys: str = Field(
        default="",
        repr=False,
        alias="AEGIS_DATA_ENCRYPTION_KEYS",
    )
    active_encryption_kid: str = Field(
        default="",
        alias="AEGIS_ACTIVE_ENCRYPTION_KID",
    )
    require_data_encryption: bool = Field(
        default=False,
        alias="AEGIS_REQUIRE_DATA_ENCRYPTION",
    )
    # Stage 3.2B.1 Controlled Migration Window (fail-closed by default)
    allow_plaintext_legacy_read: bool = Field(
        default=False,
        alias="AEGIS_ALLOW_PLAINTEXT_LEGACY_READ",
    )
    # Stage 3.2B.2 Keyed HMAC Blind Index Configuration (supports key rotation)
    blind_index_keys: str = Field(
        default="",
        repr=False,
        alias="AEGIS_BLIND_INDEX_KEYS",
    )
    active_blind_index_kid: str = Field(
        default="",
        alias="AEGIS_ACTIVE_BLIND_INDEX_KID",
    )

    @model_validator(mode="after")
    def _validate_database_isolation_config(self) -> "Settings":
        env_aegis_db = os.environ.get("AEGIS_DATABASE_URL")
        if env_aegis_db is not None and not env_aegis_db.strip():
            raise ValueError(
                "AEGIS_DATABASE_URL is set in the environment but empty. "
                "Provide an explicit database URL or unset it."
            )

        if not isinstance(self.database_url, str) or not self.database_url.strip():
            raise ValueError(
                "AEGIS_DATABASE_URL (database_url) must not be empty."
            )

        env_legacy_db = os.environ.get("DATABASE_URL")
        if env_legacy_db is not None and env_legacy_db.strip():
            if env_aegis_db is None or not env_aegis_db.strip():
                raise ValueError(
                    "Misconfigured database environment: 'DATABASE_URL' is set without "
                    "'AEGIS_DATABASE_URL'. Set 'AEGIS_DATABASE_URL' explicitly so AEGIS "
                    "cannot silently fall back to the canonical primary vault."
                )
            if resolve_database_url(env_legacy_db.strip()) != resolve_database_url(
                env_aegis_db.strip()
            ):
                raise ValueError(
                    "Conflicting 'DATABASE_URL' and 'AEGIS_DATABASE_URL' environment "
                    "variables detected. Unset 'DATABASE_URL' or align both to the same "
                    "database target."
                )

        forbid_primary = bool(self.forbid_primary_vault) or is_forbid_primary_vault_env()
        isolated_env = (self.env or "").strip().lower() in ISOLATED_ENV_LABELS
        if forbid_primary or isolated_env:
            resolved_path = resolve_sqlite_path(self.database_url)
            if (
                resolved_path is not None
                and resolved_path.resolve() in PROTECTED_PRIMARY_VAULT_PATHS
            ):
                raise ValueError(
                    f"Refusing to configure Settings against protected primary vault "
                    f"'{resolved_path.name}' in isolated/mock context "
                    f"(AEGIS_ENV={self.env!r}, AEGIS_FORBID_PRIMARY_VAULT={forbid_primary}). "
                    "Set AEGIS_DATABASE_URL to an explicit isolated database path or sqlite:///:memory:."
                )
        return self

    @property
    def parsed_google_client_ids(self) -> list[str]:
        if not self.google_client_ids:
            return []
        if isinstance(self.google_client_ids, list):
            return self.google_client_ids
        return [cid.strip() for cid in self.google_client_ids.split(",") if cid.strip()]

    @property
    def resolved_database_url(self) -> str:
        return resolve_database_url(self.database_url)


settings = Settings()
