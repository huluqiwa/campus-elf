"""M5-APV-05B 单元：抄送编辑资格共用判定（PUT / 详情 can_edit_cc / 候选清单同源）。"""

from uuid import UUID, uuid4

from app.approval.service import _cc_edit_allowed
from app.db.models.approval import (
    APPROVAL_TYPE_ACCOUNT_TERMINATION,
    APPROVAL_TYPE_KB_DOCUMENT,
    APPROVAL_TYPE_LEAVE,
    ApprovalRequest,
    ApprovalStep,
)

TENANT = uuid4()
TYPE_ID = uuid4()
SUBMITTER = uuid4()
ACTOR = uuid4()
OTHER = uuid4()


def _request(status: str = "PENDING") -> ApprovalRequest:
    return ApprovalRequest(
        id=uuid4(),
        tenant_id=TENANT,
        type_id=TYPE_ID,
        submitter_id=SUBMITTER,
        status=status,
        current_step=1,
        title="t",
        payload_json={},
    )


def _step(approver_id: UUID | None) -> ApprovalStep:
    return ApprovalStep(
        id=uuid4(),
        tenant_id=TENANT,
        request_id=uuid4(),
        step_no=1,
        status="PENDING",
        approver_id=approver_id,
    )


def test_submitter_always_allowed_regardless_of_type_permissions() -> None:
    for type_code in (
        APPROVAL_TYPE_KB_DOCUMENT,
        APPROVAL_TYPE_LEAVE,
        APPROVAL_TYPE_ACCOUNT_TERMINATION,
    ):
        assert _cc_edit_allowed(
            _request(), type_code, [_step(OTHER)], SUBMITTER, frozenset()
        )


def test_leave_requires_designated_approver_and_leave_permission() -> None:
    request = _request()
    steps = [_step(ACTOR)]
    assert _cc_edit_allowed(
        request, APPROVAL_TYPE_LEAVE, steps, ACTOR, frozenset({"school.approval.leave"})
    )
    # 同租持请假审批权限但不是本单指定审批人 → 禁止
    assert not _cc_edit_allowed(
        request, APPROVAL_TYPE_LEAVE, steps, OTHER, frozenset({"school.approval.leave"})
    )
    # 本单指定审批人但缺权限 → 禁止
    assert not _cc_edit_allowed(request, APPROVAL_TYPE_LEAVE, steps, ACTOR, frozenset())


def test_kb_and_termination_require_own_type_permission() -> None:
    request = _request()
    assert _cc_edit_allowed(
        request, APPROVAL_TYPE_KB_DOCUMENT, [], ACTOR, frozenset({"school.kb.approval"})
    )
    assert not _cc_edit_allowed(
        request,
        APPROVAL_TYPE_KB_DOCUMENT,
        [],
        ACTOR,
        frozenset({"school.approval.account_termination"}),
    )
    assert _cc_edit_allowed(
        request,
        APPROVAL_TYPE_ACCOUNT_TERMINATION,
        [],
        ACTOR,
        frozenset({"school.approval.account_termination"}),
    )
    assert not _cc_edit_allowed(
        request,
        APPROVAL_TYPE_ACCOUNT_TERMINATION,
        [],
        ACTOR,
        frozenset({"school.kb.approval"}),
    )


def test_unknown_type_denied_for_non_submitter() -> None:
    assert not _cc_edit_allowed(
        _request(), "UNKNOWN", [], ACTOR, frozenset({"school.kb.approval"})
    )