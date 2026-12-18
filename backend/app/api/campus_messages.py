"""C 端消息中心接口（M5 MSG-01/03/04；design §3.10）。

- `GET /campus/messages`：仅返回本人收到的站内信（带 `channel`：TENANT/PLATFORM）；
  C 端已读/举报/拉黑二期，不提供 C 端 read 接口；
- `POST /campus/messages`：C 端 1:1 文本消息（学生↔教师；禁止学生互发、禁止自发；
  必填 `Idempotency-Key`；固定 TENANT 通道，不能指定 channel/tenant_id）。

权限：`campus.message.view` / `campus.message.send`（realm=tenant）。
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from app.api.message_schemas import (
    MessageListResponse,
    MessageResponse,
    SendMessageRequest,
    http_error,
    message_response,
)
from app.auth.principal import Principal, require_permission
from app.messaging.service import (
    MessageError,
    list_campus_messages,
    record_message_denied,
    send_tenant_message,
)

router = APIRouter(prefix="/campus/messages", tags=["campus-messages"])

_ViewDep = require_permission("campus.message.view", realm="tenant")
_SendDep = require_permission("campus.message.send", realm="tenant")


def _tenant_or_403(principal: Principal) -> UUID:
    if principal.realm != "tenant" or principal.tenant_id is None:
        raise HTTPException(status_code=403, detail="消息功能只在校方租户上下文内可用")
    return principal.tenant_id


@router.get("", response_model=MessageListResponse)
async def list_campus_messages_endpoint(
    principal: Annotated[Principal, _ViewDep],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    cursor: str | None = None,
) -> MessageListResponse:
    """C 端收到的站内信列表（只读，游标分页）。"""

    tenant_id = _tenant_or_403(principal)
    try:
        views, next_cursor = await list_campus_messages(
            tenant_id=tenant_id,
            user_id=principal.user_id,
            limit=limit,
            cursor=cursor,
        )
    except MessageError as exc:
        raise http_error(exc) from exc
    return MessageListResponse(
        messages=[message_response(view) for view in views],
        next_cursor=next_cursor,
    )


@router.post("", response_model=MessageResponse, status_code=201)
async def send_campus_message(
    payload: SendMessageRequest,
    principal: Annotated[Principal, _SendDep],
    request: Request,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> MessageResponse:
    """C 端 1:1 发送消息（学生↔教师；201 新建 / 200 幂等重放）。"""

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
            origin="campus",
            request_id=request_id,
        )
    except MessageError as exc:
        if exc.http_status in (403, 404, 409):
            await record_message_denied(
                tenant_id=tenant_id,
                actor_id=principal.user_id,
                actor_realm="tenant",
                action="campus.message.send.denied",
                code=exc.code,
                thread_id=payload.thread_id,
                request_id=request_id,
            )
        raise http_error(exc) from exc
    response.status_code = 200 if replayed else 201
    return message_response(view, replayed=replayed)