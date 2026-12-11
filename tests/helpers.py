from __future__ import annotations

from typing import Any

ORG = "11111111-1111-4111-8111-111111111111"
OTHER_ORG = "22222222-2222-4222-8222-222222222222"

STEPS: list[dict[str, Any]] = [
    {
        "step_key": "check-in",
        "step_no": 1,
        "title": "来宾签到",
        "instruction": "核对邀请信息并完成登记",
        "sla_minutes": 30,
        "required_role": "receptionist",
        "checklist": ["核对姓名", "发放访客卡"],
    },
    {
        "step_key": "tour",
        "step_no": 2,
        "title": "场地参观",
        "instruction": "按动线介绍共享空间与配套服务",
        "sla_minutes": 60,
        "required_role": "host",
        "checklist": [],
    },
    {
        "step_key": "patrol",
        "step_no": 3,
        "title": "巡检",
        "instruction": "按清单完成场地巡检",
        "sla_minutes": 120,
        "required_role": "duty-manager",
        "checklist": ["门锁", "灯光", "空调"],
    },
]


def headers(org: str = ORG, actor: str = "qa-user") -> dict[str, str]:
    return {"X-Org-Id": org, "X-User-Id": actor}


def steps() -> list[dict[str, Any]]:
    return [dict(step) for step in STEPS]


def create_template(
    client,
    *,
    code: str = "tpl-demo",
    name: str = "来宾接待 SOP",
    step_list: list[dict[str, Any]] | None = None,
    org: str = ORG,
) -> dict[str, Any]:
    response = client.post(
        "/api/sop/templates",
        json={"code": code, "name": name, "steps": steps() if step_list is None else step_list},
        headers=headers(org),
    )
    assert response.status_code == 201, response.text
    return response.json()


def publish(client, template_id: str, notes: str = "首次发布", org: str = ORG) -> dict[str, Any]:
    response = client.post(
        f"/api/sop/templates/{template_id}/publish",
        json={"release_notes": notes},
        headers=headers(org),
    )
    assert response.status_code == 200, response.text
    return response.json()


def replace_draft(client, template_id: str, step_list: list[dict[str, Any]], org: str = ORG):
    response = client.put(
        f"/api/sop/templates/{template_id}/draft",
        json={"steps": step_list},
        headers=headers(org),
    )
    return response


def start_instance(client, template_id: str, org: str = ORG) -> dict[str, Any]:
    response = client.post(
        "/api/sop/instances",
        json={"template_id": template_id},
        headers=headers(org),
    )
    assert response.status_code == 201, response.text
    return response.json()


def get_instance(client, instance_id: str, org: str = ORG) -> dict[str, Any]:
    response = client.get(f"/api/sop/instances/{instance_id}", headers=headers(org))
    assert response.status_code == 200, response.text
    return response.json()


def step_by_key(instance: dict[str, Any], key: str) -> dict[str, Any]:
    return next(step for step in instance["steps"] if step["step_key"] == key)
