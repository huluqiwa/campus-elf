"""M5 LEAVE-01/02 + APV-03：请假表与审批引擎请假扩展。

`docs/design-briefs/M5-LEAVE-01-02.md`（已确认 D1-A..D6-A；design §4.5/§5.10）：

- 新建 `leave_requests` / `leave_status_history`（租户级：FORCE RLS + 租户策略 + GRANT）；
- `approval_requests` 新增可空 `leave_request_id`（复合 FK + PENDING 部分唯一索引，
  并与 `document_version_id` 互斥）；`approval_steps` 新增可空 `approver_id`
  （LEAVE 目标审批人，KB 遗留 NULL）；`approval_actions` 新增可空 `idempotency_key`
  （同租户同操作者唯一，用于审批动作幂等重放）；
- downgrade：按依赖逆序删除新增列/索引/约束与两张新表；库中若已有 LEAVE 数据，
  需先归档删除（回滚前清空 leave_requests）。

**数据前提**：无（新表 + 可空列，不影响既有 KB 审批行）。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "b9c2d4e6f8a1"
down_revision: str | None = "a7b8c9d0e1f2"
branch_labels: str | None = None
depends_on: str | None = None

_TENANT_EXPR = (
    "tenant_id = case when pg_input_is_valid("
    "current_setting('app.tenant_id', true), 'uuid') "
    "then current_setting('app.tenant_id', true)::uuid else null end"
)

_LEAVE_STATUS_SQL = "status IN ('DRAFT', 'PENDING', 'APPROVED', 'REJECTED', 'WITHDRAWN')"
_HISTORY_FROM_SQL = (
    "from_status IS NULL OR from_status IN ('DRAFT', 'PENDING', 'APPROVED', 'REJECTED', 'WITHDRAWN')"
)
_HISTORY_TO_SQL = "to_status IN ('DRAFT', 'PENDING', 'APPROVED', 'REJECTED', 'WITHDRAWN')"


def _rls_and_grant(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant_isolation ON {table} TO campus_elf_tenant "
        f"USING ({_TENANT_EXPR}) WITH CHECK ({_TENANT_EXPR})"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO campus_elf_tenant")


def upgrade() -> None:
    op.create_table(
        "leave_requests",
        sa.Column("student_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("approver_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("student_name", sa.String(length=64), nullable=True),
        sa.Column("student_no", sa.String(length=32), nullable=True),
        sa.Column("class_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("class_name", sa.String(length=64), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("days", sa.Integer(), nullable=True),
        sa.Column("start_date", sa.Date(), nullable=True),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="DRAFT", nullable=False),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("create_idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("create_request_hash", sa.String(length=64), nullable=True),
        sa.Column("submit_idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(_LEAVE_STATUS_SQL, name="ck_leave_requests_status_valid"),
        sa.CheckConstraint("days IS NULL OR days >= 1", name="ck_leave_requests_days_positive"),
        sa.CheckConstraint("days IS NULL OR days <= 366", name="ck_leave_requests_days_max"),
        sa.CheckConstraint(
            "start_date IS NULL OR end_date IS NULL OR end_date >= start_date",
            name="ck_leave_requests_date_range_valid",
        ),
        sa.CheckConstraint(
            "reason IS NULL OR char_length(reason) <= 1000",
            name="ck_leave_requests_reason_length",
        ),
        sa.CheckConstraint(
            "approver_id IS NULL OR approver_id <> student_id",
            name="ck_leave_requests_approver_not_student",
        ),
        sa.CheckConstraint(
            "("
            "(status = 'DRAFT' AND submitted_at IS NULL AND decided_at IS NULL)"
            " OR (status = 'PENDING' AND submitted_at IS NOT NULL AND decided_at IS NULL)"
            " OR (status IN ('APPROVED', 'REJECTED', 'WITHDRAWN')"
            "     AND submitted_at IS NOT NULL AND decided_at IS NOT NULL)"
            ")",
            name="ck_leave_requests_status_timestamps_consistent",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_leave_requests")),
        sa.UniqueConstraint("id", "tenant_id", name="uq_leave_requests_id_tenant_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_leave_requests_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["student_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_leave_requests_student_id_users",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["approver_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_leave_requests_approver_id_users",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["class_id", "tenant_id"],
            ["classes.id", "classes.tenant_id"],
            name="fk_leave_requests_class_id_classes",
            ondelete="SET NULL",
        ),
    )
    op.create_index("ix_leave_requests_tenant_id", "leave_requests", ["tenant_id"])
    op.create_index(
        "uq_leave_requests_tenant_student_create_key",
        "leave_requests",
        ["tenant_id", "student_id", "create_idempotency_key"],
        unique=True,
        postgresql_where=sa.text("create_idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_leave_requests_tenant_student_submit_key",
        "leave_requests",
        ["tenant_id", "student_id", "submit_idempotency_key"],
        unique=True,
        postgresql_where=sa.text("submit_idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_leave_requests_tenant_student_created",
        "leave_requests",
        ["tenant_id", "student_id", "created_at"],
    )
    op.create_index(
        "ix_leave_requests_tenant_approver_status",
        "leave_requests",
        ["tenant_id", "approver_id", "status"],
    )
    op.create_index(
        "ix_leave_requests_tenant_status_created",
        "leave_requests",
        ["tenant_id", "status", "created_at"],
    )

    op.create_table(
        "leave_status_history",
        sa.Column("leave_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("from_status", sa.String(length=16), nullable=True),
        sa.Column("to_status", sa.String(length=16), nullable=False),
        sa.Column("actor_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            _HISTORY_FROM_SQL, name="ck_leave_status_history_from_status_valid"
        ),
        sa.CheckConstraint(_HISTORY_TO_SQL, name="ck_leave_status_history_to_status_valid"),
        sa.CheckConstraint(
            "from_status IS NULL OR from_status <> to_status",
            name="ck_leave_status_history_status_changed",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_leave_status_history")),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_leave_status_history_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["leave_id", "tenant_id"],
            ["leave_requests.id", "leave_requests.tenant_id"],
            name="fk_leave_status_history_leave_id_leave_requests",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_leave_status_history_actor_id_users",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_leave_status_history_tenant_id", "leave_status_history", ["tenant_id"])
    op.create_index(
        "ix_leave_status_history_tenant_leave_created",
        "leave_status_history",
        ["tenant_id", "leave_id", "created_at"],
    )

    op.add_column(
        "approval_requests",
        sa.Column("leave_request_id", pg.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_approval_requests_leave_request_id_leave_requests",
        "approval_requests",
        "leave_requests",
        ["leave_request_id", "tenant_id"],
        ["id", "tenant_id"],
        ondelete="CASCADE",
    )
    op.create_check_constraint(
        "ck_approval_requests_subject_exclusive",
        "approval_requests",
        "NOT (document_version_id IS NOT NULL AND leave_request_id IS NOT NULL)",
    )
    op.create_index(
        "uq_approval_requests_tenant_leave_pending",
        "approval_requests",
        ["tenant_id", "leave_request_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )

    op.add_column(
        "approval_steps",
        sa.Column("approver_id", pg.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_approval_steps_approver_id_users",
        "approval_steps",
        "users",
        ["approver_id", "tenant_id"],
        ["id", "tenant_id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_approval_steps_tenant_approver_status",
        "approval_steps",
        ["tenant_id", "approver_id", "status"],
    )

    op.add_column(
        "approval_actions",
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
    )
    op.create_index(
        "uq_approval_actions_tenant_actor_idempotency",
        "approval_actions",
        ["tenant_id", "actor_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )

    for table in ("leave_requests", "leave_status_history"):
        _rls_and_grant(table)


def downgrade() -> None:
    op.drop_index("uq_approval_actions_tenant_actor_idempotency", table_name="approval_actions")
    op.drop_column("approval_actions", "idempotency_key")

    op.drop_index("ix_approval_steps_tenant_approver_status", table_name="approval_steps")
    op.drop_constraint(
        "fk_approval_steps_approver_id_users", "approval_steps", type_="foreignkey"
    )
    op.drop_column("approval_steps", "approver_id")

    op.drop_index("uq_approval_requests_tenant_leave_pending", table_name="approval_requests")
    op.drop_constraint("ck_approval_requests_subject_exclusive", "approval_requests", type_="check")
    op.drop_constraint(
        "fk_approval_requests_leave_request_id_leave_requests",
        "approval_requests",
        type_="foreignkey",
    )
    op.drop_column("approval_requests", "leave_request_id")

    op.drop_table("leave_status_history")
    op.drop_table("leave_requests")