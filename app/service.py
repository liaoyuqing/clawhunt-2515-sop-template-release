from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import audit_outbox
from .audit import AuditEvent, AuditSink, utcnow
from .diff import compute_diff
from .errors import Conflict, NotFound, ValidationFailed
from .models import (
    SopInstance,
    SopInstanceStep,
    SopTemplate,
    SopTemplateStep,
    SopTemplateVersion,
)
from .versioning import build_instance_plan, frozen_diff

# The business transaction commits first; only then is the outbox row handed to
# the sink. A failed delivery never fails the request (the row stays queued and
# the background dispatcher retries it with backoff).


def _audit_ref(row, state: str) -> dict[str, str]:
    return {"event_id": str(row.id), "state": audit_outbox.audit_state(state)}


def _deliver_after_commit(session: Session, audit: AuditSink | None, row) -> str:
    # Called only after a successful commit; the row is durable by then.
    # Without a sink (sync worker without app state) delivery is left to the
    # background dispatcher: the event is committed, so nothing is lost.
    if audit is None:
        return "failed"
    return audit_outbox.deliver_after_commit(session.get_bind(), audit, row.id)


SNAPSHOT_FIELDS = (
    "step_key",
    "step_no",
    "title",
    "instruction",
    "sla_minutes",
    "required_role",
    "checklist",
)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _text(value: str | None) -> str:
    return (value or "").strip()


def _draft_step_errors(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Structural checks for a draft: stable keys and usable step numbers only."""
    errors: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for step in steps:
        key = step["step_key"]
        if not key:
            errors.append(
                {"loc": ["body", "steps"], "msg": "step_key must not be blank", "type": "value_error"}
            )
            continue
        if key in seen_keys:
            errors.append(
                {
                    "loc": ["body", "steps", key, "step_key"],
                    "msg": "step_key must be unique within a template",
                    "type": "value_error",
                }
            )
        seen_keys.add(key)
        if step["step_no"] < 1:
            errors.append(
                {
                    "loc": ["body", "steps", key, "step_no"],
                    "msg": "step_no must be >= 1",
                    "type": "value_error",
                }
            )
    return errors


def _publish_step_errors(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Completeness checks enforced when a draft is published."""
    errors = _draft_step_errors(steps)
    for step in steps:
        key = step["step_key"]
        if not key:
            continue
        if not step["title"]:
            errors.append(
                {
                    "loc": ["body", "steps", key, "title"],
                    "msg": "title must not be blank",
                    "type": "value_error",
                }
            )
        if not step["instruction"]:
            errors.append(
                {
                    "loc": ["body", "steps", key, "instruction"],
                    "msg": "instruction must not be blank",
                    "type": "value_error",
                }
            )
        if step["sla_minutes"] < 1:
            errors.append(
                {
                    "loc": ["body", "steps", key, "sla_minutes"],
                    "msg": "sla_minutes must be >= 1",
                    "type": "value_error",
                }
            )
    return errors


def normalize_steps(raw_steps: list[Any]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_steps, start=1):
        data = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw)
        data["step_no"] = data.get("step_no") or index
        data["step_key"] = _text(data.get("step_key"))
        data["title"] = _text(data.get("title"))
        data["instruction"] = _text(data.get("instruction"))
        data["sla_minutes"] = int(data.get("sla_minutes") or 0)
        data["required_role"] = _text(data.get("required_role")) or None
        data["checklist"] = data.get("checklist") or []
        steps.append(data)
    return steps


def _get_template_for_update(
    session: Session, template_id: uuid.UUID, org_id: uuid.UUID, *, share: bool = False
) -> SopTemplate:
    # org_id is part of the WHERE clause, so another tenant's row is indistinguishable
    # from a missing row: both yield 404 without leaking the existence of the row.
    stmt = (
        select(SopTemplate)
        .where(
            SopTemplate.id == template_id,
            SopTemplate.org_id == org_id,
            SopTemplate.deleted_at.is_(None),
        )
        .with_for_update(read=share)
    )
    template = session.execute(stmt).scalar_one_or_none()
    if template is None:
        raise NotFound("template_not_found")
    return template


def _get_template(session: Session, template_id: uuid.UUID, org_id: uuid.UUID) -> SopTemplate:
    template = session.execute(
        select(SopTemplate).where(
            SopTemplate.id == template_id,
            SopTemplate.org_id == org_id,
            SopTemplate.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if template is None:
        raise NotFound("template_not_found")
    return template


def _draft_steps(session: Session, template_id: uuid.UUID) -> list[SopTemplateStep]:
    return list(
        session.execute(
            select(SopTemplateStep)
            .where(
                SopTemplateStep.template_id == template_id,
                SopTemplateStep.deleted_at.is_(None),
            )
            .order_by(SopTemplateStep.step_no, SopTemplateStep.step_key)
        ).scalars()
    )


def step_snapshot(step: SopTemplateStep | dict[str, Any]) -> dict[str, Any]:
    data = step if isinstance(step, dict) else {field: getattr(step, field) for field in SNAPSHOT_FIELDS}
    return {field: data[field] for field in SNAPSHOT_FIELDS}


def template_to_dict(template: SopTemplate, steps: list[SopTemplateStep]) -> dict[str, Any]:
    return {
        "id": str(template.id),
        "org_id": str(template.org_id),
        "site_id": str(template.site_id) if template.site_id else None,
        "code": template.code,
        "name": template.name,
        "status": template.status,
        "published_version_no": template.published_version_no,
        "disabled_at": _iso(template.disabled_at),
        "steps": [step_snapshot(step) for step in steps],
    }


def version_to_dict(version: SopTemplateVersion) -> dict[str, Any]:
    return {
        "template_id": str(version.template_id),
        "version_no": version.version_no,
        "release_notes": version.release_notes,
        "published_at": _iso(version.published_at),
        "published_by": version.published_by,
        "snapshot": version.snapshot,
    }


def instance_to_dict(instance: SopInstance, steps: list[SopInstanceStep]) -> dict[str, Any]:
    return {
        "id": str(instance.id),
        "org_id": str(instance.org_id),
        "template_id": str(instance.template_id),
        "template_version_no": instance.template_version_no,
        "status": instance.status,
        "started_at": _iso(instance.started_at),
        "completed_at": _iso(instance.completed_at),
        "steps": [
            {
                "step_key": step.step_key,
                "step_no": step.step_no,
                "title": step.title,
                "instruction": step.instruction,
                "sla_minutes": step.sla_minutes,
                "required_role": step.required_role,
                "checklist": step.checklist,
                "due_at": _iso(step.due_at),
                "status": step.status,
                "completed_at": _iso(step.completed_at),
                "completed_by": step.completed_by,
            }
            for step in steps
        ],
    }


def create_template(
    session: Session,
    *,
    org_id: uuid.UUID,
    actor: str,
    code: str,
    name: str,
    site_id: uuid.UUID | None,
    raw_steps: list[Any],
) -> dict[str, Any]:
    code = _text(code)
    name = _text(name)
    errors: list[dict[str, Any]] = []
    if not code:
        errors.append({"loc": ["body", "code"], "msg": "code must not be blank", "type": "value_error"})
    if not name:
        errors.append({"loc": ["body", "name"], "msg": "name must not be blank", "type": "value_error"})
    steps = normalize_steps(raw_steps)
    errors.extend(_draft_step_errors(steps))
    if errors:
        raise ValidationFailed(errors)

    duplicate = session.execute(
        select(SopTemplate.id).where(
            SopTemplate.org_id == org_id,
            SopTemplate.code == code,
            SopTemplate.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if duplicate is not None:
        raise Conflict("template_code_exists", code=code)

    now = utcnow()
    template = SopTemplate(
        org_id=org_id,
        site_id=site_id,
        code=code,
        name=name,
        status="draft",
        created_by=actor,
        created_at=now,
        updated_at=now,
    )
    session.add(template)
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise Conflict("template_code_exists", code=code) from exc

    for step in steps:
        session.add(
            SopTemplateStep(
                org_id=org_id,
                site_id=site_id,
                template_id=template.id,
                step_key=step["step_key"],
                step_no=step["step_no"],
                title=step["title"],
                instruction=step["instruction"],
                sla_minutes=step["sla_minutes"],
                required_role=step["required_role"],
                checklist=step["checklist"],
                created_by=actor,
                created_at=now,
                updated_at=now,
            )
        )
    session.commit()
    return template_to_dict(template, _draft_steps(session, template.id))


def replace_draft_steps(
    session: Session,
    *,
    template_id: uuid.UUID,
    org_id: uuid.UUID,
    actor: str,
    raw_steps: list[Any],
) -> dict[str, Any]:
    template = _get_template_for_update(session, template_id, org_id)
    if template.status == "disabled":
        raise Conflict("template_disabled", template_id=str(template.id))

    steps = normalize_steps(raw_steps)
    errors = _draft_step_errors(steps)
    if errors:
        raise ValidationFailed(errors)

    now = utcnow()
    existing = _draft_steps(session, template.id)
    for step in existing:
        step.deleted_at = now
        step.updated_at = now
    session.flush()

    for step in steps:
        session.add(
            SopTemplateStep(
                org_id=template.org_id,
                site_id=template.site_id,
                template_id=template.id,
                step_key=step["step_key"],
                step_no=step["step_no"],
                title=step["title"],
                instruction=step["instruction"],
                sla_minutes=step["sla_minutes"],
                required_role=step["required_role"],
                checklist=step["checklist"],
                created_by=actor,
                created_at=now,
                updated_at=now,
            )
        )
    template.updated_at = now
    session.commit()
    return template_to_dict(template, _draft_steps(session, template.id))


def publish_template(
    session: Session,
    *,
    template_id: uuid.UUID,
    org_id: uuid.UUID,
    actor: str,
    release_notes: str,
    audit: AuditSink | None = None,
) -> dict[str, Any]:
    template = _get_template_for_update(session, template_id, org_id)
    if template.status == "disabled":
        raise Conflict("template_disabled", template_id=str(template.id))

    notes = _text(release_notes)
    if not notes:
        raise ValidationFailed(
            [
                {
                    "loc": ["body", "release_notes"],
                    "msg": "release_notes must not be blank",
                    "type": "value_error",
                }
            ]
        )

    draft_steps = _draft_steps(session, template.id)
    if not draft_steps:
        raise ValidationFailed(
            [
                {
                    "loc": ["body", "steps"],
                    "msg": "at least one step is required",
                    "type": "value_error",
                }
            ]
        )

    step_dicts = [step_snapshot(step) for step in draft_steps]
    errors = _publish_step_errors(step_dicts)
    if errors:
        raise ValidationFailed(errors)

    new_version_no = (template.published_version_no or 0) + 1
    previous: SopTemplateVersion | None = None
    if template.published_version_no:
        previous = session.execute(
            select(SopTemplateVersion).where(
                SopTemplateVersion.template_id == template.id,
                SopTemplateVersion.version_no == template.published_version_no,
            )
        ).scalar_one()

    now = utcnow()
    snapshot = {
        "template_id": str(template.id),
        "code": template.code,
        "name": template.name,
        "version_no": new_version_no,
        "release_notes": notes,
        "steps": step_dicts,
    }
    diff = compute_diff(previous.snapshot if previous else None, snapshot)

    version = SopTemplateVersion(
        org_id=template.org_id,
        site_id=template.site_id,
        template_id=template.id,
        version_no=new_version_no,
        release_notes=notes,
        snapshot=snapshot,
        published_at=now,
        published_by=actor,
        created_by=actor,
        created_at=now,
        updated_at=now,
    )
    session.add(version)
    template.published_version_no = new_version_no
    template.status = "published"
    template.updated_at = now

    # The audit event is written to the outbox on this same transaction, so it is
    # durable exactly when the version is. The audit service is contacted only
    # after commit, and a failure there just leaves the row queued.
    audit_row = audit_outbox.enqueue(
        session,
        AuditEvent(
            event_type="sop.template.published",
            entity_type="sop_template",
            entity_id=str(template.id),
            org_id=str(template.org_id),
            actor=actor,
            occurred_at=now.isoformat(),
            diff=diff,
            context={
                "code": template.code,
                "version_no": new_version_no,
                "release_notes": notes,
                "step_count": len(step_dicts),
            },
        ),
        now=now,
    )
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise Conflict(
            "version_conflict", template_id=str(template_id), version_no=new_version_no
        ) from exc
    delivery = _deliver_after_commit(session, audit, audit_row)

    return {
        "template_id": str(template.id),
        "version_no": version.version_no,
        "release_notes": version.release_notes,
        "published_at": _iso(version.published_at),
        "published_by": version.published_by,
        "diff": diff,
        "audit": _audit_ref(audit_row, delivery),
    }


def disable_template(
    session: Session,
    *,
    template_id: uuid.UUID,
    org_id: uuid.UUID,
    actor: str,
    audit: AuditSink | None = None,
) -> dict[str, Any]:
    template = _get_template_for_update(session, template_id, org_id)
    if template.status == "disabled":
        raise Conflict("template_already_disabled", template_id=str(template.id))

    now = utcnow()
    template.status = "disabled"
    template.disabled_at = now
    template.disabled_by = actor
    template.updated_at = now
    published_version = None
    if template.published_version_no:
        published_version = session.execute(
            select(SopTemplateVersion).where(
                SopTemplateVersion.template_id == template.id,
                SopTemplateVersion.version_no == template.published_version_no,
            )
        ).scalar_one_or_none()
    diff = frozen_diff(published_version.snapshot if published_version else None)
    audit_row = audit_outbox.enqueue(
        session,
        AuditEvent(
            event_type="sop.template.disabled",
            entity_type="sop_template",
            entity_id=str(template.id),
            org_id=str(template.org_id),
            actor=actor,
            occurred_at=now.isoformat(),
            diff=diff,
            context={
                "published_version_no": template.published_version_no,
                "disabled_by": actor,
                "step_count": len(diff["unchanged"]),
            },
        ),
        now=now,
    )
    session.commit()
    delivery = _deliver_after_commit(session, audit, audit_row)
    result = template_to_dict(template, _draft_steps(session, template.id))
    result["audit"] = _audit_ref(audit_row, delivery)
    return result


def enable_template(
    session: Session,
    *,
    template_id: uuid.UUID,
    org_id: uuid.UUID,
    actor: str,
    audit: AuditSink | None = None,
) -> dict[str, Any]:
    template = _get_template_for_update(session, template_id, org_id)
    if template.status != "disabled":
        raise Conflict("template_not_disabled", template_id=str(template.id))

    now = utcnow()
    template.status = "published" if template.published_version_no else "draft"
    template.disabled_at = None
    template.disabled_by = None
    template.updated_at = now
    audit_row = audit_outbox.enqueue(
        session,
        AuditEvent(
            event_type="sop.template.enabled",
            entity_type="sop_template",
            entity_id=str(template.id),
            org_id=str(template.org_id),
            actor=actor,
            occurred_at=now.isoformat(),
            diff=None,
            context={"published_version_no": template.published_version_no},
        ),
        now=now,
    )
    session.commit()
    delivery = _deliver_after_commit(session, audit, audit_row)
    result = template_to_dict(template, _draft_steps(session, template.id))
    result["audit"] = _audit_ref(audit_row, delivery)
    return result


def get_template_view(
    session: Session, *, template_id: uuid.UUID, org_id: uuid.UUID
) -> dict[str, Any]:
    template = _get_template(session, template_id, org_id)
    return template_to_dict(template, _draft_steps(session, template.id))


def get_version_view(
    session: Session, *, template_id: uuid.UUID, org_id: uuid.UUID, version_no: int
) -> dict[str, Any]:
    template = _get_template(session, template_id, org_id)
    version = session.execute(
        select(SopTemplateVersion).where(
            SopTemplateVersion.template_id == template.id,
            SopTemplateVersion.version_no == version_no,
        )
    ).scalar_one_or_none()
    if version is None:
        raise NotFound("version_not_found", template_id=str(template.id), version_no=version_no)
    return version_to_dict(version)


def start_instance(
    session: Session,
    *,
    template_id: uuid.UUID,
    org_id: uuid.UUID,
    actor: str,
) -> dict[str, Any]:
    template = _get_template_for_update(session, template_id, org_id, share=True)
    if template.status == "disabled":
        raise Conflict("template_disabled", template_id=str(template.id))
    if not template.published_version_no:
        raise Conflict("template_not_published", template_id=str(template.id))

    version = session.execute(
        select(SopTemplateVersion).where(
            SopTemplateVersion.template_id == template.id,
            SopTemplateVersion.version_no == template.published_version_no,
        )
    ).scalar_one()

    now = utcnow()
    instance = SopInstance(
        org_id=template.org_id,
        site_id=template.site_id,
        template_id=template.id,
        template_version_no=version.version_no,
        snapshot=version.snapshot,
        status="running",
        started_at=now,
        created_by=actor,
        created_at=now,
        updated_at=now,
    )
    session.add(instance)
    session.flush()

    steps: list[SopInstanceStep] = []
    plan = build_instance_plan(version.snapshot, now)
    for step in plan["steps"]:
        instance_step = SopInstanceStep(
            org_id=template.org_id,
            site_id=template.site_id,
            instance_id=instance.id,
            step_key=step["step_key"],
            step_no=step["step_no"],
            title=step["title"],
            instruction=step["instruction"],
            sla_minutes=step["sla_minutes"],
            required_role=step["required_role"],
            checklist=step["checklist"],
            due_at=step["due_at"],
            status="pending",
            created_by=actor,
            created_at=now,
            updated_at=now,
        )
        session.add(instance_step)
        steps.append(instance_step)
    session.commit()
    return instance_to_dict(instance, sorted(steps, key=lambda item: (item.step_no, item.step_key)))


def _instance_steps(session: Session, instance_id: uuid.UUID) -> list[SopInstanceStep]:
    return list(
        session.execute(
            select(SopInstanceStep)
            .where(SopInstanceStep.instance_id == instance_id)
            .order_by(SopInstanceStep.step_no, SopInstanceStep.step_key)
        ).scalars()
    )


def get_instance_view(
    session: Session, *, instance_id: uuid.UUID, org_id: uuid.UUID
) -> dict[str, Any]:
    instance = session.execute(
        select(SopInstance).where(
            SopInstance.id == instance_id, SopInstance.org_id == org_id
        )
    ).scalar_one_or_none()
    if instance is None:
        raise NotFound("instance_not_found")
    return instance_to_dict(instance, _instance_steps(session, instance.id))


def complete_step(
    session: Session,
    *,
    instance_id: uuid.UUID,
    step_key: str,
    org_id: uuid.UUID,
    actor: str,
) -> dict[str, Any]:
    instance = session.execute(
        select(SopInstance)
        .where(SopInstance.id == instance_id, SopInstance.org_id == org_id)
        .with_for_update()
    ).scalar_one_or_none()
    if instance is None:
        raise NotFound("instance_not_found")
    if instance.status != "running":
        raise Conflict("instance_not_running", instance_id=str(instance.id), status=instance.status)

    step = session.execute(
        select(SopInstanceStep).where(
            SopInstanceStep.instance_id == instance.id,
            SopInstanceStep.step_key == step_key,
        )
    ).scalar_one_or_none()
    if step is None:
        raise NotFound("step_not_found", instance_id=str(instance.id), step_key=step_key)
    if step.status == "completed":
        raise Conflict("step_already_completed", step_key=step_key)

    now = utcnow()
    step.status = "completed"
    step.completed_at = now
    step.completed_by = actor
    step.updated_at = now
    session.flush()

    remaining = session.execute(
        select(func.count())
        .select_from(SopInstanceStep)
        .where(
            SopInstanceStep.instance_id == instance.id,
            SopInstanceStep.status != "completed",
        )
    ).scalar_one()
    if remaining == 0:
        instance.status = "completed"
        instance.completed_at = now
        instance.updated_at = now
    session.commit()
    return instance_to_dict(instance, _instance_steps(session, instance.id))