"""账号删除/撤权服务（M5 DEL-01/02/03 + APV-04）。

口径见 `docs/design-briefs/M5-DEL-01-03.md`：

- 自助提交（`submit_self_termination`）与管理撤权提交（`submit_admin_termination`）：
  必填 `Idempotency-Key`，同键同载荷重放原申请（`replayed=true`），同键异载荷 409
  `IDEMPOTENCY_KEY_REUSED`，换键但该用户已有进行中申请 409
  `ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS`；唯一活跃超管不报错，转
  `PENDING_SAAS_REVIEW` 等待平台复核（不创建本校审批单；TD-564 / design-briefs/M5-DEL-SAAS）。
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

from sqlalchemy import and_, text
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
    INITIATORS,
    RETENTION_PERIOD,
    TERMINATION_APPEALED,
    TERMINATION_FROZEN,
    TERMINATION_PENDING_APPROVAL,
    TERMINATION_PENDING_SAAS_REVIEW,
    TERMINATION_REJECTED,
    TERMINATION_RETENTION_READONLY,
    TERMINATION_STATUSES,
    AccountTerminationEvent,
    AccountTerminationRequest,
    DeletionProof,
)
from app.db.repository import CursorError, ScopeBypass, TenantScopedRepository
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
TEMPLATE_APPEALED_ADMIN = "ACCOUNT_TERMINATION_APPEALED_ADMIN"
TEMPLATE_APPEAL_MAINTAINED = "ACCOUNT_TERMINATION_APPEAL_MAINTAINED"
TEMPLATE_APPEAL_REVOKED = "ACCOUNT_TERMINATION_APPEAL_REVOKED"
TEMPLATE_FROZEN = "ACCOUNT_TERMINATION_FROZEN"
TEMPLATE_UNFROZEN = "ACCOUNT_TERMINATION_UNFROZEN"

SUBJECT_REQUESTED = "账号删除/撤权申请通知"
SUBJECT_APPROVED = "账号删除/撤权申请已通过"
SUBJECT_REJECTED = "账号删除/撤权申请未通过"
SUBJECT_APPEALED_ADMIN = "账号删除/撤权申诉待复核"
SUBJECT_APPEAL_MAINTAINED = "账号删除/撤权申诉复核结果：维持"
SUBJECT_APPEAL_REVOKED = "账号删除/撤权申诉复核结果：撤销"
SUBJECT_FROZEN = "账号删除/撤权保留期已冻结"
SUBJECT_UNFROZEN = "账号删除/撤权保留期已复核恢复"

MAX_EXTEND_DAYS = 30
MAX_TERMINATION_CANDIDATE_QUERY_LENGTH = 50
MAX_TERMINATION_CANDIDATE_LIMIT = 50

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


@dataclass(frozen=True, slots=True)
class MyTerminationEventView:
    """C 端本人进度事件（只含事件类型与时间，不含操作人/内部备注）。"""

    event_type: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class MyTerminationView:
    """C 端本人可见的终止申请进度（最小字段）。"""

    id: UUID
    status: str
    initiator_type: str
    retention_start_at: datetime | None
    retention_end_at: datetime | None
    freeze_started_at: datetime | None
    appeal_submitted_at: datetime | None
    created_at: datetime
    reject_reason: str | None
    events: tuple[MyTerminationEventView, ...]


@dataclass(frozen=True, slots=True)
class TerminationListItemView:
    """B 端终止申请列表项（不含登录名/邮箱/学号/工号/证件等敏感字段）。"""

    id: UUID
    status: str
    initiator_type: str
    subject_user_id: UUID
    subject_display_name: str | None
    subject_user_type: str | None
    requested_by: UUID
    requested_by_display_name: str | None
    retention_end_at: datetime | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TerminationEventView:
    """B 端详情时间线事件（操作人显示名可空，原因仅授权管理端可见）。"""

    event_type: str
    created_at: datetime
    actor_id: UUID | None
    actor_display_name: str | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class TerminationDetailView:
    """B 端终止申请详情（不返回删除证明对象键/范围哈希/删除范围 JSON）。"""

    id: UUID
    status: str
    initiator_type: str
    subject_user_id: UUID
    subject_display_name: str | None
    subject_user_type: str | None
    requested_by: UUID
    requested_by_display_name: str | None
    reason: str | None
    approval_request_id: UUID | None
    retention_start_at: datetime | None
    retention_end_at: datetime | None
    freeze_started_at: datetime | None
    freeze_reason: str | None
    appeal_submitted_at: datetime | None
    created_at: datetime
    updated_at: datetime
    events: tuple[TerminationEventView, ...]
    proof_generated_at: datetime | None
    proof_backup_expiry_at: datetime | None


@dataclass(frozen=True, slots=True)
class TerminationSubjectCandidateView:
    """管理员发起撤权/删除时的账号候选（只含 id/显示名/类型）。"""

    id: UUID
    display_name: str | None
    user_type: str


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


def normalize_required_reason(reason: str | None) -> str:
    """申诉/冻结/复核理由：去空白后必填且不超过 500 字（纯函数）。"""

    cleaned = reason.strip() if reason is not None else ""
    if not cleaned or len(cleaned) > AUDIT_REASON_MAX_LENGTH:
        raise TerminationError(
            "ACCOUNT_TERMINATION_REASON_INVALID",
            f"理由必填且不超过 {AUDIT_REASON_MAX_LENGTH} 字",
            422,
            field="reason",
        )
    return cleaned


def normalize_extend_days(extend_days: int | None) -> int:
    """复核解冻的额外延长天数：0–30 天（纯函数）。"""

    value = 0 if extend_days is None else extend_days
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or value > MAX_EXTEND_DAYS:
        raise TerminationError(
            "ACCOUNT_TERMINATION_EXTEND_INVALID",
            f"延长天数需在 0–{MAX_EXTEND_DAYS} 天之间",
            422,
            field="extend_days",
        )
    return value


def adjust_retention_end(
    retention_end_at: datetime,
    paused_from: datetime | None,
    now: datetime,
    *,
    extend_days: int = 0,
) -> datetime:
    """恢复保留期截止时间：原截止 + 暂停时长（不小于 0）+ 额外延长天数（纯函数）。"""

    days = normalize_extend_days(extend_days)
    extra = timedelta(0)
    if paused_from is not None and now > paused_from:
        extra = now - paused_from
    return retention_end_at + extra + timedelta(days=days)


def transition_request_fingerprint(
    *,
    scope: str,
    actor_id: UUID,
    termination_id: UUID | None,
    reason: str | None,
    extra: str = "",
) -> str:
    """申诉/冻结/复核动作请求指纹（纯函数）。"""

    raw = f"{scope}|{actor_id}|{termination_id or ''}|{reason or ''}|{extra}".encode()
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


def _proof_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[DeletionProof]:
    return TenantScopedRepository(session, DeletionProof, tenant_id, scope=_BYPASS)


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
    session: AsyncSession,
    tenant_id: UUID,
    subject_user_id: UUID,
    *,
    for_update: bool = False,
) -> AccountTerminationRequest | None:
    stmt = (
        _termination_repo(session, tenant_id)
        .base_query()
        .where(
            AccountTerminationRequest.subject_user_id == subject_user_id,
            AccountTerminationRequest.status.in_(ACTIVE_TERMINATION_STATUSES),
        )
    )
    if for_update:
        stmt = stmt.with_for_update()
    return cast(
        AccountTerminationRequest | None, (await session.execute(stmt)).scalar_one_or_none()
    )


async def _find_event_by_key(
    session: AsyncSession, tenant_id: UUID, actor_id: UUID, key: str
) -> AccountTerminationEvent | None:
    stmt = (
        _event_repo(session, tenant_id)
        .base_query()
        .where(
            AccountTerminationEvent.actor_id == actor_id,
            AccountTerminationEvent.idempotency_key == key,
        )
    )
    return cast(
        AccountTerminationEvent | None, (await session.execute(stmt)).scalar_one_or_none()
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
    allow_retention_readonly_receiver: bool = False,
) -> tuple[UUID | None, str | None]:
    """同事务发站内信；白名单错误降级返回 (None, 跳过原因)，其余抛 TerminationError。

    `allow_retention_readonly_receiver` 仅由终止服务模板通知显式打开，普通消息接口不受影响。
    """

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
            allow_retention_readonly_receiver=allow_retention_readonly_receiver,
        )
    except MessageError as exc:
        if exc.code in NOTIFY_SKIP_CODES:
            return None, exc.code
        raise TerminationError(exc.code, exc.message, exc.http_status) from exc
    return message.id, None


async def _enter_retention_readonly_for_subject(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    subject_user_id: UUID,
) -> list[UUID]:
    """把 active 目标账号转入 5 天只读保留期并撤销活跃刷新家族（本校审批通过/平台通过共用）。

    与账号停用同口径：只撤「未撤销且未过期」活着家族（谓词与 UPDATE 逐字一致）；
    所有语句显式带 tenant_id，调用方已在租户连接内并先对目标用户行加 `FOR UPDATE` 锁。
    """
    families: list[UUID] = list(
        (
            await session.execute(
                text(
                    "select distinct family_id from public.refresh_tokens "
                    "where user_id = :uid and tenant_id = :tid "
                    "and revoked_at is null and expires_at > now()"
                ),
                {"uid": subject_user_id, "tid": tenant_id},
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
        {"uid": subject_user_id, "tid": tenant_id},
    )
    changed = await session.execute(
        text(
            "update public.users set status = 'retention_readonly', "
            "token_version = token_version + 1, updated_at = now() "
            "where id = :uid and tenant_id = :tid and status = 'active'"
        ),
        {"uid": subject_user_id, "tid": tenant_id},
    )
    if cast(Any, changed).rowcount != 1:
        raise TerminationError(
            "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE",
            "被处理账号当前状态不可进入保留期",
            409,
        )
    return families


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
    if await _find_active_for_subject(session, tenant_id, subject_user_id) is not None:
        raise TerminationError(
            "ACCOUNT_TERMINATION_ALREADY_IN_PROGRESS",
            "该账号已有进行中的删除/撤权申请",
            409,
        )
    saas_required = await _is_unique_active_super_admin(session, tenant_id, subject_user_id)

    term_id = uuid4()
    now = datetime.now(UTC)
    request = AccountTerminationRequest(
        id=term_id,
        tenant_id=tenant_id,
        subject_user_id=subject_user_id,
        initiator_type=initiator_type,
        requested_by=actor_id,
        status=(
            TERMINATION_PENDING_SAAS_REVIEW if saas_required else TERMINATION_PENDING_APPROVAL
        ),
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
    approval_view: ApprovalRequestView | None = None
    if not saas_required:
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
        requested_content = (
            "您的账号收到一条账号删除/撤权申请，已提交平台复核，复核结果将另行通知。"
            if saas_required
            else "您的账号收到一条账号删除/撤权申请，已提交审批，审批结果将另行通知。"
        )
        message_id, skipped_reason = await _notify_in_session(
            session,
            tenant_id=tenant_id,
            sender_id=actor_id,
            receiver_id=subject_user_id,
            subject=SUBJECT_REQUESTED,
            content=requested_content,
            idempotency_key=f"account-termination-requested-{term_id}",
            template_code=TEMPLATE_REQUESTED,
            request_id=request_id,
        )
        notified = message_id is not None

    approval_request_id = approval_view.id if approval_view is not None else None
    audit_action = (
        "campus.account_termination.requested"
        if initiator_type == INITIATOR_SELF
        else "school.account_termination.requested"
    )
    audit_metadata: dict[str, Any] = {
        "subject_user_id": str(subject_user_id),
        "initiator_type": initiator_type,
        "approval_request_id": str(approval_request_id) if approval_request_id else None,
    }
    if saas_required:
        audit_metadata["routed_to"] = "saas_review"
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
        approval_request_id=approval_request_id,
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
                families = await _enter_retention_readonly_for_subject(
                    session,
                    tenant_id=tenant_id,
                    subject_user_id=termination.subject_user_id,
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


async def _active_appeal_reviewer_ids(
    session: AsyncSession, tenant_id: UUID
) -> list[UUID]:
    """同租持有申诉处理权限且状态 active 的用户（按 id 稳定排序）。"""

    rows = await session.execute(
        text(
            "select distinct u.id from public.users u "
            "join public.user_roles ur on ur.user_id = u.id and ur.tenant_id = u.tenant_id "
            "join public.role_permissions rp on rp.role_id = ur.role_id "
            "and rp.tenant_id = ur.tenant_id "
            "join public.permissions p on p.id = rp.permission_id "
            "where u.tenant_id = :tid and u.status = 'active' "
            "and p.code = 'school.account_termination.appeal' "
            "order by u.id"
        ),
        {"tid": tenant_id},
    )
    return [row[0] for row in rows.all()]


async def _notify_subject(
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
    """终止流程给被处理人的模板通知：显式允许 retention_readonly 收件人。"""

    return await _notify_in_session(
        session,
        tenant_id=tenant_id,
        sender_id=sender_id,
        receiver_id=receiver_id,
        subject=subject,
        content=content,
        idempotency_key=idempotency_key,
        template_code=template_code,
        request_id=request_id,
        allow_retention_readonly_receiver=True,
    )


async def _notify_appeal_reviewers(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    termination: AccountTerminationRequest,
    event_id: UUID,
    request_id: str | None,
) -> tuple[int, UUID | None, str | None]:
    """申诉提交通知持申诉处理权限的管理员；无可用发送者/收件人时降级留痕。"""

    reviewers = await _active_appeal_reviewer_ids(session, tenant_id)
    reviewers = [uid for uid in reviewers if uid != termination.subject_user_id]
    sender_id: UUID | None = None
    if termination.approved_by is not None:
        sender = await _user_repo(session, tenant_id).get(termination.approved_by)
        if sender is not None and sender.status == "active":
            sender_id = sender.id
    if sender_id is None:
        if len(reviewers) < 2:
            return 0, None, "MESSAGE_SENDER_UNAVAILABLE" if reviewers else "NO_ACTIVE_RECIPIENT"
        sender_id = reviewers[0]
    recipient_ids = [uid for uid in reviewers if uid != sender_id]
    if not recipient_ids:
        return 0, None, "NO_ACTIVE_RECIPIENT"
    sent = 0
    first_message_id: UUID | None = None
    skipped_reason: str | None = None
    for receiver_id in recipient_ids:
        message_id, skipped = await _notify_in_session(
            session,
            tenant_id=tenant_id,
            sender_id=sender_id,
            receiver_id=receiver_id,
            subject=SUBJECT_APPEALED_ADMIN,
            content="有用户提交了账号删除/撤权申诉，请及时复核。",
            idempotency_key=f"account-termination-appealed-{event_id}-{receiver_id}",
            template_code=TEMPLATE_APPEALED_ADMIN,
            request_id=request_id,
        )
        if message_id is not None:
            sent += 1
            if first_message_id is None:
                first_message_id = message_id
        elif skipped is not None:
            skipped_reason = skipped
    if sent == 0:
        return 0, None, skipped_reason or "NO_ACTIVE_RECIPIENT"
    return sent, first_message_id, None


async def _replay_existing_event(
    session: AsyncSession,
    tenant_id: UUID,
    request: AccountTerminationRequest,
    *,
    existing: AccountTerminationEvent,
    expected_type: str,
    expected_hash: str,
) -> AccountTerminationView:
    if existing.event_type != expected_type or existing.request_hash != expected_hash:
        raise TerminationError(
            "IDEMPOTENCY_KEY_REUSED",
            "该 Idempotency-Key 已用于另一次账号删除/撤权操作",
            409,
        )
    return await _to_view(session, tenant_id, request, replayed=True)


async def _append_success_audit(
    session: AsyncSession,
    *,
    action: str,
    tenant_id: UUID,
    termination_id: UUID,
    actor_id: UUID,
    metadata: dict[str, Any],
    request_id: str | None,
) -> None:
    await append_audit(
        session,
        action=action,
        resource_type="account_termination_request",
        resource_id=str(termination_id),
        actor_realm="tenant",
        actor_id=actor_id,
        tenant_id=tenant_id,
        result="success",
        metadata=metadata,
        request_id=request_id,
    )


async def _notify_outcome_and_audit(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    termination: AccountTerminationRequest,
    sender_id: UUID,
    subject: str,
    content: str,
    template_code: str,
    message_key: str,
    audit_action: str,
    metadata: dict[str, Any],
    request_id: str | None,
) -> UUID | None:
    message_id, skipped_reason = await _notify_subject(
        session,
        tenant_id=tenant_id,
        sender_id=sender_id,
        receiver_id=termination.subject_user_id,
        subject=subject,
        content=content,
        idempotency_key=message_key,
        template_code=template_code,
        request_id=request_id,
    )
    metadata["notified"] = message_id is not None
    metadata["message_id"] = str(message_id) if message_id is not None else None
    if skipped_reason is not None:
        metadata["notify_skipped_reason"] = skipped_reason
    await _append_success_audit(
        session,
        action=audit_action,
        tenant_id=tenant_id,
        termination_id=termination.id,
        actor_id=sender_id,
        metadata=metadata,
        request_id=request_id,
    )
    return message_id


async def submit_self_appeal(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    reason: str | None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> AccountTerminationView:
    """DEL-04：保留期只读账号本人提交申诉（RETENTION_READONLY → APPEALED）。"""

    termination_id: UUID | None = None
    try:
        key = _require_idempotency_key(idempotency_key)
        cleaned_reason = normalize_required_reason(reason)
        async with db_session(tenant_id=tenant_id) as session:
            termination = await _find_active_for_subject(
                session, tenant_id, actor_id, for_update=True
            )
            existing = await _find_event_by_key(session, tenant_id, actor_id, key)
            if existing is not None:
                existing_request = termination
                if existing_request is None or existing_request.id != existing.request_id:
                    existing_request = await _termination_repo(session, tenant_id).get(
                        existing.request_id
                    )
                if existing_request is None:
                    raise TerminationError(
                        "ACCOUNT_TERMINATION_NOT_APPEALABLE", "当前没有可申诉的保留期申请", 409
                    )
                termination_id = existing_request.id
                expected_hash = transition_request_fingerprint(
                    scope="appeal",
                    actor_id=actor_id,
                    termination_id=existing_request.id,
                    reason=cleaned_reason,
                )
                return await _replay_existing_event(
                    session,
                    tenant_id,
                    existing_request,
                    existing=existing,
                    expected_type="appealed",
                    expected_hash=expected_hash,
                )
            if termination is None or termination.status != TERMINATION_RETENTION_READONLY:
                raise TerminationError(
                    "ACCOUNT_TERMINATION_NOT_APPEALABLE", "当前没有可申诉的保留期申请", 409
                )
            termination_id = termination.id
            subject = await _user_repo(session, tenant_id).get(actor_id, with_for_update=True)
            if subject is None or subject.status != "retention_readonly":
                raise TerminationError(
                    "ACCOUNT_TERMINATION_NOT_APPEALABLE", "当前账号状态不可申诉", 409
                )
            fingerprint = transition_request_fingerprint(
                scope="appeal",
                actor_id=actor_id,
                termination_id=termination.id,
                reason=cleaned_reason,
            )
            now = datetime.now(UTC)
            termination.status = TERMINATION_APPEALED
            termination.appeal_submitted_at = now
            event = await _event_repo(session, tenant_id).add(
                AccountTerminationEvent(
                    tenant_id=tenant_id,
                    request_id=termination.id,
                    event_type="appealed",
                    actor_id=actor_id,
                    reason=cleaned_reason,
                    idempotency_key=key,
                    request_hash=fingerprint,
                )
            )
            notified_count, first_message_id, skipped_reason = await _notify_appeal_reviewers(
                session,
                tenant_id=tenant_id,
                termination=termination,
                event_id=event.id,
                request_id=request_id,
            )
            audit_metadata: dict[str, Any] = {
                "subject_user_id": str(termination.subject_user_id),
                "from_status": TERMINATION_RETENTION_READONLY,
                "to_status": TERMINATION_APPEALED,
                "appeal_submitted_at": now.isoformat(),
                "notified": notified_count > 0,
                "notified_count": notified_count,
                "message_id": str(first_message_id) if first_message_id is not None else None,
            }
            if skipped_reason is not None:
                audit_metadata["notify_skipped_reason"] = skipped_reason
            await _append_success_audit(
                session,
                action="campus.account_termination.appealed",
                tenant_id=tenant_id,
                termination_id=termination.id,
                actor_id=actor_id,
                metadata=audit_metadata,
                request_id=request_id,
            )
            await session.flush()
            return await _to_view(session, tenant_id, termination, replayed=False)
    except TerminationError as exc:
        if exc.http_status in (403, 404, 409, 422):
            await record_termination_denied(
                tenant_id=tenant_id,
                actor_id=actor_id,
                subject_user_id=actor_id,
                request_id=request_id,
                code=exc.code,
                termination_id=termination_id,
                action="appeal",
                audit_action="campus.account_termination.appeal.denied",
            )
        raise
    except IntegrityError as exc:
        await record_termination_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            subject_user_id=actor_id,
            request_id=request_id,
            code="IDEMPOTENCY_KEY_REUSED",
            termination_id=termination_id,
            action="appeal",
            audit_action="campus.account_termination.appeal.denied",
        )
        raise TerminationError(
            "IDEMPOTENCY_KEY_REUSED", "该 Idempotency-Key 已用于另一次账号删除/撤权操作", 409
        ) from exc


async def freeze_termination(
    *,
    tenant_id: UUID,
    termination_id: UUID,
    actor_id: UUID,
    reason: str | None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> AccountTerminationView:
    """DEL-04：冻结保留期申请（RETENTION_READONLY → FROZEN，暂停倒计时）。"""

    try:
        key = _require_idempotency_key(idempotency_key)
        cleaned_reason = normalize_required_reason(reason)
        expected_hash = transition_request_fingerprint(
            scope="freeze",
            actor_id=actor_id,
            termination_id=termination_id,
            reason=cleaned_reason,
        )
        async with db_session(tenant_id=tenant_id) as session:
            termination = await _termination_repo(session, tenant_id).get(
                termination_id, with_for_update=True
            )
            if termination is None:
                raise TerminationError("ACCOUNT_TERMINATION_NOT_FOUND", "申请不存在", 404)
            existing = await _find_event_by_key(session, tenant_id, actor_id, key)
            if existing is not None:
                if existing.request_id != termination_id:
                    raise TerminationError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一次账号删除/撤权操作",
                        409,
                    )
                return await _replay_existing_event(
                    session,
                    tenant_id,
                    termination,
                    existing=existing,
                    expected_type="frozen",
                    expected_hash=expected_hash,
                )
            if termination.status != TERMINATION_RETENTION_READONLY:
                raise TerminationError(
                    "ACCOUNT_TERMINATION_NOT_FREEZABLE", "当前申请状态不可冻结", 409
                )
            now = datetime.now(UTC)
            termination.status = TERMINATION_FROZEN
            termination.freeze_started_at = now
            termination.freeze_reason = cleaned_reason
            event = await _event_repo(session, tenant_id).add(
                AccountTerminationEvent(
                    tenant_id=tenant_id,
                    request_id=termination.id,
                    event_type="frozen",
                    actor_id=actor_id,
                    reason=cleaned_reason,
                    idempotency_key=key,
                    request_hash=expected_hash,
                )
            )
            audit_metadata: dict[str, Any] = {
                "subject_user_id": str(termination.subject_user_id),
                "from_status": TERMINATION_RETENTION_READONLY,
                "to_status": TERMINATION_FROZEN,
                "freeze_started_at": now.isoformat(),
                "retention_end_at": (
                    termination.retention_end_at.isoformat()
                    if termination.retention_end_at is not None
                    else None
                ),
            }
            await _notify_outcome_and_audit(
                session,
                tenant_id=tenant_id,
                termination=termination,
                sender_id=actor_id,
                subject=SUBJECT_FROZEN,
                content="您的账号删除/撤权保留期已冻结，倒计时暂停，等待管理员人工复核。",
                template_code=TEMPLATE_FROZEN,
                message_key=f"account-termination-frozen-{event.id}",
                audit_action="school.account_termination.frozen",
                metadata=audit_metadata,
                request_id=request_id,
            )
            await session.flush()
            return await _to_view(session, tenant_id, termination, replayed=False)
    except TerminationError as exc:
        if exc.http_status in (403, 404, 409, 422):
            await record_termination_denied(
                tenant_id=tenant_id,
                actor_id=actor_id,
                request_id=request_id,
                code=exc.code,
                termination_id=termination_id,
                action="freeze",
                audit_action="school.account_termination.freeze.denied",
            )
        raise
    except IntegrityError as exc:
        await record_termination_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            request_id=request_id,
            code="IDEMPOTENCY_KEY_REUSED",
            termination_id=termination_id,
            action="freeze",
            audit_action="school.account_termination.freeze.denied",
        )
        raise TerminationError(
            "IDEMPOTENCY_KEY_REUSED", "该 Idempotency-Key 已用于另一次账号删除/撤权操作", 409
        ) from exc


async def unfreeze_termination(
    *,
    tenant_id: UUID,
    termination_id: UUID,
    actor_id: UUID,
    reason: str | None,
    extend_days: int | None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> AccountTerminationView:
    """DEL-04：冻结复核恢复/延长（FROZEN → RETENTION_READONLY）。"""

    try:
        key = _require_idempotency_key(idempotency_key)
        cleaned_reason = normalize_required_reason(reason)
        days = normalize_extend_days(extend_days)
        expected_hash = transition_request_fingerprint(
            scope="unfreeze",
            actor_id=actor_id,
            termination_id=termination_id,
            reason=cleaned_reason,
            extra=str(days),
        )
        async with db_session(tenant_id=tenant_id) as session:
            termination = await _termination_repo(session, tenant_id).get(
                termination_id, with_for_update=True
            )
            if termination is None:
                raise TerminationError("ACCOUNT_TERMINATION_NOT_FOUND", "申请不存在", 404)
            existing = await _find_event_by_key(session, tenant_id, actor_id, key)
            if existing is not None:
                if existing.request_id != termination_id:
                    raise TerminationError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一次账号删除/撤权操作",
                        409,
                    )
                return await _replay_existing_event(
                    session,
                    tenant_id,
                    termination,
                    existing=existing,
                    expected_type="unfrozen",
                    expected_hash=expected_hash,
                )
            if (
                termination.status != TERMINATION_FROZEN
                or termination.freeze_started_at is None
                or termination.retention_end_at is None
            ):
                raise TerminationError(
                    "ACCOUNT_TERMINATION_NOT_FROZEN", "当前申请状态不可解冻复核", 409
                )
            now = datetime.now(UTC)
            previous_end = termination.retention_end_at
            new_end = adjust_retention_end(
                previous_end, termination.freeze_started_at, now, extend_days=days
            )
            paused_seconds = max(0, int((now - termination.freeze_started_at).total_seconds()))
            termination.status = TERMINATION_RETENTION_READONLY
            termination.retention_end_at = new_end
            termination.freeze_started_at = None
            termination.freeze_reason = None
            event = await _event_repo(session, tenant_id).add(
                AccountTerminationEvent(
                    tenant_id=tenant_id,
                    request_id=termination.id,
                    event_type="unfrozen",
                    actor_id=actor_id,
                    reason=cleaned_reason,
                    idempotency_key=key,
                    request_hash=expected_hash,
                )
            )
            audit_metadata: dict[str, Any] = {
                "subject_user_id": str(termination.subject_user_id),
                "from_status": TERMINATION_FROZEN,
                "to_status": TERMINATION_RETENTION_READONLY,
                "previous_retention_end_at": previous_end.isoformat(),
                "retention_end_at": new_end.isoformat(),
                "paused_seconds": paused_seconds,
                "extend_days": days,
            }
            await _notify_outcome_and_audit(
                session,
                tenant_id=tenant_id,
                termination=termination,
                sender_id=actor_id,
                subject=SUBJECT_UNFROZEN,
                content=(
                    "您的账号删除/撤权保留期已完成复核，倒计时恢复"
                    f"（截止北京时间 {_beijing_date_text(new_end)}）。"
                ),
                template_code=TEMPLATE_UNFROZEN,
                message_key=f"account-termination-unfrozen-{event.id}",
                audit_action="school.account_termination.unfrozen",
                metadata=audit_metadata,
                request_id=request_id,
            )
            await session.flush()
            return await _to_view(session, tenant_id, termination, replayed=False)
    except TerminationError as exc:
        if exc.http_status in (403, 404, 409, 422):
            await record_termination_denied(
                tenant_id=tenant_id,
                actor_id=actor_id,
                request_id=request_id,
                code=exc.code,
                termination_id=termination_id,
                action="unfreeze",
                audit_action="school.account_termination.freeze.denied",
            )
        raise
    except IntegrityError as exc:
        await record_termination_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            request_id=request_id,
            code="IDEMPOTENCY_KEY_REUSED",
            termination_id=termination_id,
            action="unfreeze",
            audit_action="school.account_termination.freeze.denied",
        )
        raise TerminationError(
            "IDEMPOTENCY_KEY_REUSED", "该 Idempotency-Key 已用于另一次账号删除/撤权操作", 409
        ) from exc


async def review_appeal(
    *,
    tenant_id: UUID,
    termination_id: UUID,
    actor_id: UUID,
    decision: str,
    reason: str | None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> AccountTerminationView:
    """DEL-04：处理申诉（APPEALED → 维持 RETENTION_READONLY / 撤销 REJECTED 恢复 active）。"""

    families: list[UUID] = []
    try:
        key = _require_idempotency_key(idempotency_key)
        cleaned_reason = normalize_required_reason(reason)
        if decision not in ("maintain", "revoke"):
            raise TerminationError(
                "ACCOUNT_TERMINATION_DECISION_INVALID", "复核结论非法", 422, field="decision"
            )
        expected_type = "appeal_maintained" if decision == "maintain" else "appeal_revoked"
        expected_hash = transition_request_fingerprint(
            scope=f"appeal_review:{decision}",
            actor_id=actor_id,
            termination_id=termination_id,
            reason=cleaned_reason,
        )
        async with db_session(tenant_id=tenant_id) as session:
            termination = await _termination_repo(session, tenant_id).get(
                termination_id, with_for_update=True
            )
            if termination is None:
                raise TerminationError("ACCOUNT_TERMINATION_NOT_FOUND", "申请不存在", 404)
            existing = await _find_event_by_key(session, tenant_id, actor_id, key)
            if existing is not None:
                if existing.request_id != termination_id:
                    raise TerminationError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一次账号删除/撤权操作",
                        409,
                    )
                return await _replay_existing_event(
                    session,
                    tenant_id,
                    termination,
                    existing=existing,
                    expected_type=expected_type,
                    expected_hash=expected_hash,
                )
            if (
                termination.status != TERMINATION_APPEALED
                or termination.appeal_submitted_at is None
                or termination.retention_end_at is None
            ):
                raise TerminationError(
                    "ACCOUNT_TERMINATION_NOT_APPEALED", "当前申请状态不可处理申诉", 409
                )
            now = datetime.now(UTC)
            if decision == "maintain":
                previous_end = termination.retention_end_at
                new_end = adjust_retention_end(
                    previous_end, termination.appeal_submitted_at, now
                )
                paused_seconds = max(
                    0, int((now - termination.appeal_submitted_at).total_seconds())
                )
                termination.status = TERMINATION_RETENTION_READONLY
                termination.retention_end_at = new_end
                termination.appeal_submitted_at = None
                event = await _event_repo(session, tenant_id).add(
                    AccountTerminationEvent(
                        tenant_id=tenant_id,
                        request_id=termination.id,
                        event_type="appeal_maintained",
                        actor_id=actor_id,
                        reason=cleaned_reason,
                        idempotency_key=key,
                        request_hash=expected_hash,
                    )
                )
                audit_metadata: dict[str, Any] = {
                    "subject_user_id": str(termination.subject_user_id),
                    "decision": "maintain",
                    "from_status": TERMINATION_APPEALED,
                    "to_status": TERMINATION_RETENTION_READONLY,
                    "previous_retention_end_at": previous_end.isoformat(),
                    "retention_end_at": new_end.isoformat(),
                    "paused_seconds": paused_seconds,
                }
                await _notify_outcome_and_audit(
                    session,
                    tenant_id=tenant_id,
                    termination=termination,
                    sender_id=actor_id,
                    subject=SUBJECT_APPEAL_MAINTAINED,
                    content=(
                        "您的账号删除/撤权申诉已复核，维持原处理；保留期继续计算"
                        f"（截止北京时间 {_beijing_date_text(new_end)}）。"
                    ),
                    template_code=TEMPLATE_APPEAL_MAINTAINED,
                    message_key=f"account-termination-appeal-maintained-{event.id}",
                    audit_action="school.account_termination.appeal_maintained",
                    metadata=audit_metadata,
                    request_id=request_id,
                )
            else:
                subject = await _user_repo(session, tenant_id).get(
                    termination.subject_user_id, with_for_update=True
                )
                if subject is None or subject.status != "retention_readonly":
                    raise TerminationError(
                        "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE",
                        "被处理账号当前状态不可恢复",
                        409,
                    )
                changed = await session.execute(
                    text(
                        "update public.users set status = 'active', "
                        "token_version = token_version + 1, updated_at = now() "
                        "where id = :uid and tenant_id = :tid and status = 'retention_readonly'"
                    ),
                    {"uid": termination.subject_user_id, "tid": tenant_id},
                )
                if cast(Any, changed).rowcount != 1:
                    raise TerminationError(
                        "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE",
                        "被处理账号当前状态不可恢复",
                        409,
                    )
                # raw SQL 更新后同步身份映射，避免后续通知读到旧 retention_readonly。
                await session.refresh(subject)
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
                        "revoked_reason = 'admin_revoke' "
                        "where user_id = :uid and tenant_id = :tid "
                        "and revoked_at is null and expires_at > now()"
                    ),
                    {"uid": termination.subject_user_id, "tid": tenant_id},
                )
                termination.status = TERMINATION_REJECTED
                termination.appeal_submitted_at = None
                event = await _event_repo(session, tenant_id).add(
                    AccountTerminationEvent(
                        tenant_id=tenant_id,
                        request_id=termination.id,
                        event_type="appeal_revoked",
                        actor_id=actor_id,
                        reason=cleaned_reason,
                        idempotency_key=key,
                        request_hash=expected_hash,
                    )
                )
                audit_metadata = {
                    "subject_user_id": str(termination.subject_user_id),
                    "decision": "revoke",
                    "from_status": TERMINATION_APPEALED,
                    "to_status": TERMINATION_REJECTED,
                    "sessions_revoked": len(families),
                }
                await _notify_outcome_and_audit(
                    session,
                    tenant_id=tenant_id,
                    termination=termination,
                    sender_id=actor_id,
                    subject=SUBJECT_APPEAL_REVOKED,
                    content="您的账号删除/撤权申诉已复核通过并撤销原处理，账号已恢复正常使用。",
                    template_code=TEMPLATE_APPEAL_REVOKED,
                    message_key=f"account-termination-appeal-revoked-{event.id}",
                    audit_action="school.account_termination.appeal_revoked",
                    metadata=audit_metadata,
                    request_id=request_id,
                )
            await session.flush()
            view = await _to_view(session, tenant_id, termination, replayed=False)
    except TerminationError as exc:
        if exc.http_status in (403, 404, 409, 422):
            await record_termination_denied(
                tenant_id=tenant_id,
                actor_id=actor_id,
                request_id=request_id,
                code=exc.code,
                termination_id=termination_id,
                action=decision,
                audit_action="school.account_termination.appeal.denied",
            )
        raise
    except IntegrityError as exc:
        await record_termination_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            request_id=request_id,
            code="IDEMPOTENCY_KEY_REUSED",
            termination_id=termination_id,
            action=decision,
            audit_action="school.account_termination.appeal.denied",
        )
        raise TerminationError(
            "IDEMPOTENCY_KEY_REUSED", "该 Idempotency-Key 已用于另一次账号删除/撤权操作", 409
        ) from exc
    if families:
        await revocation.delete_sessions(families, realm="tenant")
    return view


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


async def _load_user_profiles(
    session: AsyncSession, tenant_id: UUID, user_ids: set[UUID]
) -> dict[UUID, tuple[str | None, str]]:
    """同租批量取用户显示名与类型；缺失/已匿名化用户返回空映射项。"""

    if not user_ids:
        return {}
    rows = (
        await session.execute(
            _user_repo(session, tenant_id)
            .base_query()
            .with_only_columns(User.id, User.display_name, User.user_type)
            .where(User.id.in_(user_ids))
        )
    ).all()
    return {row[0]: (row[1], row[2]) for row in rows}


async def _load_events_by_request(
    session: AsyncSession, tenant_id: UUID, request_ids: set[UUID]
) -> dict[UUID, list[AccountTerminationEvent]]:
    if not request_ids:
        return {}
    rows = (
        (
            await session.execute(
                _event_repo(session, tenant_id)
                .base_query()
                .where(AccountTerminationEvent.request_id.in_(request_ids))
                .order_by(
                    AccountTerminationEvent.created_at.asc(),
                    AccountTerminationEvent.id.asc(),
                )
            )
        )
        .scalars()
        .all()
    )
    grouped: dict[UUID, list[AccountTerminationEvent]] = {}
    for event in rows:
        grouped.setdefault(event.request_id, []).append(event)
    return grouped


async def list_my_terminations(
    *,
    tenant_id: UUID,
    subject_user_id: UUID,
    limit: int = 20,
    cursor: str | None = None,
) -> tuple[list[MyTerminationView], str | None]:
    """C 端本人进度：按被处理人查询（含本人自提与管理员发起），最小字段。"""

    if limit < 1 or limit > MAX_TERMINATION_CANDIDATE_LIMIT:
        raise TerminationError(
            "ACCOUNT_TERMINATION_LIMIT_INVALID",
            f"每页条数需在 1–{MAX_TERMINATION_CANDIDATE_LIMIT} 之间",
            422,
            field="limit",
        )
    async with db_session(tenant_id=tenant_id) as session:
        try:
            requests, next_cursor = await _termination_repo(session, tenant_id).list_cursor(
                limit=limit,
                cursor=cursor,
                extra=AccountTerminationRequest.subject_user_id == subject_user_id,
            )
        except CursorError as exc:
            raise TerminationError(
                "ACCOUNT_TERMINATION_CURSOR_INVALID", "分页游标非法", 422, field="cursor"
            ) from exc
        events_by_request = await _load_events_by_request(
            session, tenant_id, {request.id for request in requests}
        )
        items: list[MyTerminationView] = []
        for request in requests:
            events = events_by_request.get(request.id, [])
            reject_reason = next(
                (
                    event.reason
                    for event in reversed(events)
                    if event.event_type in ("rejected", "saas_rejected") and event.reason
                ),
                None,
            )
            items.append(
                MyTerminationView(
                    id=request.id,
                    status=request.status,
                    initiator_type=request.initiator_type,
                    retention_start_at=request.retention_start_at,
                    retention_end_at=request.retention_end_at,
                    freeze_started_at=request.freeze_started_at,
                    appeal_submitted_at=request.appeal_submitted_at,
                    created_at=request.created_at,
                    reject_reason=reject_reason,
                    events=tuple(
                        MyTerminationEventView(
                            event_type=event.event_type, created_at=event.created_at
                        )
                        for event in events
                    ),
                )
            )
        return items, next_cursor


async def list_terminations(
    *,
    tenant_id: UUID,
    status: str | None = None,
    initiator_type: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
) -> tuple[list[TerminationListItemView], str | None]:
    """B 端终止申请列表：状态/发起方式筛选 + keyset 游标，最小字段。"""

    if limit < 1 or limit > MAX_TERMINATION_CANDIDATE_LIMIT:
        raise TerminationError(
            "ACCOUNT_TERMINATION_LIMIT_INVALID",
            f"每页条数需在 1–{MAX_TERMINATION_CANDIDATE_LIMIT} 之间",
            422,
            field="limit",
        )
    conditions = []
    if status is not None and status.strip():
        normalized_status = status.strip()
        if normalized_status not in TERMINATION_STATUSES:
            raise TerminationError(
                "ACCOUNT_TERMINATION_FILTER_INVALID",
                "状态筛选值非法",
                422,
                field="status",
            )
        conditions.append(AccountTerminationRequest.status == normalized_status)
    if initiator_type is not None and initiator_type.strip():
        normalized_initiator = initiator_type.strip()
        if normalized_initiator not in INITIATORS:
            raise TerminationError(
                "ACCOUNT_TERMINATION_FILTER_INVALID",
                "发起方式筛选值非法",
                422,
                field="initiator_type",
            )
        conditions.append(AccountTerminationRequest.initiator_type == normalized_initiator)
    async with db_session(tenant_id=tenant_id) as session:
        try:
            requests, next_cursor = await _termination_repo(session, tenant_id).list_cursor(
                limit=limit,
                cursor=cursor,
                extra=and_(*conditions) if conditions else None,
            )
        except CursorError as exc:
            raise TerminationError(
                "ACCOUNT_TERMINATION_CURSOR_INVALID", "分页游标非法", 422, field="cursor"
            ) from exc
        user_ids = {request.subject_user_id for request in requests} | {
            request.requested_by for request in requests
        }
        profiles = await _load_user_profiles(session, tenant_id, user_ids)
        items: list[TerminationListItemView] = []
        for request in requests:
            subject_profile = profiles.get(request.subject_user_id)
            requester_profile = profiles.get(request.requested_by)
            items.append(
                TerminationListItemView(
                    id=request.id,
                    status=request.status,
                    initiator_type=request.initiator_type,
                    subject_user_id=request.subject_user_id,
                    subject_display_name=(
                        subject_profile[0] if subject_profile is not None else None
                    ),
                    subject_user_type=(
                        subject_profile[1] if subject_profile is not None else None
                    ),
                    requested_by=request.requested_by,
                    requested_by_display_name=(
                        requester_profile[0] if requester_profile is not None else None
                    ),
                    retention_end_at=request.retention_end_at,
                    created_at=request.created_at,
                )
            )
        return items, next_cursor


async def get_termination_detail(
    *,
    tenant_id: UUID,
    termination_id: UUID,
) -> TerminationDetailView:
    """B 端终止申请详情：同租 404、事件时间线、删除证明仅时间字段。"""

    async with db_session(tenant_id=tenant_id) as session:
        request = await _termination_repo(session, tenant_id).get(termination_id)
        if request is None:
            raise TerminationError("ACCOUNT_TERMINATION_NOT_FOUND", "申请不存在", 404)
        events_by_request = await _load_events_by_request(session, tenant_id, {request.id})
        events = events_by_request.get(request.id, [])
        actor_ids = {event.actor_id for event in events if event.actor_id is not None}
        profiles = await _load_user_profiles(
            session,
            tenant_id,
            {request.subject_user_id, request.requested_by} | actor_ids,
        )
        subject_profile = profiles.get(request.subject_user_id)
        requester_profile = profiles.get(request.requested_by)
        proof = (
            await session.execute(
                _proof_repo(session, tenant_id)
                .base_query()
                .where(DeletionProof.request_id == request.id)
            )
        ).scalars().first()
        approval_request_id = await _approval_request_id_for(session, tenant_id, request.id)
        submitted_reason = next(
            (event.reason for event in events if event.event_type == "submitted"), None
        )
        return TerminationDetailView(
            id=request.id,
            status=request.status,
            initiator_type=request.initiator_type,
            subject_user_id=request.subject_user_id,
            subject_display_name=subject_profile[0] if subject_profile is not None else None,
            subject_user_type=subject_profile[1] if subject_profile is not None else None,
            requested_by=request.requested_by,
            requested_by_display_name=(
                requester_profile[0] if requester_profile is not None else None
            ),
            reason=submitted_reason,
            approval_request_id=approval_request_id,
            retention_start_at=request.retention_start_at,
            retention_end_at=request.retention_end_at,
            freeze_started_at=request.freeze_started_at,
            freeze_reason=request.freeze_reason,
            appeal_submitted_at=request.appeal_submitted_at,
            created_at=request.created_at,
            updated_at=request.updated_at,
            events=tuple(
                TerminationEventView(
                    event_type=event.event_type,
                    created_at=event.created_at,
                    actor_id=event.actor_id,
                    actor_display_name=(
                        profiles[event.actor_id][0]
                        if event.actor_id is not None and event.actor_id in profiles
                        else None
                    ),
                    reason=event.reason,
                )
                for event in events
            ),
            proof_generated_at=proof.generated_at if proof is not None else None,
            proof_backup_expiry_at=proof.backup_expiry_at if proof is not None else None,
        )


async def list_termination_subject_candidates(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    q: str | None = None,
    limit: int = 20,
) -> tuple[list[TerminationSubjectCandidateView], bool]:
    """管理员发起撤权/删除候选：同租 active 非本人，只返回 id/显示名/类型。"""

    if limit < 1 or limit > MAX_TERMINATION_CANDIDATE_LIMIT:
        raise TerminationError(
            "ACCOUNT_TERMINATION_CANDIDATE_LIMIT_INVALID",
            f"候选数量需在 1–{MAX_TERMINATION_CANDIDATE_LIMIT} 之间",
            422,
            field="limit",
        )
    search = (q or "").strip()
    if len(search) > MAX_TERMINATION_CANDIDATE_QUERY_LENGTH:
        raise TerminationError(
            "ACCOUNT_TERMINATION_CANDIDATE_QUERY_INVALID",
            f"搜索词不能超过 {MAX_TERMINATION_CANDIDATE_QUERY_LENGTH} 个字符",
            422,
            field="q",
        )
    async with db_session(tenant_id=tenant_id) as session:
        stmt = (
            _user_repo(session, tenant_id)
            .base_query()
            .with_only_columns(User.id, User.display_name, User.user_type)
            .where(User.status == "active", User.id != actor_id)
        )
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
            TerminationSubjectCandidateView(
                id=row[0], display_name=row[1], user_type=row[2]
            )
            for row in rows[:limit]
        ]
        return items, has_more


__all__ = [
    "AccountTerminationView",
    "MyTerminationEventView",
    "MyTerminationView",
    "TerminationDetailView",
    "TerminationError",
    "TerminationEventView",
    "TerminationListItemView",
    "TerminationSubjectCandidateView",
    "adjust_retention_end",
    "decide_termination_approval",
    "freeze_termination",
    "normalize_extend_days",
    "normalize_required_reason",
    "normalize_termination_reason",
    "record_termination_denied",
    "review_appeal",
    "submit_admin_termination",
    "submit_self_appeal",
    "submit_self_termination",
    "termination_request_fingerprint",
    "transition_request_fingerprint",
    "unfreeze_termination",
]