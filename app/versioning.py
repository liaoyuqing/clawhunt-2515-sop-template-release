from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable


def resolve_published_version(versions: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Return the highest-numbered version record from an in-memory list.

    Each record is a plain mapping with ``version_no`` and ``snapshot`` so the
    resolver runs without a database session (offline unit tests) and can also
    be fed rows loaded by the service layer.
    """
    candidates = [
        version
        for version in versions
        if version.get("snapshot") and version.get("version_no") is not None
    ]
    if not candidates:
        raise LookupError("no published version available")
    return max(candidates, key=lambda version: int(version["version_no"]))


def plan_for_snapshot(snapshot: dict[str, Any], started_at: datetime) -> list[dict[str, Any]]:
    """Materialise instance steps from a frozen snapshot.

    ``due_at`` is computed exactly once as ``started_at + sla_minutes``; later
    template edits or publications cannot move an existing instance's deadline.
    """
    plan: list[dict[str, Any]] = []
    for step in snapshot.get("steps", []):
        plan.append(
            {
                "step_key": step["step_key"],
                "step_no": step["step_no"],
                "title": step["title"],
                "instruction": step["instruction"],
                "sla_minutes": step["sla_minutes"],
                "required_role": step.get("required_role"),
                "checklist": list(step.get("checklist") or []),
                "due_at": started_at + timedelta(minutes=step["sla_minutes"]),
            }
        )
    return plan


def build_instance_plan(snapshot: dict[str, Any], started_at: datetime) -> dict[str, Any]:
    """Bind a frozen version snapshot to a concrete start time."""
    return {
        "version_no": snapshot.get("version_no"),
        "steps": plan_for_snapshot(snapshot, started_at),
    }


def frozen_diff(snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Diff summary for an action that freezes the published version.

    Disable adds, removes and modifies nothing: every published step key is
    reported as unchanged. That is a real summary of the frozen state, not an
    empty placeholder, and it is written to the audit sink.
    """
    version_no = (snapshot or {}).get("version_no")
    step_keys = [step["step_key"] for step in (snapshot or {}).get("steps", [])]
    return {
        "from_version_no": version_no,
        "to_version_no": version_no,
        "added": [],
        "removed": [],
        "modified": [],
        "reordered": [],
        "unchanged": step_keys,
    }
