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
    ApprovalCcCandidateView,
    ApprovalCcRecipientView,
    ApprovalDetail,
    ApprovalError,
    ApprovalRequestView,
    ApprovalTypeConfigView,
    get_request_detail,
    get_request_type_code,
    list_approval_type_configs,
    list_cc,
    list_cc_candidates,
    list_done,
    list_todo,
    record_approval_admin_denied,
    replace_cc_recipients,
    update_approval_type_config,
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
approval_types_router = APIRouter(
    prefix="/school/approval-types", tags=["school-approval-types"]
)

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


_CC_EDITOR_PERMISSION_CODES: tuple[str, ...] = (
    "school.approval.todo",
    "school.kb.approval",
    "school.approval.leave",
    "school.approval.account_termination",
    "school.kb.upload",
    "campus.leave.create",
)


async def _approval_cc_editor(
    request: Request, principal: CurrentPrincipal
) -> Principal:
    """抄送设置入口：租户上下文即可进入，具体“提交人或该类型审批人”由服务层按单判定。"""

    if principal.realm != "tenant" or principal.tenant_id is None:
        await ensure_permission(principal, "school.approval.todo", request, realm="tenant")
    return principal


_approval_cc_editor.__rbac_permissions__ = _CC_EDITOR_PERMISSION_CODES  # type: ignore[attr-defined]
_approval_cc_editor.__rbac_realm__ = "tenant"  # type: ignore[attr-defined]
ApprovalCcEditorDep = Depends(_approval_cc_editor)


async def _approval_config_editor(
    request: Request, principal: CurrentPrincipal
) -> Principal:
    """超时配置修改入口：缺权限时写 `school.approval.type.denied` 后 403。"""

    if principal.realm != "tenant" or principal.tenant_id is None:
        await ensure_permission(principal, "school.approval.config", request, realm="tenant")
        raise HTTPException(status_code=403, detail="审批配置只在校方租户上下文内可用")
    tenant_id = principal.tenant_id
    if not principal.has_permission("school.approval.config"):
        await record_approval_admin_denied(
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            request_id=getattr(request.state, "request_id", None),
            code="AUTH_PERMISSION_DENIED",
            action="update_config",
            resource_type="approval_type",
            resource_id=request.path_params.get("code", "approval_type"),
            audit_action="school.approval.type.denied",
        )
        raise HTTPException(
            status_code=403, detail="缺少权限：school.approval.config"
        )
    return principal


_approval_config_editor.__rbac_permissions__ = ("school.approval.config",)  # type: ignore[attr-defined]
_approval_config_editor.__rbac_realm__ = "tenant"  # type: ignore[attr-defined]
ApprovalConfigEditorDep = Depends(_approval_config_editor)


async def _approval_config_reader(
    request: Request, principal: CurrentPrincipal
) -> Principal:
    """超时配置查看入口：缺权限时写 `school.approval.type.denied` 后 403。"""

    if principal.realm != "tenant" or principal.tenant_id is None:
        await ensure_permission(principal, "school.approval.config", request, realm="tenant")
        raise HTTPException(status_code=403, detail="审批配置只在校方租户上下文内可用")
    tenant_id = principal.tenant_id
    if not principal.has_permission("school.approval.config"):
        await record_approval_admin_denied(
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            request_id=getattr(request.state, "request_id", None),
            code="AUTH_PERMISSION_DENIED",
            action="view_config",
            resource_type="approval_type",
            resource_id="approval_type",
            audit_action="school.approval.type.denied",
        )
        raise HTTPException(
            status_code=403, detail="缺少权限：school.approval.config"
        )
    return principal


_approval_config_reader.__rbac_permissions__ = ("school.approval.config",)  # type: ignore[attr-defined]
_approval_config_reader.__rbac_realm__ = "tenant"  # type: ignore[attr-defined]
ApprovalConfigReaderDep = Depends(_approval_config_reader)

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
    reminded_at: datetime | None = None
    escalated_at: datetime | None = None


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


class ApprovalCcRecipientResponse(BaseModel):
    """审批抄送人（只读可见，不授予审批权）。"""

    id: UUID
    user_id: UUID
    added_by: UUID
    created_at: datetime
    display_name: str | None = None


class ApprovalCcCandidateResponse(BaseModel):
    """抄送候选人（只下发 id + 显示名，不下发登录名/学号/工号/邮箱）。"""

    id: UUID
    display_name: str | None = None


class ApprovalCcCandidateListResponse(BaseModel):
    """抄送候选清单（最多返回 limit 条，has_more 提示继续输入姓名缩小范围）。"""

    items: list[ApprovalCcCandidateResponse]
    has_more: bool = False


class ApprovalDetailResponse(BaseModel):
    """审批单详情（单 + 步骤 + 动作 + 抄送人）。"""

    request: ApprovalRequestResponse
    steps: list[ApprovalStepResponse]
    actions: list[ApprovalActionResponse]
    cc_recipients: list[ApprovalCcRecipientResponse] = []
    can_edit_cc: bool = False


class ApprovalCcReplacePayload(BaseModel):
    """整体替换抄送人列表（user_ids 必填，去重后最多 20 人，由服务层校验）。"""

    user_ids: list[UUID]


class ApprovalCcResponse(BaseModel):
    """审批单抄送人列表响应。"""

    request_id: UUID
    recipients: list[ApprovalCcRecipientResponse]


class ApprovalTypeConfigResponse(BaseModel):
    """审批类型超时配置（未落库类型由服务层按默认值合成展示）。"""

    code: str
    name: str
    enabled: bool
    remind_after_hours: int
    escalate_after_hours: int


class ApprovalTypeConfigUpdatePayload(BaseModel):
    """更新审批类型超时配置（理由 1–200 字与阈值边界由服务层校验并审计）。"""

    remind_after_hours: int
    escalate_after_hours: int
    reason: str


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


def _cc_response(recipient: ApprovalCcRecipientView) -> ApprovalCcRecipientResponse:
    return ApprovalCcRecipientResponse(
        id=recipient.id,
        user_id=recipient.user_id,
        added_by=recipient.added_by,
        created_at=recipient.created_at,
        display_name=recipient.display_name,
    )


def _cc_candidate_response(
    candidate: ApprovalCcCandidateView,
) -> ApprovalCcCandidateResponse:
    return ApprovalCcCandidateResponse(
        id=candidate.id,
        display_name=candidate.display_name,
    )


def _config_response(config: ApprovalTypeConfigView) -> ApprovalTypeConfigResponse:
    return ApprovalTypeConfigResponse(
        code=config.code,
        name=config.name,
        enabled=config.enabled,
        remind_after_hours=config.remind_after_hours,
        escalate_after_hours=config.escalate_after_hours,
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
                reminded_at=step.reminded_at,
                escalated_at=step.escalated_at,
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
        cc_recipients=[_cc_response(recipient) for recipient in detail.cc_recipients],
        can_edit_cc=detail.can_edit_cc,
    )


@router.get("/todo", response_model=PageResponse[ApprovalRequestResponse])
async def list_approval_todo(
    viewer: Annotated[Principal, TodoDep],
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query()] = None,
    type_code: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
) -> PageResponse[ApprovalRequestResponse]:
    """待办：全部 PENDING 审批单（默认 20，上限 100），可选按类型过滤。"""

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
                type_code=type_code,
                status=status,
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
    type_code: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
) -> PageResponse[ApprovalRequestResponse]:
    """已办：与当前用户有过动作往来的审批单，可选按类型/终态过滤。"""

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
                type_code=type_code,
                status=status,
            )
        except ApprovalError as exc:
            raise _http_error(exc) from exc
    return PageResponse(
        items=[_request_response(row) for row in rows],
        next_cursor=next_cursor,
    )


@router.get("/cc", response_model=PageResponse[ApprovalRequestResponse])
async def list_approval_cc(
    viewer: Annotated[Principal, TodoDep],
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    cursor: Annotated[str | None, Query()] = None,
    type_code: Annotated[str | None, Query()] = None,
    status: Annotated[str | None, Query()] = None,
) -> PageResponse[ApprovalRequestResponse]:
    """抄送我的审批单，可选按类型/终态过滤。"""

    tenant_id = _tenant_or_403(viewer)
    async with db_session(tenant_id=tenant_id) as session:
        try:
            rows, next_cursor = await list_cc(
                session,
                tenant_id=tenant_id,
                actor_id=viewer.user_id,
                limit=limit,
                cursor=cursor,
                can_view_termination=viewer.has_permission(
                    "school.approval.account_termination"
                ),
                type_code=type_code,
                status=status,
            )
        except ApprovalError as exc:
            raise _http_error(exc) from exc
    return PageResponse(
        items=[_request_response(row) for row in rows],
        next_cursor=next_cursor,
    )


@router.get(
    "/{approval_request_id}/cc-candidates",
    response_model=ApprovalCcCandidateListResponse,
)
async def list_approval_cc_candidates(
    approval_request_id: UUID,
    viewer: Annotated[Principal, TodoDep],
    request: Request,
    q: Annotated[str | None, Query(max_length=50)] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> ApprovalCcCandidateListResponse:
    """抄送候选（仅可编辑抄送者；只下发 id + 显示名）。"""

    tenant_id = _tenant_or_403(viewer)
    try:
        async with db_session(tenant_id=tenant_id) as session:
            items, has_more = await list_cc_candidates(
                session,
                tenant_id=tenant_id,
                request_id=approval_request_id,
                actor_id=viewer.user_id,
                actor_permissions=viewer.permissions,
                q=q,
                limit=limit,
            )
    except ApprovalError as exc:
        await record_approval_admin_denied(
            tenant_id=tenant_id,
            actor_id=viewer.user_id,
            request_id=getattr(request.state, "request_id", None),
            code=exc.code,
            action="list_cc_candidates",
            resource_type="approval_request",
            resource_id=str(approval_request_id),
            audit_action="school.approval.cc.denied",
            metadata={"approval_request_id": str(approval_request_id)},
        )
        raise _http_error(exc) from exc
    return ApprovalCcCandidateListResponse(
        items=[_cc_candidate_response(item) for item in items],
        has_more=has_more,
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
            viewer_permissions=viewer.permissions,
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


@router.put("/{approval_request_id}/cc", response_model=ApprovalCcResponse)
async def put_approval_cc(
    approval_request_id: UUID,
    viewer: Annotated[Principal, ApprovalCcEditorDep],
    payload: ApprovalCcReplacePayload,
    request: Request,
) -> ApprovalCcResponse:
    """整体替换审批单抄送人（仅 PENDING；提交人或该类型审批人可改）。"""

    tenant_id = _tenant_or_403(viewer)
    actor_permissions = frozenset(
        code
        for code in (
            "school.kb.approval",
            "school.approval.leave",
            "school.approval.account_termination",
        )
        if viewer.has_permission(code)
    )
    try:
        async with db_session(tenant_id=tenant_id) as session:
            recipients = await replace_cc_recipients(
                session,
                tenant_id=tenant_id,
                request_id=approval_request_id,
                actor_id=viewer.user_id,
                user_ids=payload.user_ids,
                actor_permissions=actor_permissions,
            )
    except ApprovalError as exc:
        await record_approval_admin_denied(
            tenant_id=tenant_id,
            actor_id=viewer.user_id,
            request_id=getattr(request.state, "request_id", None),
            code=exc.code,
            action="update_cc",
            resource_type="approval_request",
            resource_id=str(approval_request_id),
            audit_action="school.approval.cc.denied",
            metadata={"approval_request_id": str(approval_request_id)},
        )
        raise _http_error(exc) from exc
    return ApprovalCcResponse(
        request_id=approval_request_id,
        recipients=[_cc_response(recipient) for recipient in recipients],
    )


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


@approval_types_router.get("", response_model=list[ApprovalTypeConfigResponse])
async def get_approval_type_configs(
    viewer: Annotated[Principal, ApprovalConfigReaderDep],
) -> list[ApprovalTypeConfigResponse]:
    """列出三类审批的超时催办/升级配置（不落库类型按默认值合成展示）。"""

    tenant_id = _tenant_or_403(viewer)
    async with db_session(tenant_id=tenant_id) as session:
        configs = await list_approval_type_configs(session, tenant_id=tenant_id)
    return [_config_response(config) for config in configs]


@approval_types_router.put("/{code}", response_model=ApprovalTypeConfigResponse)
async def put_approval_type_config(
    code: str,
    viewer: Annotated[Principal, ApprovalConfigEditorDep],
    payload: ApprovalTypeConfigUpdatePayload,
    request: Request,
) -> ApprovalTypeConfigResponse:
    """更新某类型审批的超时阈值（仅持 school.approval.config 者，理由必填并审计）。"""

    tenant_id = _tenant_or_403(viewer)
    try:
        async with db_session(tenant_id=tenant_id) as session:
            config = await update_approval_type_config(
                session,
                tenant_id=tenant_id,
                code=code,
                remind_after_hours=payload.remind_after_hours,
                escalate_after_hours=payload.escalate_after_hours,
                reason=payload.reason,
                actor_id=viewer.user_id,
            )
    except ApprovalError as exc:
        await record_approval_admin_denied(
            tenant_id=tenant_id,
            actor_id=viewer.user_id,
            request_id=getattr(request.state, "request_id", None),
            code=exc.code,
            action="update_config",
            resource_type="approval_type",
            resource_id=code,
            audit_action="school.approval.type.denied",
            metadata={"type_code": code},
        )
        raise _http_error(exc) from exc
    return _config_response(config)
