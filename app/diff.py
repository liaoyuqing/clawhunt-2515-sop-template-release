from __future__ import annotations

from typing import Any

COMPARED_FIELDS = ("title", "instruction", "sla_minutes", "required_role", "checklist")


def _steps_by_key(snapshot: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not snapshot:
        return {}
    return {step["step_key"]: step for step in snapshot.get("steps", [])}


def compute_diff(previous: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    """Compare two template snapshots by stable step_key (not by step_no, so that
    reordering steps is reported as a reorder instead of a delete plus an add)."""
    prev = _steps_by_key(previous)
    curr = _steps_by_key(current)

    added = [
        {"step_key": key, "step_no": curr[key]["step_no"], "title": curr[key]["title"]}
        for key in curr
        if key not in prev
    ]
    removed = [
        {"step_key": key, "step_no": prev[key]["step_no"], "title": prev[key]["title"]}
        for key in prev
        if key not in curr
    ]
    modified: list[dict[str, Any]] = []
    reordered: list[dict[str, Any]] = []
    unchanged = 0
    for key in curr:
        if key not in prev:
            continue
        step_changes = 0
        for field in COMPARED_FIELDS:
            if prev[key].get(field) != curr[key].get(field):
                modified.append(
                    {
                        "step_key": key,
                        "field": field,
                        "from": prev[key].get(field),
                        "to": curr[key].get(field),
                    }
                )
                step_changes += 1
        if prev[key]["step_no"] != curr[key]["step_no"]:
            reordered.append(
                {"step_key": key, "from": prev[key]["step_no"], "to": curr[key]["step_no"]}
            )
            step_changes += 1
        if step_changes == 0:
            unchanged += 1

    added.sort(key=lambda item: (item["step_no"], item["step_key"]))
    removed.sort(key=lambda item: (item["step_no"], item["step_key"]))
    reordered.sort(key=lambda item: item["step_key"])
    modified.sort(key=lambda item: (item["step_key"], item["field"]))

    return {
        "from_version_no": (previous or {}).get("version_no"),
        "to_version_no": current.get("version_no"),
        "added": added,
        "removed": removed,
        "modified": modified,
        "reordered": reordered,
        "unchanged": unchanged,
    }
