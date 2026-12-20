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

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from app.auth.principal import Principal, require_permission
from app.termination.service import (
    AccountTerminationView,
    TerminationError,
    freeze_termination,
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
