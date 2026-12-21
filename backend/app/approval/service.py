"""审批引擎最小实现（M3 KB-02 / APV-01 子集，`docs/design-briefs/M3-KB-02.md` 已确认 D6）。

口径（`docs/state-machines.md` §6 / `docs/spec.md` §3.8）：

- 本点只有单步审批：`approval_steps` 恒 1 行，审批人池 = 持 `school.kb.approval`
  且**非提交人非上传者**（`docs/rbac-matrix.md`「上传者不得自批」+ spec「提交人不能自批」；
  判定复用 `app/approval/sod.py::evaluate_self_approval`，例外开关**不接入**，恒 403）；
- 列表/详情/动作按**租户级**（D5：权限码为主判据，不按提交人数据范围裁剪；
  与 `GET /school/permission-accounts` 的 TD-237 口径同源），仓储层用
  `ScopeBypass` 显式声明该口径，租户隔离仍由 `tenant_id` 谓词 + RLS 兜底；
- 决定/撤销走 `with_for_update` 行锁 + PENDING 状态校验：同一审批单只有一个最终动作
  （state-machines §11），并发第二个动作拿到锁后看到终态即 409；
- 审计由调用方（KB 服务层）以业务动作名写（`school.kb.approval.*`），引擎本身不重复留痕；
- 附件表/多步审批/超时提醒/通知不在本点（TD-286 → M5 APV-01 完整版）。
"""

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.approval.sod import ApprovalSeparationError, evaluate_self_approval
from app.audit.writer import append_audit
from app.core.metrics import record_audit_write_failure
from app.db.models.approval import (
    APPROVAL_TYPE_ACCOUNT_TERMINATION,
    APPROVAL_TYPE_KB_DOCUMENT,
    APPROVAL_TYPE_LEAVE,
    ApprovalAction,
    ApprovalCcRecipient,
    ApprovalRequest,
    ApprovalStep,
    ApprovalType,
)
from app.db.models.identity import User
from app.db.repository import ScopeBypass, TenantScopedRepository
from app.db.session import db_session

logger = logging.getLogger(__name__)

REASON_MAX_LENGTH = 500
IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,128}$")
SUPPORTED_APPROVAL_TYPES: tuple[str, ...] = (
    APPROVAL_TYPE_KB_DOCUMENT,
    APPROVAL_TYPE_LEAVE,
    APPROVAL_TYPE_ACCOUNT_TERMINATION,
)
DONE_STATUS_FILTERS: frozenset[str] = frozenset({"APPROVED", "REJECTED", "CANCELLED"})
TYPE_DECIDE_PERMISSIONS: dict[str, str] = {
    APPROVAL_TYPE_KB_DOCUMENT: "school.kb.approval",
    APPROVAL_TYPE_LEAVE: "school.approval.leave",
    APPROVAL_TYPE_ACCOUNT_TERMINATION: "school.approval.account_termination",
}
DEFAULT_REMIND_AFTER_HOURS = 24
DEFAULT_ESCALATE_AFTER_HOURS = 48
MIN_TIMEOUT_HOURS = 1
MAX_TIMEOUT_HOURS = 720
MAX_CC_RECIPIENTS = 20
CONFIG_REASON_MAX_LENGTH = 200
_TYPE_NAMES: dict[str, str] = {
    APPROVAL_TYPE_KB_DOCUMENT: "知识库文档版本审批",
    APPROVAL_TYPE_LEAVE: "请假审批",
    APPROVAL_TYPE_ACCOUNT_TERMINATION: "账号删除/撤权审批",
}

_REPOSITORY_BYPASS = ScopeBypass(
    reason="审批是租户级治理动作（简报 D5）：按权限码鉴权，不按提交人数据范围裁剪"
)


class ApprovalError(Exception):
    """审批业务错误（带机器可读码与建议 HTTP 状态码，供接口层映射）。"""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.extra: dict[str, Any] = extra or {}


@dataclass(frozen=True, slots=True)
class ApprovalStepView:
    id: UUID
    step_no: int
    status: str
    approver_id: UUID | None
    acted_by: UUID | None
    acted_at: datetime | None
    comment: str | None
    reminded_at: datetime | None = None
    escalated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ApprovalCcRecipientView:
    id: UUID
    user_id: UUID
    added_by: UUID
    created_at: datetime
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalCcCandidateView:
    id: UUID
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class ApprovalTypeConfigView:
    code: str
    name: str
    enabled: bool
    remind_after_hours: int
    escalate_after_hours: int


@dataclass(frozen=True, slots=True)
class ApprovalActionView:
    id: UUID
    actor_id: UUID
    action: str
    reason: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class ApprovalRequestView:
    id: UUID
    type_code: str
    title: str
    status: str
    result: str | None
    reject_reason: str | None
    submitter_id: UUID
    document_version_id: UUID | None
    leave_request_id: UUID | None
    account_termination_request_id: UUID | None
    payload: dict[str, Any] | None
    current_step: int
    created_at: datetime
    completed_at: datetime | None


@dataclass(frozen=True, slots=True)
class ApprovalDetail:
    request: ApprovalRequestView
    steps: tuple[ApprovalStepView, ...]
    actions: tuple[ApprovalActionView, ...]
    cc_recipients: tuple[ApprovalCcRecipientView, ...] = ()
    can_edit_cc: bool = False


def _request_repository(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[ApprovalRequest]:
    return TenantScopedRepository(session, ApprovalRequest, tenant_id, scope=_REPOSITORY_BYPASS)


def _step_repository(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[ApprovalStep]:
    return TenantScopedRepository(session, ApprovalStep, tenant_id, scope=_REPOSITORY_BYPASS)


def _action_repository(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[ApprovalAction]:
    return TenantScopedRepository(session, ApprovalAction, tenant_id, scope=_REPOSITORY_BYPASS)


def _cc_repository(
    session: AsyncSession, tenant_id: UUID
) -> TenantScopedRepository[ApprovalCcRecipient]:
    return TenantScopedRepository(
        session, ApprovalCcRecipient, tenant_id, scope=_REPOSITORY_BYPASS
    )


def _type_repository(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[ApprovalType]:
    return TenantScopedRepository(session, ApprovalType, tenant_id, scope=_REPOSITORY_BYPASS)


def _request_view(request: ApprovalRequest, type_code: str) -> ApprovalRequestView:
    return ApprovalRequestView(
        id=request.id,
        type_code=type_code,
        title=request.title,
        status=request.status,
        result=request.result,
        reject_reason=request.reject_reason,
        submitter_id=request.submitter_id,
        document_version_id=request.document_version_id,
        leave_request_id=request.leave_request_id,
        account_termination_request_id=request.account_termination_request_id,
        payload=dict(request.payload_json) if request.payload_json else None,
        current_step=request.current_step,
        created_at=request.created_at,
        completed_at=request.completed_at,
    )


def _step_view(step: ApprovalStep) -> ApprovalStepView:
    return ApprovalStepView(
        id=step.id,
        step_no=step.step_no,
        status=step.status,
        approver_id=step.approver_id,
        acted_by=step.acted_by,
        acted_at=step.acted_at,
        comment=step.comment,
        reminded_at=step.reminded_at,
        escalated_at=step.escalated_at,
    )


def _cc_view(
    recipient: ApprovalCcRecipient, display_name: str | None = None
) -> ApprovalCcRecipientView:
    return ApprovalCcRecipientView(
        id=recipient.id,
        user_id=recipient.user_id,
        added_by=recipient.added_by,
        created_at=recipient.created_at,
        display_name=display_name,
    )


def _cc_edit_allowed(
    request: ApprovalRequest,
    type_code: str,
    steps: Sequence[ApprovalStep],
    actor_id: UUID,
    actor_permissions: frozenset[str],
) -> bool:
    """设置抄送资格（PUT/详情 can_edit_cc/候选清单共用，避免规则漂移）。"""

    if actor_id == request.submitter_id:
        return True
    if type_code == APPROVAL_TYPE_LEAVE:
        # LEAVE 单按人指派审批：只有持请假审批权限且为本单指定审批人的教师可改抄送，
        # 不能仅凭类型权限让同租其他教师把自己加入抄送后读取请假内容。
        assigned = any(step.approver_id == actor_id for step in steps)
        return bool("school.approval.leave" in actor_permissions and assigned)
    required = TYPE_DECIDE_PERMISSIONS.get(type_code, "")
    return bool(required and required in actor_permissions)


def _type_config_view(approval_type: ApprovalType) -> ApprovalTypeConfigView:
    return ApprovalTypeConfigView(
        code=approval_type.code,
        name=approval_type.name,
        enabled=approval_type.enabled,
        remind_after_hours=approval_type.remind_after_hours,
        escalate_after_hours=approval_type.escalate_after_hours,
    )


def _action_view(action: ApprovalAction) -> ApprovalActionView:
    return ApprovalActionView(
        id=action.id,
        actor_id=action.actor_id,
        action=action.action,
        reason=action.reason,
        created_at=action.created_at,
    )


async def ensure_type(
    session: AsyncSession, *, tenant_id: UUID, code: str = APPROVAL_TYPE_KB_DOCUMENT
) -> ApprovalType:
    """按租户取审批类型（没有则创建；当前支持 KB_DOCUMENT 与 LEAVE）。

    首次提交存在并发窗口（同租户两笔同时首提撞 `uq_approval_types_tenant_code`）：
    INSERT 放在 SAVEPOINT 里，撞唯一约束时回滚到保存点后重查（外层事务不受污染）。
    """

    repository = _type_repository(session, tenant_id)
    stmt = repository.base_query().where(ApprovalType.code == code)
    existing = cast(
        ApprovalType | None, (await session.execute(stmt)).scalar_one_or_none()
    )
    if existing is not None:
        return existing
    approval_type = ApprovalType(
        tenant_id=tenant_id,
        code=code,
        name=_TYPE_NAMES.get(code, code),
        enabled=True,
        remind_after_hours=DEFAULT_REMIND_AFTER_HOURS,
        escalate_after_hours=DEFAULT_ESCALATE_AFTER_HOURS,
    )
    try:
        async with session.begin_nested():
            await repository.add(approval_type)
            await session.flush()
    except IntegrityError:
        recheck = cast(
            ApprovalType | None,
            (await session.execute(stmt)).scalar_one_or_none(),
        )
        if recheck is None:
            raise
        return recheck
    return approval_type


async def submit_request(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    title: str,
    submitter_id: UUID,
    payload: dict[str, Any],
    document_version_id: UUID | None = None,
    leave_request_id: UUID | None = None,
    account_termination_request_id: UUID | None = None,
    approver_id: UUID | None = None,
    type_code: str = APPROVAL_TYPE_KB_DOCUMENT,
) -> ApprovalRequestView:
    """创建审批单（PENDING + 单步 + submit 动作留痕）。

    「同一版本/同一请假单最多一个 PENDING 单」由部分唯一索引兜底：并发撞索引时
    `IntegrityError` 向上抛，由调用方映射为 409。`approver_id` 仅 LEAVE 使用，
    KB 遗留为空（权限池口径）。
    """

    approval_type = await ensure_type(session, tenant_id=tenant_id, code=type_code)
    if not approval_type.enabled:
        raise ApprovalError(
            "APPROVAL_TYPE_DISABLED", "该审批类型已停用，不能提交", 409
        )
    if type_code == APPROVAL_TYPE_LEAVE:
        if (
            leave_request_id is None
            or approver_id is None
            or document_version_id is not None
            or account_termination_request_id is not None
        ):
            raise ApprovalError(
                "APPROVAL_SUBJECT_INVALID", "请假审批必须且只能绑定请假单与指定审批人", 422
            )
    elif type_code == APPROVAL_TYPE_KB_DOCUMENT:
        if (
            document_version_id is None
            or leave_request_id is not None
            or account_termination_request_id is not None
            or approver_id is not None
        ):
            raise ApprovalError(
                "APPROVAL_SUBJECT_INVALID", "文档审批必须且只能绑定文档版本", 422
            )
    elif type_code == APPROVAL_TYPE_ACCOUNT_TERMINATION:
        if (
            account_termination_request_id is None
            or document_version_id is not None
            or leave_request_id is not None
            or approver_id is not None
        ):
            raise ApprovalError(
                "APPROVAL_SUBJECT_INVALID", "账号删除/撤权审批必须且只能绑定终止申请", 422
            )
    else:
        raise ApprovalError(
            "APPROVAL_TYPE_UNSUPPORTED", "暂不支持该审批类型", 409
        )
    request_repository = _request_repository(session, tenant_id)
    step_repository = _step_repository(session, tenant_id)
    action_repository = _action_repository(session, tenant_id)

    request = ApprovalRequest(
        tenant_id=tenant_id,
        type_id=approval_type.id,
        document_version_id=document_version_id,
        leave_request_id=leave_request_id,
        account_termination_request_id=account_termination_request_id,
        submitter_id=submitter_id,
        status="PENDING",
        current_step=1,
        title=title,
        payload_json=payload,
    )
    await request_repository.add(request)
    await session.flush()

    step = ApprovalStep(
        tenant_id=tenant_id,
        request_id=request.id,
        step_no=1,
        status="PENDING",
        approver_id=approver_id,
    )
    await step_repository.add(step)
    await action_repository.add(
        ApprovalAction(
            tenant_id=tenant_id,
            request_id=request.id,
            actor_id=submitter_id,
            action="submit",
        )
    )
    await session.flush()
    from app.approval import notify as approval_notify

    await approval_notify.notify_submitted(
        session,
        tenant_id=tenant_id,
        target=approval_notify.ApprovalTarget.from_request(request, step, approval_type.code),
    )
    return _request_view(request, approval_type.code)


async def _locked_request(
    session: AsyncSession, tenant_id: UUID, request_id: UUID
) -> ApprovalRequest | None:
    """行锁取审批单（读改写竞争的唯一收口）。

    必须带 `populate_existing`：调用方往往先普通读过同一行，身份映射里已缓存
    PENDING；`FOR UPDATE` 只保证 SQL 阻塞后拿到**最新行**，不加该选项时
    SQLAlchemy 会把**缓存里的旧属性**原样返回（并发第二路看到假 PENDING → 双赢家）。
    scan_task 没有这个问题是因为它每次都开新短事务（身份映射为空）。
    """

    repository = _request_repository(session, tenant_id)
    stmt = (
        repository.base_query()
        .where(ApprovalRequest.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return cast(
        ApprovalRequest | None, (await session.execute(stmt)).scalar_one_or_none()
    )


def _guard_self_approval(
    request: ApprovalRequest, actor_id: UUID, forbidden_actor_ids: tuple[UUID, ...]
) -> None:
    """提交人/上传者不能审批（复用 sod 判定内核；例外开关不接入，恒 403）。"""

    for forbidden in forbidden_actor_ids:
        try:
            evaluate_self_approval(
                submitter_id=forbidden,
                reviewer_id=actor_id,
                exception_enabled=False,
                reason=None,
            )
        except ApprovalSeparationError as exc:
            raise ApprovalError(
                exc.code,
                "提交人或被处理人不能审批该事项（无例外通道）",
                exc.http_status,
            ) from exc


async def _find_action_by_key(
    session: AsyncSession, tenant_id: UUID, actor_id: UUID, idempotency_key: str
) -> ApprovalAction | None:
    repository = _action_repository(session, tenant_id)
    stmt = repository.base_query().where(
        ApprovalAction.actor_id == actor_id,
        ApprovalAction.idempotency_key == idempotency_key,
    )
    return cast(ApprovalAction | None, (await session.execute(stmt)).scalar_one_or_none())


async def _replay_decision(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    request_id: UUID,
    existing_action: ApprovalAction,
    action: str,
    cleaned_reason: str | None,
) -> ApprovalRequestView:
    """同键同载荷返回原审批单视图；同键不同请求/动作/理由一律 409。"""

    if (
        existing_action.request_id != request_id
        or existing_action.action != action
        or (existing_action.reason or None) != (cleaned_reason or None)
    ):
        raise ApprovalError(
            "IDEMPOTENCY_KEY_REUSED",
            "该 Idempotency-Key 已用于另一次审批动作",
            409,
        )
    request = await _request_repository(session, tenant_id).get(request_id)
    if request is None:
        raise ApprovalError("APPROVAL_NOT_FOUND", "审批单不存在", 404)
    return _request_view(request, await _type_code(session, tenant_id, request.type_id))


async def decide_request(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    request_id: UUID,
    actor_id: UUID,
    action: str,
    reason: str | None,
    forbidden_actor_ids: tuple[UUID, ...] = (),
    idempotency_key: str | None = None,
) -> ApprovalRequestView:
    """通过（action='approve'）或驳回（action='reject'）一个 PENDING 审批单。

    行锁 + PENDING 校验保证「同一审批单仅一个最终动作」；驳回理由必填。
    业务状态（KB 版本/请假单）由调用方在同一事务内迁移。
    提供 `idempotency_key` 时：同键同载荷重放原审批单视图，同键不同载荷 409。
    """

    if action not in ("approve", "reject"):
        raise ValueError(f"未知的审批动作：{action}")
    if idempotency_key is not None and not IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key):
        raise ApprovalError(
            "IDEMPOTENCY_KEY_INVALID",
            "Idempotency-Key 格式非法（需 8–128 位字母/数字/._:-）",
            422,
        )
    cleaned_reason = (reason.strip() or None) if reason else None
    if idempotency_key is not None:
        existing_action = await _find_action_by_key(
            session, tenant_id, actor_id, idempotency_key
        )
        if existing_action is not None:
            return await _replay_decision(
                session,
                tenant_id=tenant_id,
                request_id=request_id,
                existing_action=existing_action,
                action=action,
                cleaned_reason=cleaned_reason,
            )
    request = await _locked_request(session, tenant_id, request_id)
    if request is None:
        raise ApprovalError("APPROVAL_NOT_FOUND", "审批单不存在", 404)
    if request.status != "PENDING":
        # 并发同键重试：等待行锁期间首请求可能已提交终态与动作，复核后按重放处理。
        if idempotency_key is not None:
            existing_action = await _find_action_by_key(
                session, tenant_id, actor_id, idempotency_key
            )
            if existing_action is not None:
                return await _replay_decision(
                    session,
                    tenant_id=tenant_id,
                    request_id=request_id,
                    existing_action=existing_action,
                    action=action,
                    cleaned_reason=cleaned_reason,
                )
        raise ApprovalError(
            "APPROVAL_ALREADY_DECIDED",
            "该审批单已有最终结论",
            409,
            extra={"status": request.status, "result": request.result},
        )
    _guard_self_approval(request, actor_id, forbidden_actor_ids)
    # 保持 KB 原有错误优先级：先锁单/状态/自批检查，再校验驳回理由。
    if action == "reject" and not cleaned_reason:
        raise ApprovalError("REJECT_REASON_REQUIRED", "驳回必须填写理由", 422)
    if cleaned_reason is not None and len(cleaned_reason) > REASON_MAX_LENGTH:
        raise ApprovalError(
            "REASON_TOO_LONG", f"理由长度不能超过 {REASON_MAX_LENGTH} 字", 422
        )

    now = datetime.now(UTC)
    result = "approve" if action == "approve" else "reject"
    request.status = "APPROVED" if action == "approve" else "REJECTED"
    request.result = result
    request.reject_reason = cleaned_reason if action == "reject" else None
    request.completed_at = now

    step_repository = _step_repository(session, tenant_id)
    step = (
        await session.execute(
            step_repository.base_query().where(
                ApprovalStep.request_id == request_id,
                ApprovalStep.step_no == request.current_step,
            )
        )
    ).scalar_one()
    step.status = request.status
    step.acted_by = actor_id
    step.acted_at = now
    step.comment = cleaned_reason

    await _action_repository(session, tenant_id).add(
        ApprovalAction(
            tenant_id=tenant_id,
            request_id=request.id,
            step_id=step.id,
            actor_id=actor_id,
            action=action,
            reason=cleaned_reason,
            idempotency_key=idempotency_key,
        )
    )
    try:
        await session.flush()
    except IntegrityError as exc:
        if idempotency_key is not None:
            raise ApprovalError(
                "IDEMPOTENCY_KEY_REUSED",
                "该 Idempotency-Key 已用于另一次审批动作",
                409,
            ) from exc
        raise
    type_code = await _type_code(session, tenant_id, request.type_id)
    from app.approval import notify as approval_notify

    cc_user_ids = await _cc_user_ids(session, tenant_id, request.id)
    await approval_notify.notify_decided(
        session,
        tenant_id=tenant_id,
        target=approval_notify.ApprovalTarget.from_request(request, step, type_code),
        result=action,
        cc_user_ids=cc_user_ids,
    )
    return _request_view(request, type_code)


async def cancel_request(
    session: AsyncSession, *, tenant_id: UUID, request_id: UUID, actor_id: UUID
) -> ApprovalRequestView:
    """提交人撤销自己的 PENDING 审批单（版本状态由调用方保持 PENDING_APPROVAL）。"""

    request = await _locked_request(session, tenant_id, request_id)
    if request is None:
        raise ApprovalError("APPROVAL_NOT_FOUND", "审批单不存在", 404)
    if request.status != "PENDING":
        raise ApprovalError(
            "APPROVAL_ALREADY_DECIDED",
            "该审批单已有最终结论，不能撤销",
            409,
            extra={"status": request.status, "result": request.result},
        )
    if request.submitter_id != actor_id:
        raise ApprovalError(
            "APPROVAL_CANCEL_FORBIDDEN", "只有提交人可以撤销该审批单", 403
        )

    now = datetime.now(UTC)
    request.status = "CANCELLED"
    request.result = "cancel"
    request.completed_at = now

    step_repository = _step_repository(session, tenant_id)
    step = (
        await session.execute(
            step_repository.base_query().where(
                ApprovalStep.request_id == request_id,
                ApprovalStep.step_no == request.current_step,
            )
        )
    ).scalar_one()
    step.status = "CANCELLED"
    step.acted_by = actor_id
    step.acted_at = now

    action_repository = _action_repository(session, tenant_id)
    await action_repository.add(
        ApprovalAction(
            tenant_id=tenant_id,
            request_id=request.id,
            step_id=step.id,
            actor_id=actor_id,
            action="cancel",
        )
    )
    await session.flush()
    type_code = await _type_code(session, tenant_id, request.type_id)
    from app.approval import notify as approval_notify

    cc_user_ids = await _cc_user_ids(session, tenant_id, request.id)
    await approval_notify.notify_cancelled(
        session,
        tenant_id=tenant_id,
        target=approval_notify.ApprovalTarget.from_request(request, step, type_code),
        cc_user_ids=cc_user_ids,
    )
    return _request_view(request, type_code)


async def _type_code(session: AsyncSession, tenant_id: UUID, type_id: UUID) -> str:
    repository: TenantScopedRepository[ApprovalType] = TenantScopedRepository(
        session, ApprovalType, tenant_id, scope=_REPOSITORY_BYPASS
    )
    approval_type = await repository.get(type_id)
    return approval_type.code if approval_type is not None else ""


async def list_todo(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    actor_id: UUID,
    limit: int = 20,
    cursor: str | None = None,
    can_view_termination: bool = False,
    type_code: str | None = None,
    status: str | None = None,
) -> tuple[list[ApprovalRequestView], str | None]:
    """待办（created_at DESC, id DESC 游标分页）。

    可见性（M5 D3-A）：KB_DOCUMENT 维持租户级 PENDING 全量；LEAVE 仅返回
    `approval_steps.approver_id = 当前用户` 的 PENDING 单，避免向无关教师
    泄露请假理由等个人信息。M5 DEL（D4-A）：ACCOUNT_TERMINATION 仅对持
    `school.approval.account_termination`（由接口层传 can_view_termination）
    的审批人可见。
    """

    repository = _request_repository(session, tenant_id)
    step_repository = _step_repository(session, tenant_id)
    leave_todo_ids = (
        step_repository.base_query()
        .where(
            ApprovalStep.approver_id == actor_id,
            ApprovalStep.status == "PENDING",
        )
        .with_only_columns(ApprovalStep.request_id)
    )
    leave_type_ids = (
        TenantScopedRepository(session, ApprovalType, tenant_id, scope=_REPOSITORY_BYPASS)
        .base_query()
        .where(ApprovalType.code == APPROVAL_TYPE_LEAVE)
        .with_only_columns(ApprovalType.id)
    )
    visibility_clauses = [
        or_(
            ApprovalRequest.type_id.not_in(leave_type_ids),
            and_(
                ApprovalRequest.type_id.in_(leave_type_ids),
                ApprovalRequest.id.in_(leave_todo_ids),
            ),
        )
    ]
    if not can_view_termination:
        termination_type_ids = (
            TenantScopedRepository(session, ApprovalType, tenant_id, scope=_REPOSITORY_BYPASS)
            .base_query()
            .where(ApprovalType.code == APPROVAL_TYPE_ACCOUNT_TERMINATION)
            .with_only_columns(ApprovalType.id)
        )
        visibility_clauses.append(ApprovalRequest.type_id.not_in(termination_type_ids))
    visibility = and_(*visibility_clauses)
    if status is not None:
        raise ApprovalError("APPROVAL_FILTER_INVALID", "待办固定为 PENDING，不支持状态筛选", 422)
    _validate_type_code_filter(type_code)
    todo_extra: Any = and_(ApprovalRequest.status == "PENDING", visibility)
    if type_code is not None:
        todo_extra = and_(
            todo_extra,
            ApprovalRequest.type_id.in_(await _type_id_filter(session, tenant_id, type_code)),
        )
    try:
        rows, next_cursor = await repository.list_cursor(
            limit=limit,
            cursor=cursor,
            extra=todo_extra,
        )
    except ValueError as exc:
        raise ApprovalError("INVALID_CURSOR", "分页游标无效", 400) from exc
    type_codes = await _type_codes_for(session, tenant_id, rows)
    return [_request_view(row, type_codes[row.type_id]) for row in rows], next_cursor


async def list_done(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    actor_id: UUID,
    limit: int = 20,
    cursor: str | None = None,
    can_view_termination: bool = False,
    type_code: str | None = None,
    status: str | None = None,
) -> tuple[list[ApprovalRequestView], str | None]:
    """已办：与当前用户有过动作往来（提交/通过/驳回/撤销）的审批单。

    ACCOUNT_TERMINATION 单仅对持 `school.approval.account_termination` 者返回（D4-A）；
    可选按类型码与终态结果过滤（M5-APV-05）。
    """

    _validate_type_code_filter(type_code)
    _validate_status_filter(status)
    repository = _request_repository(session, tenant_id)
    action_repository = _action_repository(session, tenant_id)
    # 子查询同样走仓储 base_query（带租户谓词），避免裸 select 触发守卫。
    acted_ids = (
        action_repository.base_query()
        .where(ApprovalAction.actor_id == actor_id)
        .with_only_columns(ApprovalAction.request_id)
    )
    done_extra: Any = ApprovalRequest.id.in_(acted_ids)
    if not can_view_termination:
        termination_type_ids = (
            _type_repository(session, tenant_id)
            .base_query()
            .where(ApprovalType.code == APPROVAL_TYPE_ACCOUNT_TERMINATION)
            .with_only_columns(ApprovalType.id)
        )
        done_extra = and_(done_extra, ApprovalRequest.type_id.not_in(termination_type_ids))
    if type_code is not None:
        done_extra = and_(
            done_extra,
            ApprovalRequest.type_id.in_(await _type_id_filter(session, tenant_id, type_code)),
        )
    if status is not None:
        done_extra = and_(done_extra, ApprovalRequest.status == status)
    try:
        rows, next_cursor = await repository.list_cursor(
            limit=limit, cursor=cursor, extra=done_extra
        )
    except ValueError as exc:
        raise ApprovalError("INVALID_CURSOR", "分页游标无效", 400) from exc
    type_codes = await _type_codes_for(session, tenant_id, rows)
    return [_request_view(row, type_codes[row.type_id]) for row in rows], next_cursor


async def list_cc(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    actor_id: UUID,
    limit: int = 20,
    cursor: str | None = None,
    can_view_termination: bool = False,
    type_code: str | None = None,
    status: str | None = None,
) -> tuple[list[ApprovalRequestView], str | None]:
    """抄送我的审批单（与当前用户被抄送记录关联；可选类型/终态过滤）。"""

    _validate_type_code_filter(type_code)
    _validate_status_filter(status)
    repository = _request_repository(session, tenant_id)
    cc_ids = (
        _cc_repository(session, tenant_id)
        .base_query()
        .where(ApprovalCcRecipient.user_id == actor_id)
        .with_only_columns(ApprovalCcRecipient.request_id)
    )
    cc_extra: Any = ApprovalRequest.id.in_(cc_ids)
    if not can_view_termination:
        termination_type_ids = (
            _type_repository(session, tenant_id)
            .base_query()
            .where(ApprovalType.code == APPROVAL_TYPE_ACCOUNT_TERMINATION)
            .with_only_columns(ApprovalType.id)
        )
        cc_extra = and_(cc_extra, ApprovalRequest.type_id.not_in(termination_type_ids))
    if type_code is not None:
        cc_extra = and_(
            cc_extra,
            ApprovalRequest.type_id.in_(await _type_id_filter(session, tenant_id, type_code)),
        )
    if status is not None:
        cc_extra = and_(cc_extra, ApprovalRequest.status == status)
    try:
        rows, next_cursor = await repository.list_cursor(
            limit=limit, cursor=cursor, extra=cc_extra
        )
    except ValueError as exc:
        raise ApprovalError("INVALID_CURSOR", "分页游标无效", 400) from exc
    type_codes = await _type_codes_for(session, tenant_id, rows)
    return [_request_view(row, type_codes[row.type_id]) for row in rows], next_cursor


def _validate_type_code_filter(type_code: str | None) -> None:
    if type_code is not None and type_code not in SUPPORTED_APPROVAL_TYPES:
        raise ApprovalError(
            "APPROVAL_FILTER_INVALID", "审批类型筛选值不合法", 422
        )


def _validate_status_filter(status: str | None) -> None:
    if status is not None and status not in DONE_STATUS_FILTERS:
        raise ApprovalError(
            "APPROVAL_FILTER_INVALID", "审批状态筛选值不合法", 422
        )


async def _type_id_filter(session: AsyncSession, tenant_id: UUID, type_code: str) -> list[UUID]:
    type_id = (
        await session.execute(
            _type_repository(session, tenant_id)
            .base_query()
            .where(ApprovalType.code == type_code)
            .with_only_columns(ApprovalType.id)
        )
    ).scalar_one_or_none()
    return [type_id] if type_id is not None else []


def _user_repository(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[User]:
    return TenantScopedRepository(
        session, User, tenant_id, scope=_REPOSITORY_BYPASS, owner_attr="id"
    )


async def _cc_recipients(
    session: AsyncSession, tenant_id: UUID, request_id: UUID
) -> list[ApprovalCcRecipient]:
    rows = (
        await session.execute(
            _cc_repository(session, tenant_id)
            .base_query()
            .where(ApprovalCcRecipient.request_id == request_id)
            .order_by(ApprovalCcRecipient.created_at.asc(), ApprovalCcRecipient.id.asc())
        )
    ).scalars().all()
    return list(rows)


async def _cc_user_ids(session: AsyncSession, tenant_id: UUID, request_id: UUID) -> list[UUID]:
    return [row.user_id for row in await _cc_recipients(session, tenant_id, request_id)]


async def _cc_display_names(
    session: AsyncSession, tenant_id: UUID, user_ids: list[UUID]
) -> dict[UUID, str | None]:
    if not user_ids:
        return {}
    user_repo = _user_repository(session, tenant_id)
    result = await session.execute(
        user_repo.base_query()
        .where(User.id.in_(set(user_ids)))
        .with_only_columns(User.id, User.display_name)
    )
    return {row[0]: row[1] for row in result.all()}


async def _cc_views_for_request(
    session: AsyncSession, tenant_id: UUID, request_id: UUID
) -> list[ApprovalCcRecipientView]:
    rows = await _cc_recipients(session, tenant_id, request_id)
    names = await _cc_display_names(session, tenant_id, [row.user_id for row in rows])
    return [_cc_view(row, names.get(row.user_id)) for row in rows]


async def list_approval_cc_recipients(
    session: AsyncSession, *, tenant_id: UUID, request_id: UUID
) -> list[ApprovalCcRecipientView]:
    """列出某审批单抄送人（调用方保证可见性）。"""

    return await _cc_views_for_request(session, tenant_id, request_id)


async def list_cc_candidates(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    request_id: UUID,
    actor_id: UUID,
    actor_permissions: frozenset[str],
    q: str | None = None,
    limit: int = 20,
) -> tuple[list[ApprovalCcCandidateView], bool]:
    """可按姓名搜索的抄送候选（只读；判定与 PUT 抄送共用）。"""

    request = await _request_repository(session, tenant_id).get(request_id)
    if request is None:
        raise ApprovalError("APPROVAL_NOT_FOUND", "审批单不存在", 404)
    if request.status != "PENDING":
        raise ApprovalError(
            "APPROVAL_ALREADY_DECIDED",
            "该审批单已有最终结论，不能设置抄送",
            409,
            extra={"status": request.status, "result": request.result},
        )
    type_code = await _type_code(session, tenant_id, request.type_id)
    steps = (
        (
            await session.execute(
                _step_repository(session, tenant_id)
                .base_query()
                .where(ApprovalStep.request_id == request_id)
                .order_by(ApprovalStep.step_no.asc())
            )
        )
        .scalars()
        .all()
    )
    if not _cc_edit_allowed(request, type_code, steps, actor_id, actor_permissions):
        raise ApprovalError(
            "APPROVAL_CC_FORBIDDEN", "仅提交人或该类型审批人可设置抄送", 403
        )
    from app.approval import notify as approval_notify

    eligible_ids = set(
        await approval_notify.active_user_ids_with_permission(
            session, tenant_id, "school.approval.todo"
        )
    )
    if type_code == APPROVAL_TYPE_ACCOUNT_TERMINATION:
        eligible_ids &= set(
            await approval_notify.active_user_ids_with_permission(
                session, tenant_id, "school.approval.account_termination"
            )
        )
    eligible_ids.discard(request.submitter_id)
    if not eligible_ids:
        return [], False
    user_repo = _user_repository(session, tenant_id)
    stmt = user_repo.base_query().where(
        User.id.in_(eligible_ids),
        User.status == "active",
        User.id != request.submitter_id,
    )
    keyword = (q or "").strip()
    if keyword:
        escaped = (
            keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        )
        stmt = stmt.where(
            User.display_name.is_not(None),
            User.display_name.ilike(f"%{escaped}%", escape="\\"),
        )
    candidate_stmt = (
        stmt.order_by(User.display_name.asc().nulls_last(), User.id.asc())
        .limit(limit + 1)
        .with_only_columns(User.id, User.display_name)
    )
    candidate_rows = (await session.execute(candidate_stmt)).all()
    has_more = len(candidate_rows) > limit
    items = [
        ApprovalCcCandidateView(id=row[0], display_name=row[1])
        for row in candidate_rows[:limit]
    ]
    return items, has_more


async def replace_cc_recipients(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    request_id: UUID,
    actor_id: UUID,
    user_ids: list[UUID],
    actor_permissions: frozenset[str],
) -> list[ApprovalCcRecipientView]:
    """整体替换审批单抄送人（M5-APV-05 D2）：仅 PENDING；提交人或该类型审批人可改（LEAVE 须为本单指定审批人）。"""

    request = await _locked_request(session, tenant_id, request_id)
    if request is None:
        raise ApprovalError("APPROVAL_NOT_FOUND", "审批单不存在", 404)
    if request.status != "PENDING":
        raise ApprovalError(
            "APPROVAL_ALREADY_DECIDED",
            "该审批单已有最终结论，不能设置抄送",
            409,
            extra={"status": request.status, "result": request.result},
        )
    type_code = await _type_code(session, tenant_id, request.type_id)
    step_rows = (
        (
            await session.execute(
                _step_repository(session, tenant_id)
                .base_query()
                .where(ApprovalStep.request_id == request_id)
                .order_by(ApprovalStep.step_no.asc())
            )
        )
        .scalars()
        .all()
    )
    if not _cc_edit_allowed(request, type_code, step_rows, actor_id, actor_permissions):
        raise ApprovalError(
            "APPROVAL_CC_FORBIDDEN", "仅提交人或该类型审批人可设置抄送", 403
        )
    unique_ids = sorted(set(user_ids), key=str)
    if len(unique_ids) > MAX_CC_RECIPIENTS:
        raise ApprovalError(
            "APPROVAL_CC_LIMIT_EXCEEDED",
            f"每张审批单最多设置 {MAX_CC_RECIPIENTS} 个抄送人",
            422,
        )
    from app.approval import notify as approval_notify

    todo_permission_ids = set(
        await approval_notify.active_user_ids_with_permission(
            session, tenant_id, "school.approval.todo"
        )
    )
    termination_permission_ids: set[UUID] | None = None
    if type_code == APPROVAL_TYPE_ACCOUNT_TERMINATION:
        termination_permission_ids = set(
            await approval_notify.active_user_ids_with_permission(
                session, tenant_id, "school.approval.account_termination"
            )
        )
    user_repo = _user_repository(session, tenant_id)
    for user_id in unique_ids:
        if user_id == request.submitter_id:
            raise ApprovalError(
                "APPROVAL_CC_RECIPIENT_INVALID", "不能把提交人加为抄送人", 422
            )
        recipient = await user_repo.get(user_id)
        if recipient is None or recipient.status != "active":
            raise ApprovalError(
                "APPROVAL_CC_RECIPIENT_INVALID", "抄送人必须是本校启用中的账号", 422
            )
        if user_id not in todo_permission_ids:
            raise ApprovalError(
                "APPROVAL_CC_RECIPIENT_INVALID",
                "抄送人须持审批中心访问权限（school.approval.todo）",
                422,
            )
        if termination_permission_ids is not None and user_id not in termination_permission_ids:
            raise ApprovalError(
                "APPROVAL_CC_RECIPIENT_INVALID",
                "账号删除/撤权审批的抄送人必须持对应审批权限",
                422,
            )
    cc_repo = _cc_repository(session, tenant_id)
    existing_rows = await _cc_recipients(session, tenant_id, request_id)
    existing_by_user = {row.user_id: row for row in existing_rows}
    new_set = set(unique_ids)
    removed_ids: list[UUID] = []
    for user_id, row in existing_by_user.items():
        if user_id not in new_set:
            await cc_repo.delete(row)
            removed_ids.append(user_id)
    added_rows: list[ApprovalCcRecipient] = []
    for user_id in unique_ids:
        if user_id not in existing_by_user:
            row = ApprovalCcRecipient(
                tenant_id=tenant_id,
                request_id=request_id,
                user_id=user_id,
                added_by=actor_id,
            )
            await cc_repo.add(row)
            added_rows.append(row)
    await session.flush()
    await approval_notify.notify_cc_added(
        session,
        tenant_id=tenant_id,
        target=approval_notify.ApprovalTarget.from_request(request, None, type_code),
        added_rows=added_rows,
    )
    await append_audit(
        session,
        action="school.approval.cc.updated",
        resource_type="approval_request",
        resource_id=str(request_id),
        actor_realm="tenant",
        actor_id=actor_id,
        tenant_id=tenant_id,
        result="success",
        metadata={
            "approval_request_id": str(request_id),
            "type_code": type_code,
            "added_user_ids": [str(row.user_id) for row in added_rows],
            "removed_user_ids": [str(uid) for uid in sorted(removed_ids, key=str)],
            "total_recipients": len(unique_ids),
        },
    )
    return await _cc_views_for_request(session, tenant_id, request_id)


async def list_approval_type_configs(
    session: AsyncSession, *, tenant_id: UUID
) -> list[ApprovalTypeConfigView]:
    """列出三类审批超时配置（未落库类型按默认值合成展示，不写库）。"""

    rows = (
        await session.execute(_type_repository(session, tenant_id).base_query())
    ).scalars().all()
    by_code = {row.code: row for row in rows}
    result: list[ApprovalTypeConfigView] = []
    for code in SUPPORTED_APPROVAL_TYPES:
        row = by_code.get(code)
        if row is not None:
            result.append(_type_config_view(row))
        else:
            result.append(
                ApprovalTypeConfigView(
                    code=code,
                    name=_TYPE_NAMES[code],
                    enabled=True,
                    remind_after_hours=DEFAULT_REMIND_AFTER_HOURS,
                    escalate_after_hours=DEFAULT_ESCALATE_AFTER_HOURS,
                )
            )
    return result


async def update_approval_type_config(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    code: str,
    remind_after_hours: int,
    escalate_after_hours: int,
    reason: str,
    actor_id: UUID,
) -> ApprovalTypeConfigView:
    """更新某类型审批超时阈值（仅校方超管权限入口；理由必填并写审计）。"""

    if code not in SUPPORTED_APPROVAL_TYPES:
        raise ApprovalError("APPROVAL_TYPE_NOT_FOUND", "审批类型不存在", 404)
    if (
        isinstance(remind_after_hours, bool)
        or isinstance(escalate_after_hours, bool)
        or not MIN_TIMEOUT_HOURS <= remind_after_hours <= MAX_TIMEOUT_HOURS
        or not MIN_TIMEOUT_HOURS <= escalate_after_hours <= MAX_TIMEOUT_HOURS
        or escalate_after_hours <= remind_after_hours
    ):
        raise ApprovalError(
            "APPROVAL_TIMEOUT_CONFIG_INVALID",
            f"超时阈值须为 {MIN_TIMEOUT_HOURS}–{MAX_TIMEOUT_HOURS} 小时且升级阈值大于提醒阈值",
            422,
        )
    cleaned_reason = reason.strip() if reason else ""
    if not cleaned_reason or len(cleaned_reason) > CONFIG_REASON_MAX_LENGTH:
        raise ApprovalError(
            "APPROVAL_CONFIG_REASON_INVALID",
            f"修改审批超时配置必须填写 1–{CONFIG_REASON_MAX_LENGTH} 字理由",
            422,
        )
    await ensure_type(session, tenant_id=tenant_id, code=code)
    # 行锁串行化并发配置修改：保证后写者的 before 基于先写者提交后的值，审计链连贯。
    approval_type = (
        await session.execute(
            _type_repository(session, tenant_id)
            .base_query()
            .where(ApprovalType.code == code)
            .with_for_update()
        )
    ).scalar_one()
    before = {
        "remind_after_hours": approval_type.remind_after_hours,
        "escalate_after_hours": approval_type.escalate_after_hours,
    }
    approval_type.remind_after_hours = remind_after_hours
    approval_type.escalate_after_hours = escalate_after_hours
    await session.flush()
    await append_audit(
        session,
        action="school.approval.type.updated",
        resource_type="approval_type",
        resource_id=code,
        actor_realm="tenant",
        actor_id=actor_id,
        tenant_id=tenant_id,
        result="success",
        metadata={
            "type_code": code,
            "before": before,
            "after": {
                "remind_after_hours": remind_after_hours,
                "escalate_after_hours": escalate_after_hours,
            },
            "reason": cleaned_reason,
        },
    )
    return _type_config_view(approval_type)


async def record_approval_admin_denied(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    request_id: str | None,
    code: str,
    action: str,
    resource_type: str,
    resource_id: str,
    audit_action: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    """独立事务写抄送/配置等审批管理拒绝审计（仅 id/码/动作，不落敏感文本）。"""

    flushed = False
    try:
        async with db_session(tenant_id=tenant_id) as session:
            payload: dict[str, Any] = {"code": code, "action": action}
            if metadata:
                payload.update(metadata)
            await append_audit(
                session,
                action=audit_action,
                resource_type=resource_type,
                resource_id=resource_id,
                actor_realm="tenant",
                actor_id=actor_id,
                tenant_id=tenant_id,
                result="denied",
                metadata=payload,
                request_id=request_id,
            )
            flushed = True
    except Exception as exc:  # 审计故障不得放行或阻断业务拒绝
        if flushed:
            record_audit_write_failure(audit_action)
        logger.warning(
            "审批管理拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
            extra={"approval_request_id": resource_id},
        )


async def _type_codes_for(
    session: AsyncSession, tenant_id: UUID, requests: list[ApprovalRequest]
) -> dict[UUID, str]:
    if not requests:
        return {}
    repository: TenantScopedRepository[ApprovalType] = TenantScopedRepository(
        session, ApprovalType, tenant_id, scope=_REPOSITORY_BYPASS
    )
    rows = (
        await session.execute(
            repository.base_query().where(
                ApprovalType.id.in_({request.type_id for request in requests})
            )
        )
    ).scalars().all()
    return {row.id: row.code for row in rows}


async def get_request_type_code(
    session: AsyncSession, *, tenant_id: UUID, request_id: UUID
) -> str | None:
    """读取审批单类型码（单不存在返回 None；供接口层按类型分发与错误顺序收口）。"""

    request = await _request_repository(session, tenant_id).get(request_id)
    if request is None:
        return None
    return await _type_code(session, tenant_id, request.type_id)


async def get_request_detail(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    request_id: UUID,
    viewer_id: UUID | None = None,
    can_view_termination: bool = False,
    viewer_permissions: frozenset[str] = frozenset(),
) -> ApprovalDetail | None:
    """审批单详情（含步骤与动作留痕；跨租/不存在一律 None）。

    M5 D3-A：LEAVE 单仅目标审批人（`approval_steps.approver_id = viewer_id`）可见，
    非目标审批人返回 None 由接口层映射 404，避免泄露存在性与请假内容；
    M5 DEL（D4-A）：ACCOUNT_TERMINATION 单仅对持
    `school.approval.account_termination` 的审批人可见（can_view_termination）；
    KB_DOCUMENT 维持原租户口径。
    """

    repository = _request_repository(session, tenant_id)
    request = await repository.get(request_id)
    if request is None:
        return None
    type_code = await _type_code(session, tenant_id, request.type_id)
    step_repository = _step_repository(session, tenant_id)
    steps = (
        (
            await session.execute(
                step_repository.base_query()
                .where(ApprovalStep.request_id == request_id)
                .order_by(ApprovalStep.step_no.asc())
            )
        )
        .scalars()
        .all()
    )
    cc_rows = await _cc_recipients(session, tenant_id, request_id)
    is_cc = viewer_id is not None and any(row.user_id == viewer_id for row in cc_rows)
    if type_code == APPROVAL_TYPE_ACCOUNT_TERMINATION and not can_view_termination:
        return None
    if type_code == APPROVAL_TYPE_LEAVE:
        if viewer_id is None:
            return None
        assigned = any(
            (
                step.step_no == request.current_step
                and step.approver_id == viewer_id
            )
            or step.acted_by == viewer_id
            for step in steps
        )
        if not assigned and not is_cc:
            return None
    action_repository = _action_repository(session, tenant_id)
    actions = (
        (
            await session.execute(
                action_repository.base_query()
                .where(ApprovalAction.request_id == request_id)
                .order_by(ApprovalAction.created_at.asc(), ApprovalAction.id.asc())
            )
        )
        .scalars()
        .all()
    )
    cc_names = await _cc_display_names(
        session, tenant_id, [row.user_id for row in cc_rows]
    )
    can_edit_cc = bool(
        viewer_id is not None
        and request.status == "PENDING"
        and _cc_edit_allowed(
            request, type_code, steps, viewer_id, viewer_permissions
        )
    )
    return ApprovalDetail(
        request=_request_view(request, type_code),
        steps=tuple(_step_view(step) for step in steps),
        actions=tuple(_action_view(action) for action in actions),
        cc_recipients=tuple(
            _cc_view(row, cc_names.get(row.user_id)) for row in cc_rows
        ),
        can_edit_cc=can_edit_cc,
    )
