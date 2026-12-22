"""账号删除/撤权提交接口（M5 DEL-01/02/03 + APV-04）。

- `POST /campus/account-termination`：C 端本人自助删除申请（`campus.account_termination.request`）；
- `POST /school/account-terminations`：B 端管理员对本校用户发起撤权/删除申请
  （`school.account_termination.request`）。

两个端点都必须带 `Idempotency-Key`；成功固定 201（重放 `replayed=true` 同响应体），
错误统一 `detail={"code","message"}`（与审批中心/请假接口一致）。
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel

from app.auth.principal import (
    CurrentPrincipal,
    Principal,
    ensure_any_permission,
    require_permission,
)
from app.termination.service import (
    AccountTerminationView,
    TerminationDetailView,
    TerminationError,
    TerminationListItemView,
    TerminationSubjectCandidateView,
    freeze_termination,
    get_termination_detail,
    list_my_terminations,
    list_termination_subject_candidates,
    list_terminations,
    review_appeal,
    submit_admin_termination,
    submit_self_appeal,
    submit_self_termination,
    unfreeze_termination,
)

campus_router = APIRouter(prefix="/campus", tags=["campus"])
school_router = APIRouter(prefix="/school", tags=["school"])

_SelfDep = require_permission("campus.account_termination.request", realm="tenant")
_AdminDep = require_permission("school.account_termination.request", realm="tenant")
_AppealDep = require_permission("campus.account_termination.appeal", realm="tenant")
_FreezeDep = require_permission("school.account_termination.freeze", realm="tenant")
_AppealReviewDep = require_permission("school.account_termination.appeal", realm="tenant")

_C_PROGRESS_PERMISSIONS = (
    "campus.account_termination.request",
    "campus.account_termination.appeal",
)
_SCHOOL_VIEW_PERMISSIONS = (
    "school.account_termination.request",
    "school.account_termination.freeze",
    "school.account_termination.appeal",
)


async def _campus_progress_reader(request: Request, principal: CurrentPrincipal) -> Principal:
    """C 端进度读取：本人自助申请或申诉任一权限即可。

    拒绝审计的 resource_id 拼接串须保持在 64 字符以内（audit_logs.resource_id 上限），
    故有任一权限的租户主体直接放行；拒绝路径只带单个代表权限写审计（沿用
    school_approvals._approval_actor 的既有做法）。
    """

    if principal.realm == "tenant" and any(
        principal.has_permission(code) for code in _C_PROGRESS_PERMISSIONS
    ):
        return principal
    await ensure_any_permission(
        principal, ("campus.account_termination.request",), request, realm="tenant"
    )
    return principal


_campus_progress_reader.__rbac_permissions__ = _C_PROGRESS_PERMISSIONS  # type: ignore[attr-defined]
_campus_progress_reader.__rbac_realm__ = "tenant"  # type: ignore[attr-defined]
_CampusProgressDep = Depends(_campus_progress_reader)


async def _school_termination_viewer(request: Request, principal: CurrentPrincipal) -> Principal:
    """B 端终止申请读接口：发起/冻结/申诉复核任一管理权限即可。

    同 `_campus_progress_reader`：任一权限直接放行，拒绝路径用单个代表权限写
    64 字符以内的审计 resource_id。
    """

    if principal.realm == "tenant" and any(
        principal.has_permission(code) for code in _SCHOOL_VIEW_PERMISSIONS
    ):
        return principal
    await ensure_any_permission(
        principal, ("school.account_termination.request",), request, realm="tenant"
    )
    return principal


_school_termination_viewer.__rbac_permissions__ = _SCHOOL_VIEW_PERMISSIONS  # type: ignore[attr-defined]
_school_termination_viewer.__rbac_realm__ = "tenant"  # type: ignore[attr-defined]
_SchoolViewDep = Depends(_school_termination_viewer)


class SelfTerminationSubmitRequest(BaseModel):
    """C 端自助删除申请载荷（理由可选，服务层再校验长度）。"""

    reason: str | None = None


class AdminTerminationSubmitRequest(BaseModel):
    """B 端撤权/删除申请载荷（目标必填；理由服务层强制必填 1–500）。"""

    subject_user_id: UUID
    reason: str | None = None


class SelfAppealRequest(BaseModel):
    """C 端本人申诉载荷（理由服务层强制必填 1–500）。"""

    reason: str | None = None


class FreezeRequest(BaseModel):
    """冻结保留期申请载荷（理由服务层强制必填 1–500）。"""

    reason: str | None = None


class UnfreezeRequest(BaseModel):
    """冻结复核恢复/延长载荷（理由必填；extend_days 0–30）。"""

    reason: str | None = None
    extend_days: int = 0


class AppealReviewRequest(BaseModel):
    """申诉复核载荷（decision=maintain|revoke；理由必填 1–500）。"""

    decision: str
    reason: str | None = None


class AccountTerminationResponse(BaseModel):
    """终止申请提交响应（D10）。"""

    id: UUID
    status: str
    initiator_type: str
    subject_user_id: UUID
    requested_by: UUID
    approval_request_id: UUID | None
    retention_start_at: datetime | None
    retention_end_at: datetime | None
    created_at: datetime
    replayed: bool


class MyTerminationEventResponse(BaseModel):
    event_type: str
    created_at: datetime


class MyTerminationResponse(BaseModel):
    """C 端本人进度项（最小字段，不含内部操作人与备注）。"""

    id: UUID
    status: str
    initiator_type: str
    retention_start_at: datetime | None
    retention_end_at: datetime | None
    freeze_started_at: datetime | None
    appeal_submitted_at: datetime | None
    created_at: datetime
    reject_reason: str | None
    events: list[MyTerminationEventResponse]


class MyTerminationListResponse(BaseModel):
    items: list[MyTerminationResponse]
    next_cursor: str | None = None


class TerminationListItemResponse(BaseModel):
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


class TerminationListResponse(BaseModel):
    items: list[TerminationListItemResponse]
    next_cursor: str | None = None


class TerminationEventResponse(BaseModel):
    event_type: str
    created_at: datetime
    actor_id: UUID | None
    actor_display_name: str | None
    reason: str | None


class TerminationDetailResponse(TerminationListItemResponse):
    reason: str | None
    approval_request_id: UUID | None
    retention_start_at: datetime | None
    freeze_started_at: datetime | None
    freeze_reason: str | None
    appeal_submitted_at: datetime | None
    updated_at: datetime
    events: list[TerminationEventResponse]
    proof_generated_at: datetime | None
    proof_backup_expiry_at: datetime | None


class TerminationSubjectCandidateResponse(BaseModel):
    id: UUID
    display_name: str | None
    user_type: str


class TerminationSubjectCandidateListResponse(BaseModel):
    items: list[TerminationSubjectCandidateResponse]
    has_more: bool


def _response(view: AccountTerminationView) -> AccountTerminationResponse:
    return AccountTerminationResponse(
        id=view.id,
        status=view.status,
        initiator_type=view.initiator_type,
        subject_user_id=view.subject_user_id,
        requested_by=view.requested_by,
        approval_request_id=view.approval_request_id,
        retention_start_at=view.retention_start_at,
        retention_end_at=view.retention_end_at,
        created_at=view.created_at,
        replayed=view.replayed,
    )


def _http_error(error: TerminationError) -> HTTPException:
    detail: dict[str, object] = {"code": error.code, "message": error.message}
    if error.field is not None:
        detail["field"] = error.field
    return HTTPException(status_code=error.http_status, detail=detail)


def _list_item_response(view: TerminationListItemView) -> TerminationListItemResponse:
    return TerminationListItemResponse(
        id=view.id,
        status=view.status,
        initiator_type=view.initiator_type,
        subject_user_id=view.subject_user_id,
        subject_display_name=view.subject_display_name,
        subject_user_type=view.subject_user_type,
        requested_by=view.requested_by,
        requested_by_display_name=view.requested_by_display_name,
        retention_end_at=view.retention_end_at,
        created_at=view.created_at,
    )


def _detail_response(view: TerminationDetailView) -> TerminationDetailResponse:
    return TerminationDetailResponse(
        id=view.id,
        status=view.status,
        initiator_type=view.initiator_type,
        subject_user_id=view.subject_user_id,
        subject_display_name=view.subject_display_name,
        subject_user_type=view.subject_user_type,
        requested_by=view.requested_by,
        requested_by_display_name=view.requested_by_display_name,
        retention_end_at=view.retention_end_at,
        created_at=view.created_at,
        reason=view.reason,
        approval_request_id=view.approval_request_id,
        retention_start_at=view.retention_start_at,
        freeze_started_at=view.freeze_started_at,
        freeze_reason=view.freeze_reason,
        appeal_submitted_at=view.appeal_submitted_at,
        updated_at=view.updated_at,
        events=[
            TerminationEventResponse(
                event_type=event.event_type,
                created_at=event.created_at,
                actor_id=event.actor_id,
                actor_display_name=event.actor_display_name,
                reason=event.reason,
            )
            for event in view.events
        ],
        proof_generated_at=view.proof_generated_at,
        proof_backup_expiry_at=view.proof_backup_expiry_at,
    )


def _candidate_response(
    view: TerminationSubjectCandidateView,
) -> TerminationSubjectCandidateResponse:
    return TerminationSubjectCandidateResponse(
        id=view.id, display_name=view.display_name, user_type=view.user_type
    )


@campus_router.get(
    "/account-termination/me", response_model=MyTerminationListResponse
)
async def list_my_account_termination(
    principal: Annotated[Principal, _CampusProgressDep],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
) -> MyTerminationListResponse:
    """C 端本人查看账号删除/撤权进度（只含自己作为被处理人的申请）。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        items, next_cursor = await list_my_terminations(
            tenant_id=tenant_id,
            subject_user_id=principal.user_id,
            limit=limit,
            cursor=cursor,
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return MyTerminationListResponse(
        items=[
            MyTerminationResponse(
                id=item.id,
                status=item.status,
                initiator_type=item.initiator_type,
                retention_start_at=item.retention_start_at,
                retention_end_at=item.retention_end_at,
                freeze_started_at=item.freeze_started_at,
                appeal_submitted_at=item.appeal_submitted_at,
                created_at=item.created_at,
                reject_reason=item.reject_reason,
                events=[
                    MyTerminationEventResponse(
                        event_type=event.event_type, created_at=event.created_at
                    )
                    for event in item.events
                ],
            )
            for item in items
        ],
        next_cursor=next_cursor,
    )


@school_router.get("/account-terminations", response_model=TerminationListResponse)
async def list_account_terminations(
    principal: Annotated[Principal, _SchoolViewDep],
    status: str | None = None,
    initiator_type: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    cursor: str | None = None,
) -> TerminationListResponse:
    """B 端账号删除/撤权申请列表（同租，支持状态/发起方式筛选与游标分页）。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        items, next_cursor = await list_terminations(
            tenant_id=tenant_id,
            status=status,
            initiator_type=initiator_type,
            limit=limit,
            cursor=cursor,
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return TerminationListResponse(
        items=[_list_item_response(item) for item in items],
        next_cursor=next_cursor,
    )


@school_router.get(
    "/account-terminations/subject-candidates",
    response_model=TerminationSubjectCandidateListResponse,
)
async def list_account_termination_subject_candidates(
    principal: Annotated[Principal, _AdminDep],
    q: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> TerminationSubjectCandidateListResponse:
    """管理员发起撤权/删除申请时的账号候选搜索（同租 active 非本人）。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        items, has_more = await list_termination_subject_candidates(
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            q=q,
            limit=limit,
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return TerminationSubjectCandidateListResponse(
        items=[_candidate_response(item) for item in items],
        has_more=has_more,
    )


@school_router.get(
    "/account-terminations/{termination_id}", response_model=TerminationDetailResponse
)
async def get_account_termination_detail(
    termination_id: UUID,
    principal: Annotated[Principal, _SchoolViewDep],
) -> TerminationDetailResponse:
    """B 端账号删除/撤权申请详情（同租；跨租/不存在统一 404）。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        view = await get_termination_detail(
            tenant_id=tenant_id,
            termination_id=termination_id,
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return _detail_response(view)


@campus_router.post("/account-termination", response_model=AccountTerminationResponse, status_code=201)
async def create_self_account_termination(
    payload: SelfTerminationSubmitRequest,
    principal: Annotated[Principal, _SelfDep],
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AccountTerminationResponse:
    """DEL-01：本人提交账号删除申请。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        view = await submit_self_termination(
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            reason=payload.reason,
            idempotency_key=idempotency_key,
            request_id=getattr(request.state, "request_id", None),
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return _response(view)


@school_router.post(
    "/account-terminations", response_model=AccountTerminationResponse, status_code=201
)
async def create_admin_account_termination(
    payload: AdminTerminationSubmitRequest,
    principal: Annotated[Principal, _AdminDep],
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AccountTerminationResponse:
    """DEL-02：管理员对同租其他账号发起撤权/删除申请。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        view = await submit_admin_termination(
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            subject_user_id=payload.subject_user_id,
            reason=payload.reason,
            idempotency_key=idempotency_key,
            request_id=getattr(request.state, "request_id", None),
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return _response(view)

@campus_router.post(
    "/account-termination/appeal", response_model=AccountTerminationResponse, status_code=200
)
async def create_self_account_termination_appeal(
    payload: SelfAppealRequest,
    principal: Annotated[Principal, _AppealDep],
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AccountTerminationResponse:
    """DEL-04：保留期只读账号本人提交申诉。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        view = await submit_self_appeal(
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            reason=payload.reason,
            idempotency_key=idempotency_key,
            request_id=getattr(request.state, "request_id", None),
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return _response(view)


@school_router.post(
    "/account-terminations/{termination_id}/freeze",
    response_model=AccountTerminationResponse,
    status_code=200,
)
async def freeze_account_termination(
    termination_id: UUID,
    payload: FreezeRequest,
    principal: Annotated[Principal, _FreezeDep],
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AccountTerminationResponse:
    """DEL-04：冻结保留期申请（暂停倒计时，转人工复核）。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        view = await freeze_termination(
            tenant_id=tenant_id,
            termination_id=termination_id,
            actor_id=principal.user_id,
            reason=payload.reason,
            idempotency_key=idempotency_key,
            request_id=getattr(request.state, "request_id", None),
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return _response(view)


@school_router.post(
    "/account-terminations/{termination_id}/unfreeze",
    response_model=AccountTerminationResponse,
    status_code=200,
)
async def unfreeze_account_termination(
    termination_id: UUID,
    payload: UnfreezeRequest,
    principal: Annotated[Principal, _FreezeDep],
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AccountTerminationResponse:
    """DEL-04：冻结复核恢复/延长（FROZEN → RETENTION_READONLY）。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        view = await unfreeze_termination(
            tenant_id=tenant_id,
            termination_id=termination_id,
            actor_id=principal.user_id,
            reason=payload.reason,
            extend_days=payload.extend_days,
            idempotency_key=idempotency_key,
            request_id=getattr(request.state, "request_id", None),
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return _response(view)


@school_router.post(
    "/account-terminations/{termination_id}/appeal-review",
    response_model=AccountTerminationResponse,
    status_code=200,
)
async def review_account_termination_appeal(
    termination_id: UUID,
    payload: AppealReviewRequest,
    principal: Annotated[Principal, _AppealReviewDep],
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> AccountTerminationResponse:
    """DEL-04：处理申诉（维持 → 恢复只读倒计时；撤销 → 恢复 active）。"""

    tenant_id = principal.tenant_id
    if tenant_id is None:
        raise HTTPException(status_code=403, detail="缺少租户上下文")
    try:
        view = await review_appeal(
            tenant_id=tenant_id,
            termination_id=termination_id,
            actor_id=principal.user_id,
            decision=payload.decision,
            reason=payload.reason,
            idempotency_key=idempotency_key,
            request_id=getattr(request.state, "request_id", None),
        )
    except TerminationError as exc:
        raise _http_error(exc) from exc
    return _response(view)
