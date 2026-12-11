"""Audit outbox: enqueue inside the business transaction, deliver afterwards.

Design notes (pid 2515):

* enqueue() only INSERTs a row. It runs on the request session before commit,
  so the audit event and the business change share one transaction: either both
  are durable or neither is. The request never talks to the audit service, so a
  slow or dead audit service cannot block or fail publish/disable.
* deliver_pending() takes due rows with SELECT ... FOR UPDATE SKIP LOCKED, so
  several dispatchers never pick the same row and a stuck delivery only blocks
  its own row.
* Delivery is at-least-once with exponential backoff 1, 2, 4, ... capped at
  300s. attempts >= MAX_ATTEMPTS marks the row dead (last_error prefix
  "dead: "); the row is kept, never deleted, so nothing is silently lost.
* audit_state() reports delivered (the post-commit attempt in the request path
  succeeded) or queued (the row is durable, the dispatcher will retry).
"""
from __future__ import annotations

import logging
import os
import threading
import uuid
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .audit import AuditDeliveryError, AuditEvent, AuditSink, utcnow
from .models import SopAuditOutbox

logger = logging.getLogger(__name__)

BACKOFF_CAP_SECONDS = 300
MAX_ATTEMPTS = 10
DEAD_PREFIX = "dead: "
DISPATCH_INTERVAL_SECONDS = 5


def backoff_seconds(attempts: int) -> int:
    """1, 2, 4, 8, ... capped at 300 seconds (attempts is the new attempt count)."""
    if attempts <= 0:
        return 1
    return min(2 ** (attempts - 1), BACKOFF_CAP_SECONDS)


def audit_dispatcher_enabled() -> bool:
    """SOP_AUDIT_DISPATCHER=0 disables the background thread (tests tick by hand)."""
    raw = (os.environ.get("SOP_AUDIT_DISPATCHER") or "").strip()
    return raw.lower() not in {"0", "false", "no", "off"}


def enqueue(
    session: Session,
    event: AuditEvent,
    *,
    now: datetime | None = None,
) -> SopAuditOutbox:
    """INSERT the event into the outbox on the caller transaction (no commit)."""
    created = now or utcnow()
    row = SopAuditOutbox(
        id=uuid.uuid4(),
        org_id=uuid.UUID(event.org_id),
        event_type=event.event_type,
        payload=event.as_payload(),
        created_at=created,
        delivered_at=None,
        attempts=0,
        next_attempt_at=created,
        last_error=None,
    )
    session.add(row)
    session.flush()
    return row


def _mark_delivered(session: Session, row: SopAuditOutbox, now: datetime) -> None:
    row.delivered_at = now
    row.attempts = row.attempts + 1
    row.last_error = None
    session.flush()


def _mark_failed(session: Session, row: SopAuditOutbox, error: str, now: datetime) -> None:
    attempts = row.attempts + 1
    row.attempts = attempts
    if attempts >= MAX_ATTEMPTS:
        row.last_error = DEAD_PREFIX + error
        row.next_attempt_at = now
    else:
        row.last_error = error
        row.next_attempt_at = now + timedelta(seconds=backoff_seconds(attempts))
    session.flush()


def _is_dead(row: SopAuditOutbox) -> bool:
    return bool(row.last_error) and row.last_error.startswith(DEAD_PREFIX)


def deliver_one(engine, sink: AuditSink, event_id: uuid.UUID) -> str:
    """Deliver exactly one outbox row: delivered|failed|dead|missing."""
    with Session(engine, expire_on_commit=False) as session:
        row = session.get(SopAuditOutbox, event_id, with_for_update=True)
        if row is None or row.delivered_at is not None:
            return "missing"
        if row.attempts >= MAX_ATTEMPTS:
            return "dead"
        moment = utcnow()
        try:
            sink.record(AuditEvent.from_payload(row.payload))
        except AuditDeliveryError as exc:
            _mark_failed(session, row, str(exc), moment)
            state = "dead" if _is_dead(row) else "failed"
            session.commit()
            logger.warning("audit outbox %s delivery failed (attempt %s): %s", row.id, row.attempts, exc)
            return state
        _mark_delivered(session, row, moment)
        session.commit()
        return "delivered"


def deliver_pending(
    engine,
    sink: AuditSink,
    *,
    limit: int = 50,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Deliver due, undelivered rows claimed with FOR UPDATE SKIP LOCKED."""
    moment = now or utcnow()
    result: dict[str, Any] = {
        "now": moment.isoformat(),
        "claimed": 0,
        "delivered": 0,
        "failed": 0,
        "dead": 0,
        "events": [],
        "errors": [],
    }
    with Session(engine, expire_on_commit=False) as session:
        ids = list(
            session.scalars(
                select(SopAuditOutbox.id)
                .where(
                    SopAuditOutbox.delivered_at.is_(None),
                    SopAuditOutbox.next_attempt_at <= moment,
                    SopAuditOutbox.attempts < MAX_ATTEMPTS,
                )
                .order_by(SopAuditOutbox.next_attempt_at, SopAuditOutbox.id)
                .limit(limit)
                .with_for_update(skip_locked=True, of=SopAuditOutbox)
            )
        )
        result["claimed"] = len(ids)
        for event_id in ids:
            row = session.get(SopAuditOutbox, event_id)
            try:
                sink.record(AuditEvent.from_payload(row.payload))
            except AuditDeliveryError as exc:
                _mark_failed(session, row, str(exc), moment)
                state = "dead" if _is_dead(row) else "failed"
                result["errors"].append({"event_id": str(event_id), "error": str(exc)})
            else:
                _mark_delivered(session, row, moment)
                state = "delivered"
                result["delivered"] += 1
            result[state] = result.get(state, 0) + (0 if state == "delivered" else 1)
            result["events"].append({"event_id": str(event_id), "state": state})
        session.commit()
    return result


def deliver_after_commit(engine, sink: AuditSink, event_id: uuid.UUID) -> str:
    """Best-effort delivery right after commit; a failure only schedules a retry."""
    try:
        return deliver_one(engine, sink, event_id)
    except Exception:  # noqa: BLE001 - the row stays queued for the dispatcher
        logger.exception("audit outbox post-commit delivery crashed")
        return "failed"


def audit_state(state: str) -> str:
    return "delivered" if state == "delivered" else "queued"


def pending_count(session: Session) -> int:
    return int(
        session.scalar(
            select(func.count(SopAuditOutbox.id)).where(SopAuditOutbox.delivered_at.is_(None))
        )
        or 0
    )


class OutboxDispatcher:
    """Daemon thread that calls deliver_pending() every interval seconds."""

    def __init__(self, engine, sink: AuditSink, interval: float = DISPATCH_INTERVAL_SECONDS) -> None:
        self.engine = engine
        self.sink = sink
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.ticks = 0

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="sop-audit-dispatcher", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.tick()

    def tick(self) -> dict[str, Any]:
        self.ticks += 1
        try:
            return deliver_pending(self.engine, self.sink)
        except Exception:  # noqa: BLE001 - a transient DB error must not kill the thread
            logger.exception("audit outbox dispatcher tick failed")
            return {"claimed": 0, "delivered": 0, "failed": 0, "dead": 0, "events": [], "errors": []}

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
