"""Audit delivery failure handling for pid 2515.

The HttpAuditSink posts every state change to the audit service before the
business transaction commits. These tests pin the failure modes down:

* a hung audit service times out (bounded by SOP_AUDIT_TIMEOUT_SECONDS),
* a 5xx answer and a connection error are both surfaced, never swallowed,
* and a failed delivery rolls the business transaction back: the response is 503
  with detail.code=audit_unavailable and the database keeps no new version.

urlopen is monkeypatched everywhere, so nothing here opens a socket.
"""
from __future__ import annotations

import json
import socket
import urllib.request

import pytest
from sqlalchemy import text

from app.audit import (
    DEFAULT_AUDIT_TIMEOUT_SECONDS,
    AuditDeliveryError,
    AuditEvent,
    HttpAuditSink,
    InMemoryAuditSink,
    audit_timeout_from_env,
    build_audit_sink,
)
from tests.conftest import build_client
from tests.helpers import ORG, create_template, headers

AUDIT_URL = "https://audit.internal.example/v1/sop"


class _FakeResponse:
    """Minimal stand-in for the object returned by urllib.request.urlopen."""

    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _event() -> AuditEvent:
    return AuditEvent(
        event_type="sop.template.published",
        entity_type="sop_template",
        entity_id="11111111-1111-4111-8111-111111111111",
        org_id=ORG,
        actor="qa-user",
        occurred_at="2026-01-01T00:00:00+00:00",
        diff={"added": [], "removed": [], "unchanged": []},
        context={"code": "tpl-demo", "version_no": 1},
    )


def test_timeout_is_bounded_and_surfaced(monkeypatch):
    """A hung audit service raises AuditDeliveryError naming the timeout, and urlopen got the bound."""
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["timeout"] = timeout
        seen["endpoint"] = request.full_url
        raise socket.timeout("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    sink = HttpAuditSink(AUDIT_URL, timeout=1.5)
    with pytest.raises(AuditDeliveryError) as excinfo:
        sink.record(_event())
    message = str(excinfo.value)
    assert "timed out after 1.5s" in message, message
    assert "timed out" in message
    assert seen == {"timeout": 1.5, "endpoint": AUDIT_URL + "/events"}
    print("AUDIT_TIMEOUT " + json.dumps({"exception": type(excinfo.value).__name__, "message": message}))


def test_http_5xx_is_surfaced(monkeypatch):
    """A 5xx answer is an AuditDeliveryError carrying the status code."""
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _FakeResponse(500))
    sink = HttpAuditSink(AUDIT_URL)
    with pytest.raises(AuditDeliveryError) as excinfo:
        sink.record(_event())
    message = str(excinfo.value)
    assert "HTTP 500" in message, message
    print("AUDIT_HTTP5XX " + json.dumps({"exception": type(excinfo.value).__name__, "message": message}))


def test_connection_error_is_surfaced(monkeypatch):
    """A connection-level OSError is wrapped, keeping the original text."""

    def fake_urlopen(request, timeout=None):
        raise ConnectionRefusedError("[Errno 111] Connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    sink = HttpAuditSink(AUDIT_URL)
    with pytest.raises(AuditDeliveryError) as excinfo:
        sink.record(_event())
    message = str(excinfo.value)
    assert message.startswith("audit sink unavailable:"), message
    assert "Connection refused" in message
    print("AUDIT_OSERROR " + json.dumps({"exception": type(excinfo.value).__name__, "message": message}))


def test_successful_delivery_returns_none(monkeypatch):
    """The happy path sends one JSON POST and returns quietly (2xx)."""
    calls = []

    def fake_urlopen(request, timeout=None):
        calls.append((request.full_url, request.get_method(), timeout, json.loads(request.data)))
        return _FakeResponse(202)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    HttpAuditSink(AUDIT_URL, timeout=2.0).record(_event())
    assert len(calls) == 1
    url, method, timeout, payload = calls[0]
    assert (url, method, timeout) == (AUDIT_URL + "/events", "POST", 2.0)
    assert payload["event_type"] == "sop.template.published" and payload["org_id"] == ORG


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, DEFAULT_AUDIT_TIMEOUT_SECONDS),
        ("", DEFAULT_AUDIT_TIMEOUT_SECONDS),
        ("  ", DEFAULT_AUDIT_TIMEOUT_SECONDS),
        ("abc", DEFAULT_AUDIT_TIMEOUT_SECONDS),
        ("0", DEFAULT_AUDIT_TIMEOUT_SECONDS),
        ("-2", DEFAULT_AUDIT_TIMEOUT_SECONDS),
        ("0.25", 0.25),
        ("10", 10.0),
    ],
)
def test_timeout_is_configurable(monkeypatch, raw, expected):
    """SOP_AUDIT_TIMEOUT_SECONDS overrides the 3.0s default and rejects bad values."""
    if raw is None:
        monkeypatch.delenv("SOP_AUDIT_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("SOP_AUDIT_TIMEOUT_SECONDS", raw)
    assert audit_timeout_from_env() == expected
    sink = build_audit_sink(AUDIT_URL)
    assert isinstance(sink, HttpAuditSink) and sink.timeout == expected


def test_default_timeout_is_documented_value():
    """The shipped default is 3.0s, matching README and the solution text."""
    assert DEFAULT_AUDIT_TIMEOUT_SECONDS == 3.0
    assert HttpAuditSink(AUDIT_URL).timeout == 3.0


class _FailingSink:
    def record(self, event: AuditEvent) -> None:
        raise AuditDeliveryError("audit sink timed out after 3s: timed out")


class _RecordingSink(InMemoryAuditSink):
    pass


def test_audit_failure_rolls_back_publish(client, db_engine):
    """A failed audit delivery during publish leaves no new version and answers 503."""
    template = create_template(client, code="tpl-audit", name="审计回滚 SOP")
    before = client.get(f"/api/sop/templates/{template['id']}", headers=headers(ORG)).json()
    assert before["status"] == "draft" and before["published_version_no"] is None

    from tests.conftest import build_client

    failing = _FailingSink()
    with build_client(db_engine, failing) as other:
        response = other.post(
            f"/api/sop/templates/{template['id']}/publish",
            json={"release_notes": "审计不可用时不得发布"},
            headers=headers(ORG),
        )
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "audit_unavailable", response.text

    after = client.get(f"/api/sop/templates/{template['id']}", headers=headers(ORG)).json()
    assert after["published_version_no"] is None
    assert after["status"] == "draft"
    with db_engine.connect() as conn:
        versions = conn.execute(
            text("SELECT count(*) FROM sop_template_versions WHERE template_id = :tid"),
            {"tid": template["id"]},
        ).scalar_one()
    assert versions == 0
    print(
        "AUDIT_ROLLBACK "
        + json.dumps({"status": response.status_code, "versions": versions,
                      "published_version_no": after["published_version_no"]})
    )


def test_audit_failure_on_disable_keeps_template_enabled(client, db_engine):
    """The same guard applies to disable: 503 and the template stays published."""
    template = create_template(client, code="tpl-audit-2", name="审计回滚停用 SOP")
    published = client.post(
        f"/api/sop/templates/{template['id']}/publish",
        json={"release_notes": "v1"},
        headers=headers(ORG),
    )
    assert published.status_code == 200, published.text

    from tests.conftest import build_client

    with build_client(db_engine, _FailingSink()) as other:
        disabled = other.post(
            f"/api/sop/templates/{template['id']}/disable", headers=headers(ORG)
        )
    assert disabled.status_code == 503, disabled.text
    current = client.get(f"/api/sop/templates/{template['id']}", headers=headers(ORG)).json()
    assert current["status"] == "published"
    assert current["disabled_at"] is None


def test_successful_publish_is_audited_once(client, db_engine):
    """The control case: a healthy sink records exactly one publish event."""
    template = create_template(client, code="tpl-audit-ok", name="审计成功 SOP")
    sink = _RecordingSink()
    from tests.conftest import build_client

    with build_client(db_engine, sink) as other:
        response = other.post(
            f"/api/sop/templates/{template['id']}/publish",
            json={"release_notes": "v1"},
            headers=headers(ORG),
        )
    assert response.status_code == 200, response.text
    assert [event.event_type for event in sink.calls] == ["sop.template.published"]
    assert sink.calls[0].org_id == ORG