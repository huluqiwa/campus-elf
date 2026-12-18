"""C 端学生请假接口（M5 LEAVE-01/02；`docs/design-briefs/M5-LEAVE-01-02.md` D5-A）。

路由（前缀 `/campus/leaves`）：

- `POST /campus/leaves`：创建 DRAFT（可部分字段；必填 `Idempotency-Key`，同键同载荷重放）；
- `GET /campus/leaves`：本人列表（游标分页）；
- `GET /campus/leaves/{leave_id}`：本人详情/只读预览（他人/跨租 404）；
- `PATCH /campus/leaves/{leave_id}`：编辑 DRAFT（部分字段）；
- `DELETE /campus/leaves/{leave_id}`：物理删除 DRAFT（非 DRAFT 409）；
- `POST /campus/leaves/{leave_id}/submit`：完整校验后 DRAFT→PENDING + 建审批单（必填 `Idempotency-Key`）；
- `POST /campus/leaves/{leave_id}/withdraw`：撤回本人 PENDING（PENDING→WITHDRAWN + 审批单 CANCELLED）。

所有查询/动作按当前登录学生与同租租户收口；草稿权限 `campus.leave.create`，
撤回权限 `campus.leave.withdraw`；不信任前端传入的姓名/学号/班级（Schema 禁止额外字段）。
"""

from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from app.api.pagination import PageResponse
from app.auth.principal import Principal, require_permission
from app.leave.service import (
    LeaveError,
    LeaveView,
    create_draft,
    delete_draft,
    get_form_context,
    get_my_leave,
    list_my_leaves,
    record_leave_access_denied,
    submit_leave,
    update_draft,
    withdraw_leave,
)

router = APIRouter(prefix="/campus/leaves", tags=["campus-leaves"])

CampusLeaveDep = require_permission("campus.leave.create", realm="tenant")
CampusLeaveWithdrawDep = require_permission("campus.leave.withdraw", realm="tenant")

MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20


class LeaveDraftCreateRequest(BaseModel):
    """创建草稿载荷（可只传部分字段；额外字段直接拒绝，防伪造快照）。"""

    model_config = ConfigDict(extra="forbid")

    approver_id: UUID | None = None
    reason: str | None = None
    days: int | None = None
    start_date: date | None = None
    end_date: date | None = None


class LeaveDraftUpdateRequest(BaseModel):
    """编辑草稿载荷（`model_fields_set` 区分「未传」与「显式置空」）。"""

    model_config = ConfigDict(extra="forbid")

    approver_id: UUID | None = None
    reason: str | None = None
    days: int | None = None
    start_date: date | None = None
    end_date: date | None = None


class LeaveResponse(BaseModel):
    """请假单视图。"""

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
    replayed: bool = False


class LeaveApproverOptionResponse(BaseModel):
    """可选审批人（最小字段）。"""

    id: UUID
    display_name: str | None
    roles: list[str]


class LeaveFormContextResponse(BaseModel):
    """C 端请假表单上下文：档案快照 + 可选审批人 + 阻塞码。"""

    student_name: str | None
    student_no: str | None
    class_id: UUID | None
    class_name: str | None
    approvers: list[LeaveApproverOptionResponse]
    blockers: list[str]


def _tenant_or_403(principal: Principal) -> UUID:
    if principal.realm != "tenant" or principal.tenant_id is None:
        raise HTTPException(status_code=403, detail="请假功能只在校方租户上下文内可用")
    return principal.tenant_id


def _http_error(error: LeaveError) -> HTTPException:
    detail: dict[str, object] = {"code": error.code, "message": error.message}
    if error.field is not None:
        detail["field"] = error.field
    return HTTPException(status_code=error.http_status, detail=detail)


async def _audited_http_error(
    error: LeaveError,
    *,
    tenant_id: UUID,
    actor_id: UUID,
    leave_id: UUID | None,
    action: str,
    request_id: str | None,
) -> HTTPException:
    """越权/冲突拒绝写独立审计后仍返回原 HTTP 错误（不向调用方泄露存在性）。"""

    if error.http_status in (403, 404, 409):
        await record_leave_access_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            leave_id=leave_id,
            action=action,
            code=error.code,
            request_id=request_id,
        )
    return _http_error(error)


def _leave_response(view: LeaveView, *, replayed: bool = False) -> LeaveResponse:
    return LeaveResponse(
        id=view.id,
        student_id=view.student_id,
        approver_id=view.approver_id,
        student_name=view.student_name,
        student_no=view.student_no,
        class_id=view.class_id,
        class_name=view.class_name,
        reason=view.reason,
        days=view.days,
        start_date=view.start_date,
        end_date=view.end_date,
        status=view.status,
        submitted_at=view.submitted_at,
        decided_at=view.decided_at,
        created_at=view.created_at,
        updated_at=view.updated_at,
        approval_request_id=view.approval_request_id,
        approval_result=view.approval_result,
        decision_reason=view.decision_reason,
        replayed=replayed,
    )


@router.post("", status_code=201, response_model=LeaveResponse)
async def create_leave_draft(
    request: Request,
    response: Response,
    principal: Annotated[Principal, CampusLeaveDep],
    payload: LeaveDraftCreateRequest | None = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> LeaveResponse:
    """创建请假草稿（201 新建 / 200 幂等重放）。"""

    tenant_id = _tenant_or_403(principal)
    values = payload.model_fields_set if payload is not None else set()
    data = payload if payload is not None else LeaveDraftCreateRequest()
    try:
        view, replayed = await create_draft(
            tenant_id=tenant_id,
            student_id=principal.user_id,
            approver_id=data.approver_id if "approver_id" in values else None,
            reason=data.reason if "reason" in values else None,
            days=data.days if "days" in values else None,
            start_date=data.start_date if "start_date" in values else None,
            end_date=data.end_date if "end_date" in values else None,
            idempotency_key=idempotency_key,
            request_id=getattr(request.state, "request_id", None),
        )
    except LeaveError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            leave_id=None,
            action="create_draft",
            request_id=getattr(request.state, "request_id", None),
        ) from exc
    response.status_code = 200 if replayed else 201
    return _leave_response(view, replayed=replayed)


@router.get("", response_model=PageResponse[LeaveResponse])
async def list_leaves(
    principal: Annotated[Principal, CampusLeaveDep],
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query()] = None,
) -> PageResponse[LeaveResponse]:
    """本人请假列表（默认 20，上限 100，游标分页）。"""

    tenant_id = _tenant_or_403(principal)
    try:
        views, next_cursor = await list_my_leaves(
            tenant_id=tenant_id,
            student_id=principal.user_id,
            limit=limit,
            cursor=cursor,
        )
    except LeaveError as exc:
        raise _http_error(exc) from exc
    return PageResponse(
        items=[_leave_response(view) for view in views],
        next_cursor=next_cursor,
    )


@router.get("/form-context", response_model=LeaveFormContextResponse)
async def get_leave_form_context(
    principal: Annotated[Principal, CampusLeaveDep],
) -> LeaveFormContextResponse:
    """本人请假表单上下文：姓名/学号/班级快照、本班班主任/辅导员选项与阻塞码。"""

    tenant_id = _tenant_or_403(principal)
    context = await get_form_context(tenant_id=tenant_id, student_id=principal.user_id)
    return LeaveFormContextResponse(
        student_name=context.student_name,
        student_no=context.student_no,
        class_id=context.class_id,
        class_name=context.class_name,
        approvers=[
            LeaveApproverOptionResponse(
                id=option.id,
                display_name=option.display_name,
                roles=list(option.roles),
            )
            for option in context.approvers
        ],
        blockers=list(context.blockers),
    )


@router.get("/{leave_id}", response_model=LeaveResponse)
async def get_leave_detail(
    leave_id: UUID,
    request: Request,
    principal: Annotated[Principal, CampusLeaveDep],
) -> LeaveResponse:
    """本人请假详情/只读预览（他人/跨租 404）。"""

    tenant_id = _tenant_or_403(principal)
    try:
        view = await get_my_leave(
            tenant_id=tenant_id, student_id=principal.user_id, leave_id=leave_id
        )
    except LeaveError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            leave_id=leave_id,
            action="get_detail",
            request_id=getattr(request.state, "request_id", None),
        ) from exc
    return _leave_response(view)


@router.patch("/{leave_id}", response_model=LeaveResponse)
async def update_leave_draft(
    leave_id: UUID,
    request: Request,
    principal: Annotated[Principal, CampusLeaveDep],
    payload: LeaveDraftUpdateRequest,
) -> LeaveResponse:
    """编辑本人 DRAFT 请假单（非 DRAFT 409）。"""

    tenant_id = _tenant_or_403(principal)
    updates = payload.model_dump(exclude_unset=True)
    try:
        view = await update_draft(
            tenant_id=tenant_id,
            student_id=principal.user_id,
            leave_id=leave_id,
            updates=updates,
            request_id=getattr(request.state, "request_id", None),
        )
    except LeaveError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            leave_id=leave_id,
            action="update_draft",
            request_id=getattr(request.state, "request_id", None),
        ) from exc
    return _leave_response(view)


@router.delete("/{leave_id}", status_code=204)
async def delete_leave_draft(
    leave_id: UUID,
    request: Request,
    principal: Annotated[Principal, CampusLeaveDep],
) -> Response:
    """物理删除本人 DRAFT 请假单（重复删除/非本人/跨租 404）。"""

    tenant_id = _tenant_or_403(principal)
    try:
        await delete_draft(
            tenant_id=tenant_id,
            student_id=principal.user_id,
            leave_id=leave_id,
            request_id=getattr(request.state, "request_id", None),
        )
    except LeaveError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            leave_id=leave_id,
            action="delete_draft",
            request_id=getattr(request.state, "request_id", None),
        ) from exc
    return Response(status_code=204)


@router.post("/{leave_id}/submit", response_model=LeaveResponse)
async def submit_leave_draft(
    leave_id: UUID,
    request: Request,
    principal: Annotated[Principal, CampusLeaveDep],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> LeaveResponse:
    """提交请假草稿（完整校验；DRAFT→PENDING + 建审批单；同键同载荷重放）。"""

    tenant_id = _tenant_or_403(principal)
    try:
        view, replayed = await submit_leave(
            tenant_id=tenant_id,
            student_id=principal.user_id,
            leave_id=leave_id,
            idempotency_key=idempotency_key,
            request_id=getattr(request.state, "request_id", None),
        )
    except LeaveError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            leave_id=leave_id,
            action="submit",
            request_id=getattr(request.state, "request_id", None),
        ) from exc
    return _leave_response(view, replayed=replayed)


@router.post("/{leave_id}/withdraw", response_model=LeaveResponse)
async def withdraw_leave_request(
    leave_id: UUID,
    request: Request,
    principal: Annotated[Principal, CampusLeaveWithdrawDep],
) -> LeaveResponse:
    """撤回本人待审批请假单（PENDING→WITHDRAWN + 审批单 CANCELLED）。"""

    tenant_id = _tenant_or_403(principal)
    try:
        view = await withdraw_leave(
            tenant_id=tenant_id,
            student_id=principal.user_id,
            leave_id=leave_id,
            request_id=getattr(request.state, "request_id", None),
        )
    except LeaveError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            leave_id=leave_id,
            action="withdraw",
            request_id=getattr(request.state, "request_id", None),
        ) from exc
    return _leave_response(view)