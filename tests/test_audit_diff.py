from __future__ import annotations

from app.audit import AuditEvent
from tests.conftest import outbox_rows
from tests.helpers import create_template, headers, publish, replace_draft, steps


def _payloads(db_engine, template_id, event_type):
    return [
        row["payload"]
        for row in outbox_rows(db_engine, template_id)
        if row["event_type"] == event_type
    ]


def _seed_steps():
    seeded = steps()
    seeded[0]["title"] = "签字确认"
    seeded[0]["step_key"] = "sign"
    seeded[1]["title"] = "填写日报"
    seeded[1]["step_key"] = "report"
    return seeded


def test_audit_event_for_publish_contains_added_removed_modified_diff(client, audit, db_engine):
    seeded = _seed_steps()
    template = create_template(client, step_list=seeded)
    publish(client, template["id"], notes="v1")
    # The event is read back from the outbox row (not from the in-memory stub):
    # the transaction wrote it, then the post-commit delivery handed it to the sink.
    assert len(audit.calls) == 1
    rows = outbox_rows(db_engine, template["id"])
    assert [row["event_type"] for row in rows] == ["sop.template.published"]
    assert rows[0]["delivered_at"] is not None and rows[0]["attempts"] == 1
    first = AuditEvent.from_payload(rows[0]["payload"])
    assert first.event_type == "sop.template.published"
    assert first.entity_id == template["id"]
    assert first.diff["from_version_no"] is None
    assert len(first.diff["added"]) == 3

    next_steps = [dict(step) for step in seeded if step["step_key"] != "sign"]
    for step in next_steps:
        if step["step_key"] == "patrol":
            step["sla_minutes"] = 90
    next_steps.append(
        {
            "step_key": "chk-lock",
            "step_no": 4,
            "title": "复核门锁",
            "instruction": "复核全部门锁状态",
            "sla_minutes": 15,
        }
    )
    assert replace_draft(client, template["id"], next_steps).status_code == 200
    publish(client, template["id"], notes="v2: 增删改各一处")

    assert len(audit.calls) == 2
    published = _payloads(db_engine, template["id"], "sop.template.published")
    assert len(published) == 2
    event = AuditEvent.from_payload(published[1])
    assert event.event_type == "sop.template.published"
    diff = event.diff
    assert diff["from_version_no"] == 1
    assert diff["to_version_no"] == 2
    assert diff["added"] == [{"step_key": "chk-lock", "step_no": 4, "title": "复核门锁"}]
    assert diff["removed"] == [{"step_key": "sign", "step_no": 1, "title": "签字确认"}]
    assert diff["modified"] == [
        {"step_key": "patrol", "field": "sla_minutes", "from": 120, "to": 90}
    ]
    assert diff["unchanged"] == 1
    assert event.context["version_no"] == 2
    assert event.actor == "qa-user"


def test_disable_writes_audit_event_with_frozen_diff(client, audit, db_engine):
    template = create_template(client)
    publish(client, template["id"], notes="v1")
    response = client.post(f"/api/sop/templates/{template['id']}/disable", headers=headers())
    assert response.status_code == 200, response.text

    assert [event.event_type for event in audit.calls if event.event_type == "sop.template.disabled"] == [
        "sop.template.disabled"
    ]
    disabled_events = _payloads(db_engine, template["id"], "sop.template.disabled")
    assert len(disabled_events) == 1
    event = AuditEvent.from_payload(disabled_events[0])
    assert set(event.diff) >= {"added", "removed", "modified", "reordered", "unchanged"}
    assert event.diff == {
        "from_version_no": 1,
        "to_version_no": 1,
        "added": [],
        "removed": [],
        "modified": [],
        "reordered": [],
        "unchanged": ["check-in", "tour", "patrol"],
    }
    payload = AuditEvent.from_payload(disabled_events[0]).as_payload()
    assert payload["diff"]["unchanged"] == ["check-in", "tour", "patrol"]
    assert event.context == {
        "published_version_no": 1,
        "disabled_by": "qa-user",
        "step_count": 3,
    }
    assert event.entity_id == template["id"]
