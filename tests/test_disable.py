from __future__ import annotations

from tests.helpers import create_template, get_instance, headers, publish, start_instance, steps


def test_disable_blocks_new_instances_but_running_instance_finishes(client):
    template = create_template(client)
    publish(client, template["id"], notes="v1")
    instance = start_instance(client, template["id"])

    disabled = client.post(f"/api/sop/templates/{template['id']}/disable", headers=headers())
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"
    assert disabled.json()["disabled_at"] is not None

    blocked = client.post(
        "/api/sop/instances", json={"template_id": template["id"]}, headers=headers()
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == {
        "code": "template_disabled",
        "template_id": template["id"],
    }

    # The instance started before disable keeps running and can finish.
    for key in ("check-in", "tour", "patrol"):
        response = client.post(
            f"/api/sop/instances/{instance['id']}/steps/{key}/complete", headers=headers()
        )
        assert response.status_code == 200, response.text
    assert response.json()["status"] == "completed"
    assert get_instance(client, instance["id"])["status"] == "completed"


def test_disable_keeps_published_version_and_second_disable_conflicts(client):
    template = create_template(client)
    publish(client, template["id"], notes="v1")

    first = client.post(f"/api/sop/templates/{template['id']}/disable", headers=headers())
    assert first.status_code == 200
    assert first.json()["published_version_no"] == 1

    detail = client.get(f"/api/sop/templates/{template['id']}", headers=headers()).json()
    assert detail["published_version_no"] == 1
    assert detail["status"] == "disabled"
    assert [step["step_key"] for step in detail["steps"]] == ["check-in", "tour", "patrol"]

    second = client.post(f"/api/sop/templates/{template['id']}/disable", headers=headers())
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "template_already_disabled"
    assert steps()[0]["step_key"] == "check-in"
