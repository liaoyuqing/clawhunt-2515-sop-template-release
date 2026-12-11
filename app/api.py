from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import service as svc
from .audit import AuditSink

router = APIRouter(prefix="/api/sop", tags=["sop"])


def get_session(request: Request):
    with request.app.state.session_factory() as session:
        yield session


def get_org_id(request: Request) -> uuid.UUID:
    """Resolve the tenant id from the X-Org-Id header.

    The header is injected by the platform gateway from the login session. This
    service only verifies its shape: exactly one value, a strict canonical UUID
    (lower-case hex, no urn:uuid: prefix, no braces, no upper case). Anything else
    is rejected with 422 before any query runs, so a malformed or ambiguous tenant
    id can never reach the org-scoped SQL.
    """
    values = request.headers.getlist("X-Org-Id")
    raw = values[0].strip() if values else None
    if not raw:
        raise RequestValidationError(
            [
                {
                    "type": "missing",
                    "loc": ["header", "X-Org-Id"],
                    "msg": "X-Org-Id header is required",
                }
            ]
        )
    if len(values) > 1:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ["header", "X-Org-Id"],
                    "msg": "X-Org-Id must be sent exactly once",
                }
            ]
        )
    try:
        org_id = uuid.UUID(raw)
    except (ValueError, AttributeError, TypeError):
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ["header", "X-Org-Id"],
                    "msg": "X-Org-Id must be a UUID",
                }
            ]
        )
    if str(org_id) != raw:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ["header", "X-Org-Id"],
                    "msg": "X-Org-Id must be canonical lower-case hex without braces or prefixes",
                    "code": "org_id_not_canonical",
                }
            ]
        )
    return org_id


def get_actor(x_user_id: Annotated[str | None, Header(alias="X-User-Id")] = None) -> str:
    return (x_user_id or "system").strip() or "system"


def get_audit_sink(request: Request) -> AuditSink | None:
    # Delivery only: the outbox row is already committed, so this sink is the
    # best-effort first attempt. A None sink leaves it to the dispatcher.
    return getattr(request.app.state, "audit_sink", None)


def get_site_id(x_site_id: Annotated[uuid.UUID | None, Header(alias="X-Site-Id")] = None) -> uuid.UUID | None:
    return x_site_id


SessionDep = Annotated[Session, Depends(get_session)]
AuditDep = Annotated[AuditSink | None, Depends(get_audit_sink)]
OrgDep = Annotated[uuid.UUID, Depends(get_org_id)]
ActorDep = Annotated[str, Depends(get_actor)]
SiteDep = Annotated[uuid.UUID | None, Depends(get_site_id)]


class StepIn(BaseModel):
    # Draft editing is deliberately permissive: completeness is enforced on publish,
    # so a draft may temporarily miss a title, instruction or SLA.
    step_key: str = Field(max_length=64)
    step_no: int | None = None
    title: str = ""
    instruction: str = ""
    sla_minutes: int = 0
    required_role: str | None = Field(default=None, max_length=64)
    checklist: list[Any] = Field(default_factory=list)


class TemplateCreate(BaseModel):
    code: str
    name: str
    steps: list[StepIn] = Field(default_factory=list)


class DraftReplace(BaseModel):
    steps: list[StepIn]


class PublishRequest(BaseModel):
    release_notes: str


class InstanceCreate(BaseModel):
    template_id: uuid.UUID


@router.post("/templates", status_code=201)
def create_template(
    payload: TemplateCreate,
    session: SessionDep,
    org_id: OrgDep,
    actor: ActorDep,
    site_id: SiteDep,
) -> dict[str, Any]:
    return svc.create_template(
        session,
        org_id=org_id,
        actor=actor,
        code=payload.code,
        name=payload.name,
        site_id=site_id,
        raw_steps=payload.steps,
    )


@router.get("/templates/{template_id}")
def get_template(template_id: uuid.UUID, session: SessionDep, org_id: OrgDep) -> dict[str, Any]:
    return svc.get_template_view(session, template_id=template_id, org_id=org_id)


@router.put("/templates/{template_id}/draft")
def replace_draft(
    template_id: uuid.UUID,
    payload: DraftReplace,
    session: SessionDep,
    org_id: OrgDep,
    actor: ActorDep,
) -> dict[str, Any]:
    return svc.replace_draft_steps(
        session, template_id=template_id, org_id=org_id, actor=actor, raw_steps=payload.steps
    )


@router.post("/templates/{template_id}/publish")
def publish_template(
    template_id: uuid.UUID,
    payload: PublishRequest,
    session: SessionDep,
    org_id: OrgDep,
    actor: ActorDep,
    audit: AuditDep = None,
) -> dict[str, Any]:
    return svc.publish_template(
        session,
        template_id=template_id,
        org_id=org_id,
        actor=actor,
        release_notes=payload.release_notes,
        audit=audit,
    )


@router.post("/templates/{template_id}/disable")
def disable_template(
    template_id: uuid.UUID,
    session: SessionDep,
    org_id: OrgDep,
    actor: ActorDep,
    audit: AuditDep = None,
) -> dict[str, Any]:
    return svc.disable_template(
        session, template_id=template_id, org_id=org_id, actor=actor, audit=audit
    )


@router.post("/templates/{template_id}/enable")
def enable_template(
    template_id: uuid.UUID,
    session: SessionDep,
    org_id: OrgDep,
    actor: ActorDep,
    audit: AuditDep = None,
) -> dict[str, Any]:
    return svc.enable_template(
        session, template_id=template_id, org_id=org_id, actor=actor, audit=audit
    )


@router.get("/templates/{template_id}/versions/{version_no}")
def get_version(
    template_id: uuid.UUID, version_no: int, session: SessionDep, org_id: OrgDep
) -> dict[str, Any]:
    return svc.get_version_view(
        session, template_id=template_id, org_id=org_id, version_no=version_no
    )


@router.post("/instances", status_code=201)
def start_instance(
    payload: InstanceCreate, session: SessionDep, org_id: OrgDep, actor: ActorDep
) -> dict[str, Any]:
    return svc.start_instance(
        session, template_id=payload.template_id, org_id=org_id, actor=actor
    )


@router.get("/instances/{instance_id}")
def get_instance(instance_id: uuid.UUID, session: SessionDep, org_id: OrgDep) -> dict[str, Any]:
    return svc.get_instance_view(session, instance_id=instance_id, org_id=org_id)


@router.post("/instances/{instance_id}/steps/{step_key}/complete")
def complete_step(
    instance_id: uuid.UUID,
    step_key: str,
    session: SessionDep,
    org_id: OrgDep,
    actor: ActorDep,
) -> dict[str, Any]:
    return svc.complete_step(
        session, instance_id=instance_id, step_key=step_key, org_id=org_id, actor=actor
    )