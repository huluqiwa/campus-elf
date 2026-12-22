"""平台侧唯一超管账号删除/撤权复核接口（M5-DEL-SAAS / TD-564）。

- `GET /platform/tenants/{tenant_id}/account-terminations`：指定学校申请队列；
- `GET /platform/tenants/{tenant_id}/account-terminations/{termination_id}`：详情；
- `POST /platform/tenants/{tenant_id}/account-terminations/{termination_id}/review`：
  平台超管通过/驳回（必填 `Idempotency-Key` 与理由 1–500 字）。

权限：仅 `platform.account_termination.review`（realm=platform，默认只给 SaaS 超管）。
所有拒绝/冲突统一写平台拒绝审计（best-effort，不改变业务错误）。
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from app.auth.principal import Principal, require_permission
from app.termination.saas_review import (
    PlatformTerminationDetailView,
    PlatformTerminationListItemView,
    PlatformTerminationReviewView,
    get_platform_termination_detail,
    list_platform_terminations,
    record_platform_review_denied,
    review_platform_termination,
)
from app.termination.service import TerminationError

router = APIRouter(
    prefix="/platform/tenants/{tenant_id}/account-terminations",
    tags=["platform-account-terminations"],
)

_ReviewDep = require_permission("platform.account_termination.review", realm="platform")


class PlatformTerminationEventResponse(BaseModel):
    event_type: str
    created_at: datetime
    actor_display_name: str | None
    reason: str | None


class PlatformTerminationListItemResponse(BaseModel):
    id: UUID
    status: str
    initiator_type: str
    subject_user_id: UUID
    subject_display_name: str | None
    subject_user_type: str | None
    requested_by: UUID
    requested_by_display_name: str | None
    reason: str | None
    retention_end_at: datetime | None
    created_at: datetime
    saas_review_decision: str | None
    saas_reviewed_at: datetime | None


class PlatformTerminationListQueryResponse(BaseModel):
    items: list[PlatformTerminationListItemResponse]
    next_cursor: str | None


class PlatformTerminationDetailResponse(PlatformTerminationListItemResponse):
    approval_request_id: UUID | None
    retention_start_at: datetime | None
    freeze_started_at: datetime | None
    freeze_reason: str | None
    appeal_submitted_at: datetime | None
    updated_at: datetime
    saas_reviewed_by: UUID | None
    saas_reviewer_account: str | None
    saas_review_reason: str | None
    events: list[PlatformTerminationEventResponse]


class PlatformTerminationReviewRequest(BaseModel):
    decision: str | None = None
    reason: str | None = None


class PlatformTerminationReviewResponse(BaseModel):
    id: UUID
    status: str
    decision: str
    replayed: bool
    saas_reviewed_at: datetime


def _http_error(error: TerminationError) -> HTTPException:
    detail: dict[str, object] = {"code": error.code, "message": error.message}
    if error.field is not None:
        detail["field"] = error.field
    return HTTPException(status_code=error.http_status, detail=detail)


def _audited_decision(value: str | None) -> str | None:
    """拒绝审计里的决定值：去首尾空白并截断，空串记 null。"""

    if value is None:
        return None
    cleaned = value.strip()
    return cleaned[:32] if cleaned else None


async def _audited_http_error(
    error: TerminationError,
    *,
    platform_user_id: UUID,
    tenant_id: UUID,
    action: str,
    decision: str | None = None,
    termination_id: UUID | None = None,
    request_id: str | None = None,
) -> HTTPException:
    if error.http_status in (403, 404, 409, 422):
        # 目标租户不存在时审计列写 NULL；租户存在（含跨租/参数/冲突）写目标 tenant_id。
        resolved_tenant_id = (
            None if error.code == "ACCOUNT_TERMINATION_TENANT_NOT_FOUND" else tenant_id
        )
        await record_platform_review_denied(
            platform_user_id=platform_user_id,
            code=error.code,
            action=action,
            target_tenant_id=tenant_id,
            tenant_id=resolved_tenant_id,
            decision=decision,
            termination_id=termination_id,
            request_id=request_id,
        )
    return _http_error(error)


def _list_item_response(
    view: PlatformTerminationListItemView,
) -> PlatformTerminationListItemResponse:
    return PlatformTerminationListItemResponse(
        id=view.id,
        status=view.status,
        initiator_type=view.initiator_type,
        subject_user_id=view.subject_user_id,
        subject_display_name=view.subject_display_name,
        subject_user_type=view.subject_user_type,
        requested_by=view.requested_by,
        requested_by_display_name=view.requested_by_display_name,
        reason=view.reason,
        retention_end_at=view.retention_end_at,
        created_at=view.created_at,
        saas_review_decision=view.saas_review_decision,
        saas_reviewed_at=view.saas_reviewed_at,
    )


def _detail_response(
    view: PlatformTerminationDetailView,
) -> PlatformTerminationDetailResponse:
    return PlatformTerminationDetailResponse(
        id=view.id,
        status=view.status,
        initiator_type=view.initiator_type,
        subject_user_id=view.subject_user_id,
        subject_display_name=view.subject_display_name,
        subject_user_type=view.subject_user_type,
        requested_by=view.requested_by,
        requested_by_display_name=view.requested_by_display_name,
        reason=view.reason,
        retention_end_at=view.retention_end_at,
        created_at=view.created_at,
        saas_review_decision=view.saas_review_decision,
        saas_reviewed_at=view.saas_reviewed_at,
        approval_request_id=view.approval_request_id,
        retention_start_at=view.retention_start_at,
        freeze_started_at=view.freeze_started_at,
        freeze_reason=view.freeze_reason,
        appeal_submitted_at=view.appeal_submitted_at,
        updated_at=view.updated_at,
        saas_reviewed_by=view.saas_reviewed_by,
        saas_reviewer_account=view.saas_reviewer_account,
        saas_review_reason=view.saas_review_reason,
        events=[
            PlatformTerminationEventResponse(
                event_type=event.event_type,
                created_at=event.created_at,
                actor_display_name=event.actor_display_name,
                reason=event.reason,
            )
            for event in view.events
        ],
    )


def _review_response(view: PlatformTerminationReviewView) -> PlatformTerminationReviewResponse:
    return PlatformTerminationReviewResponse(
        id=view.id,
        status=view.status,
        decision=view.decision,
        replayed=view.replayed,
        saas_reviewed_at=view.saas_reviewed_at,
    )


@router.get("", response_model=PlatformTerminationListQueryResponse)
async def list_platform_account_terminations(
    tenant_id: UUID,
    principal: Annotated[Principal, _ReviewDep],
    request: Request,
    status: str | None = None,
    initiator_type: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
) -> PlatformTerminationListQueryResponse:
    """指定学校账号删除/撤权申请列表（平台超管复核队列）。"""

    request_id = getattr(request.state, "request_id", None)
    try:
        items, next_cursor = await list_platform_terminations(
            tenant_id=tenant_id,
            status=status,
            initiator_type=initiator_type,
            limit=limit,
            cursor=cursor,
        )
    except TerminationError as exc:
        raise await _audited_http_error(
            exc,
            platform_user_id=principal.user_id,
            tenant_id=tenant_id,
            action="list",
            request_id=request_id,
        ) from exc
    return PlatformTerminationListQueryResponse(
        items=[_list_item_response(item) for item in items],
        next_cursor=next_cursor,
    )


@router.get("/{termination_id}", response_model=PlatformTerminationDetailResponse)
async def get_platform_account_termination(
    tenant_id: UUID,
    termination_id: UUID,
    principal: Annotated[Principal, _ReviewDep],
    request: Request,
) -> PlatformTerminationDetailResponse:
    """指定学校单份账号删除/撤权申请详情。"""

    request_id = getattr(request.state, "request_id", None)
    try:
        view = await get_platform_termination_detail(
            tenant_id=tenant_id,
            termination_id=termination_id,
        )
    except TerminationError as exc:
        raise await _audited_http_error(
            exc,
            platform_user_id=principal.user_id,
            tenant_id=tenant_id,
            action="detail",
            termination_id=termination_id,
            request_id=request_id,
        ) from exc
    return _detail_response(view)


@router.post("/{termination_id}/review", response_model=PlatformTerminationReviewResponse)
async def review_platform_account_termination(
    tenant_id: UUID,
    termination_id: UUID,
    payload: PlatformTerminationReviewRequest,
    principal: Annotated[Principal, _ReviewDep],
    request: Request,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> PlatformTerminationReviewResponse:
    """平台超管通过/驳回唯一超管账号删除/撤权申请。"""

    request_id = getattr(request.state, "request_id", None)
    try:
        view = await review_platform_termination(
            tenant_id=tenant_id,
            termination_id=termination_id,
            platform_user_id=principal.user_id,
            decision=payload.decision or "",
            reason=payload.reason,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )
    except TerminationError as exc:
        raise await _audited_http_error(
            exc,
            platform_user_id=principal.user_id,
            tenant_id=tenant_id,
            action="review",
            decision=_audited_decision(payload.decision),
            termination_id=termination_id,
            request_id=request_id,
        ) from exc
    return _review_response(view)
