from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.versioning import build_instance_plan, frozen_diff, resolve_published_version

STARTED_AT = datetime(2026, 12, 11, 2, 0, tzinfo=timezone.utc)


def _snapshot(version_no: int, sla_minutes: int) -> dict:
    return {
        "version_no": version_no,
        "steps": [
            {
                "step_key": "check-in",
                "step_no": 1,
                "title": "来宾签到",
                "instruction": "核对访客信息",
                "sla_minutes": 15,
                "required_role": "front-desk",
                "checklist": ["核对姓名"],
            },
            {
                "step_key": "patrol",
                "step_no": 3,
                "title": "园区巡检",
                "instruction": "沿规定路线巡检",
                "sla_minutes": sla_minutes,
                "required_role": "security",
                "checklist": [],
            },
        ],
    }


def test_frozen_v1_plan_keeps_sla_after_v2_is_published():
    v1 = _snapshot(1, 120)
    v2 = _snapshot(2, 60)

    chosen_v1 = resolve_published_version([{"version_no": 1, "snapshot": v1}])
    plan_a = build_instance_plan(chosen_v1["snapshot"], STARTED_AT)
    patrol_a = next(step for step in plan_a["steps"] if step["step_key"] == "patrol")
    assert plan_a["version_no"] == 1
    assert patrol_a["sla_minutes"] == 120
    assert patrol_a["due_at"] == STARTED_AT + timedelta(minutes=120)

    chosen_v2 = resolve_published_version(
        [{"version_no": 1, "snapshot": v1}, {"version_no": 2, "snapshot": v2}]
    )
    plan_b = build_instance_plan(chosen_v2["snapshot"], STARTED_AT)
    patrol_b = next(step for step in plan_b["steps"] if step["step_key"] == "patrol")
    assert plan_b["version_no"] == 2
    assert patrol_b["sla_minutes"] == 60
    assert patrol_b["due_at"] == STARTED_AT + timedelta(minutes=60)

    # The frozen v1 plan is stable even after v2 exists.
    assert patrol_a["due_at"] == STARTED_AT + timedelta(minutes=120)


def test_resolve_published_version_selects_highest_number():
    v1 = {"version_no": 1, "snapshot": _snapshot(1, 120)}
    v2 = {"version_no": 2, "snapshot": _snapshot(2, 90)}
    v3 = {"version_no": 3, "snapshot": _snapshot(3, 45)}

    assert resolve_published_version([v2, v1, v3])["version_no"] == 3
    with pytest.raises(LookupError):
        resolve_published_version([])


def test_frozen_diff_reports_every_published_step_as_unchanged():
    diff = frozen_diff(_snapshot(1, 120))

    assert diff["from_version_no"] == 1
    assert diff["to_version_no"] == 1
    assert diff["added"] == []
    assert diff["removed"] == []
    assert diff["modified"] == []
    assert diff["unchanged"] == ["check-in", "patrol"]
