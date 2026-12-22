"""消息中心服务（M5 MSG-01/02/03/04；`docs/design-briefs/M5-MSG-01-04.md`）。

- 所有操作按显式 `tenant_id` 打开租户会话（FORCE RLS + 仓储租户过滤）；
- 站内信发送：幂等键 + 请求指纹（同键同载荷重放 / 同键异载荷 409）、
  同租户参与者校验、禁止自发/学生互发/跨租发送；收件人有邮箱时同事务创建
  `message_deliveries(EMAIL)` 与 `outbox_events`；
- 通道隔离：`TENANT` 线程由租户/校园入口创建，`PLATFORM` 线程只能由平台入口创建；
  租户侧不能回复 PLATFORM 线程；跨租线程/收件人一律 404；
- B 端已读：仅收件人可标记，首次写审计 `school.message.read`，重复调用幂等；
- 死信重发：仅消息发送者、仅 `DEAD` 状态可重发，重置投递并追加新 outbox 事件；
- 审计只放 id/通道/状态，不落消息正文、主题、邮箱或 SMTP 异常原文。
"""

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import cast
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.approval.service import IDEMPOTENCY_KEY_RE
from app.audit.writer import append_audit
from app.core.metrics import record_audit_write_failure
from app.db.models.identity import User
from app.db.models.message import (
    EVENT_MESSAGE_EMAIL,
    Message,
    MessageDelivery,
    MessageThread,
    OutboxEvent,
)
from app.db.repository import CursorError, ScopeBypass, TenantScopedRepository
from app.db.session import db_session

logger = logging.getLogger(__name__)

MAX_CONTENT_LENGTH = 2000
MAX_SUBJECT_LENGTH = 200
MAX_PAGE_SIZE = 100
MAX_RECIPIENT_CANDIDATES = 50
MAX_CANDIDATE_QUERY_LENGTH = 50

# 首次 + 3 次重试：第 4 次失败进入 DEAD（spec「重试 3 次」字面口径）
MAX_EMAIL_ATTEMPTS = 4
RETRY_BASE_SECONDS = 60

CHANNEL_TENANT = "TENANT"
CHANNEL_PLATFORM = "PLATFORM"

_BYPASS = ScopeBypass(
    reason="消息服务按显式 tenant_id + 会话参与者校验，绕过数据范围以便统一 404/403 判定"
)


class MessageError(Exception):
    """消息业务错误（机器可读码 + HTTP 状态 + 可选字段名）。"""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int,
        *,
        field: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.field = field


@dataclass(frozen=True, slots=True)
class DeliveryView:
    id: UUID
    channel: str
    status: str
    attempts: int
    next_retry_at: datetime | None
    last_error: str | None
    sent_at: datetime | None


@dataclass(frozen=True, slots=True)
class MessageRecipientCandidateView:
    id: UUID
    display_name: str | None


@dataclass(frozen=True, slots=True)
class MessageView:
    id: UUID
    thread_id: UUID
    channel: str
    subject: str | None
    sender_id: UUID | None
    sender_platform_id: UUID | None
    sender_display_name: str | None
    receiver_id: UUID
    receiver_display_name: str | None
    content: str
    read_at: datetime | None
    template_code: str | None
    created_at: datetime
    delivery: DeliveryView | None


def _message_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[Message]:
    return TenantScopedRepository(session, Message, tenant_id, scope=_BYPASS)


def _thread_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[MessageThread]:
    return TenantScopedRepository(session, MessageThread, tenant_id, scope=_BYPASS)


def _delivery_repo(
    session: AsyncSession, tenant_id: UUID
) -> TenantScopedRepository[MessageDelivery]:
    return TenantScopedRepository(session, MessageDelivery, tenant_id, scope=_BYPASS)


def _outbox_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[OutboxEvent]:
    return TenantScopedRepository(session, OutboxEvent, tenant_id, scope=_BYPASS)


def _user_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[User]:
    return TenantScopedRepository(session, User, tenant_id, scope=_BYPASS, owner_attr="id")


def _require_idempotency_key(key: str | None) -> str:
    if key is None or not key.strip():
        raise MessageError("IDEMPOTENCY_KEY_REQUIRED", "缺少 Idempotency-Key 请求头", 422)
    value = key.strip()
    if not IDEMPOTENCY_KEY_RE.fullmatch(value):
        raise MessageError(
            "IDEMPOTENCY_KEY_INVALID",
            "Idempotency-Key 格式非法（需 8–128 位字母/数字/._:-）",
            422,
        )
    return value


def normalize_message_content(content: str) -> str:
    """校验并规范化消息正文（纯文本 1–2000 码点，去首尾空白后不允许为空）。"""

    if not isinstance(content, str):
        raise MessageError(
            "MESSAGE_CONTENT_INVALID", "消息内容需为 1–2000 个字符的纯文本", 422, field="content"
        )
    value = content.strip()
    if len(value) < 1 or len(value) > MAX_CONTENT_LENGTH:
        raise MessageError(
            "MESSAGE_CONTENT_INVALID",
            f"消息内容需为 1–{MAX_CONTENT_LENGTH} 个字符的纯文本",
            422,
            field="content",
        )
    return value


def normalize_subject(subject: str | None) -> str | None:
    """校验并规范化消息主题（可空；非空时去首尾空白且 ≤200 码点）。"""

    if subject is None:
        return None
    value = subject.strip()
    if not value:
        return None
    if len(value) > MAX_SUBJECT_LENGTH:
        raise MessageError(
            "MESSAGE_SUBJECT_INVALID",
            f"消息主题不能超过 {MAX_SUBJECT_LENGTH} 个字符",
            422,
            field="subject",
        )
    return value


def message_fingerprint(
    *, thread_id: UUID | None, receiver_id: UUID, subject: str | None, content: str
) -> str:
    """发送请求指纹（同键同载荷才可幂等重放）。"""

    payload = {
        "thread_id": str(thread_id) if thread_id is not None else None,
        "receiver_id": str(receiver_id),
        "subject": subject,
        "content": content,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def retry_delay_seconds(attempt: int) -> int:
    """第 `attempt` 次尝试失败后的指数退避秒数（1→60、2→120、3→240）。"""

    if attempt < 1 or attempt >= MAX_EMAIL_ATTEMPTS:
        raise ValueError(f"attempt 必须在 1..{MAX_EMAIL_ATTEMPTS - 1} 范围内：{attempt}")
    return int(RETRY_BASE_SECONDS * (2 ** (attempt - 1)))


def safe_delivery_error(exc: BaseException) -> str:
    """投递失败摘要：只存异常类型名，避免 SMTP 响应/正文/邮箱进入库与日志。"""

    return f"{type(exc).__module__}.{type(exc).__name__}"[:500]


def _delivery_view(delivery: MessageDelivery) -> DeliveryView:
    return DeliveryView(
        id=delivery.id,
        channel=delivery.channel,
        status=delivery.status,
        attempts=delivery.attempts,
        next_retry_at=delivery.next_retry_at,
        last_error=delivery.last_error,
        sent_at=delivery.sent_at,
    )


async def _find_by_tenant_key(
    session: AsyncSession, tenant_id: UUID, sender_id: UUID, key: str
) -> Message | None:
    stmt = (
        _message_repo(session, tenant_id)
        .base_query()
        .where(Message.sender_id == sender_id, Message.idempotency_key == key)
    )
    return cast(Message | None, (await session.execute(stmt)).scalar_one_or_none())


async def _find_by_system_key(
    session: AsyncSession, tenant_id: UUID, key: str
) -> Message | None:
    stmt = (
        _message_repo(session, tenant_id)
        .base_query()
        .where(
            Message.sender_id.is_(None),
            Message.sender_platform_id.is_(None),
            Message.idempotency_key == key,
        )
    )
    return cast(Message | None, (await session.execute(stmt)).scalar_one_or_none())


async def _find_by_platform_key(
    session: AsyncSession, tenant_id: UUID, platform_user_id: UUID, key: str
) -> Message | None:
    stmt = (
        _message_repo(session, tenant_id)
        .base_query()
        .where(
            Message.sender_platform_id == platform_user_id,
            Message.idempotency_key == key,
        )
    )
    return cast(Message | None, (await session.execute(stmt)).scalar_one_or_none())


async def _load_views(
    session: AsyncSession,
    tenant_id: UUID,
    messages: list[Message],
    *,
    include_delivery: bool,
) -> list[MessageView]:
    if not messages:
        return []
    thread_ids = {message.thread_id for message in messages}
    thread_rows = (
        (
            await session.execute(
                _thread_repo(session, tenant_id)
                .base_query()
                .where(MessageThread.id.in_(thread_ids))
            )
        )
        .scalars()
        .all()
    )
    threads = {thread.id: thread for thread in thread_rows}
    user_ids = {message.sender_id for message in messages if message.sender_id is not None} | {
        message.receiver_id for message in messages
    }
    display_names: dict[UUID, str | None] = {}
    if user_ids:
        user_rows = (
            await session.execute(
                _user_repo(session, tenant_id)
                .base_query()
                .with_only_columns(User.id, User.display_name)
                .where(User.id.in_(user_ids))
            )
        ).all()
        display_names = {row[0]: row[1] for row in user_rows}
    deliveries: dict[UUID, MessageDelivery] = {}
    if include_delivery:
        message_ids = {message.id for message in messages}
        delivery_rows = (
            (
                await session.execute(
                    _delivery_repo(session, tenant_id)
                    .base_query()
                    .where(MessageDelivery.message_id.in_(message_ids))
                )
            )
            .scalars()
            .all()
        )
        for delivery in delivery_rows:
            deliveries.setdefault(delivery.message_id, delivery)

    views: list[MessageView] = []
    for message in messages:
        thread = threads[message.thread_id]
        delivery = deliveries.get(message.id) if include_delivery else None
        views.append(
            MessageView(
                id=message.id,
                thread_id=message.thread_id,
                channel=thread.channel,
                subject=thread.subject,
                sender_id=message.sender_id,
                sender_platform_id=message.sender_platform_id,
                sender_display_name=(
                    display_names.get(message.sender_id)
                    if message.sender_id is not None
                    else None
                ),
                receiver_id=message.receiver_id,
                receiver_display_name=display_names.get(message.receiver_id),
                content=message.content,
                read_at=message.read_at,
                template_code=message.template_code,
                created_at=message.created_at,
                delivery=_delivery_view(delivery) if delivery is not None else None,
            )
        )
    return views


async def _resolve_tenant_thread(
    session: AsyncSession,
    tenant_id: UUID,
    sender_id: UUID,
    receiver_id: UUID,
    *,
    thread_id: UUID | None,
    subject: str | None,
) -> MessageThread:
    if thread_id is None:
        thread = MessageThread(
            tenant_id=tenant_id,
            channel=CHANNEL_TENANT,
            source_tenant_id=tenant_id,
            subject=subject,
            created_by=sender_id,
            created_by_platform_id=None,
        )
        await _thread_repo(session, tenant_id).add(thread)
        return thread

    existing_thread = await _thread_repo(session, tenant_id).get(thread_id)
    if existing_thread is None:
        raise MessageError("MESSAGE_THREAD_NOT_FOUND", "消息会话不存在", 404)
    thread = existing_thread
    if thread.channel == CHANNEL_PLATFORM:
        raise MessageError(
            "MESSAGE_CHANNEL_REPLY_FORBIDDEN",
            "平台消息通道不可回复，也不能向其他租户发送消息",
            403,
        )
    existing = (
        (
            await session.execute(
                _message_repo(session, tenant_id)
                .base_query()
                .where(Message.thread_id == thread.id)
            )
        )
        .scalars()
        .all()
    )
    counterparts = {
        message.receiver_id
        if message.sender_id == sender_id
        else message.sender_id
        for message in existing
        if message.sender_id == sender_id or message.receiver_id == sender_id
    }
    if receiver_id not in counterparts:
        raise MessageError(
            "MESSAGE_THREAD_PARTICIPANT_MISMATCH",
            "不能在未参与的会话中向该收件人发送消息",
            403,
        )
    if subject is not None and thread.subject is None:
        thread.subject = subject
    return thread


async def _resolve_platform_thread(
    session: AsyncSession,
    tenant_id: UUID,
    platform_user_id: UUID,
    receiver_id: UUID,
    *,
    thread_id: UUID | None,
    subject: str | None,
) -> MessageThread:
    if thread_id is None:
        thread = MessageThread(
            tenant_id=tenant_id,
            channel=CHANNEL_PLATFORM,
            source_tenant_id=None,
            subject=subject,
            created_by=None,
            created_by_platform_id=platform_user_id,
        )
        await _thread_repo(session, tenant_id).add(thread)
        return thread

    existing_thread = await _thread_repo(session, tenant_id).get(thread_id)
    if existing_thread is None:
        raise MessageError("MESSAGE_THREAD_NOT_FOUND", "消息会话不存在", 404)
    thread = existing_thread
    if thread.channel != CHANNEL_PLATFORM:
        raise MessageError(
            "MESSAGE_CHANNEL_ISOLATION_VIOLATION",
            "平台账号不能向租户内部会话发送消息",
            403,
        )
    if thread.created_by_platform_id != platform_user_id:
        raise MessageError("MESSAGE_THREAD_NOT_FOUND", "消息会话不存在", 404)
    existing = (
        (
            await session.execute(
                _message_repo(session, tenant_id)
                .base_query()
                .where(Message.thread_id == thread.id)
            )
        )
        .scalars()
        .all()
    )
    counterparts = {
        message.receiver_id
        for message in existing
        if message.sender_platform_id == platform_user_id
    }
    if receiver_id not in counterparts:
        raise MessageError(
            "MESSAGE_THREAD_PARTICIPANT_MISMATCH",
            "不能在未参与的会话中向该收件人发送消息",
            403,
        )
    if subject is not None and thread.subject is None:
        thread.subject = subject
    return thread


async def _queue_email_if_available(
    session: AsyncSession,
    tenant_id: UUID,
    message: Message,
    receiver: User,
    now: datetime,
) -> MessageDelivery | None:
    email = (receiver.email or "").strip()
    if not email:
        return None
    delivery = MessageDelivery(
        tenant_id=tenant_id,
        message_id=message.id,
        channel="EMAIL",
        status="PENDING",
        attempts=0,
        next_retry_at=now,
    )
    await _delivery_repo(session, tenant_id).add(delivery)
    await _outbox_repo(session, tenant_id).add(
        OutboxEvent(
            tenant_id=tenant_id,
            event_type=EVENT_MESSAGE_EMAIL,
            payload_json={
                "delivery_id": str(delivery.id),
                "message_id": str(message.id),
            },
            status="PENDING",
            attempts=0,
            next_retry_at=now,
        )
    )
    return delivery


async def create_tenant_message_in_session(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    sender_id: UUID,
    receiver_id: UUID,
    content: str,
    subject: str | None = None,
    thread_id: UUID | None = None,
    idempotency_key: str | None,
    template_code: str | None = None,
    origin: str = "school",
    request_id: str | None = None,
    allow_retention_readonly_receiver: bool = False,
) -> tuple[Message, MessageDelivery | None]:
    """在调用方事务内创建一条租户站内信（线程/投递/outbox/审计一并写入，不提交）。

    供跨域复用：M5-MSG-05 反馈答复要求「答复 + 站内信」同一事务；调用方负责幂等键
    唯一性与最终 `commit`。校验失败抛 `MessageError`，此时尚未写入任何行。
    """

    key = _require_idempotency_key(idempotency_key)
    body = normalize_message_content(content)
    subject_clean = normalize_subject(subject)
    sender = await _user_repo(session, tenant_id).get(sender_id)
    if sender is None or sender.status != "active":
        raise MessageError("MESSAGE_SENDER_UNAVAILABLE", "发送者账号不可用", 403)
    receiver = await _user_repo(session, tenant_id).get(receiver_id)
    if receiver is None:
        raise MessageError("MESSAGE_RECIPIENT_NOT_FOUND", "收件人不存在", 404)
    if receiver.id == sender_id:
        raise MessageError("MESSAGE_SELF_SEND_FORBIDDEN", "不能给自己发送消息", 422)
    receiver_allowed = receiver.status == "active" or (
        allow_retention_readonly_receiver and receiver.status == "retention_readonly"
    )
    if not receiver_allowed:
        raise MessageError("MESSAGE_RECIPIENT_UNAVAILABLE", "收件人账号不可用", 409)
    if sender.user_type == "student" and receiver.user_type == "student":
        raise MessageError(
            "MESSAGE_STUDENT_PEER_FORBIDDEN", "学生之间不能互发消息", 403
        )

    thread = await _resolve_tenant_thread(
        session,
        tenant_id,
        sender_id,
        receiver_id,
        thread_id=thread_id,
        subject=subject_clean,
    )
    now = datetime.now(UTC)
    message = Message(
        tenant_id=tenant_id,
        thread_id=thread.id,
        sender_id=sender_id,
        sender_platform_id=None,
        receiver_id=receiver_id,
        content=body,
        template_code=template_code,
        idempotency_key=key,
        request_hash=message_fingerprint(
            thread_id=thread_id,
            receiver_id=receiver_id,
            subject=subject_clean,
            content=body,
        ),
    )
    await _message_repo(session, tenant_id).add(message)
    delivery = await _queue_email_if_available(session, tenant_id, message, receiver, now)
    audit_action = "campus.message.sent" if origin == "campus" else "school.message.sent"
    audit_metadata: dict[str, object] = {
        "message_id": str(message.id),
        "thread_id": str(thread.id),
        "channel": CHANNEL_TENANT,
        "delivery_id": str(delivery.id) if delivery is not None else None,
        "email_queued": delivery is not None,
    }
    # 仅模板消息（如 FEEDBACK_REPLY）追加 template_code；普通发送的审计字段与抽取前完全一致。
    if template_code is not None:
        audit_metadata["template_code"] = template_code
    await append_audit(
        session,
        action=audit_action,
        resource_type="message",
        resource_id=str(message.id),
        actor_realm="tenant",
        actor_id=sender_id,
        tenant_id=tenant_id,
        result="success",
        metadata=audit_metadata,
        request_id=request_id,
    )
    return message, delivery


async def create_system_message_in_session(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    receiver_id: UUID,
    content: str,
    subject: str | None = None,
    idempotency_key: str,
    template_code: str | None = None,
    request_id: str | None = None,
    allow_retention_readonly_receiver: bool = False,
) -> tuple[Message, MessageDelivery | None]:
    """在调用方事务内写入一条系统站内信（M5-APV-05；发送者为系统，不借管理员账号）。

    口径：
    - `sender_id`/`sender_platform_id` 均为 NULL，线程为 TENANT 通道且 `created_by=NULL`；
    - 仅校验同租 active 收件人（显式开关时允许 retention_readonly 收件人，与终止域同口径）；
    - 幂等键走 `uq_messages_tenant_system_key` 部分唯一索引；同租同键已存在时幂等返回既有消息，不重复写审计；
      不提交，由调用方负责事务；
    - 审计 actor_realm='system'、actor_id=NULL，metadata 只含 id/通道/模板码等非敏感字段。
    """

    key = _require_idempotency_key(idempotency_key)
    body = normalize_message_content(content)
    subject_clean = normalize_subject(subject)
    existing = await _find_by_system_key(session, tenant_id, key)
    if existing is not None:
        # 同租同键系统消息已存在：幂等返回既有消息，不重复写线程/投递/outbox/审计。
        return existing, None
    receiver = await _user_repo(session, tenant_id).get(receiver_id)
    if receiver is None:
        raise MessageError("MESSAGE_RECIPIENT_NOT_FOUND", "收件人不存在", 404)
    receiver_allowed = receiver.status == "active" or (
        allow_retention_readonly_receiver and receiver.status == "retention_readonly"
    )
    if not receiver_allowed:
        raise MessageError("MESSAGE_RECIPIENT_UNAVAILABLE", "收件人账号不可用", 409)
    thread = MessageThread(
        tenant_id=tenant_id,
        channel=CHANNEL_TENANT,
        source_tenant_id=tenant_id,
        subject=subject_clean,
        created_by=None,
        created_by_platform_id=None,
    )
    await _thread_repo(session, tenant_id).add(thread)
    await session.flush()
    now = datetime.now(UTC)
    message = Message(
        tenant_id=tenant_id,
        thread_id=thread.id,
        sender_id=None,
        sender_platform_id=None,
        receiver_id=receiver_id,
        content=body,
        template_code=template_code,
        idempotency_key=key,
        request_hash=message_fingerprint(
            thread_id=None,
            receiver_id=receiver_id,
            subject=subject_clean,
            content=body,
        ),
    )
    await _message_repo(session, tenant_id).add(message)
    delivery = await _queue_email_if_available(session, tenant_id, message, receiver, now)
    audit_metadata: dict[str, object] = {
        "message_id": str(message.id),
        "thread_id": str(thread.id),
        "channel": CHANNEL_TENANT,
        "delivery_id": str(delivery.id) if delivery is not None else None,
        "email_queued": delivery is not None,
        "system": True,
    }
    if template_code is not None:
        audit_metadata["template_code"] = template_code
    await append_audit(
        session,
        action="school.message.sent",
        resource_type="message",
        resource_id=str(message.id),
        actor_realm="system",
        actor_id=None,
        tenant_id=tenant_id,
        result="success",
        metadata=audit_metadata,
        request_id=request_id,
    )
    return message, delivery


async def create_platform_message_in_session(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    platform_user_id: UUID,
    receiver_id: UUID,
    content: str,
    subject: str | None = None,
    idempotency_key: str,
    template_code: str | None = None,
    request_id: str | None = None,
    allow_retention_readonly_receiver: bool = False,
) -> tuple[Message, MessageDelivery | None]:
    """在调用方事务内写入一条 PLATFORM 通道站内信（M5-DEL-SAAS）。

    与 `send_platform_message` 的区别：不自行开事务/不校验租户 active，
    供终止平台复核等跨域业务与主状态变更同事务提交；发送者归属平台复核人，
    收件人默认仅 active，终止结果通知显式允许 retention_readonly。
    """

    key = _require_idempotency_key(idempotency_key)
    body = normalize_message_content(content)
    subject_clean = normalize_subject(subject)
    fingerprint = message_fingerprint(
        thread_id=None,
        receiver_id=receiver_id,
        subject=subject_clean,
        content=body,
    )
    existing = await _find_by_platform_key(session, tenant_id, platform_user_id, key)
    if existing is not None:
        if existing.request_hash != fingerprint:
            raise MessageError(
                "IDEMPOTENCY_KEY_REUSED",
                "该 Idempotency-Key 已用于另一条消息",
                409,
            )
        return existing, None
    receiver = await _user_repo(session, tenant_id).get(receiver_id)
    if receiver is None:
        raise MessageError("MESSAGE_RECIPIENT_NOT_FOUND", "收件人不存在", 404)
    receiver_allowed = receiver.status == "active" or (
        allow_retention_readonly_receiver and receiver.status == "retention_readonly"
    )
    if not receiver_allowed:
        raise MessageError("MESSAGE_RECIPIENT_UNAVAILABLE", "收件人账号不可用", 409)
    thread = await _resolve_platform_thread(
        session,
        tenant_id,
        platform_user_id,
        receiver_id,
        thread_id=None,
        subject=subject_clean,
    )
    now = datetime.now(UTC)
    message = Message(
        tenant_id=tenant_id,
        thread_id=thread.id,
        sender_id=None,
        sender_platform_id=platform_user_id,
        receiver_id=receiver_id,
        content=body,
        template_code=template_code,
        idempotency_key=key,
        request_hash=fingerprint,
    )
    await _message_repo(session, tenant_id).add(message)
    delivery = await _queue_email_if_available(session, tenant_id, message, receiver, now)
    audit_metadata: dict[str, object] = {
        "message_id": str(message.id),
        "thread_id": str(thread.id),
        "channel": CHANNEL_PLATFORM,
        "delivery_id": str(delivery.id) if delivery is not None else None,
        "email_queued": delivery is not None,
    }
    if template_code is not None:
        audit_metadata["template_code"] = template_code
    await append_audit(
        session,
        action="platform.message.sent",
        resource_type="message",
        resource_id=str(message.id),
        actor_realm="platform",
        actor_id=platform_user_id,
        tenant_id=tenant_id,
        result="success",
        metadata=audit_metadata,
        request_id=request_id,
    )
    return message, delivery


async def send_tenant_message(
    *,
    tenant_id: UUID,
    sender_id: UUID,
    receiver_id: UUID,
    content: str,
    subject: str | None = None,
    thread_id: UUID | None = None,
    idempotency_key: str | None,
    origin: str = "school",
    request_id: str | None = None,
) -> tuple[MessageView, bool]:
    """校方/校园 1:1 发送消息（同租户；同键同载荷重放，返回 (视图, replayed)）。"""

    key = _require_idempotency_key(idempotency_key)
    body = normalize_message_content(content)
    subject_clean = normalize_subject(subject)
    fingerprint = message_fingerprint(
        thread_id=thread_id,
        receiver_id=receiver_id,
        subject=subject_clean,
        content=body,
    )
    include_delivery = origin == "school"
    try:
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_tenant_key(session, tenant_id, sender_id, key)
            if existing is not None:
                if existing.request_hash != fingerprint:
                    raise MessageError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一条消息",
                        409,
                    )
                views = await _load_views(
                    session, tenant_id, [existing], include_delivery=include_delivery
                )
                return views[0], True

            message, _delivery = await create_tenant_message_in_session(
                session,
                tenant_id=tenant_id,
                sender_id=sender_id,
                receiver_id=receiver_id,
                content=body,
                subject=subject_clean,
                thread_id=thread_id,
                idempotency_key=key,
                template_code=None,
                origin=origin,
                request_id=request_id,
            )
            views = await _load_views(
                session, tenant_id, [message], include_delivery=include_delivery
            )
            await session.commit()
            return views[0], False
    except IntegrityError as exc:
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_tenant_key(session, tenant_id, sender_id, key)
            if existing is not None:
                if existing.request_hash != fingerprint:
                    raise MessageError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一条消息",
                        409,
                    ) from exc
                views = await _load_views(
                    session, tenant_id, [existing], include_delivery=include_delivery
                )
                return views[0], True
        raise MessageError("MESSAGE_SEND_CONFLICT", "消息发送冲突，请重试", 409) from exc


async def send_platform_message(
    *,
    tenant_id: UUID,
    platform_user_id: UUID,
    receiver_id: UUID,
    content: str,
    subject: str | None = None,
    thread_id: UUID | None = None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> tuple[MessageView, bool]:
    """平台账号向指定租户用户发送 PLATFORM 通道消息（独立平台会话校验租户后入租户事务）。"""

    key = _require_idempotency_key(idempotency_key)
    body = normalize_message_content(content)
    subject_clean = normalize_subject(subject)
    await _require_active_tenant(tenant_id)
    fingerprint = message_fingerprint(
        thread_id=thread_id,
        receiver_id=receiver_id,
        subject=subject_clean,
        content=body,
    )
    try:
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_platform_key(session, tenant_id, platform_user_id, key)
            if existing is not None:
                if existing.request_hash != fingerprint:
                    raise MessageError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一条消息",
                        409,
                    )
                views = await _load_views(
                    session, tenant_id, [existing], include_delivery=True
                )
                return views[0], True

            receiver = await _user_repo(session, tenant_id).get(receiver_id)
            if receiver is None:
                raise MessageError("MESSAGE_RECIPIENT_NOT_FOUND", "收件人不存在", 404)
            if receiver.status != "active":
                raise MessageError("MESSAGE_RECIPIENT_UNAVAILABLE", "收件人账号不可用", 409)
            thread = await _resolve_platform_thread(
                session,
                tenant_id,
                platform_user_id,
                receiver_id,
                thread_id=thread_id,
                subject=subject_clean,
            )
            now = datetime.now(UTC)
            message = Message(
                tenant_id=tenant_id,
                thread_id=thread.id,
                sender_id=None,
                sender_platform_id=platform_user_id,
                receiver_id=receiver_id,
                content=body,
                template_code=None,
                idempotency_key=key,
                request_hash=fingerprint,
            )
            await _message_repo(session, tenant_id).add(message)
            delivery = await _queue_email_if_available(
                session, tenant_id, message, receiver, now
            )
            await append_audit(
                session,
                action="platform.message.sent",
                resource_type="message",
                resource_id=str(message.id),
                actor_realm="platform",
                actor_id=platform_user_id,
                tenant_id=tenant_id,
                result="success",
                metadata={
                    "message_id": str(message.id),
                    "thread_id": str(thread.id),
                    "channel": CHANNEL_PLATFORM,
                    "delivery_id": str(delivery.id) if delivery is not None else None,
                    "email_queued": delivery is not None,
                },
                request_id=request_id,
            )
            views = await _load_views(session, tenant_id, [message], include_delivery=True)
            await session.commit()
            return views[0], False
    except IntegrityError as exc:
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_platform_key(session, tenant_id, platform_user_id, key)
            if existing is not None:
                if existing.request_hash != fingerprint:
                    raise MessageError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一条消息",
                        409,
                    ) from exc
                views = await _load_views(session, tenant_id, [existing], include_delivery=True)
                return views[0], True
        raise MessageError("MESSAGE_SEND_CONFLICT", "消息发送冲突，请重试", 409) from exc


async def _require_active_tenant(tenant_id: UUID) -> None:
    # Tenant 是平台表（非租户级），用平台连接校验目标租户存在且处于 active。
    from sqlalchemy import select

    from app.db.models.tenant import Tenant as TenantModel

    async with db_session(platform=True) as session:
        row = (
            await session.execute(
                select(TenantModel.id, TenantModel.status).where(TenantModel.id == tenant_id)
            )
        ).first()
        if row is None or row.status != "active":
            raise MessageError("MESSAGE_TENANT_NOT_FOUND", "目标学校不存在或未启用", 404)


async def list_school_messages(
    *,
    tenant_id: UUID,
    user_id: UUID,
    box: str = "inbox",
    limit: int = 20,
    cursor: str | None = None,
) -> tuple[list[MessageView], str | None]:
    """B 端消息列表：inbox（本人收到）/ sent（本人发出，含邮件投递状态）。"""

    if box not in ("inbox", "sent"):
        raise MessageError("MESSAGE_BOX_INVALID", "消息列表类型非法", 422, field="box")
    async with db_session(tenant_id=tenant_id) as session:
        extra = (
            Message.receiver_id == user_id
            if box == "inbox"
            else Message.sender_id == user_id
        )
        try:
            messages, next_cursor = await _message_repo(session, tenant_id).list_cursor(
                limit=limit, cursor=cursor, extra=extra
            )
        except CursorError as exc:
            raise MessageError("MESSAGE_CURSOR_INVALID", "分页游标非法", 400) from exc
        views = await _load_views(
            session, tenant_id, messages, include_delivery=(box == "sent")
        )
        return views, next_cursor


async def list_message_recipient_candidates(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    q: str | None = None,
    limit: int = 20,
) -> tuple[list[MessageRecipientCandidateView], bool]:
    """B 端发消息的收件人候选搜索（同租 active、排除本人，只返回 id + 显示名）。

    发送者为学生时额外排除学生账号，与发送服务「学生之间不能互发消息」规则对齐，
    避免弹窗列出必然发送失败的候选。
    """

    if limit < 1 or limit > MAX_RECIPIENT_CANDIDATES:
        raise MessageError(
            "MESSAGE_CANDIDATE_LIMIT_INVALID",
            f"候选数量需在 1–{MAX_RECIPIENT_CANDIDATES} 之间",
            422,
            field="limit",
        )
    search = (q or "").strip()
    if len(search) > MAX_CANDIDATE_QUERY_LENGTH:
        raise MessageError(
            "MESSAGE_CANDIDATE_QUERY_INVALID",
            f"搜索词不能超过 {MAX_CANDIDATE_QUERY_LENGTH} 个字符",
            422,
            field="q",
        )
    async with db_session(tenant_id=tenant_id) as session:
        actor = await _user_repo(session, tenant_id).get(actor_id)
        stmt = (
            _user_repo(session, tenant_id)
            .base_query()
            .with_only_columns(User.id, User.display_name)
            .where(User.status == "active", User.id != actor_id)
        )
        if actor is not None and actor.user_type == "student":
            stmt = stmt.where(User.user_type != "student")
        if search:
            escaped = (
                search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            stmt = stmt.where(User.display_name.ilike(f"%{escaped}%", escape="\\"))
        rows = (
            await session.execute(
                stmt.order_by(User.display_name.asc().nulls_last(), User.id.asc()).limit(limit + 1)
            )
        ).all()
        has_more = len(rows) > limit
        items = [
            MessageRecipientCandidateView(id=row[0], display_name=row[1])
            for row in rows[:limit]
        ]
        return items, has_more


async def list_campus_messages(
    *,
    tenant_id: UUID,
    user_id: UUID,
    limit: int = 20,
    cursor: str | None = None,
) -> tuple[list[MessageView], str | None]:
    """C 端消息列表：仅本人收到的站内信（C 端已读二期，不返回投递状态）。"""

    async with db_session(tenant_id=tenant_id) as session:
        try:
            messages, next_cursor = await _message_repo(session, tenant_id).list_cursor(
                limit=limit,
                cursor=cursor,
                extra=Message.receiver_id == user_id,
            )
        except CursorError as exc:
            raise MessageError("MESSAGE_CURSOR_INVALID", "分页游标非法", 400) from exc
        views = await _load_views(session, tenant_id, messages, include_delivery=False)
        return views, next_cursor


async def list_platform_messages(
    *,
    tenant_id: UUID,
    platform_user_id: UUID,
    limit: int = 20,
    cursor: str | None = None,
) -> tuple[list[MessageView], str | None]:
    """平台发送记录：指定租户内由当前平台账号发出的 PLATFORM 通道消息。"""

    await _require_active_tenant(tenant_id)
    async with db_session(tenant_id=tenant_id) as session:
        try:
            messages, next_cursor = await _message_repo(session, tenant_id).list_cursor(
                limit=limit,
                cursor=cursor,
                extra=Message.sender_platform_id == platform_user_id,
            )
        except CursorError as exc:
            raise MessageError("MESSAGE_CURSOR_INVALID", "分页游标非法", 400) from exc
        views = await _load_views(session, tenant_id, messages, include_delivery=True)
        return views, next_cursor


async def mark_message_read(
    *,
    tenant_id: UUID,
    user_id: UUID,
    message_id: UUID,
    request_id: str | None = None,
) -> tuple[MessageView, bool]:
    """B 端标记已读（仅收件人；首次写审计，重复调用幂等返回 (视图, changed)）。"""

    async with db_session(tenant_id=tenant_id) as session:
        message = await _message_repo(session, tenant_id).get(
            message_id, with_for_update=True
        )
        if message is None or message.receiver_id != user_id:
            raise MessageError("MESSAGE_NOT_FOUND", "消息不存在", 404)
        changed = message.read_at is None
        if changed:
            message.read_at = datetime.now(UTC)
            await append_audit(
                session,
                action="school.message.read",
                resource_type="message",
                resource_id=str(message.id),
                actor_realm="tenant",
                actor_id=user_id,
                tenant_id=tenant_id,
                result="success",
                metadata={
                    "message_id": str(message.id),
                    "thread_id": str(message.thread_id),
                },
                request_id=request_id,
            )
            views = await _load_views(session, tenant_id, [message], include_delivery=False)
            await session.commit()
            return views[0], changed
        views = await _load_views(session, tenant_id, [message], include_delivery=False)
        return views[0], changed


async def _reset_delivery_for_resend(
    session: AsyncSession,
    tenant_id: UUID,
    message: Message,
    delivery: MessageDelivery,
    now: datetime,
) -> None:
    receiver = await _user_repo(session, tenant_id).get(message.receiver_id)
    if receiver is None or not (receiver.email or "").strip():
        raise MessageError(
            "MESSAGE_RECIPIENT_EMAIL_MISSING", "收件人未登记可用邮箱，无法重发邮件", 409
        )
    if delivery.status != "DEAD":
        raise MessageError(
            "MESSAGE_DELIVERY_NOT_DEAD", "只有死信状态的邮件可以重发", 409
        )
    delivery.status = "PENDING"
    delivery.attempts = 0
    delivery.next_retry_at = now
    delivery.last_error = None
    delivery.sent_at = None
    delivery.provider_message_id = None
    await _outbox_repo(session, tenant_id).add(
        OutboxEvent(
            tenant_id=tenant_id,
            event_type=EVENT_MESSAGE_EMAIL,
            payload_json={
                "delivery_id": str(delivery.id),
                "message_id": str(message.id),
            },
            status="PENDING",
            attempts=0,
            next_retry_at=now,
        )
    )


async def resend_message_delivery(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    message_id: UUID,
    delivery_id: UUID,
    request_id: str | None = None,
) -> DeliveryView:
    """B 端发送者重发死信邮件（仅本人消息、仅 DEAD；追加新 outbox 事件）。"""

    async with db_session(tenant_id=tenant_id) as session:
        message = await _message_repo(session, tenant_id).get(
            message_id, with_for_update=True
        )
        if message is None or message.sender_id != actor_id:
            raise MessageError("MESSAGE_NOT_FOUND", "消息不存在", 404)
        delivery = await _delivery_repo(session, tenant_id).get(
            delivery_id, with_for_update=True
        )
        if delivery is None or delivery.message_id != message.id:
            raise MessageError("MESSAGE_DELIVERY_NOT_FOUND", "投递记录不存在", 404)
        now = datetime.now(UTC)
        await _reset_delivery_for_resend(session, tenant_id, message, delivery, now)
        await append_audit(
            session,
            action="school.message.resend",
            resource_type="message",
            resource_id=str(message.id),
            actor_realm="tenant",
            actor_id=actor_id,
            tenant_id=tenant_id,
            result="success",
            metadata={
                "message_id": str(message.id),
                "delivery_id": str(delivery.id),
                "channel": delivery.channel,
            },
            request_id=request_id,
        )
        await session.commit()
        return _delivery_view(delivery)


async def resend_platform_message_delivery(
    *,
    tenant_id: UUID,
    platform_user_id: UUID,
    message_id: UUID,
    delivery_id: UUID,
    request_id: str | None = None,
) -> DeliveryView:
    """平台发送者重发自己发出的 PLATFORM 消息的死信邮件。"""

    await _require_active_tenant(tenant_id)
    async with db_session(tenant_id=tenant_id) as session:
        message = await _message_repo(session, tenant_id).get(
            message_id, with_for_update=True
        )
        if message is None or message.sender_platform_id != platform_user_id:
            raise MessageError("MESSAGE_NOT_FOUND", "消息不存在", 404)
        delivery = await _delivery_repo(session, tenant_id).get(
            delivery_id, with_for_update=True
        )
        if delivery is None or delivery.message_id != message.id:
            raise MessageError("MESSAGE_DELIVERY_NOT_FOUND", "投递记录不存在", 404)
        now = datetime.now(UTC)
        await _reset_delivery_for_resend(session, tenant_id, message, delivery, now)
        await append_audit(
            session,
            action="platform.message.resend",
            resource_type="message",
            resource_id=str(message.id),
            actor_realm="platform",
            actor_id=platform_user_id,
            tenant_id=tenant_id,
            result="success",
            metadata={
                "message_id": str(message.id),
                "delivery_id": str(delivery.id),
                "channel": delivery.channel,
            },
            request_id=request_id,
        )
        await session.commit()
        return _delivery_view(delivery)


async def record_message_denied(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    actor_realm: str,
    action: str,
    code: str,
    message_id: UUID | None = None,
    thread_id: UUID | None = None,
    request_id: str | None = None,
) -> None:
    """独立事务写消息越权/冲突拒绝审计（best-effort；不落正文/邮箱）。"""

    flushed = False
    resource_id = message_id or thread_id
    try:
        async with db_session(tenant_id=tenant_id) as session:
            await append_audit(
                session,
                action=action,
                resource_type="message",
                resource_id=str(resource_id) if resource_id is not None else None,
                actor_realm=actor_realm,
                actor_id=actor_id,
                tenant_id=tenant_id,
                result="denied",
                metadata={
                    "code": code,
                    "message_id": str(message_id) if message_id is not None else None,
                    "thread_id": str(thread_id) if thread_id is not None else None,
                },
                request_id=request_id,
            )
            flushed = True
    except Exception as exc:  # 审计故障不得放行或阻断业务拒绝
        if flushed:
            record_audit_write_failure(action)
        logger.warning(
            "消息拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
            extra={"message_id": str(message_id) if message_id is not None else None},
        )


async def record_platform_message_denied(
    *,
    tenant_id: UUID | None,
    platform_user_id: UUID,
    action: str,
    code: str,
    message_id: UUID | None = None,
    thread_id: UUID | None = None,
    request_id: str | None = None,
) -> None:
    """平台通道拒绝审计（平台会话；目标租户无效时落库 tenant_id=None，目标仍保留在 metadata）。"""

    audit_tenant_id = None if code == "MESSAGE_TENANT_NOT_FOUND" else tenant_id
    flushed = False
    try:
        async with db_session(platform=True) as session:
            await append_audit(
                session,
                action=action,
                resource_type="message",
                resource_id=str(message_id or thread_id) if (message_id or thread_id) else None,
                actor_realm="platform",
                actor_id=platform_user_id,
                tenant_id=audit_tenant_id,
                result="denied",
                metadata={
                    "code": code,
                    "target_tenant_id": str(tenant_id) if tenant_id is not None else None,
                    "message_id": str(message_id) if message_id is not None else None,
                    "thread_id": str(thread_id) if thread_id is not None else None,
                },
                request_id=request_id,
            )
            flushed = True
    except Exception as exc:
        if flushed:
            record_audit_write_failure(action)
        logger.warning(
            "平台消息拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
            extra={"platform_user_id": str(platform_user_id)},
        )