"""M5-APV-05 审批超时 worker 纯逻辑单元测试（不依赖 PG/Redis）。"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.approval import timeout as timeout_module
from app.approval.timeout import (
    decide_timeout_action,
    process_approval_timeouts,
    process_due_approval_timeouts,
)

TENANT_ID = UUID("11111111-1111-4111-8111-111111111111")
BASE = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)


def test_decide_timeout_action_boundaries() -> None:
    """24h 催办、48h 升级：边界含等号；已处理/未到期返回 skipped。"""

    assert (
        decide_timeout_action(
            now=BASE + timedelta(hours=24) - timedelta(seconds=1),
            created_at=BASE,
            remind_after_hours=24,
            escalate_after_hours=48,
            reminded_at=None,
            escalated_at=None,
        )
        == "skipped"
    )
    assert (
        decide_timeout_action(
            now=BASE + timedelta(hours=24),
            created_at=BASE,
            remind_after_hours=24,
            escalate_after_hours=48,
            reminded_at=None,
            escalated_at=None,
        )
        == "reminded"
    )
    # 首次扫描就已超过 48h：直接升级（只发升级，不补发催办）
    assert (
        decide_timeout_action(
            now=BASE + timedelta(hours=48),
            created_at=BASE,
            remind_after_hours=24,
            escalate_after_hours=48,
            reminded_at=None,
            escalated_at=None,
        )
        == "escalated"
    )
    # 已催办过，到 48h 升级
    assert (
        decide_timeout_action(
            now=BASE + timedelta(hours=49),
            created_at=BASE,
            remind_after_hours=24,
            escalate_after_hours=48,
            reminded_at=BASE + timedelta(hours=24),
            escalated_at=None,
        )
        == "escalated"
    )
    # 两个时间戳都落库后不再重复
    assert (
        decide_timeout_action(
            now=BASE + timedelta(hours=72),
            created_at=BASE,
            remind_after_hours=24,
            escalate_after_hours=48,
            reminded_at=BASE + timedelta(hours=48),
            escalated_at=BASE + timedelta(hours=48),
        )
        == "skipped"
    )
    # 自定义阈值（12/36）同样按传入小时数判定
    assert (
        decide_timeout_action(
            now=BASE + timedelta(hours=12),
            created_at=BASE,
            remind_after_hours=12,
            escalate_after_hours=36,
            reminded_at=None,
            escalated_at=None,
        )
        == "reminded"
    )


@pytest.mark.asyncio
async def test_process_due_with_empty_tenant_list_returns_zero() -> None:
    """无租户时不访问数据库，返回零计数。"""

    assert await process_due_approval_timeouts(tenant_ids=[]) == {
        "tenants": 0,
        "candidates": 0,
        "reminded": 0,
        "escalated": 0,
        "skipped": 0,
        "failed": 0,
    }


@pytest.mark.asyncio
async def test_process_due_paginates_beyond_batch_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """每页 50 条 keyset 翻页；失败/跳过行不会阻塞后续同租户申请。"""

    first_page = [
        (UUID(int=index + 1), BASE + timedelta(seconds=index)) for index in range(50)
    ]
    second_page = [(UUID(int=100), BASE + timedelta(seconds=100))]
    cursors: list[tuple[datetime, UUID] | None] = []

    async def fake_list(
        tenant_id: UUID, *, after: tuple[datetime, UUID] | None = None
    ) -> list[tuple[UUID, datetime]]:
        assert tenant_id == TENANT_ID
        cursors.append(after)
        return first_page if after is None else second_page

    async def fake_process(tenant_id: UUID, request_id: UUID) -> str:
        assert tenant_id == TENANT_ID
        if request_id == UUID(int=1):
            raise RuntimeError("boom")
        if request_id == UUID(int=2):
            return "skipped"
        if request_id == UUID(int=3):
            return "reminded"
        return "escalated"

    monkeypatch.setattr(timeout_module, "_list_due_candidates", fake_list)
    monkeypatch.setattr(timeout_module, "_process_due_request", fake_process)

    result = await process_due_approval_timeouts(tenant_ids=[TENANT_ID])
    assert result == {
        "tenants": 1,
        "candidates": 51,
        "reminded": 1,
        "escalated": 48,
        "skipped": 1,
        "failed": 1,
    }
    assert cursors[0] is None
    assert cursors[1] == (first_page[-1][1], first_page[-1][0])


@pytest.mark.asyncio
async def test_arq_entrypoint_uses_process_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arq cron 入口忽略 ctx 并调用扫描函数。"""

    async def fake_process(*, tenant_ids: object = None) -> dict[str, int]:
        assert tenant_ids is None
        return {
            "tenants": 1,
            "candidates": 0,
            "reminded": 0,
            "escalated": 0,
            "skipped": 0,
            "failed": 0,
        }

    monkeypatch.setattr(timeout_module, "process_due_approval_timeouts", fake_process)
    result = await process_approval_timeouts({"job_id": "x"})
    assert result["tenants"] == 1