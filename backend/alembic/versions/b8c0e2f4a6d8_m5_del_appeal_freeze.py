"""M5-DEL-04 申诉、冻结/复核与倒计时顺延。

- account_termination_requests 新增 appeal_submitted_at；重建状态一致性 CHECK，
  约束 RETENTION_READONLY / APPEALED / FROZEN 的暂停字段组合；
- account_termination_events 新增 idempotency_key/request_hash + 部分唯一索引；
  event_type CHECK 扩展为 submitted/approved/rejected/appealed/appeal_maintained/
  appeal_revoked/frozen/unfrozen；
- 权限目录新增 campus.account_termination.appeal：调用 rbac 同步落库，并给存量
  内置租户角色补授一次（自定义角色不自动授予）。
"""

import sqlalchemy as sa
from alembic import op

from app.rbac import sync_rbac_definitions_sync

revision: str = "b8c0e2f4a6d8"
down_revision: str | None = "f3a5c7e9b1d2"
branch_labels: str | None = None
depends_on: str | None = None

_OLD_EVENT_TYPES = "event_type IN ('submitted', 'approved', 'rejected')"
_NEW_EVENT_TYPES = (
    "event_type IN ('submitted', 'approved', 'rejected', 'appealed', "
    "'appeal_maintained', 'appeal_revoked', 'frozen', 'unfrozen')"
)
_NEW_RETENTION_FIELDS = (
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
_OLD_RETENTION_FIELDS = (
    "("
    "(status = 'PENDING_APPROVAL' AND approved_by IS NULL"
    " AND retention_start_at IS NULL AND retention_end_at IS NULL)"
    " OR (status = 'RETENTION_READONLY' AND approved_by IS NOT NULL"
    " AND retention_start_at IS NOT NULL AND retention_end_at IS NOT NULL"
    " AND retention_end_at > retention_start_at)"
    " OR status IN ('REQUESTED', 'APPEALED', 'FROZEN', 'REJECTED',"
    " 'DELETED', 'ANONYMIZED', 'CANCELLED')"
    ")"
)
_BUILTIN_ROLES = (
    "'school_super_admin'",
    "'school_admin'",
    "'teacher_b_end'",
    "'student'",
    "'teacher'",
)


def upgrade() -> None:
    op.add_column(
        "account_termination_requests",
        sa.Column("appeal_submitted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.drop_constraint(
        "retention_fields_consistent",
        "account_termination_requests",
        type_="check",
    )
    op.create_check_constraint(
        "retention_fields_consistent",
        "account_termination_requests",
        _NEW_RETENTION_FIELDS,
    )

    op.add_column(
        "account_termination_events",
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "account_termination_events",
        sa.Column("request_hash", sa.String(length=64), nullable=True),
    )
    op.create_check_constraint(
        "idempotency_key_length",
        "account_termination_events",
        "idempotency_key IS NULL OR char_length(idempotency_key) BETWEEN 8 AND 128",
    )
    op.create_check_constraint(
        "request_hash_length",
        "account_termination_events",
        "request_hash IS NULL OR char_length(request_hash) = 64",
    )
    op.create_index(
        "uq_account_termination_events_tenant_actor_key",
        "account_termination_events",
        ["tenant_id", "actor_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.drop_constraint(
        "event_type_valid",
        "account_termination_events",
        type_="check",
    )
    op.create_check_constraint(
        "event_type_valid",
        "account_termination_events",
        _NEW_EVENT_TYPES,
    )

    sync_rbac_definitions_sync(op.get_bind())
    op.execute(
        "insert into public.role_permissions (tenant_id, role_id, permission_id) "
        "select r.tenant_id, r.id, p.id from public.roles r "
        "join public.permissions p on p.code = 'campus.account_termination.appeal' "
        f"where r.is_system is true and r.code in ({', '.join(_BUILTIN_ROLES)}) "
        "and exists (select 1 from public.role_permissions existing "
        "where existing.tenant_id = r.tenant_id and existing.role_id = r.id) "
        "on conflict do nothing"
    )


def downgrade() -> None:
    op.execute(
        "delete from public.role_permissions rp using public.roles r, public.permissions p "
        "where rp.role_id = r.id and rp.permission_id = p.id "
        "and p.code = 'campus.account_termination.appeal'"
    )
    op.execute(
        "delete from public.permissions where code = 'campus.account_termination.appeal'"
    )

    op.drop_constraint(
        "event_type_valid",
        "account_termination_events",
        type_="check",
    )
    op.create_check_constraint(
        "event_type_valid",
        "account_termination_events",
        _OLD_EVENT_TYPES,
    )
    op.drop_index(
        "uq_account_termination_events_tenant_actor_key",
        table_name="account_termination_events",
    )
    op.drop_constraint(
        "idempotency_key_length",
        "account_termination_events",
        type_="check",
    )
    op.drop_constraint(
        "request_hash_length",
        "account_termination_events",
        type_="check",
    )
    op.drop_column("account_termination_events", "request_hash")
    op.drop_column("account_termination_events", "idempotency_key")

    op.drop_constraint(
        "retention_fields_consistent",
        "account_termination_requests",
        type_="check",
    )
    op.create_check_constraint(
        "retention_fields_consistent",
        "account_termination_requests",
        _OLD_RETENTION_FIELDS,
    )
    op.drop_column("account_termination_requests", "appeal_submitted_at")