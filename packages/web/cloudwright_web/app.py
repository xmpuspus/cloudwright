"""FastAPI backend wrapping the Cloudwright core package."""

from __future__ import annotations

import multiprocessing
import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware

from cloudwright_web import __version__
from cloudwright_web.middleware import (  # noqa: F401
    MAX_BODY_BYTES,
    BodySizeLimitMiddleware,
    MigrationRequestGuardMiddleware,
    PathTraversalMiddleware,
    RequestIdMiddleware,
    _rate_limiter,
    _RateLimiter,
    add_cors,
)
from cloudwright_web.routers import (
    catalog_router,
    chat_router,
    compliance_router,
    cost_router,
    design_router,
    diagram_router,
    export_router,
    health_router,
    history_router,
    inference_router,
    migration_router,
    modules_router,
    plan_router,
    review_router,
    spec_router,
    validate_router,
)
from cloudwright_web.singletons import get_architect, get_catalog, get_cost_engine  # noqa: F401


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'"
        )
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response


async def _refuse_request(request: Request, error: RequestValidationError) -> JSONResponse:
    """Answer 422 also for a value such as 1e400, which Python reads as infinity and JSON cannot hold."""
    try:
        return await request_validation_exception_handler(request, error)
    except ValueError:
        details = [{key: item[key] for key in ("type", "loc", "msg")} for item in error.errors()]
        return JSONResponse({"detail": details}, status_code=422)


def _docs_enabled() -> bool:
    """Whether to expose /docs, /redoc, and /openapi.json.

    Disabled by default in production (CLOUDWRIGHT_ENV=production) to reduce
    reconnaissance surface. Override with CLOUDWRIGHT_DOCS_ENABLED=true.
    """
    explicit = os.environ.get("CLOUDWRIGHT_DOCS_ENABLED")
    if explicit is not None:
        return explicit.lower() == "true"
    env = os.environ.get("CLOUDWRIGHT_ENV", "").lower()
    return env != "production"


def _enforce_auth_requirement() -> None:
    """Refuse to start unauthenticated when explicitly required.

    ``check_api_key`` silently disables auth when CLOUDWRIGHT_API_KEY is
    unset — a deliberate local-dev convenience. But the Dockerfile CMD runs
    ``uvicorn cloudwright_web.app:app`` directly, which never calls
    ``serve()`` (the only place that used to enforce the key), so a
    container started without CLOUDWRIGHT_API_KEY silently serves every
    route unauthenticated on 0.0.0.0.

    The Dockerfile sets CLOUDWRIGHT_REQUIRE_AUTH=1 so that path now fails
    fast at startup instead. Local uvicorn/pytest runs leave the flag unset
    and stay open-by-default, unchanged.
    """
    require_auth = os.environ.get("CLOUDWRIGHT_REQUIRE_AUTH", "").strip().lower() in ("1", "true", "yes")
    if require_auth and not os.environ.get("CLOUDWRIGHT_API_KEY"):
        raise SystemExit(
            "CLOUDWRIGHT_REQUIRE_AUTH is set but CLOUDWRIGHT_API_KEY is not. "
            "Refusing to start an unauthenticated server. Set CLOUDWRIGHT_API_KEY."
        )


def create_app() -> FastAPI:
    from cloudwright.logging import configure_logging

    # Fire on every import of this module (bare `uvicorn cloudwright_web.app:app`,
    # `cloudwright chat --web`, pytest), not just the CLI's serve() path.
    # Idempotent — safe to call again from serve().
    configure_logging()

    _enforce_auth_requirement()

    docs_on = _docs_enabled()
    application = FastAPI(
        title="Cloudwright",
        version=__version__,
        description="Architecture intelligence for cloud engineers",
        docs_url="/docs" if docs_on else None,
        redoc_url="/redoc" if docs_on else None,
        openapi_url="/openapi.json" if docs_on else None,
    )
    application.add_exception_handler(RequestValidationError, _refuse_request)

    # RequestIdMiddleware MUST be added LAST so Starlette dispatches it FIRST
    # (Starlette runs middleware in reverse-add order). This way every later
    # middleware's log lines carry the request_id.
    application.add_middleware(BodySizeLimitMiddleware, max_bytes=MAX_BODY_BYTES)
    application.add_middleware(MigrationRequestGuardMiddleware)
    application.add_middleware(SecurityHeadersMiddleware)
    application.add_middleware(PathTraversalMiddleware)
    add_cors(application)
    application.add_middleware(RequestIdMiddleware)

    application.include_router(health_router, prefix="/api")
    application.include_router(history_router, prefix="/api")
    application.include_router(design_router, prefix="/api")
    application.include_router(cost_router, prefix="/api")
    application.include_router(inference_router, prefix="/api")
    application.include_router(validate_router, prefix="/api")
    application.include_router(compliance_router, prefix="/api")
    application.include_router(plan_router, prefix="/api")
    application.include_router(review_router, prefix="/api")
    application.include_router(export_router, prefix="/api")
    application.include_router(spec_router, prefix="/api")
    application.include_router(catalog_router, prefix="/api")
    application.include_router(modules_router, prefix="/api")
    application.include_router(diagram_router, prefix="/api")
    application.include_router(chat_router, prefix="/api")
    application.include_router(migration_router, prefix="/api")

    from cloudwright_web.routers.diff import router as diff_router

    application.include_router(diff_router, prefix="/api")

    # Serve frontend static files if they exist
    frontend_dist = Path(__file__).parent / "static"
    if frontend_dist.exists():
        application.mount("/assets", StaticFiles(directory=str(frontend_dist / "assets")), name="assets")

        @application.get("/{path:path}")
        def serve_frontend(path: str):
            file_path = (frontend_dist / path).resolve()
            if file_path.is_relative_to(frontend_dist.resolve()) and file_path.is_file():
                return FileResponse(str(file_path))
            return FileResponse(str(frontend_dist / "index.html"))

    return application


app = create_app()


def serve(host: str = "127.0.0.1", port: int = 8000):
    """Start the Cloudwright web server."""
    import uvicorn
    from cloudwright.logging import configure_logging

    configure_logging()

    if not os.environ.get("CLOUDWRIGHT_API_KEY"):
        raise SystemExit(
            "CLOUDWRIGHT_API_KEY environment variable is required when running the web server. "
            "Set it to a secret value that clients must pass in the X-API-Key header."
        )

    workers = min(multiprocessing.cpu_count(), 4)
    uvicorn.run("cloudwright_web.app:app", host=host, port=port, workers=workers)
