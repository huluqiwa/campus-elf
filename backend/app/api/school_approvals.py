"""校方审批中心接口（M3 KB-02 / APV-01 最小子集，`docs/design-briefs/M3-KB-02.md` D5/D6）。

- `GET /school/approvals/todo`：待办（全部 PENDING 审批单，游标分页）；
- `GET /school/approvals/done`：已办（与当前用户有过动作往来的审批单）；
- `GET /school/approvals/{request_id}`：详情（含步骤与动作留痕、版本快照 payload）；
- `POST /school/approvals/{request_id}/approve|reject`：通过/驳回（`school.kb.approval`；
  驳回理由必填；提交人/上传者自批恒 403；KB_DOCUMENT 类型才可在此决定）；
- `POST /school/approvals/{request_id}/cancel`：提交人撤销自己的 PENDING 单
  （`school.kb.upload` 自助路径；引擎强校验 submitter_id）。

列表与动作按**租户级**（D5：权限码为主判据，不按提交人数据范围裁剪）。
超时提醒/升级/通知/抄送不在本点（TD-286 → M5）。
"""

from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, StringConstraints

from app.api.pagination import PageResponse
from app.approval.service import (
    ApprovalDetail,
    ApprovalError,
    ApprovalRequestView,
    get_request_detail,
    get_request_type_code,
    list_done,
    list_todo,
)
from app.auth.principal import (
    CurrentPrincipal,
    Principal,
    ensure_any_permission,
    ensure_permission,
    require_permission,
)
from app.db.models.approval import (
    APPROVAL_TYPE_ACCOUNT_TERMINATION,
    APPROVAL_TYPE_KB_DOCUMENT,
    APPROVAL_TYPE_LEAVE,
)
from app.db.session import db_session
from app.kb.service import (
    ApprovalOutcome,
    KbError,
    cancel_version_approval,
    decide_version_approval,
)
from app.leave.service import (
    LeaveError,
    decide_leave_approval,
    record_leave_approval_denied,
)
from app.termination.service import (
    TerminationError,
    decide_termination_approval,
)

router = APIRouter(prefix="/school/approvals", tags=["school-approvals"])

TodoDep = require_permission("school.approval.todo", realm="tenant")
KbApproverDep = require_permission("school.kb.approval", realm="tenant")
UploaderDep = require_permission("school.kb.upload", realm="tenant")


async def _approval_actor(request: Request, principal: CurrentPrincipal) -> Principal:
    """审批动作入口门禁：租户上下文且至少持一种审批权限，之后才查库按类型分发。

    先挡住无任何审批权限的普通账号，避免通过 404/409/403 差异探测审批单存在性与类型；
    平台 realm / 缺权限统一走 `ensure_any_permission` 写 `auth.permission.denied` 后 403。
    拒绝审计的 resource_id 拼接串须保持在 64 字符以内，故拒绝路径仍沿用原有两种审批权限
    （KB/LEAVE）的拼接串；只持终止审批权限的账号在快速放行分支直接通过。
    """

    if principal.realm == "tenant" and any(
        principal.has_permission(code)
        for code in (
            "school.kb.approval",
            "school.approval.leave",
            "school.approval.account_termination",
        )
    ):
        return principal
    await ensure_any_permission(
        principal,
        ("school.kb.approval", "school.approval.leave"),
        request,
        realm="tenant",
    )
    return principal


# 路由鉴权清单声明：具体动作所需权限按审批类型动态校验（KB→school.kb.approval，
# LEAVE→school.approval.leave），两者均属租户域；不能在此固定要求其中一种。
_approval_actor.__rbac_permissions__ = (  # type: ignore[attr-defined]
    "school.kb.approval",
    "school.approval.leave",
    "school.approval.account_termination",
)
_approval_actor.__rbac_realm__ = "tenant"  # type: ignore[attr-defined]
ApprovalActorDep = Depends(_approval_actor)

MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 20


class ApprovalStepResponse(BaseModel):
    """审批步骤（本点恒 1 步）。"""

    id: UUID
    step_no: int
    status: str
    approver_id: UUID | None = None
    acted_by: UUID | None
    acted_at: datetime | None
    comment: str | None


class ApprovalActionResponse(BaseModel):
    """审批动作留痕。"""

    id: UUID
    actor_id: UUID
    action: str
    reason: str | None
    created_at: datetime


class ApprovalRequestResponse(BaseModel):
    """审批单（`payload` 为提交时的版本快照）。"""

    id: UUID
    type_code: str
    title: str
    status: str
    result: str | None
    reject_reason: str | None
    submitter_id: UUID
    document_version_id: UUID | None
    leave_request_id: UUID | None = None
    account_termination_request_id: UUID | None = None
    payload: dict[str, Any] | None
    current_step: int
    created_at: datetime
    completed_at: datetime | None


class ApprovalDetailResponse(BaseModel):
    """审批单详情（单 + 步骤 + 动作）。"""

    request: ApprovalRequestResponse
    steps: list[ApprovalStepResponse]
    actions: list[ApprovalActionResponse]


class KbApprovalDecidePayload(BaseModel):
    """通过/驳回的请求体（驳回理由必填由服务层裁决；理由 ≤500 字）。"""

    reason: Annotated[str | None, StringConstraints(max_length=500)] = None


def _tenant_or_403(principal: Principal) -> UUID:
    if principal.realm != "tenant" or principal.tenant_id is None:
        raise HTTPException(status_code=403, detail="审批中心只在校方租户上下文内可用")
    return principal.tenant_id


def _http_error(
    error: ApprovalError | KbError | LeaveError | TerminationError
) -> HTTPException:
    detail: dict[str, object] = {"code": error.code, "message": error.message}
    if isinstance(error, LeaveError) and error.field is not None:
        detail["field"] = error.field
    return HTTPException(status_code=error.http_status, detail=detail)


def _request_response(view: ApprovalRequestView) -> ApprovalRequestResponse:
    return ApprovalRequestResponse(
        id=view.id,
        type_code=view.type_code,
        title=view.title,
        status=view.status,
        result=view.result,
        reject_reason=view.reject_reason,
        submitter_id=view.submitter_id,
        document_version_id=view.document_version_id,
        leave_request_id=view.leave_request_id,
        account_termination_request_id=view.account_termination_request_id,
        payload=view.payload,
        current_step=view.current_step,
        created_at=view.created_at,
        completed_at=view.completed_at,
    )


def _detail_response(detail: ApprovalDetail) -> ApprovalDetailResponse:
    return ApprovalDetailResponse(
        request=_request_response(detail.request),
        steps=[
            ApprovalStepResponse(
                id=step.id,
                step_no=step.step_no,
                status=step.status,
                approver_id=step.approver_id,
                acted_by=step.acted_by,
                acted_at=step.acted_at,
                comment=step.comment,
            )
            for step in detail.steps
        ],
        actions=[
            ApprovalActionResponse(
                id=action.id,
                actor_id=action.actor_id,
                action=action.action,
                reason=action.reason,
                created_at=action.created_at,
            )
            for action in detail.actions
        ],
    )


@router.get("/todo", response_model=PageResponse[ApprovalRequestResponse])
async def list_approval_todo(
    viewer: Annotated[Principal, TodoDep],
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query()] = None,
) -> PageResponse[ApprovalRequestResponse]:
    """待办：全部 PENDING 审批单（默认 20，上限 100）。"""

    tenant_id = _tenant_or_403(viewer)
    async with db_session(tenant_id=tenant_id) as session:
        try:
            rows, next_cursor = await list_todo(
                session,
                tenant_id=tenant_id,
                actor_id=viewer.user_id,
                limit=limit,
                cursor=cursor,
                can_view_termination=viewer.has_permission(
                    "school.approval.account_termination"
                ),
            )
        except ApprovalError as exc:
            raise _http_error(exc) from exc
    return PageResponse(
        items=[_request_response(row) for row in rows],
        next_cursor=next_cursor,
    )


@router.get("/done", response_model=PageResponse[ApprovalRequestResponse])
async def list_approval_done(
    viewer: Annotated[Principal, TodoDep],
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query()] = None,
) -> PageResponse[ApprovalRequestResponse]:
    """已办：与当前用户有过动作往来的审批单。"""

    tenant_id = _tenant_or_403(viewer)
    async with db_session(tenant_id=tenant_id) as session:
        try:
            rows, next_cursor = await list_done(
                session,
                tenant_id=tenant_id,
                actor_id=viewer.user_id,
                limit=limit,
                cursor=cursor,
                can_view_termination=viewer.has_permission(
                    "school.approval.account_termination"
                ),
            )
        except ApprovalError as exc:
            raise _http_error(exc) from exc
    return PageResponse(
        items=[_request_response(row) for row in rows],
        next_cursor=next_cursor,
    )


@router.get("/{approval_request_id}", response_model=ApprovalDetailResponse)
async def get_approval_detail(
    approval_request_id: UUID,
    viewer: Annotated[Principal, TodoDep],
    request: Request,
) -> ApprovalDetailResponse:
    """审批单详情（跨租/不存在一律 404）。"""

    tenant_id = _tenant_or_403(viewer)
    async with db_session(tenant_id=tenant_id) as session:
        detail = await get_request_detail(
            session,
            tenant_id=tenant_id,
            request_id=approval_request_id,
            viewer_id=viewer.user_id,
            can_view_termination=viewer.has_permission(
                "school.approval.account_termination"
            ),
        )
    if detail is None:
        await record_leave_approval_denied(
            tenant_id=tenant_id,
            actor_id=viewer.user_id,
            request_id=getattr(request.state, "request_id", None),
            code="APPROVAL_NOT_FOUND",
            approval_request_id=approval_request_id,
            action="view",
            audit_action="school.approval.denied",
        )
        raise HTTPException(
            status_code=404,
            detail={"code": "APPROVAL_NOT_FOUND", "message": "审批单不存在"},
        )
    return _detail_response(detail)


async def _decide_approval(
    *,
    approval_request_id: UUID,
    approver: Principal,
    request: Request,
    action: str,
    payload: KbApprovalDecidePayload | None,
    idempotency_key: str | None,
) -> ApprovalRequestResponse:
    """按审批类型分发（固定顺序：租户→单存在→类型支持→类型权限→业务状态）。"""

    tenant_id = _tenant_or_403(approver)
    request_id = getattr(request.state, "request_id", None)
    async with db_session(tenant_id=tenant_id) as session:
        type_code = await get_request_type_code(
            session, tenant_id=tenant_id, request_id=approval_request_id
        )
    if type_code is None:
        await record_leave_approval_denied(
            tenant_id=tenant_id,
            actor_id=approver.user_id,
            request_id=request_id,
            code="APPROVAL_NOT_FOUND",
            approval_request_id=approval_request_id,
            action=action,
            audit_action="school.approval.denied",
        )
        raise HTTPException(
            status_code=404,
            detail={"code": "APPROVAL_NOT_FOUND", "message": "审批单不存在"},
        )
    if type_code not in (
        APPROVAL_TYPE_KB_DOCUMENT,
        APPROVAL_TYPE_LEAVE,
        APPROVAL_TYPE_ACCOUNT_TERMINATION,
    ):
        await record_leave_approval_denied(
            tenant_id=tenant_id,
            actor_id=approver.user_id,
            request_id=request_id,
            code="APPROVAL_TYPE_UNSUPPORTED",
            approval_request_id=approval_request_id,
            action=action,
            audit_action="school.approval.denied",
        )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "APPROVAL_TYPE_UNSUPPORTED",
                "message": "该审批单类型暂不支持在审批中心决定",
            },
        )
    reason = payload.reason if payload is not None else None
    if type_code == APPROVAL_TYPE_KB_DOCUMENT:
        await ensure_permission(approver, "school.kb.approval", request, realm="tenant")
        try:
            outcome = await decide_version_approval(
                tenant_id=tenant_id,
                approval_request_id=approval_request_id,
                actor_id=approver.user_id,
                action=action,
                reason=reason,
                request_id=request_id,
            )
        except KbError as exc:
            raise _http_error(exc) from exc
        return _outcome_request(outcome)
    if type_code == APPROVAL_TYPE_ACCOUNT_TERMINATION:
        await ensure_permission(
            approver, "school.approval.account_termination", request, realm="tenant"
        )
        try:
            view = await decide_termination_approval(
                tenant_id=tenant_id,
                approval_request_id=approval_request_id,
                actor_id=approver.user_id,
                action=action,
                reason=reason,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
        except TerminationError as exc:
            raise _http_error(exc) from exc
        return _request_response(view)
    await ensure_permission(approver, "school.approval.leave", request, realm="tenant")
    try:
        view = await decide_leave_approval(
            tenant_id=tenant_id,
            approval_request_id=approval_request_id,
            actor_id=approver.user_id,
            action=action,
            reason=reason,
            request_id=request_id,
            idempotency_key=idempotency_key,
        )
    except LeaveError as exc:
        raise _http_error(exc) from exc
    return _request_response(view)


@router.post("/{approval_request_id}/approve", response_model=ApprovalRequestResponse)
async def approve_approval(
    approval_request_id: UUID,
    approver: Annotated[Principal, ApprovalActorDep],
    request: Request,
    payload: KbApprovalDecidePayload | None = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> ApprovalRequestResponse:
    """通过审批单（按类型分发；KB 自批恒 403；LEAVE 仅指定审批人可动作）。"""

    return await _decide_approval(
        approval_request_id=approval_request_id,
        approver=approver,
        request=request,
        action="approve",
        payload=payload,
        idempotency_key=idempotency_key,
    )


@router.post("/{approval_request_id}/reject", response_model=ApprovalRequestResponse)
async def reject_approval(
    approval_request_id: UUID,
    approver: Annotated[Principal, ApprovalActorDep],
    request: Request,
    payload: KbApprovalDecidePayload | None = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> ApprovalRequestResponse:
    """驳回审批单（按类型分发；KB/LEAVE 驳回理由均必填）。"""

    return await _decide_approval(
        approval_request_id=approval_request_id,
        approver=approver,
        request=request,
        action="reject",
        payload=payload,
        idempotency_key=idempotency_key,
    )


@router.post("/{approval_request_id}/cancel", response_model=ApprovalRequestResponse)
async def cancel_kb_approval(
    approval_request_id: UUID,
    submitter: Annotated[Principal, UploaderDep],
    request: Request,
) -> ApprovalRequestResponse:
    """提交人撤销自己的 PENDING KB 审批单（LEAVE 走 C 端撤回，返回 409）。"""

    tenant_id = _tenant_or_403(submitter)
    request_id = getattr(request.state, "request_id", None)
    async with db_session(tenant_id=tenant_id) as session:
        type_code = await get_request_type_code(
            session, tenant_id=tenant_id, request_id=approval_request_id
        )
    if type_code is None:
        await record_leave_approval_denied(
            tenant_id=tenant_id,
            actor_id=submitter.user_id,
            request_id=request_id,
            code="APPROVAL_NOT_FOUND",
            approval_request_id=approval_request_id,
            action="cancel",
            audit_action="school.approval.denied",
        )
        raise HTTPException(
            status_code=404,
            detail={"code": "APPROVAL_NOT_FOUND", "message": "审批单不存在"},
        )
    if type_code != APPROVAL_TYPE_KB_DOCUMENT:
        await record_leave_approval_denied(
            tenant_id=tenant_id,
            actor_id=submitter.user_id,
            request_id=request_id,
            code="APPROVAL_TYPE_UNSUPPORTED",
            approval_request_id=approval_request_id,
            action="cancel",
            audit_action=(
                "school.leave.approval.denied"
                if type_code == APPROVAL_TYPE_LEAVE
                else "school.approval.denied"
            ),
        )
        raise HTTPException(
            status_code=409,
            detail={
                "code": "APPROVAL_TYPE_UNSUPPORTED",
                "message": "该审批单类型不支持在审批中心撤销（请假请走 C 端撤回）",
            },
        )
    try:
        view = await cancel_version_approval(
            tenant_id=tenant_id,
            approval_request_id=approval_request_id,
            actor_id=submitter.user_id,
            request_id=getattr(request.state, "request_id", None),
        )
    except KbError as exc:
        raise _http_error(exc) from exc
    return _request_response(view)


def _outcome_request(outcome: ApprovalOutcome) -> ApprovalRequestResponse:
    return _request_response(outcome.request)
