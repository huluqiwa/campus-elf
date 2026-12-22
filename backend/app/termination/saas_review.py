"""唯一超管账号删除/撤权：平台复核服务（TD-564 / M5-DEL-SAAS）。

口径见 `docs/design-briefs/M5-DEL-SAAS.md`：

- 平台接口按 `tenant_id` 访问（先校验租户存在，再入租户事务），不做跨租全表扫描；
- 只有平台 realm 的 `platform.account_termination.review` 权限可调用（路由层守卫）；
- 平台通过：申请 `PENDING_SAAS_REVIEW → RETENTION_READONLY`（5 天）、用户转只读、
  撤销活跃刷新令牌、事件 `saas_approved`（actor 为空）、PLATFORM 通道通知/邮件、
  平台审计；平台驳回：`REJECTED`，用户保持 active，事件 `saas_rejected`；
- 通过/驳回均必填理由 1–500 字与 `Idempotency-Key`；同键同载荷重放 200，同键异载荷 409；
- 平台复核人身份只写申请行的 `saas_reviewed_by` 与平台审计，租户侧事件不展示身份。
"""

import hashlib
import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.writer import append_audit
from app.auth import revocation
from app.core.metrics import record_audit_write_failure
from app.db.models.tenant import PlatformUser, Tenant
from app.db.models.termination import (
    INITIATORS,
    RETENTION_PERIOD,
    TERMINATION_PENDING_SAAS_REVIEW,
    TERMINATION_REJECTED,
    TERMINATION_RETENTION_READONLY,
    TERMINATION_STATUSES,
    AccountTerminationEvent,
    AccountTerminationRequest,
)
from app.db.repository import CursorError
from app.db.session import db_session
from app.messaging.service import MessageError, create_platform_message_in_session
from app.termination.service import (
    AUDIT_REASON_MAX_LENGTH,
    NOTIFY_SKIP_CODES,
    SUBJECT_APPROVED,
    SUBJECT_REJECTED,
    TEMPLATE_APPROVED,
    TEMPLATE_REJECTED,
    TerminationError,
    _approval_request_id_for,
    _beijing_date_text,
    _enter_retention_readonly_for_subject,
    _event_repo,
    _load_events_by_request,
    _load_user_profiles,
    _require_idempotency_key,
    _termination_repo,
    _user_repo,
    normalize_required_reason,
)

logger = logging.getLogger(__name__)

MAX_PLATFORM_TERMINATION_LIMIT = 50


@dataclass(frozen=True, slots=True)
class PlatformTerminationListItemView:
    """平台复核队列列表项（不含登录名/邮箱/删除证明对象键等敏感信息）。"""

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


@dataclass(frozen=True, slots=True)
class PlatformTerminationEventView:
    event_type: str
    created_at: datetime
    actor_display_name: str | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class PlatformTerminationDetailView:
    id: UUID
    status: str
    initiator_type: str
    subject_user_id: UUID
    subject_display_name: str | None
    subject_user_type: str | None
    requested_by: UUID
    requested_by_display_name: str | None
    reason: str | None
    approval_request_id: UUID | None
    retention_start_at: datetime | None
    retention_end_at: datetime | None
    freeze_started_at: datetime | None
    freeze_reason: str | None
    appeal_submitted_at: datetime | None
    created_at: datetime
    updated_at: datetime
    saas_reviewed_by: UUID | None
    saas_reviewer_account: str | None
    saas_reviewed_at: datetime | None
    saas_review_decision: str | None
    saas_review_reason: str | None
    events: tuple[PlatformTerminationEventView, ...]


@dataclass(frozen=True, slots=True)
class PlatformTerminationReviewView:
    id: UUID
    status: str
    decision: str
    replayed: bool
    saas_reviewed_at: datetime


def saas_review_fingerprint(
    *,
    tenant_id: UUID,
    termination_id: UUID,
    platform_user_id: UUID,
    decision: str,
    reason: str,
) -> str:
    """平台复核请求指纹（纯函数）：区分同键同载荷重放与同键异载荷冲突。"""

    raw = (
        f"saas-review|{tenant_id}|{termination_id}|{platform_user_id}|{decision}|{reason}"
    ).encode()
    return hashlib.sha256(raw).hexdigest()


def _validate_limit(limit: int) -> None:
    if isinstance(limit, bool) or limit < 1 or limit > MAX_PLATFORM_TERMINATION_LIMIT:
        raise TerminationError(
            "ACCOUNT_TERMINATION_LIMIT_INVALID",
            f"每页条数需在 1–{MAX_PLATFORM_TERMINATION_LIMIT} 之间",
            422,
            field="limit",
        )


def _validate_filters(status: str | None, initiator_type: str | None) -> None:
    if status is not None and status not in TERMINATION_STATUSES:
        raise TerminationError(
            "ACCOUNT_TERMINATION_FILTER_INVALID", "状态筛选不合法", 422, field="status"
        )
    if initiator_type is not None and initiator_type not in INITIATORS:
        raise TerminationError(
            "ACCOUNT_TERMINATION_FILTER_INVALID", "发起方式筛选不合法", 422, field="initiator_type"
        )


def _validate_decision(decision: str) -> None:
    if decision not in ("approve", "reject"):
        raise TerminationError(
            "ACCOUNT_TERMINATION_DECISION_INVALID", "复核决定不合法", 422, field="decision"
        )


async def _require_tenant(tenant_id: UUID) -> Tenant:
    """平台连接校验目标租户存在（不限制状态，允许暂停租户完成必要复核）。"""

    async with db_session(platform=True) as session:
        tenant = (
            await session.execute(select(Tenant).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
    if tenant is None:
        raise TerminationError("ACCOUNT_TERMINATION_TENANT_NOT_FOUND", "目标学校不存在", 404)
    return tenant


async def _platform_account(platform_user_id: UUID | None) -> str | None:
    if platform_user_id is None:
        return None
    async with db_session(platform=True) as session:
        return (
            await session.execute(
                select(PlatformUser.account).where(PlatformUser.id == platform_user_id)
            )
        ).scalar_one_or_none()


async def _find_by_saas_key(
    session: AsyncSession,
    tenant_id: UUID,
    platform_user_id: UUID,
    key: str,
) -> AccountTerminationRequest | None:
    stmt = (
        _termination_repo(session, tenant_id)
        .base_query()
        .where(
            AccountTerminationRequest.saas_reviewed_by == platform_user_id,
            AccountTerminationRequest.saas_review_idempotency_key == key,
        )
    )
    return cast(
        AccountTerminationRequest | None, (await session.execute(stmt)).scalar_one_or_none()
    )


async def _notify_platform_in_session(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    platform_user_id: UUID,
    receiver_id: UUID,
    subject: str,
    content: str,
    idempotency_key: str,
    template_code: str,
    request_id: str | None,
) -> tuple[UUID | None, str | None]:
    """同事务发平台通道站内信；白名单错误降级返回 (None, 跳过原因)。"""

    try:
        message, _delivery = await create_platform_message_in_session(
            session,
            tenant_id=tenant_id,
            platform_user_id=platform_user_id,
            receiver_id=receiver_id,
            content=content,
            subject=subject,
            idempotency_key=idempotency_key,
            template_code=template_code,
            request_id=request_id,
            allow_retention_readonly_receiver=True,
        )
    except MessageError as exc:
        if exc.code in NOTIFY_SKIP_CODES:
            return None, exc.code
        raise TerminationError(exc.code, exc.message, exc.http_status) from exc
    return message.id, None


async def _list_items_in_session(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    requests: list[AccountTerminationRequest],
) -> list[PlatformTerminationListItemView]:
    if not requests:
        return []
    events_by_request = await _load_events_by_request(
        session, tenant_id, {request.id for request in requests}
    )
    user_ids = {
        user_id
        for request in requests
        for user_id in (request.subject_user_id, request.requested_by)
    }
    profiles = await _load_user_profiles(session, tenant_id, user_ids)
    items: list[PlatformTerminationListItemView] = []
    for request in requests:
        events = events_by_request.get(request.id, [])
        reason = next((event.reason for event in events if event.event_type == "submitted"), None)
        subject_profile = profiles.get(request.subject_user_id)
        requester_profile = profiles.get(request.requested_by)
        items.append(
            PlatformTerminationListItemView(
                id=request.id,
                status=request.status,
                initiator_type=request.initiator_type,
                subject_user_id=request.subject_user_id,
                subject_display_name=(subject_profile[0] if subject_profile is not None else None),
                subject_user_type=subject_profile[1] if subject_profile is not None else None,
                requested_by=request.requested_by,
                requested_by_display_name=(
                    requester_profile[0] if requester_profile is not None else None
                ),
                reason=reason,
                retention_end_at=request.retention_end_at,
                created_at=request.created_at,
                saas_review_decision=request.saas_review_decision,
                saas_reviewed_at=request.saas_reviewed_at,
            )
        )
    return items


async def list_platform_terminations(
    *,
    tenant_id: UUID,
    status: str | None = None,
    initiator_type: str | None = None,
    limit: int = 20,
    cursor: str | None = None,
) -> tuple[list[PlatformTerminationListItemView], str | None]:
    """指定租户的终止申请队列（平台超管复核用；游标分页）。"""

    _validate_limit(limit)
    _validate_filters(status, initiator_type)
    await _require_tenant(tenant_id)
    clauses = []
    if status is not None:
        clauses.append(AccountTerminationRequest.status == status)
    if initiator_type is not None:
        clauses.append(AccountTerminationRequest.initiator_type == initiator_type)
    extra = and_(*clauses) if clauses else None
    async with db_session(tenant_id=tenant_id) as session:
        try:
            requests, next_cursor = await _termination_repo(session, tenant_id).list_cursor(
                limit=limit, cursor=cursor, extra=extra
            )
        except CursorError as exc:
            raise TerminationError(
                "ACCOUNT_TERMINATION_CURSOR_INVALID", "分页游标非法", 422, field="cursor"
            ) from exc
        items = await _list_items_in_session(session, tenant_id=tenant_id, requests=list(requests))
        return items, next_cursor


async def get_platform_termination_detail(
    *, tenant_id: UUID, termination_id: UUID
) -> PlatformTerminationDetailView:
    """指定租户单份终止申请详情（平台超管复核用）。"""

    await _require_tenant(tenant_id)
    async with db_session(tenant_id=tenant_id) as session:
        request = await _termination_repo(session, tenant_id).get(termination_id)
        if request is None:
            raise TerminationError("ACCOUNT_TERMINATION_NOT_FOUND", "申请不存在", 404)
        events_by_request = await _load_events_by_request(session, tenant_id, {request.id})
        events = events_by_request.get(request.id, [])
        actor_ids = {event.actor_id for event in events if event.actor_id is not None}
        profiles = await _load_user_profiles(
            session, tenant_id, {request.subject_user_id, request.requested_by} | actor_ids
        )
        subject_profile = profiles.get(request.subject_user_id)
        requester_profile = profiles.get(request.requested_by)
        submitted_reason = next(
            (event.reason for event in events if event.event_type == "submitted"), None
        )
        approval_request_id = await _approval_request_id_for(session, tenant_id, request.id)
        detail = PlatformTerminationDetailView(
            id=request.id,
            status=request.status,
            initiator_type=request.initiator_type,
            subject_user_id=request.subject_user_id,
            subject_display_name=(subject_profile[0] if subject_profile is not None else None),
            subject_user_type=subject_profile[1] if subject_profile is not None else None,
            requested_by=request.requested_by,
            requested_by_display_name=(
                requester_profile[0] if requester_profile is not None else None
            ),
            reason=submitted_reason,
            approval_request_id=approval_request_id,
            retention_start_at=request.retention_start_at,
            retention_end_at=request.retention_end_at,
            freeze_started_at=request.freeze_started_at,
            freeze_reason=request.freeze_reason,
            appeal_submitted_at=request.appeal_submitted_at,
            created_at=request.created_at,
            updated_at=request.updated_at,
            saas_reviewed_by=request.saas_reviewed_by,
            saas_reviewer_account=None,
            saas_reviewed_at=request.saas_reviewed_at,
            saas_review_decision=request.saas_review_decision,
            saas_review_reason=request.saas_review_reason,
            events=tuple(
                PlatformTerminationEventView(
                    event_type=event.event_type,
                    created_at=event.created_at,
                    actor_display_name=(
                        profiles[event.actor_id][0]
                        if event.actor_id is not None and event.actor_id in profiles
                        else None
                    ),
                    reason=event.reason,
                )
                for event in events
            ),
        )
    reviewer_account = await _platform_account(detail.saas_reviewed_by)
    if reviewer_account is None:
        return detail
    return replace(detail, saas_reviewer_account=reviewer_account)


def _decision_view(
    request: AccountTerminationRequest, *, replayed: bool
) -> PlatformTerminationReviewView:
    # 库层 CHECK 保证平台复核行四个核心字段齐全；缺失属数据异常，不伪造空/当前时间掩盖问题。
    if request.saas_review_decision is None or request.saas_reviewed_at is None:
        raise RuntimeError("platform-reviewed termination request is missing decision fields")
    return PlatformTerminationReviewView(
        id=request.id,
        status=request.status,
        decision=request.saas_review_decision,
        replayed=replayed,
        saas_reviewed_at=request.saas_reviewed_at,
    )


async def review_platform_termination(
    *,
    tenant_id: UUID,
    termination_id: UUID,
    platform_user_id: UUID,
    decision: str,
    reason: str | None,
    idempotency_key: str | None,
    request_id: str | None = None,
) -> PlatformTerminationReviewView:
    """平台复核决定：approve → 5 天保留期只读；reject → 用户保持 active。"""

    key = _require_idempotency_key(idempotency_key)
    _validate_decision(decision)
    cleaned_reason = normalize_required_reason(reason)
    expected_hash = saas_review_fingerprint(
        tenant_id=tenant_id,
        termination_id=termination_id,
        platform_user_id=platform_user_id,
        decision=decision,
        reason=cleaned_reason,
    )
    await _require_tenant(tenant_id)
    families: list[UUID] = []
    try:
        async with db_session(tenant_id=tenant_id) as session:
            termination = await _termination_repo(session, tenant_id).get(
                termination_id, with_for_update=True
            )
            if termination is None:
                raise TerminationError("ACCOUNT_TERMINATION_NOT_FOUND", "申请不存在", 404)
            existing = await _find_by_saas_key(session, tenant_id, platform_user_id, key)
            if existing is not None:
                if (
                    existing.id != termination_id
                    or existing.saas_review_hash != expected_hash
                    or existing.saas_review_decision != decision
                ):
                    raise TerminationError(
                        "IDEMPOTENCY_KEY_REUSED",
                        "该 Idempotency-Key 已用于另一次账号删除/撤权复核",
                        409,
                    )
                return _decision_view(existing, replayed=True)
            if termination.status != TERMINATION_PENDING_SAAS_REVIEW:
                raise TerminationError(
                    "ACCOUNT_TERMINATION_NOT_PENDING",
                    "该申请当前不在等待平台复核状态",
                    409,
                )
            now = datetime.now(UTC)
            if decision == "approve":
                subject = await _user_repo(session, tenant_id).get(
                    termination.subject_user_id, with_for_update=True
                )
                if subject is None or subject.status != "active":
                    raise TerminationError(
                        "ACCOUNT_TERMINATION_SUBJECT_UNAVAILABLE",
                        "被处理账号当前状态不可进入保留期",
                        409,
                    )
                retention_end = now + RETENTION_PERIOD
                message_id, skipped_reason = await _notify_platform_in_session(
                    session,
                    tenant_id=tenant_id,
                    platform_user_id=platform_user_id,
                    receiver_id=termination.subject_user_id,
                    subject=SUBJECT_APPROVED,
                    content=(
                        "您的账号删除/撤权申请已通过平台复核，账号已进入 5 天保留期只读状态"
                        f"（截止北京时间 {_beijing_date_text(retention_end)}），"
                        "保留期内仅可查看与申诉。"
                    ),
                    idempotency_key=f"account-termination-saas-approved-{termination.id}",
                    template_code=TEMPLATE_APPROVED,
                    request_id=request_id,
                )
                families = await _enter_retention_readonly_for_subject(
                    session,
                    tenant_id=tenant_id,
                    subject_user_id=termination.subject_user_id,
                )
                termination.status = TERMINATION_RETENTION_READONLY
                termination.retention_start_at = now
                termination.retention_end_at = retention_end
                termination.saas_reviewed_by = platform_user_id
                termination.saas_reviewed_at = now
                termination.saas_review_decision = decision
                termination.saas_review_reason = cleaned_reason
                termination.saas_review_idempotency_key = key
                termination.saas_review_hash = expected_hash
                await _event_repo(session, tenant_id).add(
                    AccountTerminationEvent(
                        tenant_id=tenant_id,
                        request_id=termination.id,
                        event_type="saas_approved",
                        actor_id=None,
                        reason=cleaned_reason,
                    )
                )
                audit_action = "platform.account_termination.approved"
                audit_metadata: dict[str, Any] = {
                    "subject_user_id": str(termination.subject_user_id),
                    "initiator_type": termination.initiator_type,
                    "decision": "approve",
                    "reason": cleaned_reason[:AUDIT_REASON_MAX_LENGTH],
                    "from_status": TERMINATION_PENDING_SAAS_REVIEW,
                    "to_status": TERMINATION_RETENTION_READONLY,
                    "retention_start_at": now.isoformat(),
                    "retention_end_at": retention_end.isoformat(),
                    "sessions_revoked": len(families),
                    "notified": message_id is not None,
                    "message_id": str(message_id) if message_id is not None else None,
                }
            else:
                message_id, skipped_reason = await _notify_platform_in_session(
                    session,
                    tenant_id=tenant_id,
                    platform_user_id=platform_user_id,
                    receiver_id=termination.subject_user_id,
                    subject=SUBJECT_REJECTED,
                    content="您的账号删除/撤权申请未通过平台复核，账号可继续正常使用。",
                    idempotency_key=f"account-termination-saas-rejected-{termination.id}",
                    template_code=TEMPLATE_REJECTED,
                    request_id=request_id,
                )
                termination.status = TERMINATION_REJECTED
                termination.saas_reviewed_by = platform_user_id
                termination.saas_reviewed_at = now
                termination.saas_review_decision = decision
                termination.saas_review_reason = cleaned_reason
                termination.saas_review_idempotency_key = key
                termination.saas_review_hash = expected_hash
                await _event_repo(session, tenant_id).add(
                    AccountTerminationEvent(
                        tenant_id=tenant_id,
                        request_id=termination.id,
                        event_type="saas_rejected",
                        actor_id=None,
                        reason=cleaned_reason,
                    )
                )
                audit_action = "platform.account_termination.rejected"
                audit_metadata = {
                    "subject_user_id": str(termination.subject_user_id),
                    "initiator_type": termination.initiator_type,
                    "decision": "reject",
                    "from_status": TERMINATION_PENDING_SAAS_REVIEW,
                    "to_status": TERMINATION_REJECTED,
                    "reason": cleaned_reason[:AUDIT_REASON_MAX_LENGTH],
                    "notified": message_id is not None,
                    "message_id": str(message_id) if message_id is not None else None,
                }
            if skipped_reason is not None:
                audit_metadata["notify_skipped_reason"] = skipped_reason
            await append_audit(
                session,
                action=audit_action,
                resource_type="account_termination_request",
                resource_id=str(termination.id),
                actor_realm="platform",
                actor_id=platform_user_id,
                tenant_id=tenant_id,
                result="success",
                metadata=audit_metadata,
                request_id=request_id,
            )
            await session.flush()
            view = _decision_view(termination, replayed=False)
    except IntegrityError as exc:
        async with db_session(tenant_id=tenant_id) as session:
            existing = await _find_by_saas_key(session, tenant_id, platform_user_id, key)
            if (
                existing is not None
                and existing.id == termination_id
                and existing.saas_review_hash == expected_hash
                and existing.saas_review_decision == decision
            ):
                return _decision_view(existing, replayed=True)
        raise TerminationError(
            "IDEMPOTENCY_KEY_REUSED",
            "该 Idempotency-Key 已用于另一次账号删除/撤权复核",
            409,
        ) from exc

    if families:
        # 提交后 best-effort 清 Redis 会话标记（库内 token_version + 刷新令牌已兜底）。
        await revocation.delete_sessions(families, realm="tenant")
    return view


async def record_platform_review_denied(
    *,
    platform_user_id: UUID,
    code: str,
    action: str,
    target_tenant_id: UUID | None,
    tenant_id: UUID | None = None,
    decision: str | None = None,
    termination_id: UUID | None = None,
    request_id: str | None = None,
) -> None:
    """平台复核拒绝/冲突审计（独立平台事务，best-effort，不改变原错误）。

    `tenant_id` 仅当目标租户可解析时写审计列；`target_tenant_id` 始终原样保留在
    metadata 供未知租户/非法 UUID 场景追溯；`decision` 为脱敏截断后的决定值或 null。
    """

    metadata: dict[str, Any] = {
        "code": code,
        "action": action,
        "decision": decision[:32] if decision is not None else None,
    }
    if target_tenant_id is not None:
        metadata["target_tenant_id"] = str(target_tenant_id)
    if termination_id is not None:
        metadata["termination_id"] = str(termination_id)
    flushed = False
    try:
        async with db_session(platform=True) as session:
            # 校验审计列外键：未知租户即使先因参数非法被拒，也只能写 NULL 列 + metadata。
            resolved_tenant_id: UUID | None = None
            if tenant_id is not None and (
                await session.scalar(select(Tenant.id).where(Tenant.id == tenant_id))
            ) is not None:
                resolved_tenant_id = tenant_id
            await append_audit(
                session,
                action="platform.account_termination.review.denied",
                resource_type="account_termination_request",
                resource_id=str(termination_id) if termination_id is not None else None,
                actor_realm="platform",
                actor_id=platform_user_id,
                tenant_id=resolved_tenant_id,
                result="denied",
                metadata=metadata,
                request_id=request_id,
            )
            flushed = True
    except Exception as exc:  # 审计故障不得放行或阻断业务拒绝
        if flushed:
            record_audit_write_failure("platform.account_termination.review.denied")
        logger.warning(
            "平台复核拒绝审计写入失败：%s.%s",
            type(exc).__module__,
            type(exc).__name__,
        )


__all__ = [
    "PlatformTerminationDetailView",
    "PlatformTerminationEventView",
    "PlatformTerminationListItemView",
    "PlatformTerminationReviewView",
    "get_platform_termination_detail",
    "list_platform_terminations",
    "record_platform_review_denied",
    "review_platform_termination",
    "saas_review_fingerprint",
]
