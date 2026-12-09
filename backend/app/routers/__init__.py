from app.routers.auth import router as auth_router
from app.routers.health import router as health_router
from app.routers.cycles import router as cycles_router, plural_router as cycles_plural_router
from app.routers.reports import router as reports_router
from app.routers.cascade import router as cascade_router
from app.routers.vitals import router as vitals_router
from app.routers.client_cascade import router as client_cascade_router
from app.routers.client_chat import router as client_chat_router
from app.routers.client_referral import router as client_referral_router
from app.routers.admin_audit import router as admin_audit_router
from app.routers.client_anamnesis_draft import router as client_anamnesis_draft_router
from app.routers.client_wellness import router as client_wellness_router
from app.routers.client_notifications import router as client_notifications_router

__all__ = [
    "auth_router",
    "health_router",
    "cycles_router",
    "cycles_plural_router",
    "reports_router",
    "cascade_router",
    "vitals_router",
    "client_cascade_router",
    "client_chat_router",
    "client_referral_router",
    "admin_audit_router",
    "client_anamnesis_draft_router",
    "client_wellness_router",
    "client_notifications_router",
]
