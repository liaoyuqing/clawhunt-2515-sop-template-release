from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "sop2515_it"


def _database_url() -> str:
    url = os.environ.get("SOP_TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip(
            "SOP_TEST_DATABASE_URL (or DATABASE_URL) is required for PostgreSQL integration tests; "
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
                        "TRUNCATE TABLE sop_instance_steps, sop_instances, sop_template_versions, "
                        "sop_template_steps, sop_templates RESTART IDENTITY CASCADE"
                    )
                )
            return
        except OperationalError:
            if attempt == 2:
                raise
            time.sleep(1.5)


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