import json
import os
import socket
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol


@dataclass
class AuditEvent:
    event_type: str
    entity_type: str
    entity_id: str
    org_id: str
    actor: str
    occurred_at: str
    diff: dict[str, Any] | None = None
    context: dict[str, Any] = field(default_factory=dict)

    def as_payload(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "AuditEvent":
        """Rebuild an event from an outbox row (JSONB round-trip)."""
        return cls(
            event_type=payload["event_type"],
            entity_type=payload["entity_type"],
            entity_id=payload["entity_id"],
            org_id=payload["org_id"],
            actor=payload["actor"],
            occurred_at=payload["occurred_at"],
            diff=payload.get("diff"),
            context=dict(payload.get("context") or {}),
        )


class AuditSink(Protocol):
    def record(self, event: AuditEvent) -> None:
        ...


class NullAuditSink:
    """Used when SOP_AUDIT_URL is not configured; keeps the service bootable offline."""

    def record(self, event: AuditEvent) -> None:
        return None


class InMemoryAuditSink:
    """Test stub: records events so tests can assert on the diff summary."""

    def __init__(self) -> None:
        self.calls: list[AuditEvent] = []

    def record(self, event: AuditEvent) -> None:
        self.calls.append(event)


class AuditDeliveryError(RuntimeError):
    pass


DEFAULT_AUDIT_TIMEOUT_SECONDS = 3.0


def audit_timeout_from_env(default: float = DEFAULT_AUDIT_TIMEOUT_SECONDS) -> float:
    """Read SOP_AUDIT_TIMEOUT_SECONDS; unset/blank/non-numeric/<=0 fall back to default."""
    raw = os.environ.get("SOP_AUDIT_TIMEOUT_SECONDS")
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


class HttpAuditSink:
    """S2-AUDIT integration point, implemented with the standard library only.

    Sends POST <SOP_AUDIT_URL>/events with the event JSON. This is the transport
    layer of the audit outbox (app/audit_outbox.py): it is only called after the
    business transaction committed (best effort, in background or right after
    commit), never inside the request transaction. Failure raises
    AuditDeliveryError, which marks the outbox row for exponential-backoff
    retry instead of aborting the business change. Each call is bounded by
    ``timeout`` seconds (connect+read), configurable via
    SOP_AUDIT_TIMEOUT_SECONDS (default 3.0), so a hung audit service cannot
    block a dispatcher thread indefinitely.
    """

    def __init__(self, base_url: str, timeout: float = DEFAULT_AUDIT_TIMEOUT_SECONDS) -> None:
        self.endpoint = base_url.rstrip("/") + "/events"
        self.timeout = timeout

    def record(self, event: AuditEvent) -> None:
        body = json.dumps(event.as_payload(), ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.endpoint,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                if response.status >= 300:
                    raise AuditDeliveryError(f"audit sink returned HTTP {response.status}")
        except (socket.timeout, TimeoutError) as exc:
            raise AuditDeliveryError(
                f"audit sink timed out after {self.timeout:g}s: {exc}"
            ) from exc
        except OSError as exc:  # URLError/HTTPError/connection errors subclass OSError
            raise AuditDeliveryError(f"audit sink unavailable: {exc}") from exc


def build_audit_sink(url: str | None) -> AuditSink:
    if not url:
        return NullAuditSink()
    return HttpAuditSink(url, timeout=audit_timeout_from_env())


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
