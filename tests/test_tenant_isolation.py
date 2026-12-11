"""Tenant isolation evidence for pid 2515.

The X-Org-Id header is injected by the platform gateway from the login session.
This module proves three layers of defence:

1. header shape validation: missing / non-UUID / non-canonical values are 422;
2. row scoping: another tenant using a valid UUID header gets 404 for every
   template and instance route, without leaking the other tenant's data;
3. database typing: org_id is a native uuid column, so a non-UUID value cannot
   be stored even if application code were bypassed.

Layer 1 and the audit timing helpers are pure HTTP/unit checks and pass without a
database; layers 2 and 3 use the PostgreSQL fixtures and are skipped offline.
"""
from __future__ import annotations

import http.client
import json
import urllib.error

import pytest
from sqlalchemy import Inspector, inspect, text
from sqlalchemy.exc import DBAPIError

from tests.helpers import (
    ORG,
    OTHER_ORG,
    create_template,
    headers,
    publish,
    start_instance,
    steps,
)

ORG_TABLES = (
    "sop_templates",
    "sop_template_steps",
    "sop_template_versions",
    "sop_instances",
    "sop_instance_steps",
)


def _detail(response):
    try:
        payload = response.json()
    except ValueError:  # pragma: no cover - defensive
        return {}
    detail = payload.get("detail")
    return detail if isinstance(detail, dict) else {}


@pytest.mark.parametrize(
    ("case", "header_value"),
    [
        ("missing", None),
        ("not-a-uuid", "not-a-uuid"),
        ("empty", ""),
        ("minus-one", "-1"),
        ("numeric", "42"),
        ("sql-fragment", "' OR 1=1 --"),
        ("uuid-upper", "ABCDEF01-2345-4678-89AB-CDEF01234567"),
        ("uuid-braced", "{" + ORG + "}"),
        ("uuid-urn", "urn:uuid:" + ORG),
        ("uuid-no-hyphen", ORG.replace("-", "")),
    ],
)
def test_org_header_rejects_malformed_values(case, header_value):
    """A malformed tenant header never reaches SQL: 422 with detail.code=invalid_request."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    class _NoDatabase:
        def session_factory(self):  # pragma: no cover - must never be called
            raise AssertionError("request reached the service layer although the header is invalid")

    sink = object()
    app = create_app(audit_sink=sink, engine=_NoDatabase())
    request_headers = {} if header_value is None else {"X-Org-Id": header_value}
    with TestClient(app) as client:
        response = client.get(
            "/api/sop/templates/11111111-1111-4111-8111-111111111111",
            headers=request_headers,
        )
    detail = _detail(response)
    assert response.status_code == 422, (case, response.text)
    assert detail.get("code") == "invalid_request", (case, response.text)
    errors = detail.get("errors") or []
    assert errors and errors[0]["loc"] == ["header", "X-Org-Id"], (case, response.text)
    if header_value:
        assert header_value not in response.text, (case, "rejected value echoed back")


def test_org_header_accepts_canonical_uuid(db_engine, clean_tables):
    """A canonical UUID header passes the shape check and is used as the row scope."""
    from app.audit import InMemoryAuditSink
    from tests.conftest import build_client

    with build_client(db_engine, InMemoryAuditSink()) as client:
        created = client.post(
            "/api/sop/templates",
            json={"code": "tpl-ok", "name": "来宾接待 SOP", "steps": steps()},
            headers=headers(ORG),
        )
        assert created.status_code == 201, created.text
        assert created.json()["org_id"] == ORG


def _two_tenant_world(client):
    """Tenant A owns a published template plus a running instance."""
    template = create_template(client, code="tpl-a", name="A 租户机密流程")
    publish(client, template["id"], notes="A v1（SLA 120）")
    instance = start_instance(client, template["id"])
    return template, instance


ATTACKS = (
    ("get-template", "get", "/api/sop/templates/{template_id}", None, "template_not_found"),
    ("get-version", "get", "/api/sop/templates/{template_id}/versions/1", None, "template_not_found"),
    ("put-draft", "put", "/api/sop/templates/{template_id}/draft", {"steps": []}, "template_not_found"),
    ("publish", "post", "/api/sop/templates/{template_id}/publish", {"release_notes": "b"}, "template_not_found"),
    ("disable", "post", "/api/sop/templates/{template_id}/disable", None, "template_not_found"),
    ("enable", "post", "/api/sop/templates/{template_id}/enable", None, "template_not_found"),
    ("start-instance", "post", "/api/sop/instances", None, "template_not_found"),
    ("get-instance", "get", "/api/sop/instances/{instance_id}", None, "instance_not_found"),
    ("complete-step", "post", "/api/sop/instances/{instance_id}/steps/check-in/complete", None, "instance_not_found"),
)


@pytest.mark.parametrize(
    ("name", "method", "path", "body", "expected_code"), ATTACKS, ids=[row[0] for row in ATTACKS]
)
def test_cross_tenant_access_is_404_without_leak(client, name, method, path, body, expected_code):
    """Tenant B never reaches tenant A rows and the error carries nothing of A's."""
    template, instance = _two_tenant_world(client)
    url = path.format(template_id=template["id"], instance_id=instance["id"])
    payload = {"template_id": template["id"]} if name == "start-instance" else body
    response = client.request(method.upper(), url, json=payload, headers=headers(OTHER_ORG))
    detail = _detail(response)

    assert response.status_code == 404, (name, response.status_code, response.text)
    assert detail.get("code") == expected_code, (name, response.text)
    leaked = {
        "template_id": template["id"],
        "code": "tpl-a",
        "name": "A 租户机密流程",
        "instance_id": instance["id"],
        "org_id": ORG,
        "steps": "来宾签到",
    }
    body_text = response.text
    for key, value in leaked.items():
        assert value not in body_text, (name, key, body_text)


def test_cross_tenant_writes_leave_tenant_a_row_untouched(client, db_engine):
    """The 404s above are not silent writes: tenant A state is bit-for-bit unchanged."""
    template, instance = _two_tenant_world(client)
    before = _tenant_a_state(client, template["id"], instance["id"])

    client.put(
        f"/api/sop/templates/{template['id']}/draft",
        json={"steps": []},
        headers=headers(OTHER_ORG),
    )
    client.post(
        f"/api/sop/templates/{template['id']}/publish",
        json={"release_notes": "b"},
        headers=headers(OTHER_ORG),
    )
    client.post(f"/api/sop/templates/{template['id']}/disable", headers=headers(OTHER_ORG))
    client.post(
        f"/api/sop/instances/{instance['id']}/steps/check-in/complete",
        headers=headers(OTHER_ORG),
    )

    after = _tenant_a_state(client, template["id"], instance["id"])
    assert after == before
    assert after["status"] == "published" and after["published_version_no"] == 1
    assert after["instance_status"] == "running" and after["check_in"] == "pending"


def _tenant_a_state(client, template_id, instance_id):
    detail = client.get(f"/api/sop/templates/{template_id}", headers=headers(ORG)).json()
    inst = client.get(f"/api/sop/instances/{instance_id}", headers=headers(ORG)).json()
    return {
        "status": detail["status"],
        "published_version_no": detail["published_version_no"],
        "steps": [(s["step_key"], s["sla_minutes"], s["title"]) for s in detail["steps"]],
        "instance_status": inst["status"],
        "check_in": next(s["status"] for s in inst["steps"] if s["step_key"] == "check-in"),
    }


def test_tenant_a_keeps_its_own_semantics(client):
    """The positive path is untouched: A still gets 200/201/409 on its own rows."""
    template, instance = _two_tenant_world(client)
    assert client.get(f"/api/sop/templates/{template['id']}", headers=headers(ORG)).status_code == 200
    assert client.get(f"/api/sop/instances/{instance['id']}", headers=headers(ORG)).status_code == 200
    done = client.post(
        f"/api/sop/instances/{instance['id']}/steps/check-in/complete", headers=headers(ORG)
    )
    assert done.status_code == 200, done.text
    assert done.json()["steps"][0]["status"] == "completed"
    again = client.post(
        f"/api/sop/instances/{instance['id']}/steps/check-in/complete", headers=headers(ORG)
    )
    assert again.status_code == 409 and _detail(again)["code"] == "step_already_completed"
    disabled = client.post(f"/api/sop/templates/{template['id']}/disable", headers=headers(ORG))
    assert disabled.status_code == 200 and disabled.json()["status"] == "disabled"
    blocked = client.post(
        "/api/sop/instances", json={"template_id": template["id"]}, headers=headers(ORG)
    )
    assert blocked.status_code == 409 and _detail(blocked)["code"] == "template_disabled"


def test_database_stores_org_id_as_native_uuid(db_engine):
    """Inspector view: org_id is a uuid column on all five tables, indexed on the root tables."""
    inspector: Inspector = inspect(db_engine)
    report = {}
    for table in ORG_TABLES:
        org_column = next(col for col in inspector.get_columns(table) if col["name"] == "org_id")
        indexes = inspector.get_indexes(table)
        org_indexes = [idx["name"] for idx in indexes if idx["column_names"] and idx["column_names"][0] == "org_id"]
        pk = inspector.get_pk_constraint(table)
        report[table] = {
            "type": str(org_column["type"]),
            "nullable": org_column["nullable"],
            "org_indexes": sorted(org_indexes),
            "org_in_pk": "org_id" in (pk.get("constrained_columns") or []),
        }
        assert "UUID" in report[table]["type"].upper(), report[table]
        assert report[table]["nullable"] is False, report[table]
    assert report["sop_templates"]["org_indexes"], report["sop_templates"]
    with db_engine.connect() as conn:
        udt = conn.execute(
            text(
                "SELECT table_name, column_name, udt_name, is_nullable "
                "FROM information_schema.columns WHERE column_name = 'org_id' "
                "AND table_schema = current_schema() "
                "AND table_name = ANY(:tables) ORDER BY table_name"
            ),
            {"tables": list(ORG_TABLES)},
        ).all()
    assert [row.udt_name for row in udt] == ["uuid"] * len(ORG_TABLES)
    assert {row.is_nullable for row in udt} == {"NO"}
    summary = {"inspector": report, "information_schema": [list(map(str, row)) for row in udt]}
    print("ORG_COLUMN_REPORT " + json.dumps(summary, ensure_ascii=False, sort_keys=True))


def test_database_rejects_non_uuid_org_id(db_engine):
    """Even direct SQL cannot store a non-UUID tenant id: PostgreSQL raises DataError."""
    error = None
    with pytest.raises(DBAPIError) as excinfo:
        with db_engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO sop_templates (id, org_id, code, name, status) "
                    "VALUES (gen_random_uuid(), :org, 'tpl-bad', 'bad org', 'draft')"
                ),
                {"org": "not-a-uuid"},
            )
    error = excinfo.value
    message = str(getattr(error, "orig", error)).replace("\n", " ")[:80]
    assert "invalid input syntax for type uuid" in message.lower(), message
    assert isinstance(error.orig, psycopg_errors_base())
    print(
        "NON_UUID_ORG_ID "
        + json.dumps(
            {
                "exception": type(error).__name__,
                "dbapi_exception": type(error.orig).__name__,
                "message_head_80": message,
            },
            ensure_ascii=False,
        )
    )
    with db_engine.connect() as conn:
        remaining = conn.execute(
            text("SELECT count(*) FROM sop_templates WHERE code = 'tpl-bad'")
        ).scalar_one()
    assert remaining == 0


def psycopg_errors_base():
    from psycopg import errors as psycopg_errors

    return psycopg_errors.DataError