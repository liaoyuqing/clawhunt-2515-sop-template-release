from __future__ import annotations

import os
import time
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "sop2515_it"


def _database_url() -> str:
    url = os.environ.get("SOP_TEST_DATABASE_URL")
    if not url:
        pytest.skip(
            "SOP_TEST_DATABASE_URL is required for PostgreSQL integration tests; "
            "offline unit tests do not need a database"
        )
    return url


def _connect(url: str, autocommit: bool = False):
    import psycopg

    dsn = url.replace("postgresql+psycopg://", "postgresql://", 1)
    last_error: Exception | None = None
    for attempt in range(4):
        try:
            return psycopg.connect(dsn, connect_timeout=15, autocommit=autocommit)
        except psycopg.OperationalError as exc:
            last_error = exc
            if attempt == 3:
                raise
            time.sleep(2)
    raise RuntimeError("database connection failed") from last_error


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _reset_schema(url: str) -> None:
    with _connect(url, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {_quote(SCHEMA)} CASCADE")
        conn.execute(f"CREATE SCHEMA {_quote(SCHEMA)}")


def _drop_schema(url: str) -> None:
    with _connect(url, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA IF EXISTS {_quote(SCHEMA)} CASCADE")


@pytest.fixture(scope="session")
def database_url() -> str:
    return _database_url()


@pytest.fixture(scope="session")
def db_engine(database_url):
    engine = create_engine(
        database_url,
        pool_pre_ping=True,
        connect_args={"options": f"-c search_path={SCHEMA}"},
    )
    yield engine
    engine.dispose()


@pytest.fixture(scope="session")
def migrated_database(db_engine, database_url):
    from alembic import command
    from alembic.config import Config

    # alembic/env.py needs DATABASE_URL; the app itself must read the isolated
    # schema (SOP_DB_SCHEMA), so a shell-level DATABASE_URL cannot leak into later
    # tests. app/db.database_url_from_env prefers DATABASE_URL over
    # SOP_TEST_DATABASE_URL, therefore the patched value is removed again by the
    # env_baseline autouse fixture below.
    os.environ["DATABASE_URL"] = database_url
    os.environ["SOP_DB_SCHEMA"] = SCHEMA
    _reset_schema(database_url)
    command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
    yield
    if os.environ.get("SOP_KEEP_SCHEMA") != "1":
        _drop_schema(database_url)


@pytest.fixture()
def clean_tables(migrated_database, db_engine):
    for attempt in range(3):
        try:
            with db_engine.begin() as conn:
                conn.execute(
                    text(
                        "TRUNCATE TABLE sop_audit_outbox, sop_instance_steps, sop_instances, "
                        "sop_template_versions, sop_template_steps, sop_templates RESTART IDENTITY CASCADE"
                    )
                )
            return
        except OperationalError:
            if attempt == 2:
                raise
            time.sleep(1.5)


@pytest.fixture(autouse=True)
def env_baseline(monkeypatch):
    """Per-test environment baseline.

    * DATABASE_URL is scrubbed so the app connects through SOP_TEST_DATABASE_URL
      and reads the isolated test schema, never the shell's default schema.
    * The background outbox thread is off; each test ticks explicitly.
    """
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("SOP_AUDIT_DISPATCHER", "0")


@pytest.fixture(autouse=True)
def no_background_dispatcher(monkeypatch):
    """The background outbox thread is off in tests; each test ticks explicitly."""
    monkeypatch.setenv("SOP_AUDIT_DISPATCHER", "0")


@pytest.fixture()
def audit():
    from app.audit import InMemoryAuditSink

    return InMemoryAuditSink()


def build_client(db_engine, audit_sink):
    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app(audit_sink=audit_sink, engine=db_engine)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def client(audit, db_engine, clean_tables):
    with build_client(db_engine, audit) as test_client:
        yield test_client


def tick(db_engine, sink, attempts_elapsed=None, now=None):
    """Run one deterministic dispatcher tick against the real database.

    attempts_elapsed advances the clock by exactly that much since the last
    attempt, so backoff schedules are tested without sleeping.
    """
    from sqlalchemy import text

    from app.audit_outbox import deliver_pending

    if now is None and attempts_elapsed is not None:
        with db_engine.connect() as conn:
            baseline = conn.execute(text("SELECT now()")).scalar_one()
        now = baseline + timedelta(seconds=attempts_elapsed)
    return deliver_pending(db_engine, sink, now=now)


def outbox_rows(db_engine, template_id: str | None = None):
    """Read outbox rows through a fresh connection (bypasses the API session)."""
    sql = (
        "SELECT id, event_type, org_id, payload, delivered_at, attempts, next_attempt_at, last_error "
        "FROM sop_audit_outbox"
    )
    params: dict[str, object] = {}
    if template_id is not None:
        sql += " WHERE payload->>'entity_id' = :entity_id"
        params["entity_id"] = template_id
    sql += " ORDER BY created_at, id"
    with db_engine.connect() as conn:
        rows = conn.execute(text(sql), params).mappings().all()
    return [dict(row) for row in rows]


def as_utc(value):
    """Normalise a timestamptz read back from PostgreSQL to a UTC-aware datetime."""
    from datetime import timezone

    return None if value is None else value.astimezone(timezone.utc)