"""账号删除/撤权服务（M5 DEL-01/02/03 + APV-04）。

口径见 `docs/design-briefs/M5-DEL-01-03.md`：

- 自助提交（`submit_self_termination`）与管理撤权提交（`submit_admin_termination`）：
  必填 `Idempotency-Key`，同键同载荷重放原申请（`replayed=true`），同键异载荷 409
  `IDEMPOTENCY_KEY_REUSED`，换键但该用户已有进行中申请 409
  `ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS`；唯一活跃超管一律 409
  `ACCOUNT_TERMINATION_SAAS_REVIEW_REQUIRED`（D8，TD-564 跟踪平台复核流程）。
- 审批决定（`decide_termination_approval`）：先 `FOR UPDATE` 锁申请行再进审批引擎锁
  审批单（统一锁序）；通过 → 申请 `RETENTION_READONLY`（5 天）+ 用户
  `retention_readonly` + `token_version+1` + 撤销活跃刷新令牌家族 + 通知 + 审计，全部
  同一事务；驳回 → 申请 `REJECTED` + 通知 + 审计，用户状态不变。
"""

import hashlib
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, cast
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.approval.service import (
    IDEMPOTENCY_KEY_RE,
    ApprovalError,
    ApprovalRequestView,
    decide_request,
    get_request_detail,
    submit_request,
)
from app.audit.writer import append_audit
from app.auth import revocation
from app.core.metrics import record_audit_write_failure
from app.db.models.approval import (
    APPROVAL_TYPE_ACCOUNT_TERMINATION,
    ApprovalAction,
    ApprovalRequest,
    ApprovalType,
)
from app.db.models.identity import User
from app.db.models.termination import (
    ACTIVE_TERMINATION_STATUSES,
    INITIATOR_ADMIN,
    INITIATOR_SELF,
    RETENTION_PERIOD,
    TERMINATION_PENDING_APPROVAL,
    TERMINATION_REJECTED,
    TERMINATION_RETENTION_READONLY,
    AccountTerminationEvent,
    AccountTerminationRequest,
)
from app.db.repository import ScopeBypass, TenantScopedRepository
from app.db.session import db_session
from app.messaging.service import MessageError, create_tenant_message_in_session
from app.rbac.admin import SUPER_ADMIN_ROLE_CODE

logger = logging.getLogger(__name__)

AUDIT_REASON_MAX_LENGTH = 500
_BYPASS = ScopeBypass(
    reason="账号删除/撤权服务按显式 tenant_id + 主体归属/审批关系校验，绕过数据范围以便统一 404/403 判定"
)

TEMPLATE_REQUESTED = "ACCOUNT_TERMINATION_REQUESTED"
TEMPLATE_APPROVED = "ACCOUNT_TERMINATION_APPROVED"
TEMPLATE_REJECTED = "ACCOUNT_TERMINATION_REJECTED"

SUBJECT_REQUESTED = "账号删除/撤权申请通知"
SUBJECT_APPROVED = "账号删除/撤权申请已通过"
SUBJECT_REJECTED = "账号删除/撤权申请未通过"

# MSG-05 口径：这四类消息域错误降级为「不通知但主流程继续」并留痕；其余错误整笔回滚。
NOTIFY_SKIP_CODES = frozenset(
    {
        "MESSAGE_RECIPIENT_NOT_FOUND",
        "MESSAGE_RECIPIENT_UNAVAILABLE",
        "MESSAGE_SELF_SEND_FORBIDDEN",
        "MESSAGE_SENDER_UNAVAILABLE",
    }
)

_BEIJING_TZ = timezone(timedelta(hours=8))


class TerminationError(Exception):
    """账号删除/撤权业务错误（机器可读码 + HTTP 状态 + 可选字段名）。"""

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
class AccountTerminationView:
    """终止申请对外视图（响应体 D10）。"""

    id: UUID
    status: str
    initiator_type: str
    subject_user_id: UUID
    requested_by: UUID
    approval_request_id: UUID | None
    retention_start_at: datetime | None
    retention_end_at: datetime | None
    created_at: datetime
    replayed: bool = False


def _require_idempotency_key(key: str | None) -> str:
    if key is None or not key.strip():
        raise TerminationError("IDEMPOTENCY_KEY_INVALID", "缺少或非法的 Idempotency-Key 请求头", 422)
    value = key.strip()
    if not IDEMPOTENCY_KEY_RE.fullmatch(value):
        raise TerminationError(
            "IDEMPOTENCY_KEY_INVALID",
            "Idempotency-Key 格式非法（需 8–128 位字母/数字/._:-）",
            422,
        )
    return value


def normalize_termination_reason(initiator_type: str, reason: str | None) -> str | None:
    """按发起类型校验并归一理由（纯函数，供单元测试）。

    ADMIN 必填（去空白后 1–500 字）；SELF 可选（去空白后至多 500 字，空串视为 None）。
    """

    cleaned = reason.strip() if reason is not None else ""
    if initiator_type == INITIATOR_ADMIN:
        if not cleaned or len(cleaned) > AUDIT_REASON_MAX_LENGTH:
            raise TerminationError(
                "ACCOUNT_TERMINATION_REASON_INVALID",
                f"撤权/删除申请理由必填且不超过 {AUDIT_REASON_MAX_LENGTH} 字",
                422,
                field="reason",
            )
        return cleaned
    if len(cleaned) > AUDIT_REASON_MAX_LENGTH:
        raise TerminationError(
            "ACCOUNT_TERMINATION_REASON_INVALID",
            f"申请说明不超过 {AUDIT_REASON_MAX_LENGTH} 字",
            422,
            field="reason",
        )
    return cleaned or None


def termination_request_fingerprint(
    *, scope: str, subject_user_id: UUID, reason: str | None
) -> str:
    """提交请求指纹：`sha256(scope|subject_user_id|reason归一)`（纯函数）。"""

    raw = f"{scope}|{subject_user_id}|{reason or ''}".encode()
    return hashlib.sha256(raw).hexdigest()


def _approval_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[ApprovalRequest]:
    return TenantScopedRepository(session, ApprovalRequest, tenant_id, scope=_BYPASS)


def _approval_type_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[ApprovalType]:
    return TenantScopedRepository(session, ApprovalType, tenant_id, scope=_BYPASS)


def _approval_action_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[ApprovalAction]:
    return TenantScopedRepository(session, ApprovalAction, tenant_id, scope=_BYPASS)


def _termination_repo(
    session: AsyncSession, tenant_id: UUID
) -> TenantScopedRepository[AccountTerminationRequest]:
    return TenantScopedRepository(session, AccountTerminationRequest, tenant_id, scope=_BYPASS)


def _event_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[AccountTerminationEvent]:
    return TenantScopedRepository(session, AccountTerminationEvent, tenant_id, scope=_BYPASS)


def _user_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[User]:
    return TenantScopedRepository(session, User, tenant_id, scope=_BYPASS)


async def _find_by_key(
    session: AsyncSession, tenant_id: UUID, requested_by: UUID, key: str
) -> AccountTerminationRequest | None:
    stmt = (
        _termination_repo(session, tenant_id)
        .base_query()
        .where(
            AccountTerminationRequest.requested_by == requested_by,
            AccountTerminationRequest.idempotency_key == key,
        )
    )
    return cast(
        AccountTerminationRequest | None, (await session.execute(stmt)).scalar_one_or_none()
    )


async def _find_active_for_subject(
    session: AsyncSession, tenant_id: UUID, subject_user_id: UUID
) -> AccountTerminationRequest | None:
    stmt = (
        _termination_repo(session, tenant_id)
        .base_query()
        .where(
            AccountTerminationRequest.subject_user_id == subject_user_id,
            AccountTerminationRequest.status.in_(ACTIVE_TERMINATION_STATUSES),
        )
    )
    return cast(
        AccountTerminationRequest | None, (await session.execute(stmt)).scalar_one_or_none()
    )


async def _approval_request_id_for(
    session: AsyncSession, tenant_id: UUID, termination_id: UUID
) -> UUID | None:
    stmt = (
        _approval_repo(session, tenant_id)
        .base_query()
        .where(ApprovalRequest.account_termination_request_id == termination_id)
    )
    row = cast(ApprovalRequest | None, (await session.execute(stmt)).scalars().first())
    return row.id if row is not None else None


async def _to_view(
    session: AsyncSession,
    tenant_id: UUID,
    request: AccountTerminationRequest,
    *,
    replayed: bool,
) -> AccountTerminationView:
    approval_id = await _approval_request_id_for(session, tenant_id, request.id)
    return AccountTerminationView(
        id=request.id,
        status=request.status,
        initiator_type=request.initiator_type,
        subject_user_id=request.subject_user_id,
        requested_by=request.requested_by,
        approval_request_id=approval_id,
        retention_start_at=request.retention_start_at,
        retention_end_at=request.retention_end_at,
        created_at=request.created_at,
        replayed=replayed,
    )


async def _is_unique_active_super_admin(
    session: AsyncSession, tenant_id: UUID, user_id: UUID
) -> bool:
    """目标是否持 `school_super_admin` 且为租户内唯一活跃超管（D8）。"""

    is_holder: int = int(
        (
            await session.execute(
                text(
                    "select count(*) from public.user_roles ur "
                    "join public.roles r on r.id = ur.role_id and r.tenant_id = ur.tenant_id "
                    "where ur.tenant_id = :tid and ur.user_id = :uid and r.code = :code"
                ),
                {"tid": tenant_id, "uid": user_id, "code": SUPER_ADMIN_ROLE_CODE},
            )
        ).scalar_one()
    )
    if is_holder == 0:
        return False
    active_total: int = int(
        (
            await session.execute(
                text(
                    "select count(*) from public.users u "
                    "join public.user_roles ur "
                    "on ur.user_id = u.id and ur.tenant_id = u.tenant_id "
                    "join public.roles r on r.id = ur.role_id and r.tenant_id = ur.tenant_id "
                    "where u.tenant_id = :tid and r.code = :code and u.status = 'active'"
                ),
                {"tid": tenant_id, "code": SUPER_ADMIN_ROLE_CODE},
            )
        ).scalar_one()
    )
    return active_total <= 1


async def _notify_in_session(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    sender_id: UUID,
    receiver_id: UUID,
    subject: str,
    content: str,
    idempotency_key: str,
    template_code: str,
    request_id: str | None,
) -> tuple[UUID | None, str | None]:
    """同事务发站内信；白名单错误降级返回 (None, 跳过原因)，其余抛 TerminationError。"""

    try:
        message, _delivery = await create_tenant_message_in_session(
            session,
            tenant_id=tenant_id,
            sender_id=sender_id,
            receiver_id=receiver_id,
            content=content,
            subject=subject,
            idempotency_key=idempotency_key,
            template_code=template_code,
            origin="school",
            request_id=request_id,
        )
    except MessageError as exc:
        if exc.code in NOTIFY_SKIP_CODES:
            return None, exc.code
        raise TerminationError(exc.code, exc.message, exc.http_status) from exc
    return message.id, None


async def _create_request_in_session(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    actor_id: UUID,
    subject_user_id: UUID,
    initiator_type: str,
    reason: str | None,
    idempotency_key: str,
    fingerprint: str,
    request_id: str | None,
) -> AccountTerminationView:
    subject = await _user_repo(session, tenant_id).get(subject_user_id)
    if subject is None:
        raise TerminationError("ACCOUNT_TERMINATION_SUBJECT_NOT_FOUND", "目标用户不存在", 404)
    if subject.status != "active":
        raise TerminationError(
            "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE", "目标账号当前状态不可发起删除/撤权申请", 409
        )
    if await _is_unique_active_super_admin(session, tenant_id, subject_user_id):
        raise TerminationError(
            "ACCOUNT_TERMINATION_SAAS_REVIEW_REQUIRED",
            "唯一超管账号的删除/撤权需由 SaaS 平台复核，本入口暂不受理",
            409,
        )
    if await _find_active_for_subject(session, tenant_id, subject_user_id) is not None:
        raise TerminationError(
            "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS",
            "该账号已有进行中的删除/撤权申请",
            409,
        )

    term_id = uuid4()
    now = datetime.now(UTC)
    request = AccountTerminationRequest(
        id=term_id,
        tenant_id=tenant_id,
        subject_user_id=subject_user_id,
        initiator_type=initiator_type,
        requested_by=actor_id,
        status=TERMINATION_PENDING_APPROVAL,
        idempotency_key=idempotency_key,
        request_hash=fingerprint,
        created_at=now,
        updated_at=now,
    )
    await _termination_repo(session, tenant_id).add(request)
    await _event_repo(session, tenant_id).add(
        AccountTerminationEvent(
            tenant_id=tenant_id,
            request_id=term_id,
            event_type="submitted",
            actor_id=actor_id,
            reason=reason,
        )
    )
    payload: dict[str, Any] = {
        "subject_user_id": str(subject_user_id),
        "initiator_type": initiator_type,
        "requested_by": str(actor_id),
        "reason": reason,
        "subject_login_id": subject.login_id,
        "subject_display_name": subject.display_name,
    }
    try:
        approval_view = await submit_request(
            session,
            tenant_id=tenant_id,
            title="账号删除/撤权申请",
            submitter_id=actor_id,
            payload=payload,
            account_termination_request_id=term_id,
            approver_id=None,
            type_code=APPROVAL_TYPE_ACCOUNT_TERMINATION,
        )
    except ApprovalError as exc:
        raise TerminationError(exc.code, exc.message, exc.http_status) from exc

    notified = False
    message_id: UUID | None = None
    skipped_reason: str | None = None
    if initiator_type == INITIATOR_ADMIN:
        message_id, skipped_reason = await _notify_in_session(
            session,
            tenant_id=tenant_id,
            sender_id=actor_id,
            receiver_id=subject_user_id,
            subject=SUBJECT_REQUESTED,
            content="您的账号收到一条账号删除/撤权申请，已提交审批，审批结果将另行通知。",
            idempotency_key=f"account-termination-requested-{term_id}",
            template_code=TEMPLATE_REQUESTED,
            request_id=request_id,
        )
        notified = message_id is not None

    audit_action = (
        "campus.account_termination.requested"
        if initiator_type == INITIATOR_SELF
        else "school.account_termination.requested"
    )
    audit_metadata: dict[str, Any] = {
        "subject_user_id": str(subject_user_id),
        "initiator_type": initiator_type,
        "approval_request_id": str(approval_view.id),
    }
    if initiator_type == INITIATOR_ADMIN:
        audit_metadata["notified"] = notified
        audit_metadata["message_id"] = str(message_id) if message_id is not None else None
        if skipped_reason is not None:
            audit_metadata["notify_skipped_reason"] = skipped_reason
    await append_audit(
        session,
        action=audit_action,
        resource_type="account_termination_request",
        resource_id=str(term_id),
        actor_realm="tenant",
        actor_id=actor_id,
        tenant_id=tenant_id,
        result="success",
        metadata=audit_metadata,
        request_id=request_id,
    )
    await session.flush()
    return AccountTerminationView(
        id=request.id,
        status=request.status,
        initiator_type=request.initiator_type,
        subject_user_id=request.subject_user_id,
        requested_by=request.requested_by,
        approval_request_id=approval_view.id,
        retention_start_at=None,
        retention_end_at=None,
        created_at=request.created_at,
        replayed=False,
    )


async def _handle_submit_integrity_error(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    subject_user_id: UUID,
    idempotency_key: str,
    fingerprint: str,
    audit_action: str,
    request_id: str | None,
    exc: IntegrityError,
) -> AccountTerminationView:
    """并发提交撞唯一索引后的收敛：同键同载荷重放 / 同键异载荷 409 / 进行中 409。"""

    async with db_session(tenant_id=tenant_id) as probe:
        existing = await _find_by_key(probe, tenant_id, actor_id, idempotency_key)
        if existing is not None:
            if existing.request_hash != fingerprint:
                await record_termination_denied(
                    tenant_id=tenant_id,
                    actor_id=actor_id,
                    subject_user_id=subject_user_id,
                    code="IDEMPOTENCY_KEY_REUSED",
                    request_id=request_id,
                    audit_action=audit_action,
                )
                raise TerminationError(
                    "IDEMPOTENCY_KEY_REUSED",
                    "该 Idempotency-Key 已用于另一次提交",
                    409,
                ) from exc
            return await _to_view(probe, tenant_id, existing, replayed=True)
        active = await _find_active_for_subject(probe, tenant_id, subject_user_id)
    code = (
        "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS"
        if active is not None
        else "ACCOUNT_TERMINATION_CONCURRENT_CONFLICT"
    )
    await record_termination_denied(
        tenant_id=tenant_id,
        actor_id=actor_id,
        subject_user_id=subject_user_id,
        code=code,
        request_id=request_id,
        audit_action=audit_action,
    )
    raise TerminationError(
        code,
        "该账号已有进行中的删除/撤权申请" if active is not None else "提交并发冲突，请稍后重试",
        409,
    ) from exc


async def submit_self_termination(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    reason: str | None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> AccountTerminationView:
    """DEL-01：学生/教师自助提交本人账号删除申请。"""

    audit_action = "campus.account_termination.denied"
    try:
        key = _require_idempotency_key(idempotency_key)
        cleaned_reason = normalize_termination_reason(INITIATOR_SELF, reason)
    except TerminationError as exc:
        await record_termination_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            subject_user_id=actor_id,
            code=exc.code,
            request_id=request_id,
            audit_action=audit_action,
        )
        raise
    fingerprint = termination_request_fingerprint(
        scope="self", subject_user_id=actor_id, reason=cleaned_reason
    )
    try:
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_key(session, tenant_id, actor_id, key)
            if existing is not None:
                if existing.request_hash != fingerprint:
                    raise TerminationError(
                        "IDEMPOTENCY_KEY_REUSED", "该 Idempotency-Key 已用于另一次提交", 409
                    )
                return await _to_view(session, tenant_id, existing, replayed=True)
            return await _create_request_in_session(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                subject_user_id=actor_id,
                initiator_type=INITIATOR_SELF,
                reason=cleaned_reason,
                idempotency_key=key,
                fingerprint=fingerprint,
                request_id=request_id,
            )
    except TerminationError as exc:
        if exc.http_status in (403, 404, 409, 422):
            await record_termination_denied(
                tenant_id=tenant_id,
                actor_id=actor_id,
                subject_user_id=actor_id,
                code=exc.code,
                request_id=request_id,
                audit_action=audit_action,
            )
        raise
    except IntegrityError as exc:
        return await _handle_submit_integrity_error(
            tenant_id=tenant_id,
            actor_id=actor_id,
            subject_user_id=actor_id,
            idempotency_key=key,
            fingerprint=fingerprint,
            audit_action=audit_action,
            request_id=request_id,
            exc=exc,
        )


async def submit_admin_termination(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    subject_user_id: UUID,
    reason: str | None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> AccountTerminationView:
    """DEL-02：管理员对同租其他账号发起撤权/删除申请（不给本人发）。"""

    audit_action = "school.account_termination.denied"
    try:
        key = _require_idempotency_key(idempotency_key)
        if subject_user_id == actor_id:
            raise TerminationError(
                "ACCOUNT_TERMINATION_SELF_FORBIDDEN",
                "不能给自己发起撤权/删除申请，请使用自助删除入口",
                422,
            )
        cleaned_reason = normalize_termination_reason(INITIATOR_ADMIN, reason)
    except TerminationError as exc:
        await record_termination_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            subject_user_id=subject_user_id,
            code=exc.code,
            request_id=request_id,
            audit_action=audit_action,
        )
        raise
    fingerprint = termination_request_fingerprint(
        scope="admin", subject_user_id=subject_user_id, reason=cleaned_reason
    )
    try:
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_key(session, tenant_id, actor_id, key)
            if existing is not None:
                if existing.request_hash != fingerprint:
                    raise TerminationError(
                        "IDEMPOTENCY_KEY_REUSED", "该 Idempotency-Key 已用于另一次提交", 409
                    )
                return await _to_view(session, tenant_id, existing, replayed=True)
            return await _create_request_in_session(
                session,
                tenant_id=tenant_id,
                actor_id=actor_id,
                subject_user_id=subject_user_id,
                initiator_type=INITIATOR_ADMIN,
                reason=cleaned_reason,
                idempotency_key=key,
                fingerprint=fingerprint,
                request_id=request_id,
            )
    except TerminationError as exc:
        if exc.http_status in (403, 404, 409, 422):
            await record_termination_denied(
                tenant_id=tenant_id,
                actor_id=actor_id,
                subject_user_id=subject_user_id,
                code=exc.code,
                request_id=request_id,
                audit_action=audit_action,
            )
        raise
    except IntegrityError as exc:
        return await _handle_submit_integrity_error(
            tenant_id=tenant_id,
            actor_id=actor_id,
            subject_user_id=subject_user_id,
            idempotency_key=key,
            fingerprint=fingerprint,
            audit_action=audit_action,
            request_id=request_id,
            exc=exc,
        )


async def _find_action_by_key(
    session: AsyncSession, tenant_id: UUID, actor_id: UUID, key: str
) -> ApprovalAction | None:
    stmt = (
        _approval_action_repo(session, tenant_id)
        .base_query()
        .where(
            ApprovalAction.actor_id == actor_id,
            ApprovalAction.idempotency_key == key,
        )
    )
    return cast(ApprovalAction | None, (await session.execute(stmt)).scalar_one_or_none())


def _beijing_date_text(value: datetime) -> str:
    return value.astimezone(_BEIJING_TZ).strftime("%Y年%m月%d日")


async def decide_termination_approval(
    *,
    tenant_id: UUID,
    approval_request_id: UUID,
    actor_id: UUID,
    action: str,
    reason: str | None,
    request_id: str | None = None,
    idempotency_key: str | None = None,
) -> ApprovalRequestView:
    """APV-04 + DEL-03：通过/驳回 ACCOUNT_TERMINATION 审批单（同一事务落副作用）。"""

    if action not in ("approve", "reject"):
        raise ValueError(f"未知的审批动作：{action}")
    key = idempotency_key.strip() if idempotency_key is not None and idempotency_key.strip() else None
    if key is not None and not IDEMPOTENCY_KEY_RE.fullmatch(key):
        raise TerminationError(
            "IDEMPOTENCY_KEY_INVALID",
            "Idempotency-Key 格式非法（需 8–128 位字母/数字/._:-）",
            422,
        )
    cleaned_reason = reason.strip() or None if reason else None
    termination_id: UUID | None = None
    families: list[UUID] = []
    try:
        async with db_session(tenant_id=tenant_id) as session:
            approval = await _approval_repo(session, tenant_id).get(approval_request_id)
            if approval is None:
                raise TerminationError("APPROVAL_NOT_FOUND", "审批单不存在", 404)
            approval_type = await _approval_type_repo(session, tenant_id).get(approval.type_id)
            type_code = approval_type.code if approval_type is not None else ""
            if type_code != APPROVAL_TYPE_ACCOUNT_TERMINATION:
                raise TerminationError(
                    "APPROVAL_TYPE_UNSUPPORTED", "该审批单类型不是账号删除/撤权审批", 409
                )
            if approval.account_termination_request_id is None:
                raise TerminationError(
                    "APPROVAL_TYPE_UNSUPPORTED", "该审批单未绑定账号删除/撤权申请", 409
                )
            termination_id = approval.account_termination_request_id
            # 统一锁序：先锁终止申请行，再进入引擎锁审批单（与提交/审批动作一致）。
            termination = await _termination_repo(session, tenant_id).get(
                termination_id, with_for_update=True
            )
            if termination is None:
                raise TerminationError("ACCOUNT_TERMINATION_NOT_FOUND", "申请不存在", 404)
            if termination.status != TERMINATION_PENDING_APPROVAL:
                if key is not None:
                    existing_action = await _find_action_by_key(
                        session, tenant_id, actor_id, key
                    )
                    if existing_action is not None:
                        if (
                            existing_action.request_id != approval_request_id
                            or existing_action.action != action
                            or (existing_action.reason or None) != (cleaned_reason or None)
                        ):
                            raise TerminationError(
                                "IDEMPOTENCY_KEY_REUSED",
                                "该 Idempotency-Key 已用于另一次审批动作",
                                409,
                            )
                        detail = await get_request_detail(
                            session,
                            tenant_id=tenant_id,
                            request_id=approval_request_id,
                            viewer_id=actor_id,
                            can_view_termination=True,
                        )
                        if detail is not None:
                            return detail.request
                raise TerminationError(
                    "ACCOUNT_TERMINATION_NOT_PENDING", "该申请当前状态不可审批", 409
                )
            try:
                request_view = await decide_request(
                    session,
                    tenant_id=tenant_id,
                    request_id=approval_request_id,
                    actor_id=actor_id,
                    action=action,
                    reason=reason,
                    forbidden_actor_ids=(termination.requested_by, termination.subject_user_id),
                    idempotency_key=key,
                )
            except ApprovalError as exc:
                raise TerminationError(exc.code, exc.message, exc.http_status) from exc
            now = request_view.completed_at or datetime.now(UTC)
            if action == "approve":
                subject = await _user_repo(session, tenant_id).get(
                    termination.subject_user_id, with_for_update=True
                )
                if subject is None or subject.status != "active":
                    raise TerminationError(
                        "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE",
                        "被处理账号当前状态不可进入保留期",
                        409,
                    )
                retention_end = now + RETENTION_PERIOD
                message_id, skipped_reason = await _notify_in_session(
                    session,
                    tenant_id=tenant_id,
                    sender_id=actor_id,
                    receiver_id=termination.subject_user_id,
                    subject=SUBJECT_APPROVED,
                    content=(
                        "您的账号删除/撤权申请已通过，账号已进入 5 天保留期只读状态"
                        f"（截止北京时间 {_beijing_date_text(retention_end)}），"
                        "保留期内仅可查看与申诉。"
                    ),
                    idempotency_key=f"account-termination-approved-{termination.id}",
                    template_code=TEMPLATE_APPROVED,
                    request_id=request_id,
                )
                # 与账号停用同口径：只撤「未撤销且未过期」活着家族（谓词与 UPDATE 逐字一致）。
                families = list(
                    (
                        await session.execute(
                            text(
                                "select distinct family_id from public.refresh_tokens "
                                "where user_id = :uid and tenant_id = :tid "
                                "and revoked_at is null and expires_at > now()"
                            ),
                            {"uid": termination.subject_user_id, "tid": tenant_id},
                        )
                    )
                    .scalars()
                    .all()
                )
                await session.execute(
                    text(
                        "update public.refresh_tokens set revoked_at = now(), "
                        "revoked_reason = 'account_deleted' "
                        "where user_id = :uid and tenant_id = :tid "
                        "and revoked_at is null and expires_at > now()"
                    ),
                    {"uid": termination.subject_user_id, "tid": tenant_id},
                )
                changed = await session.execute(
                    text(
                        "update public.users set status = 'retention_readonly', "
                        "token_version = token_version + 1, updated_at = now() "
                        "where id = :uid and tenant_id = :tid and status = 'active'"
                    ),
                    {"uid": termination.subject_user_id, "tid": tenant_id},
                )
                if cast(Any, changed).rowcount != 1:
                    raise TerminationError(
                        "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE",
                        "被处理账号当前状态不可进入保留期",
                        409,
                    )
                termination.status = TERMINATION_RETENTION_READONLY
                termination.approved_by = actor_id
                termination.retention_start_at = now
                termination.retention_end_at = retention_end
                await _event_repo(session, tenant_id).add(
                    AccountTerminationEvent(
                        tenant_id=tenant_id,
                        request_id=termination.id,
                        event_type="approved",
                        actor_id=actor_id,
                        reason=cleaned_reason,
                    )
                )
                audit_metadata: dict[str, Any] = {
                    "approval_request_id": str(approval_request_id),
                    "subject_user_id": str(termination.subject_user_id),
                    "initiator_type": termination.initiator_type,
                    "from_status": TERMINATION_PENDING_APPROVAL,
                    "to_status": TERMINATION_RETENTION_READONLY,
                    "retention_start_at": now.isoformat(),
                    "retention_end_at": retention_end.isoformat(),
                    "sessions_revoked": len(families),
                    "notified": message_id is not None,
                    "message_id": str(message_id) if message_id is not None else None,
                }
                if skipped_reason is not None:
                    audit_metadata["notify_skipped_reason"] = skipped_reason
                await append_audit(
                    session,
                    action="school.account_termination.approved",
                    resource_type="account_termination_request",
                    resource_id=str(termination.id),
                    actor_realm="tenant",
                    actor_id=actor_id,
                    tenant_id=tenant_id,
                    result="success",
                    metadata=audit_metadata,
                    request_id=request_id,
                )
            else:
                message_id, skipped_reason = await _notify_in_session(
                    session,
                    tenant_id=tenant_id,
                    sender_id=actor_id,
                    receiver_id=termination.subject_user_id,
                    subject=SUBJECT_REJECTED,
                    content="您的账号删除/撤权申请未通过，账号可继续正常使用。",
                    idempotency_key=f"account-termination-rejected-{termination.id}",
                    template_code=TEMPLATE_REJECTED,
                    request_id=request_id,
                )
                termination.status = TERMINATION_REJECTED
                await _event_repo(session, tenant_id).add(
                    AccountTerminationEvent(
                        tenant_id=tenant_id,
                        request_id=termination.id,
                        event_type="rejected",
                        actor_id=actor_id,
                        reason=cleaned_reason,
                    )
                )
                audit_metadata = {
                    "approval_request_id": str(approval_request_id),
                    "subject_user_id": str(termination.subject_user_id),
                    "initiator_type": termination.initiator_type,
                    "from_status": TERMINATION_PENDING_APPROVAL,
                    "to_status": TERMINATION_REJECTED,
                    "reason": (
                        cleaned_reason[:AUDIT_REASON_MAX_LENGTH]
                        if cleaned_reason is not None
                        else None
                    ),
                    "notified": message_id is not None,
                    "message_id": str(message_id) if message_id is not None else None,
                }
                if skipped_reason is not None:
                    audit_metadata["notify_skipped_reason"] = skipped_reason
                await append_audit(
                    session,
                    action="school.account_termination.rejected",
                    resource_type="account_termination_request",
                    resource_id=str(termination.id),
                    actor_realm="tenant",
                    actor_id=actor_id,
                    tenant_id=tenant_id,
                    result="success",
                    metadata=audit_metadata,
                    request_id=request_id,
                )
            await session.flush()
    except TerminationError as exc:
        if exc.http_status in (403, 404, 409, 422):
            await record_termination_denied(
                tenant_id=tenant_id,
                actor_id=actor_id,
                request_id=request_id,
                code=exc.code,
                approval_request_id=approval_request_id,
                termination_id=termination_id,
                action=action,
                audit_action="school.account_termination.approval.denied",
            )
        raise
    except IntegrityError as exc:
        if key is None:
            raise
        await record_termination_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            request_id=request_id,
            code="IDEMPOTENCY_KEY_REUSED",
            approval_request_id=approval_request_id,
            termination_id=termination_id,
            action=action,
            audit_action="school.account_termination.approval.denied",
        )
        raise TerminationError(
            "IDEMPOTENCY_KEY_REUSED", "该 Idempotency-Key 已用于另一次审批动作", 409
        ) from exc

    if families:
        # 提交后 best-effort 清 Redis 会话标记（失败只留 TTL 孤儿标记，库内状态已兜底）。
        await revocation.delete_sessions(families, realm="tenant")
    return request_view


async def record_termination_denied(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    subject_user_id: UUID | None = None,
    request_id: str | None,
    code: str,
    audit_action: str,
    approval_request_id: UUID | None = None,
    termination_id: UUID | None = None,
    action: str | None = None,
) -> None:
    """独立事务写拒绝审计（best-effort，不改变原错误结果；metadata 只落码与 id）。"""

    metadata: dict[str, Any] = {"code": code}
    if subject_user_id is not None:
        metadata["subject_user_id"] = str(subject_user_id)
    if approval_request_id is not None:
        metadata["approval_request_id"] = str(approval_request_id)
    if termination_id is not None:
        metadata["termination_id"] = str(termination_id)
    if action is not None:
        metadata["action"] = action
    is_approval = approval_request_id is not None
    flushed = False
    try:
        async with db_session(tenant_id=tenant_id) as session:
            await append_audit(
                session,
                action=audit_action,
                resource_type=(
                    "approval_request" if is_approval else "account_termination_request"
                ),
                resource_id=(
                    str(approval_request_id)
                    if is_approval and approval_request_id is not None
                    else (str(termination_id) if termination_id is not None else None)
                ),
                actor_realm="tenant",
                actor_id=actor_id,
                tenant_id=tenant_id,
                result="denied",
                metadata=metadata,
                request_id=request_id,
            )
            flushed = True
    except Exception as exc:  # 审计故障不得放行或阻断业务拒绝
        if flushed:
            record_audit_write_failure(audit_action)
        logger.warning(
            "账号删除/撤权拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
        )


__all__ = [
    "AccountTerminationView",
    "TerminationError",
    "decide_termination_approval",
    "normalize_termination_reason",
    "record_termination_denied",
    "submit_admin_termination",
    "submit_self_termination",
    "termination_request_fingerprint",
]