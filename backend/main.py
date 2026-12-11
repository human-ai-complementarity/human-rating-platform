from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import logging
import os
import time

from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from config import get_settings
from database import build_database
from logging_config import configure_logging
from routers import admin, posthog, raters, v1
from services import admin_groups, prolific_to_slack
from services.assistance.runner import PreparationRunner
from services.admin import feedback as feedback_service
from services.pilot_check import runs as pilot_check_runs
from services.pilot_check.checks import validate_severities

logger = logging.getLogger(__name__)


async def log_requests(
    request: Request,
    call_next: RequestResponseEndpoint,
) -> Response:
    start_time = time.time()
    response = await call_next(request)
    duration = time.time() - start_time

    if request.url.path.startswith(("/api/",)):
        logger.info(
            "HTTP request",
            extra={
                "attributes": {
                    "http.method": request.method,
                    "http.route": request.url.path,
                    "http.status_code": response.status_code,
                    "http.duration_ms": round(duration * 1000, 1),
                }
            },
        )

    return response


async def global_exception_handler(request: Request, exc: Exception):
    logger.error(
        "Unhandled exception on %s %s",
        request.method,
        request.url.path,
        exc_info=True,
        extra={
            "attributes": {
                "http.method": request.method,
                "http.route": request.url.path,
                "exception.type": type(exc).__name__,
            }
        },
    )
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


_COMMIT = os.environ.get("RENDER_GIT_COMMIT", "dev")


async def health(request: Request):
    runner = getattr(request.app.state, "preparation_runner", None)
    ready = runner is not None and runner.ready
    return JSONResponse(
        status_code=200 if ready else 503,
        content={
            "status": "healthy" if ready else "unready",
            "version": _COMMIT[:8],
            "commit": _COMMIT,
        },
    )


# Only the versioned programmatic API is meant for outside consumers; the admin
# and rater routes are internal.
_PUBLIC_PATH_PREFIX = "/api/v1"


def _configure_openapi(app: FastAPI, expose_internal_docs: bool) -> None:
    """Scope the generated OpenAPI schema to the public API.

    By default the schema (and therefore /docs, /redoc, /openapi.json) contains
    only the `/api/v1` routes. Filtering the *routes* passed to ``get_openapi``
    rather than the finished ``paths`` dict means the admin/rater request and
    response models are never emitted into ``components`` either, so the docs
    can be shared without leaking the internal surface.
    """

    def custom_openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        routes = app.routes
        if not expose_internal_docs:
            routes = [
                route
                for route in app.routes
                if getattr(route, "path", "").startswith(_PUBLIC_PATH_PREFIX)
            ]
        app.openapi_schema = get_openapi(
            title="Human Rating Platform API",
            version=app.version,
            description=(
                "Programmatic read API for experiment data. Authenticate with a "
                "bearer key: `Authorization: Bearer <key>`."
            ),
            routes=routes,
        )
        return app.openapi_schema

    app.openapi = custom_openapi


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.app.log_level)
    validate_severities(settings.pilot_check)

    logger.info(
        "Starting Human Rating Platform",
        extra={
            "attributes": {
                "log_level": settings.app.log_level,
                "prolific_enabled": settings.prolific.enabled,
                "prolific_to_slack_enabled": prolific_to_slack.forwarding_enabled(settings),
            }
        },
    )

    database = build_database(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await database.connect()
        app.state.database = database
        runner = PreparationRunner(database)
        app.state.preparation_runner = runner
        admin_groups_task: asyncio.Task | None = None
        if settings.admin_groups:
            admin_groups_task = asyncio.create_task(
                admin_groups.run_refresh_loop(settings.admin_groups), name="admin-groups"
            )
        prolific_to_slack_task: asyncio.Task | None = None
        if prolific_to_slack.forwarding_enabled(settings):
            prolific_to_slack_task = asyncio.create_task(
                prolific_to_slack.run_forwarding_loop(database.session, settings),
                name="prolific-to-slack",
            )
        try:
            runner.start()
            await runner.wait_ready()
            yield
        finally:
            if admin_groups_task is not None:
                admin_groups_task.cancel()
                with suppress(asyncio.CancelledError):
                    await admin_groups_task
            if prolific_to_slack_task is not None:
                prolific_to_slack_task.cancel()
                with suppress(asyncio.CancelledError):
                    await prolific_to_slack_task
            try:
                # Before the database goes: a cancelled run marks its row aborted.
                await pilot_check_runs.cancel_runs()
                await feedback_service.cancel_summaries()
                await runner.close()
            finally:
                await database.disconnect()

    app = FastAPI(
        title="Human Rating Platform",
        version="1.0.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.app.cors_origins or ["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.middleware("http")(log_requests)
    app.add_exception_handler(Exception, global_exception_handler)

    api_router = APIRouter(prefix="/api")
    api_router.include_router(admin.router)
    api_router.include_router(admin.secure_router)
    api_router.include_router(raters.router)
    api_router.include_router(v1.router)
    api_router.add_api_route("/health", health, methods=["GET"])
    app.include_router(api_router)
    app.include_router(posthog.router)

    _configure_openapi(app, settings.app.expose_internal_docs)

    return app


app = create_app()
