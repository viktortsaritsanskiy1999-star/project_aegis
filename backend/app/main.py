from contextlib import asynccontextmanager
from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from app.config import settings
from app.database import (
    engine,
    init_db,
    is_protected_primary_vault_engine,
    is_test_execution_context,
)
from app.routers import (
    auth_router,
    health_router,
    cycles_router,
    cycles_plural_router,
    reports_router,
    cascade_router,
    vitals_router,
    client_cascade_router,
    client_chat_router,
    client_referral_router,
    admin_audit_router,
    client_anamnesis_draft_router,
    client_wellness_router,
    client_notifications_router,
)
from app.routers.client_cascade import shutdown_active_primary_consilium_tasks
from app.services.clinical_automation_service import ClinicalAutomationWorker


@asynccontextmanager
async def lifespan(app: FastAPI):
    # In test mode or when app.state.engine is provided, use the isolated test engine
    db_engine = getattr(app.state, "engine", None)
    if db_engine is None:
        if settings.env == "testing" or (
            is_test_execution_context() and is_protected_primary_vault_engine(engine)
        ):
            db_engine = create_engine(
                "sqlite:///:memory:",
                connect_args={"check_same_thread": False},
                poolclass=StaticPool,
            )
        else:
            db_engine = engine

    backup_dir = getattr(app.state, "backup_dir", None)
    init_db(db_engine, backup_dir=backup_dir)

    if not is_test_execution_context() and getattr(app.state, "engine", None) is None:
        from app.services.audit_trail_service import get_audit_trail_service

        get_audit_trail_service().validate_startup_configuration()

    worker = None
    enable_worker = getattr(
        app.state,
        "enable_automation_worker",
        not is_test_execution_context() and getattr(app.state, "engine", None) is None,
    )
    if enable_worker:
        worker_session_factory = sessionmaker(
            autocommit=False, autoflush=False, bind=db_engine
        )
        worker = ClinicalAutomationWorker(
            session_factory=worker_session_factory,
            gateway_factory=getattr(app.state, "gateway_factory", None),
            now_provider=getattr(app.state, "now_provider", None),
            poll_interval_seconds=getattr(app.state, "worker_poll_interval", 5.0),
            enable_weekly_plan=getattr(
                app.state, "enable_weekly_plan", settings.enable_weekly_plan
            ),
            enable_server_daily_questions=getattr(
                app.state,
                "enable_server_daily_questions",
                settings.enable_server_daily_questions,
            ),
            enable_daily_journal=getattr(
                app.state, "enable_daily_journal", settings.enable_daily_journal
            ),
            enable_wellness_daily=getattr(
                app.state, "enable_wellness_daily", settings.enable_wellness_daily
            ),
            enable_wellness_user_finalization=getattr(
                app.state,
                "enable_wellness_user_finalization",
                settings.enable_wellness_user_finalization,
            ),
            enable_automatic_weekly=getattr(
                app.state, "enable_automatic_weekly", settings.enable_automatic_weekly
            ),
            enable_lab_revision=getattr(
                app.state, "enable_lab_revision", settings.enable_lab_revision
            ),
        )
        app.state.automation_worker = worker
        await worker.start()
    try:
        yield
    finally:
        await shutdown_active_primary_consilium_tasks()
        if worker is not None:
            await worker.stop()
            app.state.automation_worker = None


app = FastAPI(
    title=settings.app_name,
    version=settings.app_version,
    description="Project Aegis Private Local Windows Backend for AI Clinical Reasoning & Vitals Ingestion",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)

# Mount Routers
app.include_router(health_router)
app.include_router(auth_router)
app.include_router(cycles_router)
app.include_router(cycles_plural_router)
app.include_router(reports_router)
app.include_router(cascade_router)
app.include_router(vitals_router)
app.include_router(client_cascade_router)
app.include_router(client_chat_router)
app.include_router(client_referral_router)
app.include_router(admin_audit_router)
app.include_router(client_anamnesis_draft_router)
app.include_router(client_wellness_router)
app.include_router(client_notifications_router)
