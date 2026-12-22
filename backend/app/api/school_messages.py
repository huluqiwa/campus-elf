"""B 端消息中心接口（M5 MSG-01/02/04；design §3.10）。

- `GET /school/messages`：inbox（本人收到）/ sent（本人发出，含邮件投递状态）；
- `POST /school/messages`：向同租户单个用户发送 1:1 纯文本消息（必填
  `Idempotency-Key`，同键同载荷重放，同键异载荷 409）；
- `POST /school/messages/{message_id}/read`：收件人标记已读（幂等 + 审计）；
- `POST /school/messages/{message_id}/deliveries/{delivery_id}/resend`：
  发送者重发 DEAD 邮件（状态机 DEAD→PENDING + 新 outbox 事件 + 审计）。

权限：`school.message.view` / `school.message.send` / `school.message.read`（realm=tenant）。
租户边界：租户来自令牌，不信任请求体；跨租收件人 404 + 拒绝审计；通道固定 TENANT。
"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app.api.message_schemas import (
    DeliveryResponse,
    MessageListResponse,
    MessageRecipientCandidateListResponse,
    MessageRecipientCandidateResponse,
    MessageResponse,
    SendMessageRequest,
    delivery_response,
    http_error,
    message_response,
)
from app.auth.principal import Principal, require_permission
from app.messaging.service import (
    MessageError,
    list_message_recipient_candidates,
    list_school_messages,
    mark_message_read,
    record_message_denied,
    resend_message_delivery,
    send_tenant_message,
)

router = APIRouter(prefix="/school/messages", tags=["school-messages"])

_ViewDep = require_permission("school.message.view", realm="tenant")
_SendDep = require_permission("school.message.send", realm="tenant")
_ReadDep = require_permission("school.message.read", realm="tenant")


def _tenant_or_403(principal: Principal) -> UUID:
    if principal.realm != "tenant" or principal.tenant_id is None:
        raise HTTPException(status_code=403, detail="消息功能只在校方租户上下文内可用")
    return principal.tenant_id


async def _audited_http_error(
    error: MessageError,
    *,
    tenant_id: UUID,
    actor_id: UUID,
    action: str,
    message_id: UUID | None = None,
    thread_id: UUID | None = None,
    request_id: str | None = None,
) -> HTTPException:
    if error.http_status in (403, 404, 409):
        await record_message_denied(
            tenant_id=tenant_id,
            actor_id=actor_id,
            actor_realm="tenant",
            action=action,
            code=error.code,
            message_id=message_id,
            thread_id=thread_id,
            request_id=request_id,
        )
    return http_error(error)


@router.get("", response_model=MessageListResponse)
async def list_school_messages_endpoint(
    principal: Annotated[Principal, _ViewDep],
    box: Literal["inbox", "sent"] = "inbox",
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> MessageListResponse:
    """B 端消息列表：收件箱/发件箱（keyset 游标）。"""

    tenant_id = _tenant_or_403(principal)
    try:
        views, next_cursor = await list_school_messages(
            tenant_id=tenant_id,
            user_id=principal.user_id,
            box=box,
            limit=limit,
            cursor=cursor,
        )
    except MessageError as exc:
        raise http_error(exc) from exc
    return MessageListResponse(
        messages=[message_response(view) for view in views],
        next_cursor=next_cursor,
    )


@router.get("/recipient-candidates", response_model=MessageRecipientCandidateListResponse)
async def list_message_recipient_candidates_endpoint(
    principal: Annotated[Principal, _SendDep],
    q: str | None = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> MessageRecipientCandidateListResponse:
    """发消息收件人远程搜索（仅同租 active 非本人，只返回 id + 显示名）。"""

    tenant_id = _tenant_or_403(principal)
    try:
        items, has_more = await list_message_recipient_candidates(
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            q=q,
            limit=limit,
        )
    except MessageError as exc:
        raise http_error(exc) from exc
    return MessageRecipientCandidateListResponse(
        items=[
            MessageRecipientCandidateResponse(id=item.id, display_name=item.display_name)
            for item in items
        ],
        has_more=has_more,
    )


@router.post("", response_model=MessageResponse, status_code=201)
async def send_school_message(
    payload: SendMessageRequest,
    principal: Annotated[Principal, _SendDep],
    request: Request,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MessageResponse:
    """发送同租户消息（201 新建 / 200 幂等重放）。"""

    tenant_id = _tenant_or_403(principal)
    request_id = getattr(request.state, "request_id", None)
    try:
        view, replayed = await send_tenant_message(
            tenant_id=tenant_id,
            sender_id=principal.user_id,
            receiver_id=payload.receiver_id,
            content=payload.content,
            subject=payload.subject,
            thread_id=payload.thread_id,
            idempotency_key=idempotency_key,
            origin="school",
            request_id=request_id,
        )
    except MessageError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            action="school.message.send.denied",
            thread_id=payload.thread_id,
            request_id=request_id,
        ) from exc
    response.status_code = 200 if replayed else 201
    return message_response(view, replayed=replayed)


@router.post("/{message_id}/read", response_model=MessageResponse)
async def read_school_message(
    message_id: UUID,
    principal: Annotated[Principal, _ReadDep],
    request: Request,
) -> MessageResponse:
    """收件人标记已读（重复调用幂等，首次写审计）。"""

    tenant_id = _tenant_or_403(principal)
    request_id = getattr(request.state, "request_id", None)
    try:
        view, changed = await mark_message_read(
            tenant_id=tenant_id,
            user_id=principal.user_id,
            message_id=message_id,
            request_id=request_id,
        )
    except MessageError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            action="school.message.read.denied",
            message_id=message_id,
            request_id=request_id,
        ) from exc
    return message_response(view, replayed=not changed)


class ResendResponse(BaseModel):
    """重发结果：返回重置后的投递记录。"""

    delivery: DeliveryResponse


@router.post("/{message_id}/deliveries/{delivery_id}/resend", response_model=ResendResponse)
async def resend_school_message_delivery(
    message_id: UUID,
    delivery_id: UUID,
    principal: Annotated[Principal, _SendDep],
    request: Request,
) -> ResendResponse:
    """发送者重发死信邮件（仅 DEAD→PENDING，追加新 outbox 事件）。"""

    tenant_id = _tenant_or_403(principal)
    request_id = getattr(request.state, "request_id", None)
    try:
        delivery = await resend_message_delivery(
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            message_id=message_id,
            delivery_id=delivery_id,
            request_id=request_id,
        )
    except MessageError as exc:
        raise await _audited_http_error(
            exc,
            tenant_id=tenant_id,
            actor_id=principal.user_id,
            action="school.message.resend.denied",
            message_id=message_id,
            request_id=request_id,
        ) from exc
    return ResendResponse(delivery=delivery_response(delivery))