"""请假业务服务（M5 LEAVE-01/02 + APV-03）。

口径（`docs/design-briefs/M5-LEAVE-01-02.md` 已确认 D1-A..D6-A）：

- 学生侧：草稿创建/编辑/物理删除、提交、本人列表/详情、PENDING 撤回；
  姓名/学号/班级名由服务端从 `students` / `classes` 生成快照，不接收前端伪造。
- 审批侧：指定审批人通过/驳回（驳回理由必填），复用审批引擎
  `submit_request` / `decide_request` / `cancel_request` 的行锁与终态校验；
  LEAVE 可见性由审批中心接口按 `approval_steps.approver_id` 收口。
- 并发：所有写操作先对 `leave_requests` 加 `FOR UPDATE`（`populate_existing=True`），
  审批动作再进入引擎锁审批单；统一锁序 `leave_request → approval_request`，避免与撤回互锁。
- 审计：状态流转与草稿变更写业务审计；审批拒绝/越权写 `school.leave.approval.denied`；
  审计元数据只放 id/状态/字段名/截断到 500 字以内的审批理由，不放学生请假原文与身份敏感字段。
"""

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.approval.service import (
    IDEMPOTENCY_KEY_RE,
    ApprovalError,
    ApprovalRequestView,
    cancel_request,
    decide_request,
    get_request_detail,
    submit_request,
)
from app.audit.writer import append_audit
from app.core.metrics import record_audit_write_failure
from app.db.models.approval import (
    APPROVAL_TYPE_LEAVE,
    ApprovalAction,
    ApprovalRequest,
    ApprovalStep,
    ApprovalType,
)
from app.db.models.identity import User
from app.db.models.leave import LeaveRequest, LeaveStatusHistory
from app.db.models.org import OrgClass, Student
from app.db.repository import ScopeBypass, TenantScopedRepository
from app.db.session import db_session
from app.leave.status import (
    LEAVE_STATUS_APPROVED,
    LEAVE_STATUS_DRAFT,
    LEAVE_STATUS_PENDING,
    LEAVE_STATUS_REJECTED,
    LEAVE_STATUS_WITHDRAWN,
    InvalidLeaveTransition,
    assert_transition,
)

logger = logging.getLogger(__name__)

REASON_MIN_LENGTH = 50
REASON_MAX_LENGTH = 1000
DAYS_MAX = 366
AUDIT_REASON_MAX_LENGTH = 500

APPROVER_ROLE_HEAD_TEACHER = "HEAD_TEACHER"
APPROVER_ROLE_COUNSELOR = "COUNSELOR"

BLOCKER_PROFILE_INCOMPLETE = "LEAVE_STUDENT_PROFILE_INCOMPLETE"
BLOCKER_CLASS_NOT_ASSIGNED = "LEAVE_CLASS_NOT_ASSIGNED"
BLOCKER_APPROVER_UNAVAILABLE = "LEAVE_APPROVER_UNAVAILABLE"

_BYPASS = ScopeBypass(reason="请假服务按显式 tenant_id + 归属/分配关系校验，绕过数据范围以便统一 404/403 判定")


class LeaveError(Exception):
    """请假业务错误（机器可读码 + HTTP 状态 + 可选字段名）。"""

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
class LeaveView:
    id: UUID
    student_id: UUID
    approver_id: UUID | None
    student_name: str | None
    student_no: str | None
    class_id: UUID | None
    class_name: str | None
    reason: str | None
    days: int | None
    start_date: date | None
    end_date: date | None
    status: str
    submitted_at: datetime | None
    decided_at: datetime | None
    created_at: datetime
    updated_at: datetime
    approval_request_id: UUID | None
    approval_result: str | None
    decision_reason: str | None


@dataclass(frozen=True, slots=True)
class ApproverOption:
    """可选审批人（只输出最小字段，不回显登录名/邮箱）。"""

    id: UUID
    display_name: str | None
    roles: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LeaveFormContext:
    """C 端请假表单上下文：学生档案快照 + 本班可选审批人 + 阻塞码。"""

    student_name: str | None
    student_no: str | None
    class_id: UUID | None
    class_name: str | None
    approvers: tuple[ApproverOption, ...]
    blockers: tuple[str, ...]


def _leave_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[LeaveRequest]:
    return TenantScopedRepository(session, LeaveRequest, tenant_id, scope=_BYPASS)


def _history_repo(
    session: AsyncSession, tenant_id: UUID
) -> TenantScopedRepository[LeaveStatusHistory]:
    return TenantScopedRepository(session, LeaveStatusHistory, tenant_id, scope=_BYPASS)


def _approval_repo(
    session: AsyncSession, tenant_id: UUID
) -> TenantScopedRepository[ApprovalRequest]:
    return TenantScopedRepository(session, ApprovalRequest, tenant_id, scope=_BYPASS)


def _approval_step_repo(
    session: AsyncSession, tenant_id: UUID
) -> TenantScopedRepository[ApprovalStep]:
    return TenantScopedRepository(session, ApprovalStep, tenant_id, scope=_BYPASS)


def _approval_type_repo(
    session: AsyncSession, tenant_id: UUID
) -> TenantScopedRepository[ApprovalType]:
    return TenantScopedRepository(session, ApprovalType, tenant_id, scope=_BYPASS)


def _approval_action_repo(
    session: AsyncSession, tenant_id: UUID
) -> TenantScopedRepository[ApprovalAction]:
    return TenantScopedRepository(session, ApprovalAction, tenant_id, scope=_BYPASS)


def _student_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[Student]:
    return TenantScopedRepository(session, Student, tenant_id, scope=_BYPASS)


def _class_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[OrgClass]:
    return TenantScopedRepository(session, OrgClass, tenant_id, scope=_BYPASS)


def _user_repo(session: AsyncSession, tenant_id: UUID) -> TenantScopedRepository[User]:
    return TenantScopedRepository(session, User, tenant_id, scope=_BYPASS)


def _require_idempotency_key(key: str | None) -> str:
    if key is None or not key.strip():
        raise LeaveError("IDEMPOTENCY_KEY_REQUIRED", "缺少 Idempotency-Key 请求头", 422)
    value = key.strip()
    if not IDEMPOTENCY_KEY_RE.fullmatch(value):
        raise LeaveError(
            "IDEMPOTENCY_KEY_INVALID",
            "Idempotency-Key 格式非法（需 8–128 位字母/数字/._:-）",
            422,
        )
    return value


def _validate_optional_idempotency_key(key: str | None) -> str | None:
    if key is None or not key.strip():
        return None
    value = key.strip()
    if not IDEMPOTENCY_KEY_RE.fullmatch(value):
        raise LeaveError(
            "IDEMPOTENCY_KEY_INVALID",
            "Idempotency-Key 格式非法（需 8–128 位字母/数字/._:-）",
            422,
        )
    return value


def _normalize_reason(reason: str | None) -> str | None:
    return reason.strip() if reason is not None else None


def _validate_partial_values(
    *,
    reason: str | None,
    days: int | None,
    start_date: date | None,
    end_date: date | None,
) -> None:
    """草稿阶段只做格式/范围校验，不强制完整；字段错误带 field 返回 422。"""

    if reason is not None and len(reason) > REASON_MAX_LENGTH:
        raise LeaveError(
            "LEAVE_REASON_TOO_LONG",
            f"请假缘由不能超过 {REASON_MAX_LENGTH} 字",
            422,
            field="reason",
        )
    if days is not None and (days < 1 or days > DAYS_MAX):
        raise LeaveError(
            "LEAVE_DAYS_INVALID",
            f"请假天数必须在 1 到 {DAYS_MAX} 之间",
            422,
            field="days",
        )
    if start_date is not None and end_date is not None and end_date < start_date:
        raise LeaveError(
            "LEAVE_DATE_RANGE_INVALID", "结束日期不能早于开始日期", 422, field="end_date"
        )


def _create_fingerprint(
    *,
    approver_id: UUID | None,
    reason: str | None,
    days: int | None,
    start_date: date | None,
    end_date: date | None,
) -> str:
    canonical = json.dumps(
        {
            "approver_id": str(approver_id) if approver_id is not None else None,
            "reason": reason,
            "days": days,
            "start_date": start_date.isoformat() if start_date is not None else None,
            "end_date": end_date.isoformat() if end_date is not None else None,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _profile(
    session: AsyncSession, tenant_id: UUID, student_user_id: UUID
) -> tuple[Student | None, OrgClass | None]:
    student = (
        await session.execute(
            _student_repo(session, tenant_id)
            .base_query()
            .where(Student.user_id == student_user_id)
        )
    ).scalars().first()
    if student is None or student.class_id is None:
        return student, None
    cls = await _class_repo(session, tenant_id).get(student.class_id)
    return student, cls


async def _approver_options(
    session: AsyncSession, tenant_id: UUID, cls: OrgClass, student_id: UUID
) -> tuple[ApproverOption, ...]:
    """本班班主任/辅导员选项（按班主任→辅导员顺序，排除本人；同一人兼任时合并）。"""

    slots: tuple[tuple[UUID | None, str], ...] = (
        (cls.head_teacher_id, APPROVER_ROLE_HEAD_TEACHER),
        (cls.counselor_id, APPROVER_ROLE_COUNSELOR),
    )
    merged: dict[UUID, tuple[str | None, list[str]]] = {}
    for user_id, role in slots:
        if user_id is None or user_id == student_id:
            continue
        if user_id in merged:
            merged[user_id][1].append(role)
            continue
        user = await _user_repo(session, tenant_id).get(user_id)
        if user is None:
            # 外键保证不会出现悬空；万一缺失则跳过，避免返回不可提交的选项。
            continue
        display_name = (user.display_name or "").strip() or None
        merged[user_id] = (display_name, [role])
    return tuple(
        ApproverOption(id=user_id, display_name=display_name, roles=tuple(roles))
        for user_id, (display_name, roles) in merged.items()
    )


async def get_form_context(*, tenant_id: UUID, student_id: UUID) -> LeaveFormContext:
    """C 端请假表单上下文（只读，本人数据；权限由路由层校验）。"""

    async with db_session(tenant_id=tenant_id) as session:
        student, cls = await _profile(session, tenant_id, student_id)
        student_name = (student.name or "").strip() or None if student is not None else None
        student_no = (student.student_no or "").strip() or None if student is not None else None
        blockers: list[str] = []
        if student is None or student_name is None or student_no is None:
            blockers.append(BLOCKER_PROFILE_INCOMPLETE)
        approvers: tuple[ApproverOption, ...] = ()
        if cls is None:
            blockers.append(BLOCKER_CLASS_NOT_ASSIGNED)
        else:
            approvers = await _approver_options(session, tenant_id, cls, student_id)
            if not approvers:
                blockers.append(BLOCKER_APPROVER_UNAVAILABLE)
        return LeaveFormContext(
            student_name=student_name,
            student_no=student_no,
            class_id=cls.id if cls is not None else None,
            class_name=cls.name if cls is not None else None,
            approvers=approvers,
            blockers=tuple(blockers),
        )


def _apply_snapshot(leave: LeaveRequest, student: Student | None, cls: OrgClass | None) -> None:
    if student is not None:
        leave.student_name = (student.name or "").strip() or None
        leave.student_no = (student.student_no or "").strip() or None
    else:
        leave.student_name = None
        leave.student_no = None
    if cls is not None:
        leave.class_id = cls.id
        leave.class_name = cls.name
    else:
        # 转班/变为未分班时清掉旧快照，避免草稿回显过期班级。
        leave.class_id = None
        leave.class_name = None


async def _validate_complete(
    session: AsyncSession, tenant_id: UUID, leave: LeaveRequest
) -> tuple[Student, OrgClass]:
    reason = (leave.reason or "").strip()
    if len(reason) < REASON_MIN_LENGTH:
        raise LeaveError(
            "LEAVE_REASON_TOO_SHORT",
            f"请假缘由不少于 {REASON_MIN_LENGTH} 字（当前 {len(reason)} 字）",
            422,
            field="reason",
        )
    if len(reason) > REASON_MAX_LENGTH:
        raise LeaveError(
            "LEAVE_REASON_TOO_LONG",
            f"请假缘由不能超过 {REASON_MAX_LENGTH} 字",
            422,
            field="reason",
        )
    if leave.start_date is None:
        raise LeaveError("LEAVE_DATE_REQUIRED", "请填写开始日期", 422, field="start_date")
    if leave.end_date is None:
        raise LeaveError("LEAVE_DATE_REQUIRED", "请填写结束日期", 422, field="end_date")
    if leave.end_date < leave.start_date:
        raise LeaveError(
            "LEAVE_DATE_RANGE_INVALID", "结束日期不能早于开始日期", 422, field="end_date"
        )
    if leave.days is None or leave.days < 1 or leave.days > DAYS_MAX:
        raise LeaveError(
            "LEAVE_DAYS_INVALID",
            f"请假天数必须在 1 到 {DAYS_MAX} 之间",
            422,
            field="days",
        )
    expected_days = (leave.end_date - leave.start_date).days + 1
    if leave.days != expected_days:
        raise LeaveError(
            "LEAVE_DAYS_MISMATCH",
            f"请假天数应为 {expected_days} 天（与起止日期不一致）",
            422,
            field="days",
        )
    if leave.approver_id is None:
        raise LeaveError("LEAVE_APPROVER_REQUIRED", "请选择班主任或辅导员作为审批人", 422, field="approver_id")

    student = (
        await session.execute(
            _student_repo(session, tenant_id)
            .base_query()
            .where(Student.user_id == leave.student_id)
        )
    ).scalars().first()
    if student is None:
        raise LeaveError(
            "LEAVE_STUDENT_PROFILE_INCOMPLETE", "学生档案不存在，无法提交请假", 422, field="student_id"
        )
    if not (student.name or "").strip():
        raise LeaveError(
            "LEAVE_STUDENT_PROFILE_INCOMPLETE", "学生档案缺少姓名，无法提交请假", 422, field="student_name"
        )
    if not (student.student_no or "").strip():
        raise LeaveError(
            "LEAVE_STUDENT_PROFILE_INCOMPLETE", "学生档案缺少学号，无法提交请假", 422, field="student_no"
        )
    if student.class_id is None:
        raise LeaveError(
            "LEAVE_CLASS_NOT_ASSIGNED", "尚未分配班级，无法提交请假", 422, field="class_id"
        )
    cls = await _class_repo(session, tenant_id).get(student.class_id)
    if cls is None:
        raise LeaveError("LEAVE_CLASS_NOT_ASSIGNED", "班级不存在，无法提交请假", 422, field="class_id")
    allowed_approvers = {cls.head_teacher_id, cls.counselor_id} - {None}
    if leave.approver_id not in allowed_approvers or leave.approver_id == leave.student_id:
        raise LeaveError(
            "LEAVE_APPROVER_INVALID",
            "审批人必须是本班班主任或辅导员",
            422,
            field="approver_id",
        )
    leave.reason = reason
    _apply_snapshot(leave, student, cls)
    return student, cls


async def _approval_info_for_leaves(
    session: AsyncSession, tenant_id: UUID, leave_ids: list[UUID]
) -> dict[UUID, tuple[ApprovalRequest, str | None]]:
    if not leave_ids:
        return {}
    approvals = (
        await session.execute(
            _approval_repo(session, tenant_id)
            .base_query()
            .where(ApprovalRequest.leave_request_id.in_(leave_ids))
            .order_by(ApprovalRequest.created_at.asc(), ApprovalRequest.id.asc())
        )
    ).scalars().all()
    latest: dict[UUID, ApprovalRequest] = {}
    for approval in approvals:
        if approval.leave_request_id is not None:
            latest[approval.leave_request_id] = approval
    request_ids = [approval.id for approval in latest.values()]
    action_reasons: dict[UUID, str | None] = {}
    if request_ids:
        actions = (
            await session.execute(
                _approval_action_repo(session, tenant_id)
                .base_query()
                .where(
                    ApprovalAction.request_id.in_(request_ids),
                    ApprovalAction.action.in_(("approve", "reject")),
                )
                .order_by(ApprovalAction.created_at.asc(), ApprovalAction.id.asc())
            )
        ).scalars().all()
        for action in actions:
            action_reasons[action.request_id] = action.reason
    result: dict[UUID, tuple[ApprovalRequest, str | None]] = {}
    for leave_id, approval in latest.items():
        decision_reason = (
            approval.reject_reason
            if approval.result == "reject"
            else action_reasons.get(approval.id)
        )
        result[leave_id] = (approval, decision_reason)
    return result


async def _views_for(
    session: AsyncSession, tenant_id: UUID, leaves: list[LeaveRequest]
) -> list[LeaveView]:
    info = await _approval_info_for_leaves(session, tenant_id, [leave.id for leave in leaves])
    views: list[LeaveView] = []
    for leave in leaves:
        approval_info = info.get(leave.id)
        approval = approval_info[0] if approval_info is not None else None
        decision_reason = approval_info[1] if approval_info is not None else None
        views.append(
            LeaveView(
                id=leave.id,
                student_id=leave.student_id,
                approver_id=leave.approver_id,
                student_name=leave.student_name,
                student_no=leave.student_no,
                class_id=leave.class_id,
                class_name=leave.class_name,
                reason=leave.reason,
                days=leave.days,
                start_date=leave.start_date,
                end_date=leave.end_date,
                status=leave.status,
                submitted_at=leave.submitted_at,
                decided_at=leave.decided_at,
                created_at=leave.created_at,
                updated_at=leave.updated_at,
                approval_request_id=approval.id if approval is not None else None,
                approval_result=approval.result if approval is not None else None,
                decision_reason=decision_reason,
            )
        )
    return views


async def _view_for(
    session: AsyncSession, tenant_id: UUID, leave: LeaveRequest
) -> LeaveView:
    return (await _views_for(session, tenant_id, [leave]))[0]


async def _locked_leave(
    session: AsyncSession, tenant_id: UUID, leave_id: UUID
) -> LeaveRequest | None:
    stmt = (
        _leave_repo(session, tenant_id)
        .base_query()
        .where(LeaveRequest.id == leave_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return cast(LeaveRequest | None, (await session.execute(stmt)).scalar_one_or_none())


async def _find_by_create_key(
    session: AsyncSession, tenant_id: UUID, student_id: UUID, key: str
) -> LeaveRequest | None:
    stmt = (
        _leave_repo(session, tenant_id)
        .base_query()
        .where(
            LeaveRequest.student_id == student_id,
            LeaveRequest.create_idempotency_key == key,
        )
    )
    return cast(LeaveRequest | None, (await session.execute(stmt)).scalar_one_or_none())


async def _find_by_submit_key(
    session: AsyncSession, tenant_id: UUID, student_id: UUID, key: str
) -> LeaveRequest | None:
    stmt = (
        _leave_repo(session, tenant_id)
        .base_query()
        .where(
            LeaveRequest.student_id == student_id,
            LeaveRequest.submit_idempotency_key == key,
        )
    )
    return cast(LeaveRequest | None, (await session.execute(stmt)).scalar_one_or_none())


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


async def create_draft(
    *,
    tenant_id: UUID,
    student_id: UUID,
    approver_id: UUID | None,
    reason: str | None,
    days: int | None,
    start_date: date | None,
    end_date: date | None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> tuple[LeaveView, bool]:
    """创建请假草稿（可部分字段）；同键同载荷重放原草稿。"""

    key = _require_idempotency_key(idempotency_key)
    normalized_reason = _normalize_reason(reason)
    _validate_partial_values(
        reason=normalized_reason, days=days, start_date=start_date, end_date=end_date
    )
    fingerprint = _create_fingerprint(
        approver_id=approver_id,
        reason=normalized_reason,
        days=days,
        start_date=start_date,
        end_date=end_date,
    )
    try:
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_create_key(session, tenant_id, student_id, key)
            if existing is not None:
                if existing.create_request_hash != fingerprint:
                    raise LeaveError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一次请假草稿创建",
                        409,
                    )
                return (await _view_for(session, tenant_id, existing)), True
            if approver_id is not None:
                if approver_id == student_id:
                    raise LeaveError(
                        "LEAVE_APPROVER_INVALID",
                        "审批人不能是学生本人",
                        422,
                        field="approver_id",
                    )
                approver = await _user_repo(session, tenant_id).get(approver_id)
                if approver is None:
                    raise LeaveError(
                        "LEAVE_APPROVER_INVALID",
                        "所选审批人不存在",
                        422,
                        field="approver_id",
                    )
            student, cls = await _profile(session, tenant_id, student_id)
            leave = LeaveRequest(
                tenant_id=tenant_id,
                student_id=student_id,
                approver_id=approver_id,
                reason=normalized_reason,
                days=days,
                start_date=start_date,
                end_date=end_date,
                status=LEAVE_STATUS_DRAFT,
                create_idempotency_key=key,
                create_request_hash=fingerprint,
            )
            _apply_snapshot(leave, student, cls)
            await _leave_repo(session, tenant_id).add(leave)
            await _history_repo(session, tenant_id).add(
                LeaveStatusHistory(
                    tenant_id=tenant_id,
                    leave_id=leave.id,
                    from_status=None,
                    to_status=LEAVE_STATUS_DRAFT,
                    actor_id=student_id,
                    reason=None,
                )
            )
            await append_audit(
                session,
                action="campus.leave.draft.created",
                resource_type="leave_request",
                resource_id=str(leave.id),
                actor_realm="tenant",
                actor_id=student_id,
                tenant_id=tenant_id,
                result="success",
                metadata={"status": LEAVE_STATUS_DRAFT},
                request_id=request_id,
            )
            await session.flush()
            return (await _view_for(session, tenant_id, leave)), False
    except IntegrityError as exc:
        # 并发首提同键：回读原草稿，指纹一致则重放，否则 409。
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_create_key(session, tenant_id, student_id, key)
            if existing is not None and existing.create_request_hash == fingerprint:
                return (await _view_for(session, tenant_id, existing)), True
        raise LeaveError(
            "IDEMPOTENCY_KEY_REUSED",
            "该 Idempotency-Key 已用于另一次请假草稿创建",
            409,
        ) from exc


async def update_draft(
    *,
    tenant_id: UUID,
    student_id: UUID,
    leave_id: UUID,
    updates: dict[str, Any],
    request_id: str | None = None,
) -> LeaveView:
    """编辑本人的 DRAFT 请假单（部分字段更新；非 DRAFT 409）。"""

    async with db_session(tenant_id=tenant_id) as session:
        leave = await _locked_leave(session, tenant_id, leave_id)
        if leave is None or leave.student_id != student_id:
            raise LeaveError("LEAVE_NOT_FOUND", "请假单不存在", 404)
        if leave.status != LEAVE_STATUS_DRAFT:
            raise LeaveError("LEAVE_NOT_DRAFT", "只有草稿状态的请假单可以编辑", 409)
        if not updates:
            return await _view_for(session, tenant_id, leave)

        prospective_reason = _normalize_reason(updates.get("reason", leave.reason))
        prospective_days = updates.get("days", leave.days)
        prospective_start = updates.get("start_date", leave.start_date)
        prospective_end = updates.get("end_date", leave.end_date)
        _validate_partial_values(
            reason=prospective_reason,
            days=prospective_days,
            start_date=prospective_start,
            end_date=prospective_end,
        )
        if "approver_id" in updates and updates["approver_id"] is not None:
            approver_id = cast(UUID, updates["approver_id"])
            if approver_id == student_id:
                raise LeaveError(
                    "LEAVE_APPROVER_INVALID", "审批人不能是学生本人", 422, field="approver_id"
                )
            if await _user_repo(session, tenant_id).get(approver_id) is None:
                raise LeaveError(
                    "LEAVE_APPROVER_INVALID", "所选审批人不存在", 422, field="approver_id"
                )

        changed: list[str] = []
        if "approver_id" in updates and leave.approver_id != updates["approver_id"]:
            leave.approver_id = updates["approver_id"]
            changed.append("approver_id")
        if "reason" in updates and leave.reason != prospective_reason:
            leave.reason = prospective_reason
            changed.append("reason")
        if "days" in updates and leave.days != updates["days"]:
            leave.days = updates["days"]
            changed.append("days")
        if "start_date" in updates and leave.start_date != updates["start_date"]:
            leave.start_date = updates["start_date"]
            changed.append("start_date")
        if "end_date" in updates and leave.end_date != updates["end_date"]:
            leave.end_date = updates["end_date"]
            changed.append("end_date")
        if not changed:
            return await _view_for(session, tenant_id, leave)
        student, cls = await _profile(session, tenant_id, student_id)
        _apply_snapshot(leave, student, cls)
        await append_audit(
            session,
            action="campus.leave.draft.updated",
            resource_type="leave_request",
            resource_id=str(leave.id),
            actor_realm="tenant",
            actor_id=student_id,
            tenant_id=tenant_id,
            result="success",
            metadata={"status": LEAVE_STATUS_DRAFT, "changed_fields": sorted(changed)},
            request_id=request_id,
        )
        await session.flush()
        await session.refresh(leave)
        return await _view_for(session, tenant_id, leave)


async def delete_draft(
    *,
    tenant_id: UUID,
    student_id: UUID,
    leave_id: UUID,
    request_id: str | None = None,
) -> None:
    """物理删除本人 DRAFT 请假单（级联清历史，审计保留；非本人/跨租 404）。"""

    async with db_session(tenant_id=tenant_id) as session:
        leave = await _locked_leave(session, tenant_id, leave_id)
        if leave is None or leave.student_id != student_id:
            raise LeaveError("LEAVE_NOT_FOUND", "请假单不存在", 404)
        if leave.status != LEAVE_STATUS_DRAFT:
            raise LeaveError("LEAVE_NOT_DRAFT", "只有草稿状态的请假单可以删除", 409)
        await append_audit(
            session,
            action="campus.leave.draft.deleted",
            resource_type="leave_request",
            resource_id=str(leave.id),
            actor_realm="tenant",
            actor_id=student_id,
            tenant_id=tenant_id,
            result="success",
            metadata={"status": LEAVE_STATUS_DRAFT},
            request_id=request_id,
        )
        # 历史表外键 ON DELETE CASCADE 由数据库级联清理（不裸 ORM 删除租户表）。
        await _leave_repo(session, tenant_id).delete(leave)


async def list_my_leaves(
    *,
    tenant_id: UUID,
    student_id: UUID,
    limit: int = 20,
    cursor: str | None = None,
) -> tuple[list[LeaveView], str | None]:
    """本人的请假列表（created_at DESC, id DESC 游标分页）。"""

    async with db_session(tenant_id=tenant_id) as session:
        try:
            rows, next_cursor = await _leave_repo(session, tenant_id).list_cursor(
                limit=limit,
                cursor=cursor,
                extra=LeaveRequest.student_id == student_id,
            )
        except ValueError as exc:
            raise LeaveError("INVALID_CURSOR", "分页游标无效", 400) from exc
        views = await _views_for(session, tenant_id, list(rows))
        return views, next_cursor


async def get_my_leave(
    *, tenant_id: UUID, student_id: UUID, leave_id: UUID
) -> LeaveView:
    """本人请假详情（他人的/跨租一律 404，不泄露存在性）。"""

    async with db_session(tenant_id=tenant_id) as session:
        leave = await _leave_repo(session, tenant_id).get(leave_id)
        if leave is None or leave.student_id != student_id:
            raise LeaveError("LEAVE_NOT_FOUND", "请假单不存在", 404)
        return await _view_for(session, tenant_id, leave)


async def submit_leave(
    *,
    tenant_id: UUID,
    student_id: UUID,
    leave_id: UUID,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> tuple[LeaveView, bool]:
    """提交请假草稿：完整校验 → DRAFT→PENDING + 建立 LEAVE 审批单。"""

    key = _require_idempotency_key(idempotency_key)
    try:
        async with db_session(tenant_id=tenant_id) as session:
            existing_key = await _find_by_submit_key(session, tenant_id, student_id, key)
            if existing_key is not None and existing_key.id != leave_id:
                raise LeaveError(
                    "IDEMPOTENCY_KEY_REUSED",
                    "该 Idempotency-Key 已用于另一次请假提交",
                    409,
                )
            leave = await _locked_leave(session, tenant_id, leave_id)
            if leave is None or leave.student_id != student_id:
                raise LeaveError("LEAVE_NOT_FOUND", "请假单不存在", 404)
            if leave.status != LEAVE_STATUS_DRAFT:
                if leave.submit_idempotency_key == key and leave.status != LEAVE_STATUS_DRAFT:
                    return (await _view_for(session, tenant_id, leave)), True
                raise LeaveError("LEAVE_NOT_DRAFT", "该请假单已提交或不再是草稿", 409)

            _, cls = await _validate_complete(session, tenant_id, leave)
            now = datetime.now(UTC)
            leave.submit_idempotency_key = key
            leave.status = LEAVE_STATUS_PENDING
            leave.submitted_at = now
            try:
                assert_transition(LEAVE_STATUS_DRAFT, LEAVE_STATUS_PENDING)
            except InvalidLeaveTransition as exc:
                raise LeaveError("LEAVE_INVALID_TRANSITION", str(exc), 409) from exc
            await _history_repo(session, tenant_id).add(
                LeaveStatusHistory(
                    tenant_id=tenant_id,
                    leave_id=leave.id,
                    from_status=LEAVE_STATUS_DRAFT,
                    to_status=LEAVE_STATUS_PENDING,
                    actor_id=student_id,
                    reason=None,
                )
            )
            payload: dict[str, Any] = {
                "leave_id": str(leave.id),
                "student_name": leave.student_name,
                "student_no": leave.student_no,
                "class_id": str(cls.id),
                "class_name": cls.name,
                "reason": leave.reason,
                "days": leave.days,
                "start_date": leave.start_date.isoformat() if leave.start_date else None,
                "end_date": leave.end_date.isoformat() if leave.end_date else None,
                "approver_id": str(leave.approver_id) if leave.approver_id else None,
            }
            title = f"{(leave.student_name or '')} 请假申请（{leave.days}天）"[:200]
            try:
                approval_view = await submit_request(
                    session,
                    tenant_id=tenant_id,
                    title=title,
                    submitter_id=student_id,
                    payload=payload,
                    leave_request_id=leave.id,
                    approver_id=leave.approver_id,
                    type_code=APPROVAL_TYPE_LEAVE,
                )
            except ApprovalError as exc:
                raise LeaveError(exc.code, exc.message, exc.http_status) from exc
            await append_audit(
                session,
                action="campus.leave.submitted",
                resource_type="leave_request",
                resource_id=str(leave.id),
                actor_realm="tenant",
                actor_id=student_id,
                tenant_id=tenant_id,
                result="success",
                metadata={
                    "status": LEAVE_STATUS_PENDING,
                    "approval_request_id": str(approval_view.id),
                    "approver_id": str(leave.approver_id) if leave.approver_id else None,
                },
                request_id=request_id,
            )
            await session.flush()
            await session.refresh(leave)
            return (await _view_for(session, tenant_id, leave)), False
    except IntegrityError as exc:
        # 同键并发提交不同请假单：唯一索引兜底后回读；同单重放，异单 409。
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_submit_key(session, tenant_id, student_id, key)
            if existing is not None:
                if existing.id == leave_id:
                    return (await _view_for(session, tenant_id, existing)), True
                raise LeaveError(
                    "IDEMPOTENCY_KEY_REUSED",
                    "该 Idempotency-Key 已用于另一次请假提交",
                    409,
                ) from exc
        raise LeaveError(
            "LEAVE_ALREADY_SUBMITTED", "该请假单已提交或幂等键冲突", 409
        ) from exc


async def withdraw_leave(
    *,
    tenant_id: UUID,
    student_id: UUID,
    leave_id: UUID,
    request_id: str | None = None,
) -> LeaveView:
    """学生撤回本人 PENDING 请假单：PENDING→WITHDRAWN + 审批单 CANCELLED。"""

    async with db_session(tenant_id=tenant_id) as session:
        leave = await _locked_leave(session, tenant_id, leave_id)
        if leave is None or leave.student_id != student_id:
            raise LeaveError("LEAVE_NOT_FOUND", "请假单不存在", 404)
        if leave.status != LEAVE_STATUS_PENDING:
            raise LeaveError("LEAVE_NOT_PENDING", "只有待审批的请假单可以撤回", 409)
        approval = (
            await session.execute(
                _approval_repo(session, tenant_id)
                .base_query()
                .where(ApprovalRequest.leave_request_id == leave.id)
                .order_by(ApprovalRequest.created_at.desc(), ApprovalRequest.id.desc())
            )
        ).scalars().first()
        if approval is None:
            raise LeaveError("LEAVE_APPROVAL_NOT_FOUND", "该请假单的审批单不存在", 409)
        try:
            await cancel_request(
                session,
                tenant_id=tenant_id,
                request_id=approval.id,
                actor_id=student_id,
            )
        except ApprovalError as exc:
            raise LeaveError(exc.code, exc.message, exc.http_status) from exc
        now = datetime.now(UTC)
        try:
            assert_transition(LEAVE_STATUS_PENDING, LEAVE_STATUS_WITHDRAWN)
        except InvalidLeaveTransition as exc:
            raise LeaveError("LEAVE_INVALID_TRANSITION", str(exc), 409) from exc
        leave.status = LEAVE_STATUS_WITHDRAWN
        leave.decided_at = now
        await _history_repo(session, tenant_id).add(
            LeaveStatusHistory(
                tenant_id=tenant_id,
                leave_id=leave.id,
                from_status=LEAVE_STATUS_PENDING,
                to_status=LEAVE_STATUS_WITHDRAWN,
                actor_id=student_id,
                reason=None,
            )
        )
        await append_audit(
            session,
            action="campus.leave.withdrawn",
            resource_type="leave_request",
            resource_id=str(leave.id),
            actor_realm="tenant",
            actor_id=student_id,
            tenant_id=tenant_id,
            result="success",
            metadata={
                "status": LEAVE_STATUS_WITHDRAWN,
                "approval_request_id": str(approval.id),
            },
            request_id=request_id,
        )
        await session.flush()
        await session.refresh(leave)
        return await _view_for(session, tenant_id, leave)


async def record_leave_access_denied(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    leave_id: UUID | None,
    action: str,
    code: str,
    request_id: str | None = None,
) -> None:
    """独立事务写学生侧请假越权/状态冲突审计（best-effort，对外仍 404/409）。"""

    flushed = False
    try:
        async with db_session(tenant_id=tenant_id) as session:
            await append_audit(
                session,
                action="campus.leave.access.denied",
                resource_type="leave_request",
                resource_id=str(leave_id) if leave_id is not None else None,
                actor_realm="tenant",
                actor_id=actor_id,
                tenant_id=tenant_id,
                result="denied",
                metadata={
                    "code": code,
                    "action": action,
                    "leave_id": str(leave_id) if leave_id is not None else None,
                },
                request_id=request_id,
            )
            flushed = True
    except Exception as exc:  # 审计故障不得放行或阻断业务拒绝
        if flushed:
            # append_audit 已成功 flush，异常只能来自事务提交，补一次失败计数。
            record_audit_write_failure("campus.leave.access.denied")
        logger.warning(
            "请假越权/拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
            extra={"leave_id": str(leave_id) if leave_id is not None else None},
        )


async def record_leave_approval_denied(
    *,
    tenant_id: UUID,
    actor_id: UUID,
    request_id: str | None,
    code: str,
    approval_request_id: UUID,
    leave_id: UUID | None = None,
    action: str | None = None,
    audit_action: str = "school.leave.approval.denied",
) -> None:
    """独立事务写审批拒绝/越权审计（403/404/409；仅 id/码，不落请假原文）。"""

    flushed = False
    try:
        async with db_session(tenant_id=tenant_id) as session:
            await append_audit(
                session,
                action=audit_action,
                resource_type="approval_request",
                resource_id=str(approval_request_id),
                actor_realm="tenant",
                actor_id=actor_id,
                tenant_id=tenant_id,
                result="denied",
                metadata={
                    "code": code,
                    "approval_request_id": str(approval_request_id),
                    "leave_id": str(leave_id) if leave_id is not None else None,
                    "action": action,
                },
                request_id=request_id,
            )
            flushed = True
    except Exception as exc:  # 审计故障不得放行或阻断业务拒绝
        if flushed:
            # append_audit 已成功 flush，异常只能来自事务提交，补一次失败计数。
            record_audit_write_failure(audit_action)
        logger.warning(
            "审批拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
            extra={"approval_request_id": str(approval_request_id)},
        )


async def decide_leave_approval(
    *,
    tenant_id: UUID,
    approval_request_id: UUID,
    actor_id: UUID,
    action: str,
    reason: str | None,
    request_id: str | None = None,
    idempotency_key: str | None = None,
) -> ApprovalRequestView:
    """指定审批人通过/驳回 LEAVE 审批单（行锁 + 状态机 + 审计）。"""

    if action not in ("approve", "reject"):
        raise ValueError(f"未知的审批动作：{action}")
    key = _validate_optional_idempotency_key(idempotency_key)
    cleaned_reason = reason.strip() or None if reason else None
    leave_id: UUID | None = None
    try:
        async with db_session(tenant_id=tenant_id) as session:
            approval = await _approval_repo(session, tenant_id).get(approval_request_id)
            if approval is None:
                raise LeaveError("APPROVAL_NOT_FOUND", "审批单不存在", 404)
            approval_type = await _approval_type_repo(session, tenant_id).get(approval.type_id)
            type_code = approval_type.code if approval_type is not None else ""
            if type_code != APPROVAL_TYPE_LEAVE:
                raise LeaveError(
                    "APPROVAL_TYPE_UNSUPPORTED", "该审批单类型不是请假审批", 409
                )
            if approval.leave_request_id is None:
                raise LeaveError(
                    "APPROVAL_TYPE_UNSUPPORTED", "该审批单未绑定请假单", 409
                )
            leave_id = approval.leave_request_id
            # 统一锁序：先锁请假单，再进入引擎锁审批单（撤回路径同序）。
            leave = await _locked_leave(session, tenant_id, leave_id)
            if leave is None:
                raise LeaveError("LEAVE_NOT_FOUND", "请假单不存在", 404)
            step = (
                await session.execute(
                    _approval_step_repo(session, tenant_id)
                    .base_query()
                    .where(
                        ApprovalStep.request_id == approval_request_id,
                        ApprovalStep.step_no == approval.current_step,
                    )
                )
            ).scalars().first()
            if (
                step is None
                or step.approver_id is None
                or step.approver_id != actor_id
                or leave.approver_id != actor_id
            ):
                raise LeaveError(
                    "APPROVAL_ACTOR_NOT_ASSIGNED", "您不是该请假单的指定审批人", 403
                )
            if leave.status != LEAVE_STATUS_PENDING:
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
                            raise LeaveError(
                                "IDEMPOTENCY_KEY_REUSED",
                                "该 Idempotency-Key 已用于另一次审批动作",
                                409,
                            )
                        detail = await get_request_detail(
                            session,
                            tenant_id=tenant_id,
                            request_id=approval_request_id,
                            viewer_id=actor_id,
                        )
                        if detail is not None:
                            return detail.request
                raise LeaveError("LEAVE_NOT_PENDING", "该请假单当前状态不可审批", 409)
            try:
                request_view = await decide_request(
                    session,
                    tenant_id=tenant_id,
                    request_id=approval_request_id,
                    actor_id=actor_id,
                    action=action,
                    reason=reason,
                    forbidden_actor_ids=(leave.student_id,),
                    idempotency_key=key,
                )
            except ApprovalError as exc:
                raise LeaveError(exc.code, exc.message, exc.http_status) from exc
            now = request_view.completed_at or datetime.now(UTC)
            target = LEAVE_STATUS_APPROVED if action == "approve" else LEAVE_STATUS_REJECTED
            try:
                assert_transition(LEAVE_STATUS_PENDING, target)
            except InvalidLeaveTransition as exc:
                raise LeaveError("LEAVE_INVALID_TRANSITION", str(exc), 409) from exc
            leave.status = target
            leave.decided_at = now
            await _history_repo(session, tenant_id).add(
                LeaveStatusHistory(
                    tenant_id=tenant_id,
                    leave_id=leave.id,
                    from_status=LEAVE_STATUS_PENDING,
                    to_status=target,
                    actor_id=actor_id,
                    reason=cleaned_reason,
                )
            )
            audit_reason = (
                cleaned_reason[:AUDIT_REASON_MAX_LENGTH] if cleaned_reason is not None else None
            )
            await append_audit(
                session,
                action="campus.leave.approved" if action == "approve" else "campus.leave.rejected",
                resource_type="leave_request",
                resource_id=str(leave.id),
                actor_realm="tenant",
                actor_id=actor_id,
                tenant_id=tenant_id,
                result="success",
                metadata={
                    "approval_request_id": str(approval_request_id),
                    "from_status": LEAVE_STATUS_PENDING,
                    "to_status": target,
                    "approver_id": str(actor_id),
                    "reason": audit_reason,
                },
                request_id=request_id,
            )
            await session.flush()
            return request_view
    except LeaveError as exc:
        if exc.http_status in (403, 404, 409):
            await record_leave_approval_denied(
                tenant_id=tenant_id,
                actor_id=actor_id,
                request_id=request_id,
                code=exc.code,
                approval_request_id=approval_request_id,
                leave_id=leave_id,
                action=action,
            )
        raise
    except IntegrityError as exc:
        if key is None:
            raise
        await record_leave_approval_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            request_id=request_id,
            code="IDEMPOTENCY_KEY_REUSED",
            approval_request_id=approval_request_id,
            leave_id=leave_id,
            action=action,
        )
        raise LeaveError(
            "IDEMPOTENCY_KEY_REUSED", "该 Idempotency-Key 已用于另一次审批动作", 409
        ) from exc