"""M5-DEL-SAAS 唯一超管转 SaaS 复核（TD-564）数据层。

- `account_termination_requests` 新增 `PENDING_SAAS_REVIEW` 状态与平台复核列
  (`saas_reviewed_by/at/reason/idempotency_key/hash`)，重建状态/字段一致性 CHECK
  （平台通过或本校通过二选一；平台复核列整组非空或整组为空）；
- 重建活跃申请部分唯一索引，把 `PENDING_SAAS_REVIEW` 纳入「同一用户最多一份」；
- 新增平台队列列表索引 `(tenant_id, created_at)` 与平台复核幂等唯一索引
  `(saas_reviewed_by, saas_review_idempotency_key)`（全局唯一，跨租复用同键也拒绝）；
- `account_termination_events` 扩展 `saas_approved` / `saas_rejected`，actor_id 为空；
- 权限目录新增 `platform.account_termination.review`：调用 rbac 同步落库，并给
  存量内置 `platform_super_admin` 补授一次（平台运营/审计不授予）。

downgrade 数据前提：若已有 `PENDING_SAAS_REVIEW` 或带平台复核列的申请，需先归档
清理（否则旧状态 CHECK 与字段约束无法恢复）；平台权限与索引按升级前状态回滚。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

from app.rbac import sync_rbac_definitions_sync

revision: str = "e7b2c4d6f8a0"
down_revision: str | None = "d5f1a3c7e9b2"
branch_labels: str | None = None
depends_on: str | None = None

_OLD_STATUSES = (
    "status IN ('REQUESTED', 'PENDING_APPROVAL', 'RETENTION_READONLY', 'APPEALED',"
    " 'FROZEN', 'REJECTED', 'DELETED', 'ANONYMIZED', 'CANCELLED')"
)
_NEW_STATUSES = (
    "status IN ('REQUESTED', 'PENDING_APPROVAL', 'PENDING_SAAS_REVIEW',"
    " 'RETENTION_READONLY', 'APPEALED', 'FROZEN', 'REJECTED', 'DELETED',"
    " 'ANONYMIZED', 'CANCELLED')"
)
_OLD_ACTIVE_STATUSES = "status IN ('PENDING_APPROVAL', 'RETENTION_READONLY', 'APPEALED', 'FROZEN')"
_NEW_ACTIVE_STATUSES = (
    "status IN ('PENDING_APPROVAL', 'PENDING_SAAS_REVIEW', 'RETENTION_READONLY',"
    " 'APPEALED', 'FROZEN')"
)
_OLD_RETENTION_FIELDS = (
    "("
    "(status = 'PENDING_APPROVAL' AND approved_by IS NULL"
    " AND retention_start_at IS NULL AND retention_end_at IS NULL"
    " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
    " AND appeal_submitted_at IS NULL)"
    " OR (status = 'RETENTION_READONLY' AND approved_by IS NOT NULL"
    " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
    " AND retention_end_at > retention_start_at"
    " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
    " AND appeal_submitted_at IS NULL)"
    " OR (status = 'APPEALED' AND approved_by IS NOT NULL"
    " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
    " AND retention_end_at > retention_start_at"
    " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
    " AND appeal_submitted_at IS NOT NULL)"
    " OR (status = 'FROZEN' AND approved_by IS NOT NULL"
    " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
    " AND retention_end_at > retention_start_at"
    " AND freeze_started_at IS NOT NULL AND freeze_reason IS NOT NULL"
    " AND appeal_submitted_at IS NULL)"
    " OR (status IN ('REQUESTED', 'REJECTED', 'DELETED', 'ANONYMIZED', 'CANCELLED')"
    " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
    " AND appeal_submitted_at IS NULL)"
    ")"
)
_NEW_RETENTION_FIELDS = (
    "("
    "(status IN ('PENDING_APPROVAL', 'PENDING_SAAS_REVIEW') AND approved_by IS NULL"
    " AND saas_reviewed_by IS NULL"
    " AND retention_start_at IS NULL AND retention_end_at IS NULL"
    " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
    " AND appeal_submitted_at IS NULL)"
    " OR (status = 'RETENTION_READONLY'"
    " AND ((approved_by IS NOT NULL AND saas_reviewed_by IS NULL)"
    " OR (approved_by IS NULL AND saas_reviewed_by IS NOT NULL))"
    " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
    " AND retention_end_at > retention_start_at"
    " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
    " AND appeal_submitted_at IS NULL)"
    " OR (status = 'APPEALED'"
    " AND ((approved_by IS NOT NULL AND saas_reviewed_by IS NULL)"
    " OR (approved_by IS NULL AND saas_reviewed_by IS NOT NULL))"
    " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
    " AND retention_end_at > retention_start_at"
    " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
    " AND appeal_submitted_at IS NOT NULL)"
    " OR (status = 'FROZEN'"
    " AND ((approved_by IS NOT NULL AND saas_reviewed_by IS NULL)"
    " OR (approved_by IS NULL AND saas_reviewed_by IS NOT NULL))"
    " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
    " AND retention_end_at > retention_start_at"
    " AND freeze_started_at IS NOT NULL AND freeze_reason IS NOT NULL"
    " AND appeal_submitted_at IS NULL)"
    " OR (status IN ('REQUESTED', 'REJECTED', 'DELETED', 'ANONYMIZED', 'CANCELLED')"
    " AND freeze_started_at IS NULL AND freeze_reason IS NULL"
    " AND appeal_submitted_at IS NULL)"
    ")"
)
_SAAS_REVIEW_FIELDS = (
    "(saas_reviewed_by IS NULL AND saas_reviewed_at IS NULL"
    " AND saas_review_decision IS NULL AND saas_review_reason IS NULL"
    " AND saas_review_idempotency_key IS NULL AND saas_review_hash IS NULL)"
    " OR (saas_reviewed_by IS NOT NULL AND saas_reviewed_at IS NOT NULL"
    " AND saas_review_decision IN ('approve', 'reject')"
    " AND saas_review_reason IS NOT NULL AND saas_review_reason <> ''"
    " AND char_length(saas_review_reason) <= 500"
    " AND saas_review_idempotency_key IS NOT NULL"
    " AND char_length(saas_review_idempotency_key) BETWEEN 8 AND 128"
    " AND saas_review_hash IS NOT NULL"
    " AND char_length(saas_review_hash) = 64)"
)
_OLD_EVENT_TYPES = (
    "event_type IN ('submitted', 'approved', 'rejected', 'appealed',"
    " 'appeal_maintained', 'appeal_revoked', 'frozen', 'unfrozen', 'anonymized')"
)
_NEW_EVENT_TYPES = (
    "event_type IN ('submitted', 'approved', 'rejected', 'saas_approved',"
    " 'saas_rejected', 'appealed', 'appeal_maintained', 'appeal_revoked',"
    " 'frozen', 'unfrozen', 'anonymized')"
)
_OLD_EVENT_ACTOR_SEMANTICS = (
    "(event_type = 'anonymized' AND actor_id IS NULL)"
    " OR (event_type <> 'anonymized' AND actor_id IS NOT NULL)"
)
_NEW_EVENT_ACTOR_SEMANTICS = (
    "((event_type IN ('anonymized', 'saas_approved', 'saas_rejected')"
    " AND actor_id IS NULL)"
    " OR (event_type NOT IN ('anonymized', 'saas_approved', 'saas_rejected')"
    " AND actor_id IS NOT NULL))"
)
_PLATFORM_PERMISSION = "platform.account_termination.review"


def upgrade() -> None:
    op.add_column(
        "account_termination_requests",
        sa.Column("saas_reviewed_by", pg.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "account_termination_requests",
        sa.Column("saas_reviewed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "account_termination_requests",
        sa.Column("saas_review_decision", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "account_termination_requests",
        sa.Column("saas_review_reason", sa.Text(), nullable=True),
    )
    op.add_column(
        "account_termination_requests",
        sa.Column("saas_review_idempotency_key", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "account_termination_requests",
        sa.Column("saas_review_hash", sa.String(length=64), nullable=True),
    )
    op.create_foreign_key(
        "fk_account_termination_requests_saas_reviewed_by_platform_users",
        "account_termination_requests",
        "platform_users",
        ["saas_reviewed_by"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.drop_constraint("status_valid", "account_termination_requests", type_="check")
    op.create_check_constraint("status_valid", "account_termination_requests", _NEW_STATUSES)
    op.drop_constraint("retention_fields_consistent", "account_termination_requests", type_="check")
    op.create_check_constraint(
        "retention_fields_consistent", "account_termination_requests", _NEW_RETENTION_FIELDS
    )
    op.create_check_constraint(
        "approver_origin_exclusive",
        "account_termination_requests",
        "approved_by IS NULL OR saas_reviewed_by IS NULL",
    )
    op.create_check_constraint(
        "saas_review_fields_consistent",
        "account_termination_requests",
        _SAAS_REVIEW_FIELDS,
    )

    op.drop_index(
        "uq_account_termination_requests_tenant_subject_active",
        table_name="account_termination_requests",
    )
    op.create_index(
        "uq_account_termination_requests_tenant_subject_active",
        "account_termination_requests",
        ["tenant_id", "subject_user_id"],
        unique=True,
        postgresql_where=sa.text(_NEW_ACTIVE_STATUSES),
    )
    op.create_index(
        "ix_account_termination_requests_tenant_created",
        "account_termination_requests",
        ["tenant_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "uq_account_termination_requests_saas_reviewer_key",
        "account_termination_requests",
        ["saas_reviewed_by", "saas_review_idempotency_key"],
        unique=True,
        postgresql_where=sa.text(
            "saas_reviewed_by IS NOT NULL AND saas_review_idempotency_key IS NOT NULL"
        ),
    )

    op.drop_constraint("event_type_valid", "account_termination_events", type_="check")
    op.create_check_constraint("event_type_valid", "account_termination_events", _NEW_EVENT_TYPES)
    op.drop_constraint("event_actor_semantics", "account_termination_events", type_="check")
    op.create_check_constraint(
        "event_actor_semantics", "account_termination_events", _NEW_EVENT_ACTOR_SEMANTICS
    )

    sync_rbac_definitions_sync(op.get_bind())
    op.execute(
        "insert into public.platform_role_permissions (platform_role_id, permission_id) "
        "select pr.id, p.id from public.platform_roles pr "
        f"join public.permissions p on p.code = '{_PLATFORM_PERMISSION}' "
        "where pr.code = 'platform_super_admin' "
        "on conflict do nothing"
    )


def downgrade() -> None:
    op.execute(
        "do $$ begin "
        "if exists (select 1 from public.account_termination_requests "
        "where status = 'PENDING_SAAS_REVIEW' or saas_reviewed_by is not null) then "
        "raise exception 'cannot downgrade m5-del-saas: platform review rows exist; archive first'; "
        "end if; end $$"
    )
    # 先清掉该权限的全部角色授权（含手工授给其它平台角色的行），再删权限避免 FK 阻断降级。
    op.execute(
        "delete from public.platform_role_permissions prp using public.permissions p "
        "where prp.permission_id = p.id "
        f"and p.code = '{_PLATFORM_PERMISSION}'"
    )
    op.execute(f"delete from public.permissions where code = '{_PLATFORM_PERMISSION}'")

    op.drop_constraint("event_actor_semantics", "account_termination_events", type_="check")
    op.create_check_constraint(
        "event_actor_semantics",
        "account_termination_events",
        _OLD_EVENT_ACTOR_SEMANTICS,
    )
    op.drop_constraint("event_type_valid", "account_termination_events", type_="check")
    op.create_check_constraint("event_type_valid", "account_termination_events", _OLD_EVENT_TYPES)

    op.drop_index(
        "uq_account_termination_requests_saas_reviewer_key",
        table_name="account_termination_requests",
    )
    op.drop_index(
        "ix_account_termination_requests_tenant_created",
        table_name="account_termination_requests",
    )
    op.drop_index(
        "uq_account_termination_requests_tenant_subject_active",
        table_name="account_termination_requests",
    )
    op.create_index(
        "uq_account_termination_requests_tenant_subject_active",
        "account_termination_requests",
        ["tenant_id", "subject_user_id"],
        unique=True,
        postgresql_where=sa.text(_OLD_ACTIVE_STATUSES),
    )

    op.drop_constraint(
        "saas_review_fields_consistent", "account_termination_requests", type_="check"
    )
    op.drop_constraint("approver_origin_exclusive", "account_termination_requests", type_="check")
    op.drop_constraint("retention_fields_consistent", "account_termination_requests", type_="check")
    op.create_check_constraint(
        "retention_fields_consistent", "account_termination_requests", _OLD_RETENTION_FIELDS
    )
    op.drop_constraint("status_valid", "account_termination_requests", type_="check")
    op.create_check_constraint("status_valid", "account_termination_requests", _OLD_STATUSES)

    op.drop_constraint(
        "fk_account_termination_requests_saas_reviewed_by_platform_users",
        "account_termination_requests",
        type_="foreignkey",
    )
    op.drop_column("account_termination_requests", "saas_review_hash")
    op.drop_column("account_termination_requests", "saas_review_idempotency_key")
    op.drop_column("account_termination_requests", "saas_review_reason")
    op.drop_column("account_termination_requests", "saas_review_decision")
    op.drop_column("account_termination_requests", "saas_reviewed_at")
    op.drop_column("account_termination_requests", "saas_reviewed_by")
