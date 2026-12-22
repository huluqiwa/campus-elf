"""消息中心接口 Schema 与错误映射（M5 MSG-01/02/03/04）。"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict

from app.messaging.service import DeliveryView, MessageError, MessageView


class SendMessageRequest(BaseModel):
    """校方/校园发送消息载荷（服务端固定通道，禁止客户端传 channel/tenant_id）。"""

    model_config = ConfigDict(extra="forbid")

    receiver_id: UUID
    content: str
    subject: str | None = None
    thread_id: UUID | None = None


class PlatformSendMessageRequest(BaseModel):
    """平台向指定租户用户发送 PLATFORM 通道消息。"""

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    receiver_id: UUID
    content: str
    subject: str | None = None
    thread_id: UUID | None = None


class DeliveryResponse(BaseModel):
    id: UUID
    channel: str
    status: str
    attempts: int
    next_retry_at: datetime | None
    last_error: str | None
    sent_at: datetime | None


class MessageRecipientCandidateResponse(BaseModel):
    id: UUID
    display_name: str | None


class MessageRecipientCandidateListResponse(BaseModel):
    items: list[MessageRecipientCandidateResponse]
    has_more: bool


class MessageResponse(BaseModel):
    id: UUID
    thread_id: UUID
    channel: Literal["TENANT", "PLATFORM"]
    subject: str | None
    sender_id: UUID | None
    sender_platform_id: UUID | None
    sender_display_name: str | None
    receiver_id: UUID
    receiver_display_name: str | None
    content: str
    read_at: datetime | None
    template_code: str | None
    created_at: datetime
    delivery: DeliveryResponse | None = None
    replayed: bool = False


class MessageListResponse(BaseModel):
    messages: list[MessageResponse]
    next_cursor: str | None = None


def http_error(error: MessageError) -> HTTPException:
    detail: dict[str, object] = {"code": error.code, "message": error.message}
    if error.field is not None:
        detail["field"] = error.field
    return HTTPException(status_code=error.http_status, detail=detail)


def delivery_response(view: DeliveryView) -> DeliveryResponse:
    return DeliveryResponse(
        id=view.id,
        channel=view.channel,
        status=view.status,
        attempts=view.attempts,
        next_retry_at=view.next_retry_at,
        last_error=view.last_error,
        sent_at=view.sent_at,
    )


def message_response(view: MessageView, *, replayed: bool = False) -> MessageResponse:
    return MessageResponse(
        id=view.id,
        thread_id=view.thread_id,
        channel=view.channel,
        subject=view.subject,
        sender_id=view.sender_id,
        sender_platform_id=view.sender_platform_id,
        sender_display_name=view.sender_display_name,
        receiver_id=view.receiver_id,
        receiver_display_name=view.receiver_display_name,
        content=view.content,
        read_at=view.read_at,
        template_code=view.template_code,
        created_at=view.created_at,
        delivery=delivery_response(view.delivery) if view.delivery is not None else None,
        replayed=replayed,
    )