"""M5 MSG-01/02/03/04：消息中心后端（线程/站内信/邮件投递/outbox）。

`docs/design-briefs/M5-MSG-01-04.md`：

- 新建 `message_threads` / `messages` / `message_deliveries` / `outbox_events`
  （租户级：FORCE RLS + 租户策略 + GRANT）；
- `message_threads.source_tenant_id` 记录租户通道来源租户（PLATFORM 通道为 NULL）；
- 幂等唯一索引按租户 + 发送者（租户用户 / 平台用户 / 系统）+ `idempotency_key`；
- downgrade：按依赖逆序删除四张新表（新建表，无历史数据前提）。
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql as pg

revision: str = "c1d3e5f7a9b2"
down_revision: str | None = "b9c2d4e6f8a1"
branch_labels: str | None = None
depends_on: str | None = None

_TENANT_EXPR = (
    "tenant_id = case when pg_input_is_valid("
    "current_setting('app.tenant_id', true), 'uuid') "
    "then current_setting('app.tenant_id', true)::uuid else null end"
)

_DELIVERY_STATUS_SQL = "status IN ('PENDING', 'SENDING', 'SENT', 'RETRY', 'DEAD')"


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
        "message_threads",
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("source_tenant_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("subject", sa.String(length=200), nullable=True),
        sa.Column("created_by", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("created_by_platform_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "channel IN ('TENANT', 'PLATFORM')", name="ck_message_threads_channel_valid"
        ),
        sa.CheckConstraint(
            "(channel = 'TENANT' AND source_tenant_id = tenant_id"
            " AND created_by_platform_id IS NULL)"
            " OR (channel = 'PLATFORM' AND source_tenant_id IS NULL"
            " AND created_by IS NULL AND created_by_platform_id IS NOT NULL)",
            name="ck_message_threads_source_tenant_origin_valid",
        ),
        sa.CheckConstraint(
            "subject IS NULL OR char_length(subject) <= 200",
            name="ck_message_threads_subject_length",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_message_threads")),
        sa.UniqueConstraint("id", "tenant_id", name="uq_message_threads_id_tenant_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_message_threads_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_tenant_id"],
            ["tenants.id"],
            name="fk_message_threads_source_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_message_threads_created_by_users",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_platform_id"],
            ["platform_users.id"],
            name="fk_message_threads_created_by_platform_id_platform_users",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_message_threads_tenant_id", "message_threads", ["tenant_id"])
    op.create_index(
        "ix_message_threads_tenant_channel_created",
        "message_threads",
        ["tenant_id", "channel", "created_at"],
    )

    op.create_table(
        "messages",
        sa.Column("thread_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("sender_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("sender_platform_id", pg.UUID(as_uuid=True), nullable=True),
        sa.Column("receiver_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("template_code", sa.String(length=64), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("request_hash", sa.String(length=64), nullable=True),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "char_length(content) >= 1 AND char_length(content) <= 2000",
            name="ck_messages_content_length",
        ),
        sa.CheckConstraint(
            "NOT (sender_id IS NOT NULL AND sender_platform_id IS NOT NULL)",
            name="ck_messages_sender_origin_exclusive",
        ),
        sa.CheckConstraint(
            "sender_id IS NULL OR sender_id <> receiver_id",
            name="ck_messages_sender_not_receiver",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_messages")),
        sa.UniqueConstraint("id", "tenant_id", name="uq_messages_id_tenant_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_messages_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["thread_id", "tenant_id"],
            ["message_threads.id", "message_threads.tenant_id"],
            name="fk_messages_thread_id_message_threads",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["sender_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_messages_sender_id_users",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["sender_platform_id"],
            ["platform_users.id"],
            name="fk_messages_sender_platform_id_platform_users",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["receiver_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_messages_receiver_id_users",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_messages_tenant_id", "messages", ["tenant_id"])
    op.create_index(
        "ix_messages_tenant_receiver_created",
        "messages",
        ["tenant_id", "receiver_id", "created_at"],
    )
    op.create_index(
        "ix_messages_tenant_sender_created",
        "messages",
        ["tenant_id", "sender_id", "created_at"],
    )
    op.create_index(
        "ix_messages_tenant_platform_sender_created",
        "messages",
        ["tenant_id", "sender_platform_id", "created_at"],
    )
    op.create_index(
        "ix_messages_tenant_thread_created",
        "messages",
        ["tenant_id", "thread_id", "created_at"],
    )
    op.create_index(
        "uq_messages_tenant_sender_key",
        "messages",
        ["tenant_id", "sender_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("sender_id IS NOT NULL AND idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_messages_tenant_platform_sender_key",
        "messages",
        ["tenant_id", "sender_platform_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text("sender_platform_id IS NOT NULL AND idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "uq_messages_tenant_system_key",
        "messages",
        ["tenant_id", "idempotency_key"],
        unique=True,
        postgresql_where=sa.text(
            "sender_id IS NULL AND sender_platform_id IS NULL AND idempotency_key IS NOT NULL"
        ),
    )

    op.create_table(
        "message_deliveries",
        sa.Column("message_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column("channel", sa.String(length=16), server_default="EMAIL", nullable=False),
        sa.Column("status", sa.String(length=16), server_default="PENDING", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "next_retry_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=True,
        ),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("provider_message_id", sa.String(length=255), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            "channel IN ('EMAIL')", name="ck_message_deliveries_channel_valid"
        ),
        sa.CheckConstraint(_DELIVERY_STATUS_SQL, name="ck_message_deliveries_status_valid"),
        sa.CheckConstraint("attempts >= 0", name="ck_message_deliveries_attempts_nonnegative"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_message_deliveries")),
        sa.UniqueConstraint(
            "tenant_id", "message_id", "channel", name="uq_message_deliveries_message_channel"
        ),
        sa.UniqueConstraint("id", "tenant_id", name="uq_message_deliveries_id_tenant_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_message_deliveries_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["message_id", "tenant_id"],
            ["messages.id", "messages.tenant_id"],
            name="fk_message_deliveries_message_id_messages",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_message_deliveries_tenant_id", "message_deliveries", ["tenant_id"])
    op.create_index(
        "ix_message_deliveries_tenant_status_retry",
        "message_deliveries",
        ["tenant_id", "status", "next_retry_at"],
    )

    op.create_table(
        "outbox_events",
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("payload_json", pg.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="PENDING", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "next_retry_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_error", sa.String(length=500), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", pg.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(
            _DELIVERY_STATUS_SQL, name="ck_outbox_events_status_valid"
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_outbox_events_attempts_nonnegative"),
        sa.CheckConstraint(
            "char_length(event_type) BETWEEN 1 AND 64",
            name="ck_outbox_events_event_type_length",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_outbox_events")),
        sa.UniqueConstraint("id", "tenant_id", name="uq_outbox_events_id_tenant_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_outbox_events_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
    )
    op.create_index("ix_outbox_events_tenant_id", "outbox_events", ["tenant_id"])
    op.create_index(
        "ix_outbox_events_tenant_status_retry",
        "outbox_events",
        ["tenant_id", "status", "next_retry_at"],
    )
    op.create_index(
        "ix_outbox_events_tenant_type_status",
        "outbox_events",
        ["tenant_id", "event_type", "status"],
    )

    for table in ("message_threads", "messages", "message_deliveries", "outbox_events"):
        _rls_and_grant(table)


def downgrade() -> None:
    op.drop_table("outbox_events")
    op.drop_table("message_deliveries")
    op.drop_table("messages")
    op.drop_table("message_threads")