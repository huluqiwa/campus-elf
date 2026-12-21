"""M5-APV-05 审批抄送、按类型超时阈值与步骤提醒/升级时间戳。

- 新建 `approval_cc_recipients`（租户级：FORCE RLS + 租户策略 + GRANT SELECT, INSERT, DELETE）；
- `approval_types` 增加 `remind_after_hours`（默认 24）、`escalate_after_hours`（默认 48）与 1..720/顺序 CHECK；
- `approval_steps` 增加 `reminded_at`/`escalated_at` 与 `escalated_at IS NULL OR reminded_at IS NOT NULL` CHECK；
- 权限目录新增 `school.approval.config`，并给存量仍有权限记录的校方超管补授一次（不复活已清空角色）。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

from app.rbac import sync_rbac_definitions_sync

revision: str = "d5f1a3c7e9b2"
down_revision: str | None = "c4e6a8b0d2f1"
branch_labels: str | None = None
depends_on: str | None = None

_TENANT_EXPR = (
    "tenant_id = case when pg_input_is_valid("
    "current_setting('app.tenant_id', true), 'uuid') "
    "then current_setting('app.tenant_id', true)::uuid else null end"
)
_CONFIG_PERMISSION = "school.approval.config"


def upgrade() -> None:
    op.create_table(
        "approval_cc_recipients",
        sa.Column("request_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("added_by", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("id", pg.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_approval_cc_recipients"),
        sa.UniqueConstraint("id", "tenant_id", name="uq_approval_cc_recipients_id_tenant_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "request_id",
            "user_id",
            name="uq_approval_cc_recipients_tenant_request_user",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_approval_cc_recipients_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id", "tenant_id"],
            ["approval_requests.id", "approval_requests.tenant_id"],
            name="fk_approval_cc_recipients_request_id_approval_requests",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["user_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_approval_cc_recipients_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["added_by", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_approval_cc_recipients_added_by_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_approval_cc_recipients_tenant_id",
        "approval_cc_recipients",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        "ix_approval_cc_recipients_tenant_request",
        "approval_cc_recipients",
        ["tenant_id", "request_id"],
        unique=False,
    )
    op.create_index(
        "ix_approval_cc_recipients_tenant_user",
        "approval_cc_recipients",
        ["tenant_id", "user_id", "created_at"],
        unique=False,
    )
    op.execute("ALTER TABLE approval_cc_recipients ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE approval_cc_recipients FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY approval_cc_recipients_tenant_isolation ON approval_cc_recipients "
        f"TO campus_elf_tenant USING ({_TENANT_EXPR}) WITH CHECK ({_TENANT_EXPR})"
    )
    op.execute("GRANT SELECT, INSERT, DELETE ON approval_cc_recipients TO campus_elf_tenant")

    op.add_column(
        "approval_types",
        sa.Column(
            "remind_after_hours", sa.Integer(), nullable=False, server_default=sa.text("24")
        ),
    )
    op.add_column(
        "approval_types",
        sa.Column(
            "escalate_after_hours", sa.Integer(), nullable=False, server_default=sa.text("48")
        ),
    )
    op.create_check_constraint(
        op.f("ck_approval_types_remind_hours_range"),
        "approval_types",
        "remind_after_hours BETWEEN 1 AND 720",
    )
    op.create_check_constraint(
        op.f("ck_approval_types_escalate_hours_range"),
        "approval_types",
        "escalate_after_hours BETWEEN 1 AND 720",
    )
    op.create_check_constraint(
        op.f("ck_approval_types_timeout_hours_ordered"),
        "approval_types",
        "escalate_after_hours > remind_after_hours",
    )

    op.add_column(
        "approval_steps",
        sa.Column("reminded_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "approval_steps",
        sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_approval_steps_timeout_markers_ordered"),
        "approval_steps",
        "escalated_at IS NULL OR reminded_at IS NOT NULL",
    )

    sync_rbac_definitions_sync(op.get_bind())
    op.execute(
        "insert into public.role_permissions (tenant_id, role_id, permission_id) "
        "select r.tenant_id, r.id, p.id from public.roles r "
        f"join public.permissions p on p.code = '{_CONFIG_PERMISSION}' "
        "where r.is_system is true and r.code = 'school_super_admin' "
        "and exists (select 1 from public.role_permissions existing "
        "where existing.tenant_id = r.tenant_id and existing.role_id = r.id) "
        "on conflict do nothing"
    )


def downgrade() -> None:
    op.execute(
        "delete from public.role_permissions rp using public.roles r, public.permissions p "
        "where rp.role_id = r.id and rp.permission_id = p.id "
        f"and p.code = '{_CONFIG_PERMISSION}'"
    )
    op.execute(f"delete from public.permissions where code = '{_CONFIG_PERMISSION}'")

    op.drop_constraint(
        op.f("ck_approval_steps_timeout_markers_ordered"),
        "approval_steps",
        type_="check",
    )
    op.drop_column("approval_steps", "escalated_at")
    op.drop_column("approval_steps", "reminded_at")

    op.drop_constraint(
        op.f("ck_approval_types_timeout_hours_ordered"), "approval_types", type_="check"
    )
    op.drop_constraint(
        op.f("ck_approval_types_escalate_hours_range"), "approval_types", type_="check"
    )
    op.drop_constraint(
        op.f("ck_approval_types_remind_hours_range"), "approval_types", type_="check"
    )
    op.drop_column("approval_types", "escalate_after_hours")
    op.drop_column("approval_types", "remind_after_hours")

    op.drop_index(
        "ix_approval_cc_recipients_tenant_user", table_name="approval_cc_recipients"
    )
    op.drop_index(
        "ix_approval_cc_recipients_tenant_request", table_name="approval_cc_recipients"
    )
    op.drop_index(
        "ix_approval_cc_recipients_tenant_id", table_name="approval_cc_recipients"
    )
    op.drop_table("approval_cc_recipients")