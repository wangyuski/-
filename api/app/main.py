"""FastAPI application entrypoint, middleware, and /api/health endpoint."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import Engine
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import Settings, get_settings
from app.db import check_db_health, create_db_engine, create_session_factory, get_engine
from app.deps import CSRF_HEADER_NAME, CSRF_HEADER_VALUE, CSRF_PROTECTED_METHODS, get_app_settings
from app.errors import (
    ERROR_DEFAULT_MESSAGES,
    ErrorCode,
    error_response,
    register_exception_handlers,
)
from app.routers.admin_users import router as admin_users_router
from app.routers.audit import router as audit_router
from app.routers.auth_admin import router as auth_admin_router
from app.routers.auth_coach import router as auth_coach_router
from app.routers.coaches import router as coaches_router
from app.routers.courses_admin import router as courses_admin_router
from app.routers.dashboard import router as dashboard_router
from app.routers.exams import router as exams_router
from app.routers.exams_admin import router as exams_admin_router
from app.routers.exports import router as exports_router
from app.routers.hls import router as hls_router
from app.routers.images import router as images_router
from app.routers.imports import router as imports_router
from app.routers.learn import router as learn_router
from app.routers.materials_admin import router as materials_admin_router
from app.routers.questions import router as questions_router
from app.routers.settings import router as settings_router
from app.routers.uploads import router as uploads_router
from app.services.sweeper import ExamTimeoutSweeper


class CSRFMiddleware:
    """Require X-Requested-With: wanlong on all state-changing HTTP methods."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("method", "").upper() in CSRF_PROTECTED_METHODS:
            headers = Headers(scope=scope)
            if headers.get(CSRF_HEADER_NAME) != CSRF_HEADER_VALUE:
                response = error_response(
                    status_code=403,
                    code=ErrorCode.CSRF_REJECTED,
                    message=ERROR_DEFAULT_MESSAGES[ErrorCode.CSRF_REJECTED],
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application."""
    active_settings = settings if settings is not None else get_settings()
    engine = create_db_engine(active_settings.sqlalchemy_database_url)
    session_factory = create_session_factory(engine)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        def _sweeper_now():
            clock = getattr(application.state, "clock", None)
            return clock() if clock is not None else None

        sweeper = ExamTimeoutSweeper(
            application.state.session_factory,
            now_fn=_sweeper_now,
        )
        application.state.exam_sweeper = sweeper
        sweeper.start()
        try:
            yield
        finally:
            sweeper.stop()
            application.state.engine.dispose()

    application = FastAPI(
        title="万龙滑雪学校教练知识库与考试系统",
        version=active_settings.app_version,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.state.settings = active_settings
    application.state.engine = engine
    application.state.session_factory = session_factory

    register_exception_handlers(application)
    application.add_middleware(CSRFMiddleware)
    application.include_router(auth_coach_router)
    application.include_router(auth_admin_router)
    application.include_router(admin_users_router)
    application.include_router(audit_router)
    application.include_router(coaches_router)
    application.include_router(imports_router)
    application.include_router(questions_router)
    application.include_router(settings_router)
    application.include_router(courses_admin_router)
    application.include_router(uploads_router)
    application.include_router(hls_router)
    application.include_router(materials_admin_router)
    application.include_router(images_router)
    application.include_router(learn_router)
    application.include_router(exams_router)
    application.include_router(exams_admin_router)
    application.include_router(dashboard_router)
    application.include_router(exports_router)

    @application.get("/api/health")
    def health(
        db_engine: Engine = Depends(get_engine),
        app_settings: Settings = Depends(get_app_settings),
    ) -> JSONResponse:
        if check_db_health(db_engine):
            return JSONResponse(
                status_code=200,
                content={
                    "status": "ok",
                    "db": "ok",
                    "version": app_settings.app_version,
                },
            )
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "db": "error",
                "version": app_settings.app_version,
            },
        )

    return application


app = create_app()
