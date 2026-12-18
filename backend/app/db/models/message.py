"""消息中心模型（M5 MSG-01/02/03/04；design §4.5）。

口径（`docs/design-briefs/M5-MSG-01-04.md`）：

- 所有消息表都是租户级：`tenant_id NOT NULL` + FORCE RLS + 租户策略（迁移负责）。
- 通道由入口写入：`TENANT`（校方/校园 1:1）与 `PLATFORM`（平台发给租户）；
  `message_threads.source_tenant_id` 记录租户通道来源租户，平台通道为 NULL。
- 站内信与邮件投递解耦：`messages` 落站内信；收件人有邮箱时另建
  `message_deliveries(EMAIL)` 与 `outbox_events`，worker 按状态机异步重试
  `PENDING → SENDING → SENT / RETRY / DEAD`（首次 + 3 次重试，指数退避）。
- 幂等：发送消息在 `messages` 上按「同租户同发送者同 key」唯一，请求指纹
  区分同键同载荷重放与同键异载荷 409；平台发送者用 `sender_platform_id` 维度。
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, TenantScopedMixin, TimestampMixin, UUIDPrimaryKeyMixin

MESSAGE_CHANNELS = ("TENANT", "PLATFORM")
DELIVERY_CHANNELS = ("EMAIL",)
DELIVERY_STATUSES = ("PENDING", "SENDING", "SENT", "RETRY", "DEAD")
OUTBOX_STATUSES = ("PENDING", "SENDING", "SENT", "RETRY", "DEAD")
EVENT_MESSAGE_EMAIL = "message.deliver.email"

_CHANNEL_SQL = ", ".join(f"'{value}'" for value in MESSAGE_CHANNELS)
_DELIVERY_STATUS_SQL = ", ".join(f"'{value}'" for value in DELIVERY_STATUSES)
_OUTBOX_STATUS_SQL = ", ".join(f"'{value}'" for value in OUTBOX_STATUSES)


class MessageThread(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """消息线程：租户通道（1:1 会话）或平台通道（平台→租户）。"""

    __tablename__ = "message_threads"
    __table_args__ = (
        CheckConstraint(f"channel IN ({_CHANNEL_SQL})", name="channel_valid"),
        CheckConstraint(
            "(channel = 'TENANT' AND source_tenant_id = tenant_id"
            " AND created_by_platform_id IS NULL)"
            " OR (channel = 'PLATFORM' AND source_tenant_id IS NULL"
            " AND created_by IS NULL AND created_by_platform_id IS NOT NULL)",
            name="source_tenant_origin_valid",
        ),
        CheckConstraint(
            "subject IS NULL OR char_length(subject) <= 200",
            name="subject_length",
        ),
        UniqueConstraint("id", "tenant_id", name="uq_message_threads_id_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_message_threads_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["source_tenant_id"],
            ["tenants.id"],
            name="fk_message_threads_source_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["created_by", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_message_threads_created_by_users",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["created_by_platform_id"],
            ["platform_users.id"],
            name="fk_message_threads_created_by_platform_id_platform_users",
            ondelete="RESTRICT",
        ),
        Index("ix_message_threads_tenant_channel_created", "tenant_id", "channel", "created_at"),
    )

    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    source_tenant_id: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    subject: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    created_by_platform_id: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))


class Message(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """站内信（纯文本 1:1；无附件/群聊/学生互发）。"""

    __tablename__ = "messages"
    __table_args__ = (
        CheckConstraint(
            "char_length(content) >= 1 AND char_length(content) <= 2000",
            name="content_length",
        ),
        CheckConstraint(
            "NOT (sender_id IS NOT NULL AND sender_platform_id IS NOT NULL)",
            name="sender_origin_exclusive",
        ),
        CheckConstraint(
            "sender_id IS NULL OR sender_id <> receiver_id",
            name="sender_not_receiver",
        ),
        UniqueConstraint("id", "tenant_id", name="uq_messages_id_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_messages_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["thread_id", "tenant_id"],
            ["message_threads.id", "message_threads.tenant_id"],
            name="fk_messages_thread_id_message_threads",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["sender_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_messages_sender_id_users",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["sender_platform_id"],
            ["platform_users.id"],
            name="fk_messages_sender_platform_id_platform_users",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["receiver_id", "tenant_id"],
            ["users.id", "users.tenant_id"],
            name="fk_messages_receiver_id_users",
            ondelete="CASCADE",
        ),
        Index(
            "ix_messages_tenant_receiver_created",
            "tenant_id",
            "receiver_id",
            "created_at",
        ),
        Index(
            "ix_messages_tenant_sender_created",
            "tenant_id",
            "sender_id",
            "created_at",
        ),
        Index(
            "ix_messages_tenant_platform_sender_created",
            "tenant_id",
            "sender_platform_id",
            "created_at",
        ),
        Index(
            "ix_messages_tenant_thread_created",
            "tenant_id",
            "thread_id",
            "created_at",
        ),
        Index(
            "uq_messages_tenant_sender_key",
            "tenant_id",
            "sender_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("sender_id IS NOT NULL AND idempotency_key IS NOT NULL"),
        ),
        Index(
            "uq_messages_tenant_platform_sender_key",
            "tenant_id",
            "sender_platform_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text(
                "sender_platform_id IS NOT NULL AND idempotency_key IS NOT NULL"
            ),
        ),
        Index(
            "uq_messages_tenant_system_key",
            "tenant_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text(
                "sender_id IS NULL AND sender_platform_id IS NULL "
                "AND idempotency_key IS NOT NULL"
            ),
        ),
    )

    thread_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    sender_id: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    sender_platform_id: Mapped[UUID | None] = mapped_column(PgUUID(as_uuid=True))
    receiver_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    template_code: Mapped[str | None] = mapped_column(String(64))
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    request_hash: Mapped[str | None] = mapped_column(String(64))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MessageDelivery(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """消息投递记录（当前仅 EMAIL；重试/死信/重发状态机）。"""

    __tablename__ = "message_deliveries"
    __table_args__ = (
        CheckConstraint("channel IN ('EMAIL')", name="channel_valid"),
        CheckConstraint(f"status IN ({_DELIVERY_STATUS_SQL})", name="status_valid"),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        UniqueConstraint(
            "tenant_id", "message_id", "channel", name="uq_message_deliveries_message_channel"
        ),
        UniqueConstraint("id", "tenant_id", name="uq_message_deliveries_id_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_message_deliveries_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["message_id", "tenant_id"],
            ["messages.id", "messages.tenant_id"],
            name="fk_message_deliveries_message_id_messages",
            ondelete="CASCADE",
        ),
        Index(
            "ix_message_deliveries_tenant_status_retry",
            "tenant_id",
            "status",
            "next_retry_at",
        ),
    )

    message_id: Mapped[UUID] = mapped_column(PgUUID(as_uuid=True), nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False, server_default="EMAIL")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    last_error: Mapped[str | None] = mapped_column(String(500))
    provider_message_id: Mapped[str | None] = mapped_column(String(255))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OutboxEvent(UUIDPrimaryKeyMixin, TenantScopedMixin, TimestampMixin, Base):
    """Outbox 事件（消息邮件投递队列；状态机与投递记录同步推进）。"""

    __tablename__ = "outbox_events"
    __table_args__ = (
        CheckConstraint(f"status IN ({_OUTBOX_STATUS_SQL})", name="status_valid"),
        CheckConstraint("attempts >= 0", name="attempts_nonnegative"),
        CheckConstraint("char_length(event_type) BETWEEN 1 AND 64", name="event_type_length"),
        UniqueConstraint("id", "tenant_id", name="uq_outbox_events_id_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_outbox_events_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        Index(
            "ix_outbox_events_tenant_status_retry",
            "tenant_id",
            "status",
            "next_retry_at",
        ),
        Index(
            "ix_outbox_events_tenant_type_status",
            "tenant_id",
            "event_type",
            "status",
        ),
    )

    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_json: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_retry_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    last_error: Mapped[str | None] = mapped_column(String(500))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


__all__ = [
    "DELIVERY_CHANNELS",
    "DELIVERY_STATUSES",
    "EVENT_MESSAGE_EMAIL",
    "MESSAGE_CHANNELS",
    "OUTBOX_STATUSES",
    "Message",
    "MessageDelivery",
    "MessageThread",
    "OutboxEvent",
]