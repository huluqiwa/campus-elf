"""消息邮件 outbox 投递任务（M5 MSG-02；`docs/design-briefs/M5-MSG-01-04.md`）。

状态机：

- `PENDING → SENDING → SENT` 成功；
- 失败：若当前尝试次数 < 4，`SENDING → RETRY`，指数退避 60/120/240 秒；
- 第 4 次失败：`SENDING → DEAD`，可由发送者在 B 端人工重发（重置 delivery 并追加新 outbox 事件）；
- `SENDING` 超过 5 分钟未回写（worker 崩溃）：看门狗重置为 `RETRY`（达到上限则 `DEAD`）。

领取阶段提交事务后、在事务外调用 SMTP；投递结果只记录异常类型名，不记录收件邮箱、
消息正文或 SMTP 响应原文。
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select

from app.config import get_settings
from app.db.models.identity import User
from app.db.models.message import (
    EVENT_MESSAGE_EMAIL,
    Message,
    MessageDelivery,
    MessageThread,
    OutboxEvent,
)
from app.db.models.tenant import Tenant
from app.db.repository import ScopeBypass, TenantScopedRepository
from app.db.session import db_session
from app.integrations.mail import Mailer, build_mailer
from app.messaging.service import (
    MAX_EMAIL_ATTEMPTS,
    retry_delay_seconds,
    safe_delivery_error,
)

logger = logging.getLogger(__name__)

STALE_SENDING_AFTER = timedelta(minutes=5)
DEFAULT_EMAIL_SUBJECT = "校园陪伴精灵新消息"

_BYPASS = ScopeBypass(
    reason="消息 outbox 调度按租户逐户处理，租户边界由显式 tenant_id + FORCE RLS 保证"
)


@dataclass(slots=True)
class DispatchSummary:
    sent: int = 0
    retry: int = 0
    dead: int = 0
    recovered: int = 0
    skipped: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "sent": self.sent,
            "retry": self.retry,
            "dead": self.dead,
            "recovered": self.recovered,
            "skipped": self.skipped,
        }


@dataclass(frozen=True, slots=True)
class _Claim:
    tenant_id: UUID
    event_id: UUID
    delivery_id: UUID
    to_email: str
    subject: str
    body: str
    attempt: int


def _repo(
    session: Any, model: type[Any], tenant_id: UUID
) -> TenantScopedRepository[Any]:
    return TenantScopedRepository(session, model, tenant_id, scope=_BYPASS)


def _payload_uuid(payload: Any, key: str) -> UUID | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get(key)
    if not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


def _safe_subject(subject: str | None) -> str:
    if not subject:
        return DEFAULT_EMAIL_SUBJECT
    cleaned = subject.replace("\r", " ").replace("\n", " ").strip()
    return cleaned[:200] if cleaned else DEFAULT_EMAIL_SUBJECT


def _render_email_body(content: str) -> str:
    return (
        "你好：\n\n"
        "你有一条新的校园陪伴精灵消息：\n\n"
        f"{content}\n\n"
        "请登录校园陪伴精灵查看。此邮件由系统自动发送，请勿直接回复。\n"
    )


async def dispatch_due_messages(
    *,
    mailer: Mailer | None = None,
    now: datetime | None = None,
    limit: int = 50,
) -> DispatchSummary:
    """跨租户扫描到期的消息邮件 outbox 并投递（供 cron / 测试直接调用）。"""

    resolved_now = now or datetime.now(UTC)
    summary = DispatchSummary()
    active_mailer = mailer or build_mailer(get_settings())
    async with db_session(platform=True) as session:
        tenant_ids = list(
            (
                await session.execute(select(Tenant.id).where(Tenant.status == "active"))
            ).scalars().all()
        )
    for tenant_id in tenant_ids:
        await _recover_stale_sending(
            tenant_id=tenant_id, now=resolved_now, summary=summary
        )
        claims = await _claim_due_events(
            tenant_id=tenant_id, now=resolved_now, limit=limit, summary=summary
        )
        for claim in claims:
            error: BaseException | None = None
            try:
                await active_mailer.send(
                    to=claim.to_email, subject=claim.subject, body=claim.body
                )
            except Exception as exc:  # SMTP/网络错误统一进入重试或死信
                error = exc
            await _finish_claim(claim=claim, error=error, now=resolved_now, summary=summary)
    return summary


async def _recover_stale_sending(
    *, tenant_id: UUID, now: datetime, summary: DispatchSummary
) -> None:
    cutoff = now - STALE_SENDING_AFTER
    async with db_session(tenant_id=tenant_id) as session:
        events = list(
            (
                await session.execute(
                    _repo(session, OutboxEvent, tenant_id)
                    .base_query()
                    .where(
                        OutboxEvent.event_type == EVENT_MESSAGE_EMAIL,
                        OutboxEvent.status == "SENDING",
                        OutboxEvent.updated_at < cutoff,
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if not events:
            return
        for event in events:
            delivery_id = _payload_uuid(event.payload_json, "delivery_id")
            delivery = (
                await _repo(session, MessageDelivery, tenant_id).get(
                    delivery_id, with_for_update=True
                )
                if delivery_id is not None
                else None
            )
            if event.attempts >= MAX_EMAIL_ATTEMPTS:
                event.status = "DEAD"
                event.processed_at = now
                event.next_retry_at = now
                event.last_error = "SENDING_TIMEOUT"
                if delivery is not None and delivery.status == "SENDING":
                    delivery.status = "DEAD"
                    delivery.last_error = "SENDING_TIMEOUT"
                    delivery.next_retry_at = now
            else:
                event.status = "RETRY"
                event.next_retry_at = now
                event.last_error = "SENDING_TIMEOUT"
                if delivery is not None and delivery.status == "SENDING":
                    delivery.status = "RETRY"
                    delivery.next_retry_at = now
                    delivery.last_error = "SENDING_TIMEOUT"
            summary.recovered += 1
        await session.commit()


async def _claim_due_events(
    *, tenant_id: UUID, now: datetime, limit: int, summary: DispatchSummary
) -> list[_Claim]:
    claims: list[_Claim] = []
    async with db_session(tenant_id=tenant_id) as session:
        events = list(
            (
                await session.execute(
                    _repo(session, OutboxEvent, tenant_id)
                    .base_query()
                    .where(
                        OutboxEvent.event_type == EVENT_MESSAGE_EMAIL,
                        OutboxEvent.status.in_(("PENDING", "RETRY")),
                        OutboxEvent.next_retry_at <= now,
                    )
                    .order_by(OutboxEvent.next_retry_at.asc(), OutboxEvent.created_at.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            )
            .scalars()
            .all()
        )
        if not events:
            return []
        for event in events:
            delivery_id = _payload_uuid(event.payload_json, "delivery_id")
            message_id = _payload_uuid(event.payload_json, "message_id")
            if delivery_id is None or message_id is None:
                event.status = "DEAD"
                event.processed_at = now
                event.last_error = "INVALID_PAYLOAD"
                summary.dead += 1
                continue
            delivery = await _repo(session, MessageDelivery, tenant_id).get(
                delivery_id, with_for_update=True
            )
            if delivery is None:
                event.status = "DEAD"
                event.processed_at = now
                event.last_error = "DELIVERY_MISSING"
                summary.dead += 1
                continue
            if delivery.status in ("SENT", "DEAD"):
                event.status = delivery.status
                event.processed_at = now
                summary.skipped += 1
                continue
            if delivery.status not in ("PENDING", "RETRY"):
                event.status = "DEAD"
                event.processed_at = now
                event.last_error = "DELIVERY_NOT_SENDABLE"
                summary.skipped += 1
                continue
            message = await _repo(session, Message, tenant_id).get(message_id)
            if message is None:
                event.status = "DEAD"
                event.processed_at = now
                event.last_error = "MESSAGE_MISSING"
                delivery.status = "DEAD"
                delivery.last_error = "MESSAGE_MISSING"
                delivery.next_retry_at = now
                summary.dead += 1
                continue
            receiver = await _repo(session, User, tenant_id).get(message.receiver_id)
            to_email = (receiver.email or "").strip() if receiver is not None else ""
            if not to_email:
                event.attempts += 1
                event.status = "DEAD"
                event.processed_at = now
                event.last_error = "RECIPIENT_EMAIL_MISSING"
                delivery.attempts = event.attempts
                delivery.status = "DEAD"
                delivery.last_error = "RECIPIENT_EMAIL_MISSING"
                delivery.next_retry_at = now
                summary.dead += 1
                continue
            thread = await _repo(session, MessageThread, tenant_id).get(message.thread_id)
            subject = _safe_subject(thread.subject if thread is not None else None)
            event.attempts += 1
            event.status = "SENDING"
            event.last_error = None
            delivery.attempts = event.attempts
            delivery.status = "SENDING"
            delivery.next_retry_at = now
            delivery.last_error = None
            claims.append(
                _Claim(
                    tenant_id=tenant_id,
                    event_id=event.id,
                    delivery_id=delivery.id,
                    to_email=to_email,
                    subject=subject,
                    body=_render_email_body(message.content),
                    attempt=event.attempts,
                )
            )
        await session.commit()
    return claims


async def _finish_claim(
    *, claim: _Claim, error: BaseException | None, now: datetime, summary: DispatchSummary
) -> None:
    async with db_session(tenant_id=claim.tenant_id) as session:
        event = await _repo(session, OutboxEvent, claim.tenant_id).get(
            claim.event_id, with_for_update=True
        )
        delivery = await _repo(session, MessageDelivery, claim.tenant_id).get(
            claim.delivery_id, with_for_update=True
        )
        if (
            event is None
            or delivery is None
            or event.status != "SENDING"
            or delivery.status != "SENDING"
        ):
            summary.skipped += 1
            return
        if error is None:
            delivery.status = "SENT"
            delivery.sent_at = now
            delivery.last_error = None
            delivery.next_retry_at = None
            delivery.provider_message_id = f"local-{uuid4().hex[:24]}"
            event.status = "SENT"
            event.processed_at = now
            event.last_error = None
            summary.sent += 1
        else:
            error_text = safe_delivery_error(error)
            if claim.attempt >= MAX_EMAIL_ATTEMPTS:
                delivery.status = "DEAD"
                delivery.last_error = error_text
                delivery.next_retry_at = now
                event.status = "DEAD"
                event.last_error = error_text
                event.processed_at = now
                summary.dead += 1
            else:
                next_at = now + timedelta(seconds=retry_delay_seconds(claim.attempt))
                delivery.status = "RETRY"
                delivery.last_error = error_text
                delivery.next_retry_at = next_at
                event.status = "RETRY"
                event.last_error = error_text
                event.next_retry_at = next_at
                summary.retry += 1
        await session.commit()


async def process_message_outbox(ctx: dict[str, Any]) -> dict[str, int]:
    """Arq cron 入口：每分钟投递到期的消息邮件。"""

    mailer = ctx.get("mailer") if isinstance(ctx, dict) else None
    summary = await dispatch_due_messages(mailer=mailer)
    logger.info("message outbox dispatch: %s", summary.as_dict())
    return summary.as_dict()