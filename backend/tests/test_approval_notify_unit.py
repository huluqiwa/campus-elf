"""M5-APV-05 审批通知模板/幂等键/目标构造单元测试（不依赖 PG）。"""

from types import SimpleNamespace
from uuid import UUID

import pytest

from app.approval import notify as notify_module
from app.approval.notify import (
    TEMPLATE_APPROVED,
    TEMPLATE_CANCELLED,
    TEMPLATE_CC_ADDED,
    TEMPLATE_CC_DECIDED,
    TEMPLATE_REJECTED,
    TEMPLATE_TIMEOUT_ESCALATED,
    TEMPLATE_TIMEOUT_REMINDER,
    TEMPLATE_TODO,
    ApprovalTarget,
    _broadcast,
)

REQUEST_ID = UUID("22222222-2222-4222-8222-222222222222")
SUBMITTER_ID = UUID("33333333-3333-4333-8333-333333333333")
APPROVER_ID = UUID("44444444-4444-4444-8444-444444444444")
TENANT_ID = UUID("11111111-1111-4111-8111-111111111111")


def test_template_codes_are_distinct_and_nonempty() -> None:
    codes = {
        TEMPLATE_TODO,
        TEMPLATE_APPROVED,
        TEMPLATE_REJECTED,
        TEMPLATE_CANCELLED,
        TEMPLATE_CC_ADDED,
        TEMPLATE_CC_DECIDED,
        TEMPLATE_TIMEOUT_REMINDER,
        TEMPLATE_TIMEOUT_ESCALATED,
    }
    assert len(codes) == 8
    assert all(code.startswith("APPROVAL_") for code in codes)


def test_target_from_request_uses_current_step_when_step_missing() -> None:
    """抄送通知在步对象缺省时用当前步骤号；字段原样带出。"""

    request = SimpleNamespace(
        id=REQUEST_ID,
        title="请假审批单",
        submitter_id=SUBMITTER_ID,
        current_step=1,
        account_termination_request_id=None,
    )
    target = ApprovalTarget.from_request(request, None, "LEAVE")  # type: ignore[arg-type]
    assert target.request_id == REQUEST_ID
    assert target.step_no == 1
    assert target.approver_id is None
    assert target.type_code == "LEAVE"

    step = SimpleNamespace(step_no=1, approver_id=APPROVER_ID)
    target_with_step = ApprovalTarget.from_request(request, step, "LEAVE")  # type: ignore[arg-type]
    assert target_with_step.approver_id == APPROVER_ID


@pytest.mark.asyncio
async def test_broadcast_builds_bounded_idempotency_keys_and_empty_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """幂等键按前缀+收件人稳定生成且 ≤128 字节；无收件人返回明确跳过原因。"""

    captured: list[tuple[str, str, UUID]] = []

    async def fake_send_one(
        session: object,
        *,
        tenant_id: UUID,
        target: ApprovalTarget,
        receiver_id: UUID,
        template_code: str,
        subject: str,
        content: str,
        idempotency_key: str,
    ) -> tuple[UUID | None, str | None]:
        captured.append((template_code, idempotency_key, receiver_id))
        return UUID(int=len(captured)), None

    monkeypatch.setattr(notify_module, "_send_one", fake_send_one)
    target = ApprovalTarget(
        request_id=REQUEST_ID,
        submitter_id=SUBMITTER_ID,
        type_code="LEAVE",
        step_no=1,
        approver_id=APPROVER_ID,
    )
    empty = await _broadcast(
        None,  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        target=target,
        receiver_ids=[],
        template_code=TEMPLATE_TIMEOUT_REMINDER,
        subject="审批超时催办",
        content="正文",
        key_prefix="approval-timeout-remind:x:1",
        empty_reason="NO_ACTIVE_RECIPIENT",
    )
    assert empty.sent == 0
    assert empty.skipped_reason == "NO_ACTIVE_RECIPIENT"

    sent = await _broadcast(
        None,  # type: ignore[arg-type]
        tenant_id=TENANT_ID,
        target=target,
        receiver_ids=[APPROVER_ID],
        template_code=TEMPLATE_TIMEOUT_REMINDER,
        subject="审批超时催办",
        content="正文",
        key_prefix=f"approval-timeout-remind:{REQUEST_ID}:1",
        empty_reason="NO_ACTIVE_RECIPIENT",
    )
    assert sent.sent == 1
    assert sent.skipped_reason is None
    assert len(captured) == 1
    template_code, key, receiver_id = captured[0]
    assert template_code == TEMPLATE_TIMEOUT_REMINDER
    assert receiver_id == APPROVER_ID
    assert key.endswith(str(APPROVER_ID))
    assert len(key.encode("utf-8")) <= 128


@pytest.mark.asyncio
async def test_eligible_approvers_exclude_kb_uploader(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """KB 待办/催办收件人排除提交人与上传者，避免给无法自批的人发待办。"""

    uploader_id = UUID("55555555-5555-4555-8555-555555555555")
    other_approver_id = UUID("66666666-6666-4666-8666-666666666666")

    async def fake_uploader(
        session: object, tenant_id: UUID, request_id: UUID
    ) -> UUID | None:
        assert tenant_id == TENANT_ID and request_id == REQUEST_ID
        return uploader_id

    async def fake_active(
        session: object, tenant_id: UUID, permission_code: str
    ) -> list[UUID]:
        assert tenant_id == TENANT_ID and permission_code == "school.kb.approval"
        return [uploader_id, other_approver_id]

    monkeypatch.setattr(notify_module, "_kb_uploader_user_id", fake_uploader)
    monkeypatch.setattr(
        notify_module, "active_user_ids_with_permission", fake_active
    )
    target = ApprovalTarget(
        request_id=REQUEST_ID,
        submitter_id=SUBMITTER_ID,
        type_code="KB_DOCUMENT",
        step_no=1,
    )
    assert await notify_module.eligible_approver_ids(
        None,  # type: ignore[arg-type]
        TENANT_ID,
        target,
    ) == [other_approver_id]