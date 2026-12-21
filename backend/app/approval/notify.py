"""审批域系统通知（M5-APV-05）：收件人解析、模板文案与系统站内信发送。

口径见 `docs/design-briefs/M5-APV-05.md` D1/D5/D6：
- 系统消息发送者为系统（`sender_id=NULL`），不复用/伪造管理员发送者；
- 收件人只取同租 active 用户，按类型排除提交人/被处理人；升级按超管→role.manage→approval.todo 回退；
- 个别收件人不可用降级跳过并写 `school.approval.notification_skipped` 审计；其它错误向上抛出保持同事务原子性；
- 通知正文只用审批类型与进度/结果，不带标题原文、驳回理由、请假事由、删除理由等自由文本或联系方式（审批标题可能含姓名）。
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.writer import append_audit
from app.db.models.approval import (
    APPROVAL_TYPE_ACCOUNT_TERMINATION,
    APPROVAL_TYPE_KB_DOCUMENT,
    APPROVAL_TYPE_LEAVE,
    ApprovalCcRecipient,
    ApprovalRequest,
    ApprovalStep,
)
from app.messaging.service import MessageError, create_system_message_in_session

TEMPLATE_TODO = "APPROVAL_TODO"
TEMPLATE_APPROVED = "APPROVAL_APPROVED"
TEMPLATE_REJECTED = "APPROVAL_REJECTED"
TEMPLATE_CANCELLED = "APPROVAL_CANCELLED"
TEMPLATE_CC_ADDED = "APPROVAL_CC_ADDED"
TEMPLATE_CC_DECIDED = "APPROVAL_CC_DECIDED"
TEMPLATE_TIMEOUT_REMINDER = "APPROVAL_TIMEOUT_REMINDER"
TEMPLATE_TIMEOUT_ESCALATED = "APPROVAL_TIMEOUT_ESCALATED"

SKIP_MESSAGE_CODES: frozenset[str] = frozenset(
    {"MESSAGE_RECIPIENT_NOT_FOUND", "MESSAGE_RECIPIENT_UNAVAILABLE"}
)

_TYPE_LABELS = {
    APPROVAL_TYPE_KB_DOCUMENT: "知识库文档审批",
    APPROVAL_TYPE_LEAVE: "请假审批",
    APPROVAL_TYPE_ACCOUNT_TERMINATION: "账号删除/撤权审批",
}
_ESCALATION_FALLBACK_PERMISSIONS: tuple[str, ...] = (
    "school.role.manage",
    "school.approval.todo",
)


@dataclass(frozen=True, slots=True)
class ApprovalTarget:
    request_id: UUID
    submitter_id: UUID
    type_code: str
    step_no: int
    approver_id: UUID | None = None
    account_termination_request_id: UUID | None = None

    @classmethod
    def from_request(
        cls,
        request: ApprovalRequest,
        step: ApprovalStep | None,
        type_code: str,
    ) -> "ApprovalTarget":
        return cls(
            request_id=request.id,
            submitter_id=request.submitter_id,
            type_code=type_code,
            step_no=step.step_no if step is not None else request.current_step,
            approver_id=step.approver_id if step is not None else None,
            account_termination_request_id=request.account_termination_request_id,
        )


@dataclass(frozen=True, slots=True)
class NotificationResult:
    sent: int
    message_ids: tuple[UUID, ...]
    skipped_reason: str | None = None


async def active_user_ids_with_permission(
    session: AsyncSession, tenant_id: UUID, permission_code: str
) -> list[UUID]:
    """同租持指定权限且状态 active 的用户（按 id 稳定排序）。"""

    rows = await session.execute(
        text(
            "select distinct u.id from public.users u "
            "join public.user_roles ur on ur.user_id = u.id and ur.tenant_id = u.tenant_id "
            "join public.role_permissions rp on rp.role_id = ur.role_id "
            "and rp.tenant_id = ur.tenant_id "
            "join public.permissions p on p.id = rp.permission_id "
            "where u.tenant_id = :tid and u.status = 'active' and p.code = :code "
            "order by u.id"
        ),
        {"tid": tenant_id, "code": permission_code},
    )
    return [row[0] for row in rows.all()]


async def active_user_ids_with_role_code(
    session: AsyncSession, tenant_id: UUID, role_code: str
) -> list[UUID]:
    """同租持指定内置角色且状态 active 的用户（按 id 稳定排序）。"""

    rows = await session.execute(
        text(
            "select distinct u.id from public.users u "
            "join public.user_roles ur on ur.user_id = u.id and ur.tenant_id = u.tenant_id "
            "join public.roles r on r.id = ur.role_id and r.tenant_id = ur.tenant_id "
            "where u.tenant_id = :tid and u.status = 'active' "
            "and r.is_system is true and r.code = :code "
            "order by u.id"
        ),
        {"tid": tenant_id, "code": role_code},
    )
    return [row[0] for row in rows.all()]


async def _termination_subject_user_id(
    session: AsyncSession, tenant_id: UUID, request_id: UUID | None
) -> UUID | None:
    if request_id is None:
        return None
    row = (
        await session.execute(
            text(
                "select subject_user_id from public.account_termination_requests "
                "where tenant_id = :tid and id = :rid"
            ),
            {"tid": tenant_id, "rid": request_id},
        )
    ).one_or_none()
    return row[0] if row is not None else None


async def _kb_uploader_user_id(
    session: AsyncSession, tenant_id: UUID, request_id: UUID
) -> UUID | None:
    row = (
        await session.execute(
            text(
                "select v.created_by from public.approval_requests r "
                "join public.kb_document_versions v "
                "on v.id = r.document_version_id and v.tenant_id = r.tenant_id "
                "where r.tenant_id = :tid and r.id = :rid"
            ),
            {"tid": tenant_id, "rid": request_id},
        )
    ).one_or_none()
    return row[0] if row is not None else None


async def _is_active_user(session: AsyncSession, tenant_id: UUID, user_id: UUID) -> bool:
    row = (
        await session.execute(
            text(
                "select status from public.users where tenant_id = :tid and id = :uid"
            ),
            {"tid": tenant_id, "uid": user_id},
        )
    ).one_or_none()
    return row is not None and row[0] == "active"


async def eligible_approver_ids(
    session: AsyncSession, tenant_id: UUID, target: ApprovalTarget
) -> list[UUID]:
    """待办/催办收件人：按审批类型解析可审批 active 用户并排除提交人/被处理人/上传者。"""

    excluded: set[UUID] = {target.submitter_id}
    if target.type_code == APPROVAL_TYPE_ACCOUNT_TERMINATION:
        subject_id = await _termination_subject_user_id(
            session, tenant_id, target.account_termination_request_id
        )
        if subject_id is not None:
            excluded.add(subject_id)
    if target.type_code == APPROVAL_TYPE_LEAVE:
        if target.approver_id is None or target.approver_id in excluded:
            return []
        if not await _is_active_user(session, tenant_id, target.approver_id):
            return []
        return [target.approver_id]
    if target.type_code == APPROVAL_TYPE_KB_DOCUMENT:
        uploader_id = await _kb_uploader_user_id(session, tenant_id, target.request_id)
        if uploader_id is not None:
            excluded.add(uploader_id)
        permission = "school.kb.approval"
    elif target.type_code == APPROVAL_TYPE_ACCOUNT_TERMINATION:
        permission = "school.approval.account_termination"
    else:
        return []
    return [
        user_id
        for user_id in await active_user_ids_with_permission(session, tenant_id, permission)
        if user_id not in excluded
    ]


async def escalation_recipient_ids(
    session: AsyncSession, tenant_id: UUID, target: ApprovalTarget
) -> list[UUID]:
    """超时升级收件人：校方超管 → role.manage → approval.todo 回退（排除提交人/被处理人）。"""

    excluded: set[UUID] = {target.submitter_id}
    if target.type_code == APPROVAL_TYPE_ACCOUNT_TERMINATION:
        subject_id = await _termination_subject_user_id(
            session, tenant_id, target.account_termination_request_id
        )
        if subject_id is not None:
            excluded.add(subject_id)
    candidates = await active_user_ids_with_role_code(
        session, tenant_id, "school_super_admin"
    )
    candidates = [user_id for user_id in candidates if user_id not in excluded]
    if candidates:
        return candidates
    for permission in _ESCALATION_FALLBACK_PERMISSIONS:
        candidates = [
            user_id
            for user_id in await active_user_ids_with_permission(
                session, tenant_id, permission
            )
            if user_id not in excluded
        ]
        if candidates:
            return candidates
    return []


async def _send_one(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    target: ApprovalTarget,
    receiver_id: UUID,
    template_code: str,
    subject: str,
    content: str,
    idempotency_key: str,
) -> tuple[UUID | None, str | None]:
    try:
        async with session.begin_nested():
            message, _delivery = await create_system_message_in_session(
                session,
                tenant_id=tenant_id,
                receiver_id=receiver_id,
                subject=subject,
                content=content,
                idempotency_key=idempotency_key,
                template_code=template_code,
            )
        return message.id, None
    except MessageError as exc:
        if exc.code not in SKIP_MESSAGE_CODES:
            raise
        await append_audit(
            session,
            action="school.approval.notification_skipped",
            resource_type="approval_request",
            resource_id=str(target.request_id),
            actor_realm="system",
            actor_id=None,
            tenant_id=tenant_id,
            result="failure",
            metadata={
                "approval_request_id": str(target.request_id),
                "template_code": template_code,
                "receiver_id": str(receiver_id),
                "reason_code": exc.code,
            },
        )
        return None, exc.code


async def _broadcast(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    target: ApprovalTarget,
    receiver_ids: list[UUID],
    template_code: str,
    subject: str,
    content: str,
    key_prefix: str,
    empty_reason: str,
) -> NotificationResult:
    if not receiver_ids:
        return NotificationResult(sent=0, message_ids=(), skipped_reason=empty_reason)
    sent_ids: list[UUID] = []
    last_skipped: str | None = None
    for receiver_id in receiver_ids:
        message_id, skipped = await _send_one(
            session,
            tenant_id=tenant_id,
            target=target,
            receiver_id=receiver_id,
            template_code=template_code,
            subject=subject,
            content=content,
            idempotency_key=f"{key_prefix}:{receiver_id}",
        )
        if message_id is not None:
            sent_ids.append(message_id)
        elif skipped is not None:
            last_skipped = skipped
    if not sent_ids:
        return NotificationResult(
            sent=0, message_ids=(), skipped_reason=last_skipped or empty_reason
        )
    return NotificationResult(sent=len(sent_ids), message_ids=tuple(sent_ids))


def _type_label(type_code: str) -> str:
    return _TYPE_LABELS.get(type_code, "审批")


async def notify_submitted(
    session: AsyncSession, *, tenant_id: UUID, target: ApprovalTarget
) -> NotificationResult:
    receiver_ids = await eligible_approver_ids(session, tenant_id, target)
    return await _broadcast(
        session,
        tenant_id=tenant_id,
        target=target,
        receiver_ids=receiver_ids,
        template_code=TEMPLATE_TODO,
        subject="新的审批待办",
        content=f"您有一项{_type_label(target.type_code)}待审批，请前往审批中心处理。",
        key_prefix=f"approval-todo:{target.request_id}",
        empty_reason="NO_ACTIVE_RECIPIENT",
    )


async def notify_decided(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    target: ApprovalTarget,
    result: str,
    cc_user_ids: list[UUID],
) -> NotificationResult:
    sent_ids: list[UUID] = []
    last_skipped: str | None = None
    approved = result == "approve"
    if target.type_code in (APPROVAL_TYPE_KB_DOCUMENT, APPROVAL_TYPE_LEAVE):
        message_id, skipped = await _send_one(
            session,
            tenant_id=tenant_id,
            target=target,
            receiver_id=target.submitter_id,
            template_code=TEMPLATE_APPROVED if approved else TEMPLATE_REJECTED,
            subject="审批结果通知",
            content=(
                f"您提交的{_type_label(target.type_code)}"
                f"已{'通过' if approved else '驳回'}，请前往审批中心查看。"
            ),
            idempotency_key=f"approval-decided:{target.request_id}:{target.submitter_id}",
        )
        if message_id is not None:
            sent_ids.append(message_id)
        elif skipped is not None:
            last_skipped = skipped
    outcome = "已通过" if approved else "已驳回"
    for receiver_id in sorted(set(cc_user_ids), key=str):
        message_id, skipped = await _send_one(
            session,
            tenant_id=tenant_id,
            target=target,
            receiver_id=receiver_id,
            template_code=TEMPLATE_CC_DECIDED,
            subject="审批结果抄送",
            content=f"您抄送的{_type_label(target.type_code)}审批事项{outcome}。",
            idempotency_key=f"approval-cc-decided:{target.request_id}:{receiver_id}",
        )
        if message_id is not None:
            sent_ids.append(message_id)
        elif skipped is not None:
            last_skipped = skipped
    if not sent_ids:
        return NotificationResult(
            sent=0, message_ids=(), skipped_reason=last_skipped or "NO_ACTIVE_RECIPIENT"
        )
    return NotificationResult(sent=len(sent_ids), message_ids=tuple(sent_ids))


async def notify_cancelled(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    target: ApprovalTarget,
    cc_user_ids: list[UUID],
) -> NotificationResult:
    receiver_ids = await eligible_approver_ids(session, tenant_id, target)
    result = await _broadcast(
        session,
        tenant_id=tenant_id,
        target=target,
        receiver_ids=receiver_ids,
        template_code=TEMPLATE_CANCELLED,
        subject="审批事项已撤销",
        content=f"您待审批的{_type_label(target.type_code)}已被提交人撤销，无需处理。",
        key_prefix=f"approval-cancelled:{target.request_id}",
        empty_reason="NO_ACTIVE_RECIPIENT",
    )
    sent_ids = list(result.message_ids)
    last_skipped = result.skipped_reason
    for receiver_id in sorted(set(cc_user_ids), key=str):
        message_id, skipped = await _send_one(
            session,
            tenant_id=tenant_id,
            target=target,
            receiver_id=receiver_id,
            template_code=TEMPLATE_CC_DECIDED,
            subject="审批结果抄送",
            content=f"您抄送的{_type_label(target.type_code)}审批事项已被撤销。",
            idempotency_key=f"approval-cc-decided:{target.request_id}:{receiver_id}",
        )
        if message_id is not None:
            sent_ids.append(message_id)
        elif skipped is not None:
            last_skipped = skipped
    if not sent_ids:
        return NotificationResult(
            sent=0, message_ids=(), skipped_reason=last_skipped or "NO_ACTIVE_RECIPIENT"
        )
    return NotificationResult(sent=len(sent_ids), message_ids=tuple(sent_ids))


async def notify_cc_added(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    target: ApprovalTarget,
    added_rows: list[ApprovalCcRecipient],
) -> NotificationResult:
    sent_ids: list[UUID] = []
    last_skipped: str | None = None
    for row in added_rows:
        message_id, skipped = await _send_one(
            session,
            tenant_id=tenant_id,
            target=target,
            receiver_id=row.user_id,
            template_code=TEMPLATE_CC_ADDED,
            subject="审批事项抄送通知",
            content=f"您被抄送了{_type_label(target.type_code)}，可在审批中心查看。",
            idempotency_key=f"approval-cc-added:{target.request_id}:{row.id}",
        )
        if message_id is not None:
            sent_ids.append(message_id)
        elif skipped is not None:
            last_skipped = skipped
    if not sent_ids:
        return NotificationResult(
            sent=0, message_ids=(), skipped_reason=last_skipped
        )
    return NotificationResult(sent=len(sent_ids), message_ids=tuple(sent_ids))


async def notify_timeout_reminded(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    target: ApprovalTarget,
    remind_after_hours: int,
) -> NotificationResult:
    receiver_ids = await eligible_approver_ids(session, tenant_id, target)
    return await _broadcast(
        session,
        tenant_id=tenant_id,
        target=target,
        receiver_ids=receiver_ids,
        template_code=TEMPLATE_TIMEOUT_REMINDER,
        subject="审批超时催办",
        content=(
            f"您待审批的{_type_label(target.type_code)}"
            f"已等待超过 {remind_after_hours} 小时，请尽快处理。"
        ),
        key_prefix=f"approval-timeout-remind:{target.request_id}:{target.step_no}",
        empty_reason="NO_ACTIVE_RECIPIENT",
    )


async def notify_timeout_escalated(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    target: ApprovalTarget,
    escalate_after_hours: int,
) -> NotificationResult:
    receiver_ids = await escalation_recipient_ids(session, tenant_id, target)
    return await _broadcast(
        session,
        tenant_id=tenant_id,
        target=target,
        receiver_ids=receiver_ids,
        template_code=TEMPLATE_TIMEOUT_ESCALATED,
        subject="审批超时升级提醒",
        content=(
            f"一项{_type_label(target.type_code)}已等待超过 {escalate_after_hours} 小时仍未处理，"
            "请协调催办。"
        ),
        key_prefix=f"approval-timeout-escalate:{target.request_id}:{target.step_no}",
        empty_reason="NO_ESCALATION_RECIPIENT",
    )


__all__ = [
    "TEMPLATE_APPROVED",
    "TEMPLATE_CANCELLED",
    "TEMPLATE_CC_ADDED",
    "TEMPLATE_CC_DECIDED",
    "TEMPLATE_REJECTED",
    "TEMPLATE_TIMEOUT_ESCALATED",
    "TEMPLATE_TIMEOUT_REMINDER",
    "TEMPLATE_TODO",
    "ApprovalTarget",
    "NotificationResult",
    "active_user_ids_with_permission",
    "active_user_ids_with_role_code",
    "eligible_approver_ids",
    "escalation_recipient_ids",
    "notify_cancelled",
    "notify_cc_added",
    "notify_decided",
    "notify_submitted",
    "notify_timeout_escalated",
    "notify_timeout_reminded",
]