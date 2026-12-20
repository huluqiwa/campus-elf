"""M5-DEL-05 到期删除/匿名化、删除证明与到期 worker 数据层。

- 新建 `deletion_proofs`（租户级：FORCE RLS + 租户策略 + 仅 GRANT SELECT, INSERT（只追加，不可改删）给 `campus_elf_tenant`）；
- `account_termination_requests` 新增可空 `proof_id`（唯一 + 复合 FK ON DELETE RESTRICT），
  新增 ANONYMIZED 必须带 `proof_id` 与 `deletion_scope_json` 的 CHECK，并建到期部分索引
  `ix_account_termination_requests_due (tenant_id, retention_end_at) WHERE status='RETENTION_READONLY'`；
- `account_termination_events.actor_id` 改可空（保留原复合 FK，MATCH SIMPLE），
  `event_type` 扩展 `anonymized`，并新增校验：anonymized 事件 actor 必为空、其余事件必非空。

downgrade 数据前提：若已有 `event_type='anonymized'` 的事件记录，需先归档清理
（否则旧 CHECK 与 `actor_id NOT NULL` 无法恢复）；删除证明与匿名化结果按升级前状态回滚。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "c4e6a8b0d2f1"
down_revision: str | None = "b8c0e2f4a6d8"
branch_labels: str | None = None
depends_on: str | None = None

_TENANT_EXPR = (
    "tenant_id = case when pg_input_is_valid("
    "current_setting('app.tenant_id', true), 'uuid') "
    "then current_setting('app.tenant_id', true)::uuid else null end"
)

_OLD_EVENT_TYPES = (
    "event_type IN ('submitted', 'approved', 'rejected', 'appealed', "
    "'appeal_maintained', 'appeal_revoked', 'frozen', 'unfrozen')"
)
_NEW_EVENT_TYPES = (
    "event_type IN ('submitted', 'approved', 'rejected', 'appealed', "
    "'appeal_maintained', 'appeal_revoked', 'frozen', 'unfrozen', 'anonymized')"
)
_EVENT_ACTOR_SEMANTICS = (
    "(event_type = 'anonymized' AND actor_id IS NULL)"
    " OR (event_type <> 'anonymized' AND actor_id IS NOT NULL)"
)


def _rls_and_grant(table: str) -> None:
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {table}_tenant_isolation ON {table} TO campus_elf_tenant "
        f"USING ({_TENANT_EXPR}) WITH CHECK ({_TENANT_EXPR})"
    )
    op.execute(f"GRANT SELECT, INSERT ON {table} TO campus_elf_tenant")


def upgrade() -> None:
    op.create_table(
        "deletion_proofs",
        sa.Column("request_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("scope_hash", sa.String(length=64), nullable=False),
        sa.Column("backup_expiry_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_object_key", sa.String(length=300), nullable=False),
        sa.Column("id", pg.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name="pk_deletion_proofs"),
        sa.CheckConstraint("scope_hash ~ '^[0-9a-f]{64}$'", name="scope_hash_length"),
        sa.CheckConstraint(
            "char_length(evidence_object_key) BETWEEN 1 AND 300",
            name="evidence_object_key_length",
        ),
        sa.CheckConstraint(
            "backup_expiry_at > generated_at", name="backup_expiry_after_generated"
        ),
        sa.UniqueConstraint("id", "tenant_id", name="uq_deletion_proofs_id_tenant_id"),
        sa.UniqueConstraint("tenant_id", "request_id", name="uq_deletion_proofs_tenant_request"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_deletion_proofs_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["request_id", "tenant_id"],
            ["account_termination_requests.id", "account_termination_requests.tenant_id"],
            name="fk_deletion_proofs_request_id",
            ondelete="RESTRICT",
        ),
    )
    op.create_index(
        "ix_deletion_proofs_tenant_id", "deletion_proofs", ["tenant_id"], unique=False
    )
    op.create_index(
        "ix_deletion_proofs_tenant_generated",
        "deletion_proofs",
        ["tenant_id", "generated_at"],
        unique=False,
    )
    _rls_and_grant("deletion_proofs")

    op.add_column(
        "account_termination_requests",
        sa.Column("proof_id", pg.UUID(as_uuid=True), nullable=True),
    )
    op.create_unique_constraint(
        "uq_account_termination_requests_proof_id",
        "account_termination_requests",
        ["proof_id"],
    )
    op.create_foreign_key(
        "fk_account_termination_requests_proof_id",
        "account_termination_requests",
        "deletion_proofs",
        ["proof_id", "tenant_id"],
        ["id", "tenant_id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        "anonymized_proof_consistent",
        "account_termination_requests",
        "(status <> 'ANONYMIZED' OR (proof_id IS NOT NULL AND deletion_scope_json IS NOT NULL))",
    )
    op.create_index(
        "ix_account_termination_requests_due",
        "account_termination_requests",
        ["tenant_id", "retention_end_at"],
        unique=False,
        postgresql_where=sa.text("status = 'RETENTION_READONLY'"),
    )

    op.drop_constraint("event_type_valid", "account_termination_events", type_="check")
    op.create_check_constraint("event_type_valid", "account_termination_events", _NEW_EVENT_TYPES)
    op.alter_column(
        "account_termination_events",
        "actor_id",
        existing_type=pg.UUID(as_uuid=True),
        nullable=True,
    )
    op.create_check_constraint(
        "event_actor_semantics", "account_termination_events", _EVENT_ACTOR_SEMANTICS
    )


def downgrade() -> None:
    op.drop_constraint("event_actor_semantics", "account_termination_events", type_="check")
    op.alter_column(
        "account_termination_events",
        "actor_id",
        existing_type=pg.UUID(as_uuid=True),
        nullable=False,
    )
    op.drop_constraint("event_type_valid", "account_termination_events", type_="check")
    op.create_check_constraint("event_type_valid", "account_termination_events", _OLD_EVENT_TYPES)

    op.drop_index("ix_account_termination_requests_due", table_name="account_termination_requests")
    op.drop_constraint(
        "anonymized_proof_consistent", "account_termination_requests", type_="check"
    )
    op.drop_constraint(
        "fk_account_termination_requests_proof_id",
        "account_termination_requests",
        type_="foreignkey",
    )
    op.drop_constraint(
        "uq_account_termination_requests_proof_id",
        "account_termination_requests",
        type_="unique",
    )
    op.drop_column("account_termination_requests", "proof_id")

    op.drop_index("ix_deletion_proofs_tenant_generated", table_name="deletion_proofs")
    op.drop_index("ix_deletion_proofs_tenant_id", table_name="deletion_proofs")
    op.drop_table("deletion_proofs")