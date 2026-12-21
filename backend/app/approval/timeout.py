"""审批超时催办/升级 worker（M5-APV-05）。

口径见 `docs/design-briefs/M5-APV-05.md` D4/D5/D6：
- 只处理 PENDING 审批单的当前 PENDING 步骤；满 `escalate_after_hours` 只发升级并同步补记
  `reminded_at`/`escalated_at`；未到升级阈值但满 `remind_after_hours` 发一次催办；
- 每租户 `(created_at, id)` keyset 分页（每页 50），每单一个租户事务并 `FOR UPDATE SKIP LOCKED`；
- 单申请失败隔离计 `failed`，锁内已非 PENDING/已处理计 `skipped`；
- 无可用收件人也落时间戳并写 `notified=false` 审计，避免每轮重复刷审计；
- 不自动过期、不改审批状态机。
"""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.approval.notify import (
    ApprovalTarget,
    NotificationResult,
    notify_timeout_escalated,
    notify_timeout_reminded,
)
from app.audit.writer import append_audit
from app.db.session import db_session

logger = logging.getLogger(__name__)

TIMEOUT_BATCH_SIZE = 50
AUDIT_ACTION_REMINDED = "school.approval.timeout.reminded"
AUDIT_ACTION_ESCALATED = "school.approval.timeout.escalated"


async def _list_tenant_ids() -> list[UUID]:
    async with db_session(platform=True) as platform_session:
        result = await platform_session.execute(text("select id from tenants order by id"))
        return list(result.scalars().all())


async def _list_due_candidates(
    tenant_id: UUID,
    *,
    after: tuple[datetime, UUID] | None = None,
) -> list[tuple[UUID, datetime]]:
    """按 `(created_at, id)` keyset 取需要催办或升级的候选（每页最多 50 条）。"""

    params: dict[str, Any] = {"tid": tenant_id, "batch_size": TIMEOUT_BATCH_SIZE}
    if after is None:
        sql = """
            select r.id, r.created_at
              from approval_requests r
              join approval_steps s
                on s.request_id = r.id and s.tenant_id = r.tenant_id
               and s.step_no = r.current_step
              join approval_types t
                on t.id = r.type_id and t.tenant_id = r.tenant_id
             where r.tenant_id = :tid
               and r.status = 'PENDING'
               and s.status = 'PENDING'
               and (
                   (
                       s.escalated_at is null
                       and r.created_at <= now() - make_interval(hours => t.escalate_after_hours)
                   )
                   or (
                       s.reminded_at is null
                       and r.created_at <= now() - make_interval(hours => t.remind_after_hours)
                   )
               )
             order by r.created_at asc, r.id asc
             limit :batch_size
            """
    else:
        sql = """
            select r.id, r.created_at
              from approval_requests r
              join approval_steps s
                on s.request_id = r.id and s.tenant_id = r.tenant_id
               and s.step_no = r.current_step
              join approval_types t
                on t.id = r.type_id and t.tenant_id = r.tenant_id
             where r.tenant_id = :tid
               and r.status = 'PENDING'
               and s.status = 'PENDING'
               and (
                   (
                       s.escalated_at is null
                       and r.created_at <= now() - make_interval(hours => t.escalate_after_hours)
                   )
                   or (
                       s.reminded_at is null
                       and r.created_at <= now() - make_interval(hours => t.remind_after_hours)
                   )
               )
               and (
                   r.created_at > :after_created
                   or (r.created_at = :after_created and r.id > :after_id)
               )
             order by r.created_at asc, r.id asc
             limit :batch_size
            """
        params["after_created"], params["after_id"] = after
    async with db_session(tenant_id=tenant_id) as session:
        result = await session.execute(text(sql), params)
        return [(row[0], row[1]) for row in result.all()]


def decide_timeout_action(
    *,
    now: datetime,
    created_at: datetime,
    remind_after_hours: int,
    escalate_after_hours: int,
    reminded_at: datetime | None,
    escalated_at: datetime | None,
) -> str:
    """纯函数：按当前时刻与步骤时间戳判定应执行 `escalated|reminded|skipped`。"""

    if escalated_at is None and created_at <= now - timedelta(hours=escalate_after_hours):
        return "escalated"
    if reminded_at is None and created_at <= now - timedelta(hours=remind_after_hours):
        return "reminded"
    return "skipped"


async def _lock_candidate(
    session: AsyncSession, tenant_id: UUID, request_id: UUID
) -> Any:
    result = await session.execute(
        text(
            "select r.id, r.submitter_id, r.current_step, r.status, "
            "r.created_at, r.account_termination_request_id, "
            "t.code, t.remind_after_hours, t.escalate_after_hours, "
            "s.id, s.step_no, s.status, s.approver_id, s.reminded_at, s.escalated_at "
            "from approval_requests r "
            "join approval_types t on t.id = r.type_id and t.tenant_id = r.tenant_id "
            "join approval_steps s on s.request_id = r.id and s.tenant_id = r.tenant_id "
            "and s.step_no = r.current_step "
            "where r.tenant_id = :tid and r.id = :rid "
            "for update of r, s skip locked"
        ),
        {"tid": tenant_id, "rid": request_id},
    )
    return result.one_or_none()


async def _audit_timeout(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    target: ApprovalTarget,
    action: str,
    result: NotificationResult,
    remind_after_hours: int,
    escalate_after_hours: int,
) -> None:
    await append_audit(
        session,
        action=action,
        resource_type="approval_request",
        resource_id=str(target.request_id),
        actor_realm="system",
        actor_id=None,
        tenant_id=tenant_id,
        result="success",
        metadata={
            "approval_request_id": str(target.request_id),
            "type_code": target.type_code,
            "step_no": target.step_no,
            "remind_after_hours": remind_after_hours,
            "escalate_after_hours": escalate_after_hours,
            "notified": result.sent > 0,
            "notified_count": result.sent,
            "skipped_reason": result.skipped_reason,
        },
    )


async def _process_due_request(tenant_id: UUID, request_id: UUID) -> str:
    """锁内复核并发送催办/升级；返回 `reminded|escalated|skipped`。"""

    async with db_session(tenant_id=tenant_id) as session:
        row = await _lock_candidate(session, tenant_id, request_id)
        if row is None:
            return "skipped"
        (
            row_request_id,
            submitter_id,
            current_step,
            request_status,
            created_at,
            termination_request_id,
            type_code,
            remind_after_hours,
            escalate_after_hours,
            step_id,
            step_no,
            step_status,
            approver_id,
            reminded_at,
            escalated_at,
        ) = row
        if request_status != "PENDING" or step_status != "PENDING":
            return "skipped"
        now = datetime.now(UTC)
        action = decide_timeout_action(
            now=now,
            created_at=created_at,
            remind_after_hours=remind_after_hours,
            escalate_after_hours=escalate_after_hours,
            reminded_at=reminded_at,
            escalated_at=escalated_at,
        )
        target = ApprovalTarget(
            request_id=row_request_id,
            submitter_id=submitter_id,
            type_code=type_code,
            step_no=step_no if step_no is not None else current_step,
            approver_id=approver_id,
            account_termination_request_id=termination_request_id,
        )
        if action == "escalated":
            result = await notify_timeout_escalated(
                session,
                tenant_id=tenant_id,
                target=target,
                escalate_after_hours=escalate_after_hours,
            )
            await session.execute(
                text(
                    "update approval_steps set escalated_at = :now, "
                    "reminded_at = coalesce(reminded_at, :now) "
                    "where tenant_id = :tid and id = :sid"
                ),
                {"now": now, "tid": tenant_id, "sid": step_id},
            )
            await _audit_timeout(
                session,
                tenant_id=tenant_id,
                target=target,
                action=AUDIT_ACTION_ESCALATED,
                result=result,
                remind_after_hours=remind_after_hours,
                escalate_after_hours=escalate_after_hours,
            )
            return "escalated"
        if action == "reminded":
            result = await notify_timeout_reminded(
                session,
                tenant_id=tenant_id,
                target=target,
                remind_after_hours=remind_after_hours,
            )
            await session.execute(
                text(
                    "update approval_steps set reminded_at = :now "
                    "where tenant_id = :tid and id = :sid"
                ),
                {"now": now, "tid": tenant_id, "sid": step_id},
            )
            await _audit_timeout(
                session,
                tenant_id=tenant_id,
                target=target,
                action=AUDIT_ACTION_REMINDED,
                result=result,
                remind_after_hours=remind_after_hours,
                escalate_after_hours=escalate_after_hours,
            )
            return "reminded"
        return "skipped"


async def process_due_approval_timeouts(
    *, tenant_ids: Sequence[UUID] | None = None
) -> dict[str, int]:
    """逐租户扫描 PENDING 审批单并发送催办/升级；单申请失败隔离。"""

    resolved_tenant_ids = (
        list(tenant_ids) if tenant_ids is not None else await _list_tenant_ids()
    )
    candidates = 0
    reminded = 0
    escalated = 0
    skipped = 0
    failed = 0
    for tenant_id in resolved_tenant_ids:
        cursor: tuple[datetime, UUID] | None = None
        while True:
            try:
                page = await _list_due_candidates(tenant_id, after=cursor)
            except Exception as exc:
                logger.warning(
                    "审批超时候选扫描失败（tenant_id=%s, error=%s）",
                    tenant_id,
                    type(exc).__name__,
                )
                failed += 1
                break
            if not page:
                break
            candidates += len(page)
            for request_id, _created_at in page:
                try:
                    outcome = await _process_due_request(tenant_id, request_id)
                except Exception as exc:
                    logger.warning(
                        "审批超时处理失败（request_id=%s, error=%s）",
                        request_id,
                        type(exc).__name__,
                    )
                    failed += 1
                    continue
                if outcome == "reminded":
                    reminded += 1
                elif outcome == "escalated":
                    escalated += 1
                else:
                    skipped += 1
            cursor = (page[-1][1], page[-1][0])
            if len(page) < TIMEOUT_BATCH_SIZE:
                break
    return {
        "tenants": len(resolved_tenant_ids),
        "candidates": candidates,
        "reminded": reminded,
        "escalated": escalated,
        "skipped": skipped,
        "failed": failed,
    }


async def process_approval_timeouts(ctx: dict[str, Any] | None = None) -> dict[str, int]:
    """Arq cron 入口：扫描并发送审批超时催办/升级。"""

    _ = ctx
    return await process_due_approval_timeouts()