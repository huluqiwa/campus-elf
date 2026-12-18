"""AI 反馈域服务（M4-AI05）：提交/匿名化/快照加密/B 端处理。

所有函数在 `db_session(tenant_id=...)` 上下文中执行（租户定域 + RLS）；
审计与业务写同事务提交（清空端点先例）。

加密（D2）：快照 AES-256-GCM，复用 `ENCRYPTION_KEK`，AAD=`ai_feedback:{tenant}:{feedback}`
与 MFA（mfa:）/身份证（idcard:）同 KEK 不同 AAD 域——跨域密文不可解（AAD 绑定）。
脱敏（卡 3 / 第 1 轮审查 Minor-2）：comment 提交走**专用脱敏**（仅身份证/密钥/
内网地址）——不套输出扫描全套（REF_MARKER/XSS 属 AI 回答红线，会改写用户反馈
原文；手机号属「自身 PII 放行」AI-09 卡 4-A 口径）。
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import tuple_
from sqlalchemy.exc import IntegrityError

from app.audit.writer import append_audit
from app.db.models.ai import (
    AiFeedback,
    AiFeedbackReply,
    ChatTrace,
    Conversation,
    ConversationMessage,
)
from app.db.repository import CursorError, ScopeBypass, TenantScopedRepository, decode_cursor
from app.db.session import db_session
from app.harness.guards.rules import (
    INTERNAL_ADDR_PATTERNS,
    PII_PATTERNS,
    SECRET_PATTERNS,
)
from app.messaging.service import MessageError, create_tenant_message_in_session
from app.security.encryption import SecretDecryptError, decrypt_secret, encrypt_secret

RATING_VALUES = frozenset({"helpful", "unhelpful"})
REASON_TAGS = frozenset({"inaccurate", "irrelevant", "outdated", "harmful", "other"})
COMMENT_MAX_CHARS = 500
REPLY_MAX_CHARS = 1000
FEEDBACK_REPLY_TEMPLATE = "FEEDBACK_REPLY"
FEEDBACK_REPLY_SUBJECT = "关于你提交的反馈的答复"

_STATUS_SUBMITTED = "submitted"
_STATUS_HANDLED = "handled"
_STATUS_ANONYMIZED = "anonymized"

# 通知失败可降级为「答复成功但不投递」的消息错误码；其余（如通道/线程越界）必须冒泡。
_NOTIFY_SKIP_CODES = frozenset({
    "MESSAGE_RECIPIENT_NOT_FOUND",
    "MESSAGE_RECIPIENT_UNAVAILABLE",
    "MESSAGE_SELF_SEND_FORBIDDEN",
    "MESSAGE_SENDER_UNAVAILABLE",
})


@dataclass(frozen=True, slots=True)
class ReplyResult:
    """答复结果（站内信回执 + 反馈状态），供 API 层直接拼响应。"""

    reply_id: UUID
    message_id: UUID | None
    notified: bool
    status: str


class FeedbackError(ValueError):
    """反馈域领域异常（code 由端点层映射 HTTP 状态）。"""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def feedback_aad(tenant_id: UUID | str, feedback_id: UUID | str) -> bytes:
    """快照密文的附加认证数据（D2：绑定 tenant + feedback 行）。"""

    return f"ai_feedback:{tenant_id}:{feedback_id}".encode()


# 反馈通道专用脱敏规则（第 1 轮审查 Minor-2）：仅身份证/密钥/内网地址——
# 不套用输出扫描全套（REF_MARKER/XSS 属 AI 回答红线，套用会改写用户反馈原文；
# 手机号属「自身 PII 放行」——AI-09 卡 4-A 口径）
_REDACT_COMPILED: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    [(p, "output.pii_idcard") for p in PII_PATTERNS]
    + [(p, "output.secret") for p in SECRET_PATTERNS]  # nosec B105——规则名非密码
    + [(p, "output.internal_addr") for p in INTERNAL_ADDR_PATTERNS]
)


def redact_comment(comment: str) -> str:
    """comment 提交脱敏（卡 3）：仅清除身份证/密钥/内网地址三类。

    不拦截、不改写其他内容（反馈是用户表达通道；引用标记/XSS 等输出红线
    不适用于用户输入文本）。
    """

    redacted = comment
    for pattern, rule in _REDACT_COMPILED:
        redacted = pattern.sub(f"[REDACTED:{rule}]", redacted)
    return redacted


def encrypt_snapshot(payload: dict[str, Any], *, kek: bytes, tenant_id: UUID, feedback_id: UUID) -> str:
    """快照 JSON → AES-256-GCM 密文（AAD 绑定 tenant+feedback）。"""

    return encrypt_secret(
        json.dumps(payload, ensure_ascii=False), kek=kek, aad=feedback_aad(tenant_id, feedback_id),
    )


def decrypt_snapshot(token: str, *, kek: bytes, tenant_id: UUID, feedback_id: UUID) -> dict[str, Any]:
    """快照密文 → JSON（AAD 不符 → SecretDecryptError → 上层 404/500）。"""

    payload: dict[str, Any] = json.loads(
        decrypt_secret(token, kek=kek, aad=feedback_aad(tenant_id, feedback_id))
    )
    return payload


def _validate_payload(rating: str, reason_tags: list[str], comment: str | None) -> str:
    """提交载荷校验（卡 5 枚举 + comment 上限）；返回脱敏后的 comment。"""

    if rating not in RATING_VALUES:
        raise FeedbackError("FEEDBACK_RATING_INVALID")
    unknown = set(reason_tags) - REASON_TAGS
    if unknown:
        raise FeedbackError("FEEDBACK_TAGS_INVALID")
    if comment is not None and len(comment) > COMMENT_MAX_CHARS:
        raise FeedbackError("FEEDBACK_COMMENT_TOO_LONG")
    return redact_comment(comment) if comment else ""


async def submit_feedback(
    *,
    tenant_id: UUID,
    user_id: UUID,
    conversation_id: UUID,
    turn_id: UUID,
    trace_id: str,
    rating: str,
    reason_tags: list[str],
    comment: str | None,
    kek: bytes,
) -> tuple[UUID, bool]:
    """提交反馈（A1：consent_at 服务端记录 + 三 id 归属校验 + 幂等重放）。

    返回 (feedback_id, replayed)；replayed=True 表示同 (conversation, turn) 已有
    反馈（幂等重放，返回既有行——KB 上传先例）。
    """

    clean_comment = _validate_payload(rating, reason_tags, comment)
    unique_tags = sorted(set(reason_tags))
    async with db_session(tenant_id=tenant_id) as session:
        # 归属校验（D5）先行——幂等重放查询必须带 user_id 谓词（第 1 轮审查
        # Major-1：无谓词时同租他人拿到 conversation+turn 两 UUID 可探测
        # feedback_id 存在性，绕过 D5 的 404 语义）
        conv_repo = TenantScopedRepository(
            session, Conversation, tenant_id,
            scope=ScopeBypass(reason="AI 反馈：归属校验（会话本人）"),
        )
        conv = await conv_repo.get(conversation_id)
        if conv is None or conv.user_id != user_id:
            raise FeedbackError("FEEDBACK_TARGET_NOT_FOUND")
        trace_repo = TenantScopedRepository(
            session, ChatTrace, tenant_id,
            scope=ScopeBypass(reason="AI 反馈：归属校验（回合 trace 属本人会话）"),
        )
        trace_row = (
            await session.execute(
                trace_repo.base_query().where(
                    ChatTrace.turn_id == turn_id,
                    ChatTrace.conversation_id == conversation_id,
                    ChatTrace.user_id == user_id,
                )
            )
        ).scalars().first()
        if trace_row is None:
            raise FeedbackError("FEEDBACK_TARGET_NOT_FOUND")

        # 幂等重放（卡 2）：仅本人已有反馈才重放；Major-2 补审计（重放意图留痕）
        repo = TenantScopedRepository(
            session, AiFeedback, tenant_id,
            scope=ScopeBypass(reason="AI 反馈：本人对自身会话回合的反馈"),
        )
        existing = (
            await session.execute(
                repo.base_query().where(
                    AiFeedback.conversation_id == conversation_id,
                    AiFeedback.turn_id == turn_id,
                    AiFeedback.user_id == user_id,
                )
            )
        ).scalars().first()
        if existing is not None:
            await append_audit(
                session,
                action="campus.feedback.create",
                resource_type="ai_feedback",
                resource_id=str(existing.id),
                actor_realm="tenant",
                actor_id=user_id,
                tenant_id=tenant_id,
                result="success",
                metadata={"rating": rating, "replayed": True},
            )
            await session.commit()
            return existing.id, True

        # 快照（D1）：被反馈轮问/答/引用（trace_id 定位 conversation_messages）
        msg_repo = TenantScopedRepository(
            session, ConversationMessage, tenant_id,
            scope=ScopeBypass(reason="AI 反馈：读取本人会话被反馈轮消息构建快照"),
        )
        messages = (
            await session.execute(
                msg_repo.base_query()
                .where(
                    ConversationMessage.trace_id == trace_id,
                    ConversationMessage.conversation_id == conversation_id,
                    ConversationMessage.status != "deleted",
                )
                .order_by(ConversationMessage.created_at.asc())
            )
        ).scalars().all()
        if not messages:
            # trace_id 与会话消息对不上（客户端传错）→ 目标不存在语义（404）
            raise FeedbackError("FEEDBACK_TARGET_NOT_FOUND")
        question = next((m.content for m in messages if m.role == "user"), "")
        assistant_msg = next((m for m in messages if m.role == "assistant"), None)
        answer = assistant_msg.content if assistant_msg is not None else ""
        citations = list(assistant_msg.citations_json or []) if assistant_msg is not None else []

        feedback_id = uuid4()
        snapshot_enc = encrypt_snapshot(
            {"question": question, "answer": answer, "citations": citations},
            kek=kek, tenant_id=tenant_id, feedback_id=feedback_id,
        )
        feedback = AiFeedback(
            id=feedback_id,
            tenant_id=tenant_id,
            user_id=user_id,
            conversation_id=conversation_id,
            turn_id=turn_id,
            message_id=assistant_msg.id if assistant_msg is not None else None,
            trace_id=trace_id,
            rating=rating,
            reason_tags=unique_tags,
            comment=clean_comment or None,
            content_snapshot_enc=snapshot_enc,
            status=_STATUS_SUBMITTED,
        )
        session.add(feedback)
        try:
            await session.flush()
        except IntegrityError:
            # 并发同键双写 / 匿名化旧行占位（用户删除后对同轮重新提交——第 1 轮
            # 审查 Minor-5：唯一键禁止新插，「复活行」会写回 user_id 破坏断链
            # 不变量）→ 显式 409，语义决策随 TD-343
            await session.rollback()
            raise FeedbackError("FEEDBACK_ALREADY_EXISTS") from None
        await append_audit(
            session,
            action="campus.feedback.create",
            resource_type="ai_feedback",
            resource_id=str(feedback_id),
            actor_realm="tenant",
            actor_id=user_id,
            tenant_id=tenant_id,
            result="success",
            metadata={"rating": rating, "replayed": False},
        )
        await session.commit()
        return feedback.id, False


async def anonymize_feedback(
    *, tenant_id: UUID, user_id: UUID, feedback_id: UUID,
) -> None:
    """匿名化本人反馈（A6）：user_id 置空 + comment/快照清除 + status=anonymized。

    身份断链语义（第 1 轮实现注记，偏离简报原「已匿名化再删 → 200」）：匿名化
    后 user_id 已置空，**任何人（含原本人）再删一律 404**——保留「删除者名单」
    反而违背断链目的；幂等体现在效果层面（重复删除无可再清）。
    他人/不存在 → FEEDBACK_TARGET_NOT_FOUND（404）。
    """

    async with db_session(tenant_id=tenant_id) as session:
        repo = TenantScopedRepository(
            session, AiFeedback, tenant_id,
            scope=ScopeBypass(reason="AI 反馈：本人自助删除（匿名化）"),
        )
        feedback = await repo.get(feedback_id)
        if feedback is None or feedback.user_id != user_id:
            raise FeedbackError("FEEDBACK_TARGET_NOT_FOUND")
        if feedback.status == _STATUS_ANONYMIZED:
            raise FeedbackError("FEEDBACK_TARGET_NOT_FOUND")
        feedback.user_id = None
        feedback.comment = None
        feedback.content_snapshot_enc = None
        feedback.status = _STATUS_ANONYMIZED
        await append_audit(
            session,
            action="campus.feedback.delete",
            resource_type="ai_feedback",
            resource_id=str(feedback_id),
            actor_realm="tenant",
            actor_id=user_id,
            tenant_id=tenant_id,
            result="success",
            metadata={"anonymized": True},
        )
        await session.commit()


async def mark_handled(
    *, tenant_id: UUID, handler_id: UUID, feedback_id: UUID,
) -> bool:
    """标记已处理（A4）：submitted → handled 状态机；幂等（已处理返回 False）。"""

    async with db_session(tenant_id=tenant_id) as session:
        repo = TenantScopedRepository(
            session, AiFeedback, tenant_id,
            scope=ScopeBypass(reason="B 端反馈处理：校方授权管理员（school.feedback.update）"),
        )
        feedback = await repo.get(feedback_id)
        if feedback is None:
            raise FeedbackError("FEEDBACK_TARGET_NOT_FOUND")
        if feedback.status == _STATUS_HANDLED:
            return False
        if feedback.status == _STATUS_ANONYMIZED:
            raise FeedbackError("FEEDBACK_ANONYMIZED")
        feedback.status = _STATUS_HANDLED
        feedback.handled_by = handler_id
        feedback.handled_at = datetime.now(UTC)
        await append_audit(
            session,
            action="school.feedback.handled",
            resource_type="ai_feedback",
            resource_id=str(feedback_id),
            actor_realm="tenant",
            actor_id=handler_id,
            tenant_id=tenant_id,
            result="success",
            metadata={},
        )
        await session.commit()
        return True


async def reply_feedback(
    *, tenant_id: UUID, sender_id: UUID, feedback_id: UUID, content: str,
) -> ReplyResult:
    """答复反馈（M5-MSG-05）：答复 + 状态推进 + 站内信通知同一事务。

    - 状态：`submitted → handled` 并记录答复人为处理人；已 `handled` 保留首次处理人；
    - 通知：站内信正文即答复正文（`template_code='FEEDBACK_REPLY'`），作者有邮箱时
      同事务进入邮件 outbox；作者账号不存在/非 active 时答复仍成功，审计记
      `notified=false` 与跳过原因；
    - 匿名化反馈不可答复（409 语义）；任何失败都不产生半条答复或半条消息。
    """

    body = content.strip() if isinstance(content, str) else ""
    if not body or len(body) > REPLY_MAX_CHARS:
        raise FeedbackError("FEEDBACK_REPLY_INVALID")
    async with db_session(tenant_id=tenant_id) as session:
        repo = TenantScopedRepository(
            session, AiFeedback, tenant_id,
            scope=ScopeBypass(reason="B 端反馈答复：校方授权管理员（school.feedback.update）"),
        )
        feedback = await repo.get(feedback_id)
        if feedback is None:
            raise FeedbackError("FEEDBACK_TARGET_NOT_FOUND")
        if feedback.status == _STATUS_ANONYMIZED:
            raise FeedbackError("FEEDBACK_ANONYMIZED")
        # 主键由数据库默认 gen_random_uuid() 生成，Python 侧赋值前为 None；消息幂等键
        # 依赖 reply_id，必须在 add 之前显式生成（否则键恒为 feedback-reply-None）。
        reply_id = uuid4()
        reply = AiFeedbackReply(
            id=reply_id,
            tenant_id=tenant_id,
            feedback_id=feedback_id,
            sender_id=sender_id,
            content=body,
        )
        session.add(reply)

        handled_now = False
        if feedback.status == _STATUS_SUBMITTED:
            feedback.status = _STATUS_HANDLED
            feedback.handled_by = sender_id
            feedback.handled_at = datetime.now(UTC)
            handled_now = True

        message_id: UUID | None = None
        delivery_id: UUID | None = None
        email_queued = False
        notify_skipped_reason: str | None = None
        if feedback.user_id is None:
            # 防御分支：匿名化反馈在上方已 409，正常路径不会命中；保留以防未来状态扩展。
            notify_skipped_reason = "FEEDBACK_AUTHOR_MISSING"
        else:
            try:
                message, delivery = await create_tenant_message_in_session(
                    session,
                    tenant_id=tenant_id,
                    sender_id=sender_id,
                    receiver_id=feedback.user_id,
                    content=body,
                    subject=FEEDBACK_REPLY_SUBJECT,
                    idempotency_key=f"feedback-reply-{reply_id}",
                    template_code=FEEDBACK_REPLY_TEMPLATE,
                )
            except MessageError as exc:
                if exc.code not in _NOTIFY_SKIP_CODES:
                    raise
                # 发送者/收件人账号不可用或本人答复本人：答复照常结单，但不投递（审计留痕）
                notify_skipped_reason = exc.code
            else:
                message_id = message.id
                if delivery is not None:
                    delivery_id = delivery.id
                    email_queued = True

        await append_audit(
            session,
            action="school.feedback.replied",
            resource_type="ai_feedback",
            resource_id=str(feedback_id),
            actor_realm="tenant",
            actor_id=sender_id,
            tenant_id=tenant_id,
            result="success",
            metadata={
                "reply_id": str(reply_id),
                "message_id": str(message_id) if message_id is not None else None,
                "delivery_id": str(delivery_id) if delivery_id is not None else None,
                "email_queued": email_queued,
                "notified": message_id is not None,
                "notify_skipped_reason": notify_skipped_reason,
                "handled_now": handled_now,
                "status": feedback.status,
            },
        )
        await session.commit()
        return ReplyResult(
            reply_id=reply_id,
            message_id=message_id,
            notified=message_id is not None,
            status=feedback.status,
        )


async def get_feedback_detail(
    *, tenant_id: UUID, feedback_id: UUID, kek: bytes,
) -> dict[str, Any]:
    """B 端详情（A3）：rating/tags/status + 受控解密快照；匿名化反馈不返回快照/comment（A7）。"""

    async with db_session(tenant_id=tenant_id) as session:
        repo = TenantScopedRepository(
            session, AiFeedback, tenant_id,
            scope=ScopeBypass(reason="B 端反馈详情：校方授权管理员（school.feedback.view）"),
        )
        feedback = await repo.get(feedback_id)
        if feedback is None:
            raise FeedbackError("FEEDBACK_TARGET_NOT_FOUND")
        anonymized = feedback.status == _STATUS_ANONYMIZED
        snapshot: dict[str, Any] | None = None
        if not anonymized and feedback.content_snapshot_enc:
            # KEK 轮换/密文损坏 → 显式 503（第 1 轮审查 Minor-7：不裸 500）
            try:
                snapshot = decrypt_snapshot(
                    feedback.content_snapshot_enc,
                    kek=kek, tenant_id=tenant_id, feedback_id=feedback.id,
                )
            except (SecretDecryptError, json.JSONDecodeError) as exc:
                raise FeedbackError("FEEDBACK_SNAPSHOT_UNAVAILABLE") from exc
        # 取最新 50 条（倒序查）再按时间正序返回，避免答复超过 50 条时最新答复被丢弃。
        reply_rows = list(
            reversed(
                (
                    await session.execute(
                        TenantScopedRepository(
                            session, AiFeedbackReply, tenant_id,
                            scope=ScopeBypass(
                                reason="B 端反馈详情：校方授权管理员（school.feedback.view）"
                            ),
                        )
                        .base_query()
                        .where(AiFeedbackReply.feedback_id == feedback_id)
                        .order_by(
                            AiFeedbackReply.created_at.desc(), AiFeedbackReply.id.desc(),
                        )
                        .limit(50)
                    )
                )
                .scalars()
                .all()
            )
        )
        return {
            "id": str(feedback.id),
            "conversation_id": str(feedback.conversation_id),
            "trace_id": feedback.trace_id,
            "rating": feedback.rating,
            "reason_tags": list(feedback.reason_tags),
            # 匿名化行 comment 必为 None（库层不变量），无需特判
            "comment": feedback.comment,
            "status": feedback.status,
            "handled_at": feedback.handled_at.isoformat() if feedback.handled_at else None,
            "anonymized": anonymized,
            "snapshot": snapshot,
            "replies": [
                {
                    "id": str(reply.id),
                    "content": reply.content,
                    "sender_id": str(reply.sender_id),
                    "created_at": reply.created_at.isoformat(),
                }
                for reply in reply_rows
            ],
        }


async def list_feedback(
    *, tenant_id: UUID, rating: str | None, limit: int, cursor: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    """B 端列表（A3）：rating 可选筛选 + keyset 游标（created_at desc, id desc）。"""

    async with db_session(tenant_id=tenant_id) as session:
        repo = TenantScopedRepository(
            session, AiFeedback, tenant_id,
            scope=ScopeBypass(reason="B 端反馈列表：校方授权管理员（school.feedback.view）"),
        )
        stmt = repo.base_query()
        if rating is not None:
            if rating not in RATING_VALUES:
                raise FeedbackError("FEEDBACK_RATING_INVALID")
            stmt = stmt.where(AiFeedback.rating == rating)
        if cursor:
            try:
                cursor_dt, cursor_id = decode_cursor(cursor)
            except CursorError as exc:
                raise FeedbackError("FEEDBACK_CURSOR_INVALID") from exc
            stmt = stmt.where(
                tuple_(AiFeedback.created_at, AiFeedback.id) < (cursor_dt, cursor_id),
            )
        stmt = stmt.order_by(AiFeedback.created_at.desc(), AiFeedback.id.desc()).limit(limit + 1)
        rows = (await session.execute(stmt)).scalars().all()
    has_more = len(rows) > limit
    items = rows[:limit]
    next_cursor = (
        encode_feedback_cursor(items[-1].created_at, items[-1].id) if has_more and items else None
    )
    return [
        {
            "id": str(f.id),
            "conversation_id": str(f.conversation_id),
            "trace_id": f.trace_id,
            "rating": f.rating,
            "reason_tags": list(f.reason_tags),
            "status": f.status,
            "anonymized": f.status == _STATUS_ANONYMIZED,
            "created_at": f.created_at.isoformat(),
        }
        for f in items
    ], next_cursor


def encode_feedback_cursor(created_at: datetime, feedback_id: UUID) -> str:
    """列表游标（复用仓储 codec 的编解码对称封装）。"""

    from app.db.repository import encode_cursor

    return encode_cursor(created_at, feedback_id)

