from __future__ import annotations

from datetime import datetime, timedelta

from tests.helpers import (
    create_template,
    get_instance,
    headers,
    publish,
    replace_draft,
    start_instance,
    step_by_key,
    steps,
)


def test_v1_instance_keeps_old_sla_after_v2_publish(client):
    template = create_template(client)
    publish(client, template["id"], notes="v1: 巡检时限 120 分钟")

    instance_a = start_instance(client, template["id"])
    assert instance_a["template_version_no"] == 1
    patrol_a = step_by_key(instance_a, "patrol")
    assert patrol_a["sla_minutes"] == 120
    assert datetime.fromisoformat(patrol_a["due_at"]) == datetime.fromisoformat(
        instance_a["started_at"]
    ) + timedelta(minutes=120)

    # Draft edit alone must not touch the already-started instance.
    changed = steps()
    changed[2]["sla_minutes"] = 60
    assert replace_draft(client, template["id"], changed).status_code == 200
    assert step_by_key(get_instance(client, instance_a["id"]), "patrol")["sla_minutes"] == 120

    result_v2 = publish(client, template["id"], notes="v2: 巡检时限 120 -> 60")
    assert result_v2["version_no"] == 2

    instance_b = start_instance(client, template["id"])
    assert instance_b["template_version_no"] == 2
    patrol_b = step_by_key(instance_b, "patrol")
    assert patrol_b["sla_minutes"] == 60
    assert datetime.fromisoformat(patrol_b["due_at"]) == datetime.fromisoformat(
        instance_b["started_at"]
    ) + timedelta(minutes=60)

    # v1 instance still sees v1 after v2 was published.
    instance_a_again = get_instance(client, instance_a["id"])
    assert instance_a_again["template_version_no"] == 1
    assert step_by_key(instance_a_again, "patrol")["sla_minutes"] == 120
    assert datetime.fromisoformat(step_by_key(instance_a_again, "patrol")["due_at"]) == datetime.fromisoformat(
        patrol_a["due_at"]
    )

    # And the v1 instance can still be executed to completion.
    for key in ("check-in", "tour", "patrol"):
        response = client.post(
            f"/api/sop/instances/{instance_a['id']}/steps/{key}/complete", headers=headers()
        )
        assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"


def test_published_snapshot_is_isolated_from_later_draft_changes(client):
    template = create_template(client)
    publish(client, template["id"], notes="v1")

    changed = steps()
    changed[0]["title"] = "签到（新）"
    changed[2]["sla_minutes"] = 30
    replace_draft(client, template["id"], changed)
    publish(client, template["id"], notes="v2")

    v1 = client.get(f"/api/sop/templates/{template['id']}/versions/1", headers=headers()).json()
    v2 = client.get(f"/api/sop/templates/{template['id']}/versions/2", headers=headers()).json()
    assert v1["snapshot"]["steps"][0]["title"] == "来宾签到"
    assert v1["snapshot"]["steps"][2]["sla_minutes"] == 120
    assert v2["snapshot"]["steps"][0]["title"] == "签到（新）"
    assert v2["snapshot"]["steps"][2]["sla_minutes"] == 30
    assert v1["release_notes"] == "v1"
