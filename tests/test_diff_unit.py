from app.diff import compute_diff


def _snapshot(version_no, steps):
    return {"version_no": version_no, "steps": steps}


def _step(key, no, sla=30, title=None):
    return {
        "step_key": key,
        "step_no": no,
        "title": title or key,
        "instruction": key + " instruction",
        "sla_minutes": sla,
        "required_role": None,
        "checklist": [],
    }


def test_reorder_is_not_reported_as_delete_plus_add():
    previous = _snapshot(1, [_step("a", 1), _step("b", 2)])
    current = _snapshot(2, [_step("a", 2), _step("b", 1)])
    diff = compute_diff(previous, current)

    assert diff["added"] == []
    assert diff["removed"] == []
    assert diff["modified"] == []
    assert diff["reordered"] == [
        {"step_key": "a", "from": 1, "to": 2},
        {"step_key": "b", "from": 2, "to": 1},
    ]
    assert diff["unchanged"] == 0


def test_field_changes_are_reported_per_field():
    previous = _snapshot(1, [_step("a", 1, 30), _step("b", 2, 60)])
    changed = _step("a", 1, 45)
    changed["checklist"] = ["door"]
    current = _snapshot(2, [changed, _step("b", 2, 60)])
    diff = compute_diff(previous, current)

    assert diff["modified"] == [
        {"step_key": "a", "field": "checklist", "from": [], "to": ["door"]},
        {"step_key": "a", "field": "sla_minutes", "from": 30, "to": 45},
    ]
    assert diff["unchanged"] == 1
    assert diff["reordered"] == []
