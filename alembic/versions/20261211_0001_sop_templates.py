"""sop template release tables

Revision ID: 20261211_0001
Revises:
Create Date: 2026-12-11
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261211_0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "sop_templates",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("published_version_no", sa.Integer(), nullable=True),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("disabled_by", sa.String(length=128), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("status IN ('draft', 'published', 'disabled')", name="ck_sop_templates_status"),
        sa.PrimaryKeyConstraint("id", name="pk_sop_templates"),
    )
    op.create_index("ix_sop_templates_org_id", "sop_templates", ["org_id"])
    op.create_index(
        "uq_sop_templates_org_code",
        "sop_templates",
        ["org_id", "code"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.create_table(
        "sop_template_steps",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("template_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("step_key", sa.String(length=64), nullable=False),
        sa.Column("step_no", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("instruction", sa.Text(), nullable=False),
        sa.Column("sla_minutes", sa.Integer(), nullable=False),
        sa.Column("required_role", sa.String(length=64), nullable=True),
        sa.Column("checklist", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
        *_timestamps(),
        sa.CheckConstraint("sla_minutes > 0", name="ck_sop_template_steps_sla"),
        sa.ForeignKeyConstraint(["template_id"], ["sop_templates.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_sop_template_steps"),
    )
    op.create_index("ix_sop_template_steps_template", "sop_template_steps", ["template_id", "step_no"])
    op.create_index(
        "uq_sop_template_steps_key",
        "sop_template_steps",
        ["template_id", "step_key"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )

    op.create_table(
        "sop_template_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("template_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("release_notes", sa.Text(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_by", sa.String(length=128), nullable=True),
        *_timestamps(),
        sa.ForeignKeyConstraint(["template_id"], ["sop_templates.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_sop_template_versions"),
        sa.UniqueConstraint("template_id", "version_no", name="uq_sop_template_versions_no"),
    )
    op.create_index(
        "ix_sop_template_versions_template", "sop_template_versions", ["template_id", "version_no"]
    )

    op.create_table(
        "sop_instances",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("template_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("template_version_no", sa.Integer(), nullable=False),
        sa.Column("snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("status IN ('running', 'completed', 'aborted')", name="ck_sop_instances_status"),
        sa.ForeignKeyConstraint(["template_id"], ["sop_templates.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id", name="pk_sop_instances"),
    )
    op.create_index("ix_sop_instances_template", "sop_instances", ["template_id", "status"])

    op.create_table(
        "sop_instance_steps",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("org_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("site_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("instance_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("step_key", sa.String(length=64), nullable=False),
        sa.Column("step_no", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("instruction", sa.Text(), nullable=False),
        sa.Column("sla_minutes", sa.Integer(), nullable=False),
        sa.Column("required_role", sa.String(length=64), nullable=True),
        sa.Column("checklist", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_by", sa.String(length=128), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("status IN ('pending', 'completed', 'skipped')", name="ck_sop_instance_steps_status"),
        sa.ForeignKeyConstraint(["instance_id"], ["sop_instances.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id", name="pk_sop_instance_steps"),
        sa.UniqueConstraint("instance_id", "step_key", name="uq_sop_instance_steps_key"),
    )
    op.create_index("ix_sop_instance_steps_instance", "sop_instance_steps", ["instance_id", "step_no"])


def downgrade() -> None:
    op.drop_table("sop_instance_steps")
    op.drop_table("sop_instances")
    op.drop_table("sop_template_versions")
    op.drop_table("sop_template_steps")
    op.drop_table("sop_templates")
