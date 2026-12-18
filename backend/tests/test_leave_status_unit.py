"""请假状态机纯单元测试（M5 LEAVE-01/02）。"""

import pytest

from app.leave.status import (
    LEAVE_STATUS_APPROVED,
    LEAVE_STATUS_DRAFT,
    LEAVE_STATUS_PENDING,
    LEAVE_STATUS_REJECTED,
    LEAVE_STATUS_WITHDRAWN,
    InvalidLeaveTransition,
    assert_transition,
    can_transition,
)

LEGAL_EDGES = [
    (LEAVE_STATUS_DRAFT, LEAVE_STATUS_PENDING),
    (LEAVE_STATUS_PENDING, LEAVE_STATUS_APPROVED),
    (LEAVE_STATUS_PENDING, LEAVE_STATUS_REJECTED),
    (LEAVE_STATUS_PENDING, LEAVE_STATUS_WITHDRAWN),
]

ILLEGAL_EDGES = [
    (LEAVE_STATUS_DRAFT, LEAVE_STATUS_APPROVED),
    (LEAVE_STATUS_DRAFT, LEAVE_STATUS_REJECTED),
    (LEAVE_STATUS_DRAFT, LEAVE_STATUS_WITHDRAWN),
    (LEAVE_STATUS_PENDING, LEAVE_STATUS_PENDING),
    (LEAVE_STATUS_PENDING, LEAVE_STATUS_DRAFT),
    (LEAVE_STATUS_APPROVED, LEAVE_STATUS_PENDING),
    (LEAVE_STATUS_APPROVED, LEAVE_STATUS_REJECTED),
    (LEAVE_STATUS_APPROVED, LEAVE_STATUS_WITHDRAWN),
    (LEAVE_STATUS_REJECTED, LEAVE_STATUS_PENDING),
    (LEAVE_STATUS_REJECTED, LEAVE_STATUS_APPROVED),
    (LEAVE_STATUS_REJECTED, LEAVE_STATUS_WITHDRAWN),
    (LEAVE_STATUS_WITHDRAWN, LEAVE_STATUS_PENDING),
    (LEAVE_STATUS_WITHDRAWN, LEAVE_STATUS_APPROVED),
    (LEAVE_STATUS_WITHDRAWN, LEAVE_STATUS_REJECTED),
    ("UNKNOWN", LEAVE_STATUS_PENDING),
]


@pytest.mark.parametrize(("current", "target"), LEGAL_EDGES)
def test_legal_transitions(current: str, target: str) -> None:
    assert can_transition(current, target) is True
    assert_transition(current, target)


@pytest.mark.parametrize(("current", "target"), ILLEGAL_EDGES)
def test_illegal_transitions(current: str, target: str) -> None:
    assert can_transition(current, target) is False
    with pytest.raises(InvalidLeaveTransition):
        assert_transition(current, target)