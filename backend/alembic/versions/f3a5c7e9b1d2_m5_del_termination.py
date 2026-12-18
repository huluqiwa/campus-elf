"""M5 DEL-01/02/03 + APV-04：账号删除/撤权申请、事件与审批接入。

`docs/design-briefs/M5-DEL-01-03.md`（D3-A/D4-A）：

- `users.status` 扩容到 24 并新增取值 `retention_readonly`（5 天保留期只读态）；
- 新建 `account_termination_requests` / `account_termination_events`（租户级：FORCE RLS +
  租户策略 + GRANT 给 `campus_elf_tenant`）；
- `approval_requests` 新增可空 `account_termination_request_id`（复合 FK + PENDING 部分唯一
  索引，`subject_exclusive` 扩为「文档版本 / 请假单 / 终止申请」三者至多一个非空）；
- `deletion_proofs` 与 `account_termination_requests.proof_id` 延后到 DEL-05 迁移。

downgrade 数据前提：若已有 `users.status='retention_readonly'` 的用户或已有终止申请数据，
需先归档清理（把只读用户恢复为 active、清空两张新表）才能回滚；否则 CHECK/改列会失败。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "f3a5c7e9b1d2"
down_revision: str | None = "c1d3e5f7a9b2"
branch_labels: str | None = None
depends_on: str | None = None

_TENANT_EXPR = (
    "tenant_id = case when pg_input_is_valid("
    "current_setting('app.tenant_id', true), 'uuid') "
    "then current_setting('app.tenant_id', true)::uuid else null end"
)

_OLD_USER_STATUS_SQL = "status IN ('active', 'locked', 'disabled', 'deleted')"
_NEW_USER_STATUS_SQL = (
    "status IN ('active', 'locked', 'disabled', 'deleted', 'retention_readonly')"
)
_TERMINATION_STATUS_SQL = (
    "status IN ('REQUESTED', 'PENDING_APPROVAL', 'RETENTION_READONLY', 'APPEALED',"
    " 'FROZEN', 'REJECTED', 'DELETED', 'ANONYMIZED', 'CANCELLED')"
)
_ACTIVE_STATUS_SQL = "status IN ('PENDING_APPROVAL', 'RETENTION_READONLY', 'APPEALED', 'FROZEN')"
_SUBJECT_EXCLUSIVE_SQL = (
    "(document_version_id IS NOT NULL)::int + (leave_request_id IS NOT NULL)::int"
    " + (account_termination_request_id IS NOT NULL)::int <= 1"
)


def _rls_and_grant(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant_isolation ON {table} TO campus_elf_tenant "
        f"USING ({_TENANT_EXPR}) WITH CHECK ({_TENANT_EXPR})"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO campus_elf_tenant")


def upgrade() -> None:
    op.alter_column(
        "users",
        "status",
        existing_type=sa.String(length=16),
        type_=sa.String(length=24),
        existing_nullable=False,
    )
    op.drop_constraint("status_valid", "users", type_="check")
    op.create_check_constraint("status_valid", "users", _NEW_USER_STATUS_SQL)

    op.create_table(
        "account_termination_requests",
        sa.Column("subject_user_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("initiator_type", sa.String(length=16), nullable=False),
        sa.Column("requested_by", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            server_default="PENDING_APPROVAL",
            nullable=False,
        ),
        sa.Column("approved_by", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("retention_start_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retention_end_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("freeze_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("freeze_reason", sa.Text(), nullable=True),
        sa.Column("deletion_scope_json", pg.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("request_hash", sa.String(length=64), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(_TERMINATION_STATUS_SQL, name="status_valid"),
        sa.CheckConstraint(
            "initiator_type IN ('SELF', 'ADMIN')",
            name="initiator_type_valid",
        ),
        sa.CheckConstraint(
            "NOT (initiator_type = 'ADMIN' AND requested_by = subject_user_id)",
            name="admin_not_self",
        ),
        sa.CheckConstraint(
            "("
            "(status = 'PENDING_APPROVAL' AND approved_by IS NULL"
            " AND retention_start_at IS NULL AND retention_end_at IS NULL)"
            " OR (status = 'RETENTION_READONLY' AND approved_by IS NOT NULL"
            " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
            " AND retention_end_at > retention_start_at)"
            " OR status IN ('REQUESTED', 'APPEALED', 'FROZEN', 'REJECTED',"
            " 'DELETED', 'ANONYMIZED', 'CANCELLED')"
            ")",
            name="retention_fields_consistent",
        ),
        sa.CheckConstraint(
            "idempotency_key IS NULL OR char_length(idempotency_key) BETWEEN 8 AND 128",
            name="idempotency_key_length",
        ),
        sa.CheckConstraint(
            "request_hash IS NULL OR char_length(request_hash) = 64",
            name="request_hash_length",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account_termination_requests")),
        sa.UniqueConstraint(
            "id", "tenant_id", name="uq_account_termination_requests_id_tenant_id"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_account_termination_requests_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["subject_user_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_account_termination_requests_subject_user_id_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["requested_by", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_account_termination_requests_requested_by_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["approved_by", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_account_termination_requests_approved_by_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_account_termination_requests_tenant_id", "account_termination_requests", ["tenant_id"])
    op.create_index(
        "uq_account_termination_requests_tenant_subject_active",
        "account_termination_requests",
        ["tenant_id", "subject_user_id"],
        unique=True,
        postgresql_where=sa.text(_ACTIVE_STATUS_SQL),
    )
    op.create_index(
        "uq_account_termination_requests_tenant_requester_key",
        "account_termination_requests",
        ["tenant_id", "requested_by", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_account_termination_requests_tenant_subject_created",
        "account_termination_requests",
        ["tenant_id", "subject_user_id", "created_at"],
    )
    op.create_index(
        "ix_account_termination_requests_tenant_status_created",
        "account_termination_requests",
        ["tenant_id", "status", "created_at"],
    )

    op.create_table(
        "account_termination_events",
        sa.Column("request_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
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
            "event_type IN ('submitted', 'approved', 'rejected')",
            name="event_type_valid",
        ),
        sa.CheckConstraint(
            "reason IS NULL OR char_length(reason) <= 500",
            name="reason_length",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account_termination_events")),
        sa.UniqueConstraint("id", "tenant_id", name="uq_account_termination_events_id_tenant_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_account_termination_events_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id", "tenant_id"],
            ["account_termination_requests.id", "account_termination_requests.tenant_id"],
            name="fk_account_termination_events_request_id",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["actor_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_account_termination_events_actor_id_users",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_account_termination_events_tenant_id", "account_termination_events", ["tenant_id"])
    op.create_index(
        "ix_account_termination_events_tenant_request_created",
        "account_termination_events",
        ["tenant_id", "request_id", "created_at"],
    )

    op.add_column(
        "approval_requests",
        sa.Column("account_termination_request_id", pg.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_approval_requests_account_termination_request_id",
        "approval_requests",
        "account_termination_requests",
        ["account_termination_request_id", "tenant_id"],
        ["id", "tenant_id"],
        ondelete="CASCADE",
    )
    op.drop_constraint("ck_approval_requests_subject_exclusive", "approval_requests", type_="check")
    op.create_check_constraint(
        "ck_approval_requests_subject_exclusive",
        "approval_requests",
        _SUBJECT_EXCLUSIVE_SQL,
    )
    op.create_index(
        "uq_approval_requests_tenant_termination_pending",
        "approval_requests",
        ["tenant_id", "account_termination_request_id"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING'"),
    )

    for table in ("account_termination_requests", "account_termination_events"):
        _rls_and_grant(table)


def downgrade() -> None:
    op.drop_index("uq_approval_requests_tenant_termination_pending", table_name="approval_requests")
    op.drop_constraint("ck_approval_requests_subject_exclusive", "approval_requests", type_="check")
    op.create_check_constraint(
        "ck_approval_requests_subject_exclusive",
        "approval_requests",
        "NOT (document_version_id IS NOT NULL AND leave_request_id IS NOT NULL)",
    )
    op.drop_constraint(
        "fk_approval_requests_account_termination_request_id",
        "approval_requests",
        type_="foreignkey",
    )
    op.drop_column("approval_requests", "account_termination_request_id")

    op.drop_table("account_termination_events")
    op.drop_table("account_termination_requests")

    op.drop_constraint("status_valid", "users", type_="check")
    op.create_check_constraint("status_valid", "users", _OLD_USER_STATUS_SQL)
    op.alter_column(
        "users",
        "status",
        existing_type=sa.String(length=24),
        type_=sa.String(length=16),
        existing_nullable=False,
    )