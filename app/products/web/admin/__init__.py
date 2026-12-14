"""Admin API — router aggregator, shared DI, lightweight endpoints.

All admin endpoints live under ``/admin/api`` with ``verify_admin_key`` guard.
Endpoint handlers live in per-domain modules (``system``, ``logs_admin``,
``models_admin``, ``debug_admin``) plus ``tokens`` / ``batch`` / ``assets`` /
``cache`` / ``capability`` / ``proxy``; this module only owns shared DI and
router assembly.
"""

from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, Request

from app.platform.auth.middleware import verify_admin_key

if TYPE_CHECKING:
    from app.control.account.refresh import AccountRefreshService
    from app.control.account.repository import AccountRepository


def get_repo(request: Request) -> "AccountRepository":
    """Resolve the singleton AccountRepository from app state."""
    return request.app.state.repository


def get_refresh_svc(request: Request) -> "AccountRefreshService":
    """Resolve the singleton AccountRefreshService from app state."""
    return request.app.state.refresh_service


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/admin/api", dependencies=[Depends(verify_admin_key)])
_TAG_ADMIN_SYSTEM = "Admin - System"

# Mount sub-modules
from .tokens import router as _tokens_router  # noqa: E402
from .batch import router as _batch_router  # noqa: E402
from .assets import router as _assets_router  # noqa: E402
from .cache import router as _cache_router  # noqa: E402
from .capability import router as _capability_router  # noqa: E402
from .proxy import router as _proxy_router  # noqa: E402
from .system import router as _system_router  # noqa: E402
from .logs_admin import router as _logs_router  # noqa: E402
from .models_admin import router as _models_router  # noqa: E402
from .debug_admin import router as _debug_router  # noqa: E402

router.include_router(_tokens_router)
router.include_router(_batch_router)
router.include_router(_assets_router)
router.include_router(_cache_router)
router.include_router(_capability_router)
router.include_router(_proxy_router)
router.include_router(_system_router)
router.include_router(_logs_router)
router.include_router(_models_router)
router.include_router(_debug_router)

# Re-exported for tests and callers that import endpoints from the package.
from .models_admin import (  # noqa: E402,F401
    ModelControlRequest,
    ModelMappingAppendRequest,
    _aliases_with_empty_pool,
    _append_model_to_alias,
    _remove_model_from_aliases,
    append_model_mapping,
    control_model,
)
from .logs_admin import _summarize_request_log  # noqa: E402,F401
from .debug_admin import debug_chat  # noqa: E402,F401


__all__ = ["router", "get_repo", "get_refresh_svc"]

