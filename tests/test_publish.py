from __future__ import annotations

import uuid

from tests.helpers import ORG, OTHER_ORG, create_template, headers, publish, replace_draft, steps


def test_publish_creates_version_one_with_full_snapshot(client):
    template = create_template(client)
    result = publish(client, template["id"], notes="初版发布")

    assert result["version_no"] == 1
    assert result["published_by"] == "qa-user"
    assert [item["step_key"] for item in result["diff"]["added"]] == ["check-in", "tour", "patrol"]
    assert result["diff"]["from_version_no"] is None
    assert result["diff"]["unchanged"] == 0

    detail = client.get(f"/api/sop/templates/{template['id']}", headers=headers()).json()
    assert detail["status"] == "published"
    assert detail["published_version_no"] == 1

    version = client.get(f"/api/sop/templates/{template['id']}/versions/1", headers=headers()).json()
    assert version["release_notes"] == "初版发布"
    assert version["snapshot"]["version_no"] == 1
    assert [step["step_key"] for step in version["snapshot"]["steps"]] == [
        "check-in",
        "tour",
        "patrol",
    ]
    assert version["snapshot"]["steps"][2]["sla_minutes"] == 120


def test_blank_release_notes_returns_422_and_creates_no_version(client):
    template = create_template(client)
    response = client.post(
        f"/api/sop/templates/{template['id']}/publish",
        json={"release_notes": "   "},
        headers=headers(),
    )

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "validation_error"
    assert detail["errors"] == [
        {
            "loc": ["body", "release_notes"],
            "msg": "release_notes must not be blank",
            "type": "value_error",
        }
    ]
    after = client.get(f"/api/sop/templates/{template['id']}", headers=headers()).json()
    assert after["published_version_no"] is None
    assert after["status"] == "draft"


def test_missing_release_notes_field_returns_422(client):
    template = create_template(client)
    response = client.post(
        f"/api/sop/templates/{template['id']}/publish", json={}, headers=headers()
    )

    assert response.status_code == 422
    locs = [item["loc"] for item in response.json()["detail"]["errors"]]
    assert ["body", "release_notes"] in locs


def test_publish_without_steps_returns_422(client):
    template = create_template(client, code="tpl-empty", step_list=[])
    response = client.post(
        f"/api/sop/templates/{template['id']}/publish",
        json={"release_notes": "空模板"},
        headers=headers(),
    )

    assert response.status_code == 422
    assert response.json()["detail"]["errors"][0]["msg"] == "at least one step is required"


def test_publish_with_incomplete_step_returns_422_with_step_key(client):
    invalid_steps = steps()
    invalid_steps[1]["title"] = "   "
    template = create_template(client, code="tpl-invalid", step_list=invalid_steps)

    response = client.post(
        f"/api/sop/templates/{template['id']}/publish",
        json={"release_notes": "不完整"},
        headers=headers(),
    )

    assert response.status_code == 422
    locs = [item["loc"] for item in response.json()["detail"]["errors"]]
    assert ["body", "steps", "tour", "title"] in locs
    after = client.get(f"/api/sop/templates/{template['id']}", headers=headers()).json()
    assert after["published_version_no"] is None


def test_publish_twice_increments_version_and_diffs_against_previous(client):
    template = create_template(client)
    publish(client, template["id"], notes="v1")

    changed = steps()
    changed[2]["sla_minutes"] = 90
    assert replace_draft(client, template["id"], changed).status_code == 200

    result = publish(client, template["id"], notes="v2: 巡检时限 120 -> 90")
    assert result["version_no"] == 2
    assert result["diff"]["from_version_no"] == 1
    assert result["diff"]["modified"] == [
        {"step_key": "patrol", "field": "sla_minutes", "from": 120, "to": 90}
    ]
    assert result["diff"]["unchanged"] == 2
    assert result["diff"]["added"] == []


def test_publish_rewrites_draft_snapshot_but_keeps_published_versions(client):
    template = create_template(client)
    publish(client, template["id"], notes="v1")
    changed = steps()
    changed[2]["sla_minutes"] = 45
    replace_draft(client, template["id"], changed)

    version = client.get(f"/api/sop/templates/{template['id']}/versions/1", headers=headers()).json()
    assert version["snapshot"]["steps"][2]["sla_minutes"] == 120
    detail = client.get(f"/api/sop/templates/{template['id']}", headers=headers()).json()
    assert detail["steps"][2]["sla_minutes"] == 45


def test_publish_disabled_template_returns_409_and_enable_restores(client):
    template = create_template(client)
    publish(client, template["id"], notes="v1")
    assert client.post(f"/api/sop/templates/{template['id']}/disable", headers=headers()).status_code == 200

    blocked = client.post(
        f"/api/sop/templates/{template['id']}/publish",
        json={"release_notes": "v2"},
        headers=headers(),
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "template_disabled"

    enabled = client.post(f"/api/sop/templates/{template['id']}/enable", headers=headers())
    assert enabled.status_code == 200
    assert enabled.json()["status"] == "published"

    result = publish(client, template["id"], notes="v2 after enable")
    assert result["version_no"] == 2


def test_publish_from_another_org_returns_404(client):
    # Cross-tenant access is indistinguishable from a missing row on purpose, so
    # the caller cannot probe whether another tenant owns this id.
    template = create_template(client)
    response = client.post(
        f"/api/sop/templates/{template['id']}/publish",
        json={"release_notes": "越权"},
        headers=headers(OTHER_ORG),
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "template_not_found"

    # The template itself is still readable by its owner and untouched.
    detail = client.get(f"/api/sop/templates/{template['id']}", headers=headers()).json()
    assert detail["org_id"] == ORG
    assert detail["published_version_no"] is None


def test_unknown_template_and_version_return_404(client):
    missing = uuid.uuid4()
    response = client.post(
        f"/api/sop/templates/{missing}/publish",
        json={"release_notes": "n/a"},
        headers=headers(),
    )
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "template_not_found"

    template = create_template(client)
    response = client.get(f"/api/sop/templates/{template['id']}/versions/9", headers=headers())
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "version_not_found"