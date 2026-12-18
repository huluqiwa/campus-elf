"""平台侧消息接口（M5 MSG-03；design §3.10）。

- `POST /platform/messages`：平台账号向指定租户用户发送 PLATFORM 通道消息
  （固定 PLATFORM 通道，独立平台权限与平台会话校验目标租户）；
- `GET /platform/messages?tenant_id=...`：查看当前平台账号在指定租户发出的
  PLATFORM 消息（含邮件投递状态）；
- `POST /platform/messages/{message_id}/deliveries/{delivery_id}/resend`：
  平台发送者重发死信邮件。

权限：`platform.message.send` / `platform.message.view`（realm=platform）。
平台通道只落在目标租户内，校方只能看到 `channel=PLATFORM` 且不能回复/转发到其他租户。
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel

from app.api.message_schemas import (
    DeliveryResponse,
    MessageListResponse,
    MessageResponse,
    PlatformSendMessageRequest,
    delivery_response,
    http_error,
    message_response,
)
from app.auth.principal import Principal, require_permission
from app.messaging.service import (
    MessageError,
    list_platform_messages,
    record_platform_message_denied,
    resend_platform_message_delivery,
    send_platform_message,
)

router = APIRouter(prefix="/platform/messages", tags=["platform-messages"])

_ViewDep = require_permission("platform.message.view", realm="platform")
_SendDep = require_permission("platform.message.send", realm="platform")


async def _audited_http_error(
    error: MessageError,
    *,
    platform_user_id: UUID,
    tenant_id: UUID | None,
    action: str,
    message_id: UUID | None = None,
    thread_id: UUID | None = None,
    request_id: str | None = None,
) -> HTTPException:
    if error.http_status in (403, 404, 409):
        await record_platform_message_denied(
            tenant_id=tenant_id,
            platform_user_id=platform_user_id,
            action=action,
            code=error.code,
            message_id=message_id,
            thread_id=thread_id,
            request_id=request_id,
        )
    return http_error(error)


@router.post("", response_model=MessageResponse, status_code=201)
async def send_platform_message_endpoint(
    payload: PlatformSendMessageRequest,
    principal: Annotated[Principal, _SendDep],
    request: Request,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MessageResponse:
    """平台向目标租户用户发送消息（201 新建 / 200 幂等重放）。"""

    request_id = getattr(request.state, "request_id", None)
    try:
        view, replayed = await send_platform_message(
            tenant_id=payload.tenant_id,
            platform_user_id=principal.user_id,
            receiver_id=payload.receiver_id,
            content=payload.content,
            subject=payload.subject,
            thread_id=payload.thread_id,
            idempotency_key=idempotency_key,
            request_id=request_id,
        )
    except MessageError as exc:
        raise await _audited_http_error(
            exc,
            platform_user_id=principal.user_id,
            tenant_id=payload.tenant_id,
            action="platform.message.send.denied",
            thread_id=payload.thread_id,
            request_id=request_id,
        ) from exc
    response.status_code = 200 if replayed else 201
    return message_response(view, replayed=replayed)


@router.get("", response_model=MessageListResponse)
async def list_platform_messages_endpoint(
    principal: Annotated[Principal, _ViewDep],
    tenant_id: Annotated[UUID, Query()],
    request: Request,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> MessageListResponse:
    """指定租户内由当前平台账号发出的 PLATFORM 消息列表。"""

    request_id = getattr(request.state, "request_id", None)
    try:
        views, next_cursor = await list_platform_messages(
            tenant_id=tenant_id,
            platform_user_id=principal.user_id,
            limit=limit,
            cursor=cursor,
        )
    except MessageError as exc:
        raise await _audited_http_error(
            exc,
            platform_user_id=principal.user_id,
            tenant_id=tenant_id,
            action="platform.message.list.denied",
            request_id=request_id,
        ) from exc
    return MessageListResponse(
        messages=[message_response(view) for view in views],
        next_cursor=next_cursor,
    )


class PlatformResendResponse(BaseModel):
    delivery: DeliveryResponse


@router.post(
    "/{message_id}/deliveries/{delivery_id}/resend", response_model=PlatformResendResponse
)
async def resend_platform_message_delivery_endpoint(
    message_id: UUID,
    delivery_id: UUID,
    principal: Annotated[Principal, _SendDep],
    request: Request,
    tenant_id: Annotated[UUID, Query()],
) -> PlatformResendResponse:
    """平台发送者重发死信邮件（仅 DEAD→PENDING）。"""

    request_id = getattr(request.state, "request_id", None)
    try:
        delivery = await resend_platform_message_delivery(
            tenant_id=tenant_id,
            platform_user_id=principal.user_id,
            message_id=message_id,
            delivery_id=delivery_id,
            request_id=request_id,
        )
    except MessageError as exc:
        raise await _audited_http_error(
            exc,
            platform_user_id=principal.user_id,
            tenant_id=tenant_id,
            action="platform.message.resend.denied",
            message_id=message_id,
            request_id=request_id,
        ) from exc
    return PlatformResendResponse(delivery=delivery_response(delivery))