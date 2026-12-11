"""Print the real database version and the migrated tables (no credentials printed)."""
from __future__ import annotations

import os

import psycopg
from sqlalchemy.engine import make_url


def main() -> None:
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise SystemExit("DATABASE_URL is not set")
    parsed = make_url(url)
    schema = os.environ.get("SOP_DB_SCHEMA", "public")
    conninfo = parsed.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(conninfo, connect_timeout=15) as conn:
        print("server_version:", conn.execute("show server_version").fetchone()[0])
        print("version:", conn.execute("select version()").fetchone()[0])
        extension = conn.execute(
            "select extversion from pg_extension where extname = 'vector'"
        ).fetchone()
        print("pgvector:", extension[0] if extension else "not installed")
        tables = conn.execute(
            "select table_name from information_schema.tables "
            "where table_schema = %s order by table_name",
            (schema,),
        ).fetchall()
        print("schema:", schema)
        print("tables:", ", ".join(row[0] for row in tables))


if __name__ == "__main__":
    main()
