from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .api import router
from .audit import AuditSink, build_audit_sink
from .audit_outbox import OutboxDispatcher, audit_dispatcher_enabled
from .db import build_engine, build_session_factory, database_url_from_env
from .errors import DomainError, ValidationFailed

logger = logging.getLogger(__name__)


def create_app(
    database_url: str | None = None,
    audit_sink: AuditSink | None = None,
    engine: Any | None = None,
) -> FastAPI:
    if engine is None:
        url = database_url or database_url_from_env()
        schema = os.environ.get("SOP_DB_SCHEMA") or None
        engine = build_engine(url, schema)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        # Background audit outbox dispatcher: delivers queued events every 5s.
        # It never touches a request; stopping it only pauses retries.
        dispatcher = None
        if audit_dispatcher_enabled():
            dispatcher = OutboxDispatcher(application.state.engine, application.state.audit_sink)
            dispatcher.start()
            application.state.audit_dispatcher = dispatcher
        try:
            yield
        finally:
            if dispatcher is not None:
                dispatcher.stop()

    app = FastAPI(title="SOP template release service", version="1.1.0", lifespan=lifespan)
    app.state.engine = engine
    app.state.session_factory = build_session_factory(engine)
    app.state.audit_sink = audit_sink if audit_sink is not None else build_audit_sink(
        os.environ.get("SOP_AUDIT_URL")
    )
    app.state.audit_dispatcher = None

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        if isinstance(exc, ValidationFailed):
            return JSONResponse(
                status_code=422,
                content={"detail": {"code": "validation_error", "errors": exc.errors}},
            )
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": {"code": exc.code, **exc.extra}},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Request validation errors keep FastAPI's 422 status but are normalised to
        # the same {"detail": {"code": ...}} envelope the domain errors use, so
        # clients can branch on detail.code instead of parsing prose. Field errors
        # stay under detail.errors and never echo the rejected value back.
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "code": "invalid_request",
                    "message": "request validation failed",
                    "errors": [
                        {key: value for key, value in item.items() if key in {"type", "loc", "msg"}}
                        for item in exc.errors()
                    ],
                }
            },
        )

    app.include_router(router)
    return app


if os.environ.get("DATABASE_URL"):
    app = create_app()