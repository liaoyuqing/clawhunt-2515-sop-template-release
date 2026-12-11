"""Audit outbox: the business request never depends on the audit service.

Round 7 replaced the synchronous, in-transaction audit POST with a
transactional outbox:

* publish/disable/enable INSERT sop_audit_outbox in the business transaction,
  commit, and only then try the sink once (best effort);
* the response carries audit: {event_id, state: delivered|queued};
* a background dispatcher ticks deliver_pending() every 5s, retrying with
  backoff 1/2/4/.../300s and marking rows dead after 10 attempts (rows kept);
* nothing here opens a socket: sinks are injected stubs or monkeypatched urlopen.
"""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text

from app import audit_outbox
from app.audit import (
    DEFAULT_AUDIT_TIMEOUT_SECONDS,
    AuditDeliveryError,
    AuditEvent,
    HttpAuditSink,
    InMemoryAuditSink,
    audit_timeout_from_env,
    build_audit_sink,
)
from app.audit_outbox import (
    BACKOFF_CAP_SECONDS,
    MAX_ATTEMPTS,
    OutboxDispatcher,
    backoff_seconds,
    deliver_one,
    deliver_pending,
)
from tests.conftest import build_client, outbox_rows, tick
from tests.helpers import ORG, create_template, headers, publish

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


class _FailingSink:
    """Matches AuditSink; every delivery attempt fails like a dead audit service."""

    def __init__(self) -> None:
        self.calls: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        self.calls.append(event)
        raise AuditDeliveryError("audit sink unavailable: [Errno 111] Connection refused")


class _SwitchableSink(InMemoryAuditSink):
    """Fails until told otherwise (simulates the audit service recovering)."""

    def __init__(self) -> None:
        super().__init__()
        self.failing = True

    def record(self, event: AuditEvent) -> None:
        if self.failing:
            self.calls.append(event)
            raise AuditDeliveryError("audit sink returned HTTP 500")
        super().record(event)


# --- transport layer: HttpAuditSink (unchanged behaviour) -------------------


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
    assert seen == {"timeout": 1.5, "endpoint": AUDIT_URL + "/events"}
    print("AUDIT_TIMEOUT " + json.dumps({"exception": type(excinfo.value).__name__, "message": message}))


def test_http_5xx_is_surfaced(monkeypatch):
    """A 5xx answer is an AuditDeliveryError carrying the status code."""
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _FakeResponse(500))
    with pytest.raises(AuditDeliveryError) as excinfo:
        HttpAuditSink(AUDIT_URL).record(_event())
    assert "HTTP 500" in str(excinfo.value)


def test_connection_error_is_surfaced(monkeypatch):
    """A connection-level OSError is wrapped, keeping the original text."""

    def fake_urlopen(request, timeout=None):
        raise ConnectionRefusedError("[Errno 111] Connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(AuditDeliveryError) as excinfo:
        HttpAuditSink(AUDIT_URL).record(_event())
    assert str(excinfo.value).startswith("audit sink unavailable:")


def test_successful_delivery_posts_once(monkeypatch):
    """The happy path sends one JSON POST to the audit endpoint."""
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
        ("abc", DEFAULT_AUDIT_TIMEOUT_SECONDS),
        ("0", DEFAULT_AUDIT_TIMEOUT_SECONDS),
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


# --- request path: an audit outage never blocks or fails the business change ---


def test_publish_survives_unreachable_audit_service(client, db_engine):
    """Unreachable audit service: publish still 200, version committed, outbox row pending."""
    template = create_template(client, code="tpl-outbox-down", name="审计不可达 SOP")
    dead = _FailingSink()
    with build_client(db_engine, dead) as other:
        response = other.post(
            "/api/sop/templates/" + template["id"] + "/publish",
            json={"release_notes": "审计服务不可达时仍应发布成功"},
            headers=headers(ORG),
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["version_no"] == 1
    assert body["audit"]["state"] == "queued", body["audit"]
    uuid.UUID(body["audit"]["event_id"])

    after = client.get("/api/sop/templates/" + template["id"], headers=headers(ORG)).json()
    assert after["status"] == "published" and after["published_version_no"] == 1
    with db_engine.connect() as conn:
        versions = conn.execute(
            text("SELECT count(*) FROM sop_template_versions WHERE template_id = :tid"),
            {"tid": template["id"]},
        ).scalar_one()
    assert versions == 1
    rows = outbox_rows(db_engine, template["id"])
    assert len(rows) == 1
    row = rows[0]
    assert str(row["id"]) == body["audit"]["event_id"]
    assert row["delivered_at"] is None and row["attempts"] == 1
    assert "Connection refused" in row["last_error"]
    print(
        "OUTBOX_QUEUED "
        + json.dumps(
            {
                "status": response.status_code,
                "versions": versions,
                "published_version_no": after["published_version_no"],
                "audit_state": body["audit"]["state"],
                "delivered_at": row["delivered_at"],
                "attempts": row["attempts"],
            },
            default=str,
        )
    )


def test_disable_and_enable_survive_dead_audit_service(client, db_engine):
    """Same isolation for disable/enable; the business state changes regardless."""
    template = create_template(client, code="tpl-outbox-disable", name="停用审计不可达 SOP")
    publish(client, template["id"], notes="v1")
    with build_client(db_engine, _FailingSink()) as other:
        disabled = other.post("/api/sop/templates/" + template["id"] + "/disable", headers=headers(ORG))
        enabled = other.post("/api/sop/templates/" + template["id"] + "/enable", headers=headers(ORG))
    assert disabled.status_code == 200, disabled.text
    assert disabled.json()["status"] == "disabled"
    assert disabled.json()["audit"]["state"] == "queued"
    assert enabled.status_code == 200, enabled.text
    assert enabled.json()["status"] == "published"
    rows = outbox_rows(db_engine, template["id"])
    assert [row["event_type"] for row in rows] == [
        "sop.template.published",
        "sop.template.disabled",
        "sop.template.enabled",
    ]
    assert rows[0]["delivered_at"] is not None
    assert [row["delivered_at"] for row in rows[1:]] == [None, None]


def test_publish_survives_http_500(monkeypatch, client, db_engine):
    """A real HttpAuditSink answering 500: publish is 200 and the row is queued."""
    monkeypatch.setattr(urllib.request, "urlopen", lambda request, timeout=None: _FakeResponse(500))
    sink = HttpAuditSink(AUDIT_URL, timeout=0.5)
    template = create_template(client, code="tpl-outbox-500", name="审计 500 SOP")
    with build_client(db_engine, sink) as other:
        response = other.post(
            "/api/sop/templates/" + template["id"] + "/publish",
            json={"release_notes": "v1"},
            headers=headers(ORG),
        )
    assert response.status_code == 200, response.text
    assert response.json()["audit"]["state"] == "queued"
    row = outbox_rows(db_engine, template["id"])[0]
    assert row["delivered_at"] is None and "HTTP 500" in row["last_error"]


def test_healthy_sink_delivers_immediately(client):
    """Control case: a healthy sink delivers right after commit (state=delivered)."""
    template = create_template(client, code="tpl-outbox-ok", name="审计正常 SOP")
    body = publish(client, template["id"], notes="v1")
    assert body["audit"]["state"] == "delivered"

# --- dispatcher: retry, idempotence, backoff, dead letter -------------------


def test_tick_delivers_queued_row_once_after_recovery(client, audit, db_engine):
    """Queued while down; the next due tick after recovery delivers exactly once."""
    sink = _SwitchableSink()
    template = create_template(client, code="tpl-outbox-recover", name="审计恢复 SOP")
    with build_client(db_engine, sink) as other:
        response = other.post(
            "/api/sop/templates/" + template["id"] + "/publish",
            json={"release_notes": "v1"},
            headers=headers(ORG),
        )
    assert response.json()["audit"]["state"] == "queued"
    # Not due yet: the first failure pushed next_attempt_at backoff_seconds(1)=1s.
    not_due = tick(db_engine, sink)
    assert not_due["claimed"] == 0

    sink.calls.clear()
    sink.failing = False
    result = tick(db_engine, sink, attempts_elapsed=2)
    assert result["claimed"] == 1 and result["delivered"] == 1
    assert [event.event_type for event in sink.calls] == ["sop.template.published"]
    delivered = outbox_rows(db_engine, template["id"])[0]
    assert delivered["delivered_at"] is not None
    assert delivered["attempts"] == 2 and delivered["last_error"] is None
    again = tick(db_engine, sink, attempts_elapsed=3600)
    assert again["claimed"] == 0 and len(sink.calls) == 1
    print(
        "OUTBOX_DELIVERED_AFTER_TICK "
        + json.dumps(
            {
                "first_tick_claimed": not_due["claimed"],
                "tick_claimed": result["claimed"],
                "tick_delivered": result["delivered"],
                "second_tick_claimed": again["claimed"],
                "sink_events": len(sink.calls),
                "attempts": delivered["attempts"],
            }
        )
    )


def test_repeated_ticks_do_not_redeliver(client, audit, db_engine):
    """Once delivered_at is set the row is skipped forever."""
    template = create_template(client, code="tpl-outbox-idem", name="重复投递 SOP")
    publish(client, template["id"], notes="v1")
    audit.calls.clear()
    for _ in range(3):
        assert tick(db_engine, audit)["claimed"] == 0
    assert audit.calls == []


def test_backoff_schedule_and_cap():
    """1, 2, 4, ..., 256, then capped at 300."""
    schedule = [backoff_seconds(n) for n in range(1, MAX_ATTEMPTS + 1)]
    assert schedule == [1, 2, 4, 8, 16, 32, 64, 128, 256, BACKOFF_CAP_SECONDS]
    assert backoff_seconds(MAX_ATTEMPTS + 5) == BACKOFF_CAP_SECONDS
    assert BACKOFF_CAP_SECONDS == 300 and MAX_ATTEMPTS == 10


def _insert_due_row(db_engine) -> tuple[uuid.UUID, object]:
    """Insert one outbox row due exactly at the database clock; returns (id, clock)."""
    event = _event()
    with db_engine.begin() as conn:
        row_id = conn.execute(
            text(
                "INSERT INTO sop_audit_outbox "
                "(id, org_id, event_type, payload, created_at, attempts, next_attempt_at) "
                "VALUES (gen_random_uuid(), :org, :etype, CAST(:payload AS jsonb), now(), 0, now()) "
                "RETURNING id"
            ),
            {
                "org": ORG,
                "etype": event.event_type,
                "payload": json.dumps(event.as_payload(), ensure_ascii=False),
            },
        ).scalar_one()
        clock = conn.execute(text("SELECT next_attempt_at FROM sop_audit_outbox WHERE id = :id"),
                             {"id": row_id}).scalar_one()
    return row_id, clock


def _read_row(db_engine, row_id):
    with db_engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT delivered_at, attempts, next_attempt_at, last_error "
                "FROM sop_audit_outbox WHERE id = :id"
            ),
            {"id": row_id},
        ).mappings().one()


def test_failures_back_off_then_mark_dead(db_engine):
    """Each failed tick doubles the wait; the 10th failure marks the row dead and keeps it."""
    sink = _FailingSink()
    with db_engine.begin() as conn:
        conn.execute(text("DELETE FROM sop_audit_outbox"))
    row_id, scheduled = _insert_due_row(db_engine)
    seen = []
    for attempt in range(1, MAX_ATTEMPTS + 1):
        # The row is due at "scheduled"; tick at that instant (+1ms of drift margin).
        result = tick(db_engine, sink, now=scheduled)
        assert result["claimed"] == 1, (attempt, result)
        row = _read_row(db_engine, row_id)
        seen.append(
            {
                "attempt": row["attempts"],
                "wait_before_dead": bool((row["last_error"] or "").startswith("dead:")),
            }
        )
        if attempt < MAX_ATTEMPTS:
            assert row["attempts"] == attempt
            # next_attempt_at = attempt instant + backoff_seconds(attempt); the attempt
            # was stamped from a Python UTC clock (microseconds from the DB clock).
            gap = (row["next_attempt_at"] - scheduled).total_seconds()
            assert backoff_seconds(attempt) - 1 < gap <= backoff_seconds(attempt) + 1, (
                attempt,
                gap,
            )
            assert not (row["last_error"] or "").startswith("dead:")
            assert row["delivered_at"] is None
            scheduled = row["next_attempt_at"]
    assert [backoff_seconds(n) for n in range(1, MAX_ATTEMPTS)] == [
        1, 2, 4, 8, 16, 32, 64, 128, 256
    ]
    assert seen[-1]["attempt"] == MAX_ATTEMPTS and seen[-1]["wait_before_dead"] is True
    assert "dead:" in (_read_row(db_engine, row_id)["last_error"] or "")
    # Still present, never deleted; further ticks ignore it.
    assert tick(db_engine, sink, attempts_elapsed=86400)["claimed"] == 0
    with db_engine.connect() as conn:
        kept = conn.execute(
            text("SELECT count(*) FROM sop_audit_outbox WHERE id = :id"), {"id": row_id}
        ).scalar_one()
    assert kept == 1
    print("OUTBOX_BACKOFF " + json.dumps({"attempts": seen, "rows_kept": kept}))


def test_concurrent_ticks_do_not_double_deliver(db_engine):
    """Two ticks racing on the same due rows: SKIP LOCKED hands each row to exactly one."""
    events = []
    for _ in range(6):
        event = _event()
        event.entity_id = str(uuid.uuid4())
        events.append(event)
    with db_engine.begin() as conn:
        conn.execute(text("DELETE FROM sop_audit_outbox"))
        for event in events:
            conn.execute(
                text(
                    "INSERT INTO sop_audit_outbox "
                    "(id, org_id, event_type, payload, created_at, attempts, next_attempt_at) "
                    "VALUES (gen_random_uuid(), :org, :etype, CAST(:payload AS jsonb), now(), 0, now())"
                ),
                {
                    "org": ORG,
                    "etype": event.event_type,
                    "payload": json.dumps(event.as_payload(), ensure_ascii=False),
                },
            )

    lock = threading.Lock()

    class _SlowSink(InMemoryAuditSink):
        def record(self, event: AuditEvent) -> None:
            time.sleep(0.05)
            with lock:
                super().record(event)

    sink = _SlowSink()
    barrier = threading.Barrier(2)
    results: list[dict] = []

    def worker() -> None:
        barrier.wait()
        results.append(deliver_pending(db_engine, sink))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    claimed = [item["event_id"] for result in results for item in result["events"]]
    assert len(claimed) == len(set(claimed)) == 6
    assert sorted(event.entity_id for event in sink.calls) == sorted(e.entity_id for e in events)
    assert sum(result["delivered"] for result in results) == 6
    print(
        "OUTBOX_SKIP_LOCKED "
        + json.dumps(
            {
                "rows": len(events),
                "claimed_per_thread": [result["claimed"] for result in results],
                "delivered_per_thread": [result["delivered"] for result in results],
                "unique_claimed": len(set(claimed)),
                "sink_calls": len(sink.calls),
            }
        )
    )


def test_dispatcher_ticks_per_interval_and_ignores_temporary_errors(db_engine):
    """The daemon thread keeps ticking; a failing sink does not kill it."""
    dispatcher = OutboxDispatcher(db_engine, _FailingSink(), interval=0.05)
    dispatcher.start()
    deadline = time.monotonic() + 10
    while dispatcher.ticks < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    dispatcher.stop()
    assert dispatcher.ticks >= 2
    assert dispatcher._thread is None


def test_dispatcher_flag(monkeypatch):
    """SOP_AUDIT_DISPATCHER=0 disables the background thread; anything else enables it."""
    monkeypatch.delenv("SOP_AUDIT_DISPATCHER", raising=False)
    assert audit_outbox.audit_dispatcher_enabled() is True
    for value in ("0", "false", "off", "no"):
        monkeypatch.setenv("SOP_AUDIT_DISPATCHER", value)
        assert audit_outbox.audit_dispatcher_enabled() is False


def test_app_lifespan_starts_no_dispatcher_when_flag_off(db_engine, audit):
    """The FastAPI lifespan honours SOP_AUDIT_DISPATCHER=0 (autouse fixture)."""
    with build_client(db_engine, audit) as running:
        assert running.app.state.audit_dispatcher is None


def test_deliver_one_is_idempotent(client, db_engine):
    """deliver_one never re-sends a delivered row and reports unknown ids as missing."""
    sink = InMemoryAuditSink()
    template = create_template(client, code="tpl-outbox-one", name="单条投递 SOP")
    body = publish(client, template["id"], notes="v1")
    event_id = uuid.UUID(body["audit"]["event_id"])
    assert deliver_one(db_engine, sink, event_id) == "missing"
    assert deliver_one(db_engine, sink, uuid.uuid4()) == "missing"
    assert sink.calls == []
