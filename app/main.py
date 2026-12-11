from __future__ import annotations

import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .api import router
from .audit import AuditSink, build_audit_sink
from .db import build_engine, build_session_factory, database_url_from_env
from .errors import DomainError, ValidationFailed


def create_app(
    database_url: str | None = None,
    audit_sink: AuditSink | None = None,
    engine=None,
) -> FastAPI:
    if engine is None:
        url = database_url or database_url_from_env()
        schema = os.environ.get("SOP_DB_SCHEMA") or None
        engine = build_engine(url, schema)

    app = FastAPI(title="SOP template release service", version="1.0.0")
    app.state.engine = engine
    app.state.session_factory = build_session_factory(engine)
    app.state.audit_sink = audit_sink if audit_sink is not None else build_audit_sink(
        os.environ.get("SOP_AUDIT_URL")
    )

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        if isinstance(exc, ValidationFailed):
            return JSONResponse(status_code=422, content={"detail": exc.errors})
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": {"code": exc.code, **exc.extra}},
        )

    app.include_router(router)
    return app


if os.environ.get("DATABASE_URL"):
    app = create_app()
