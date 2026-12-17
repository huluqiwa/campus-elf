"""请假状态机（M5 LEAVE-01/02；`docs/state-machines.md` §7）。

合法迁移：
- `DRAFT → PENDING`（学生提交）
- `PENDING → APPROVED` / `REJECTED`（指定审批人通过/驳回）
- `PENDING → WITHDRAWN`（学生撤回）
- 草稿编辑/删除属于 DRAFT 内部操作，不产生状态迁移；
- `APPROVED` / `REJECTED` / `WITHDRAWN` 为终态，任何编辑/删除/再提交/再审批均非法。
"""

LEAVE_STATUS_DRAFT = "DRAFT"
LEAVE_STATUS_PENDING = "PENDING"
LEAVE_STATUS_APPROVED = "APPROVED"
LEAVE_STATUS_REJECTED = "REJECTED"
LEAVE_STATUS_WITHDRAWN = "WITHDRAWN"

LEAVE_STATUSES: tuple[str, ...] = (
    LEAVE_STATUS_DRAFT,
    LEAVE_STATUS_PENDING,
    LEAVE_STATUS_APPROVED,
    LEAVE_STATUS_REJECTED,
    LEAVE_STATUS_WITHDRAWN,
)

_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    LEAVE_STATUS_DRAFT: frozenset({LEAVE_STATUS_PENDING}),
    LEAVE_STATUS_PENDING: frozenset(
        {LEAVE_STATUS_APPROVED, LEAVE_STATUS_REJECTED, LEAVE_STATUS_WITHDRAWN}
    ),
    LEAVE_STATUS_APPROVED: frozenset(),
    LEAVE_STATUS_REJECTED: frozenset(),
    LEAVE_STATUS_WITHDRAWN: frozenset(),
}


class InvalidLeaveTransition(Exception):
    """请假状态机非法迁移。"""

    code = "LEAVE_INVALID_TRANSITION"


def can_transition(current: str, target: str) -> bool:
    """判断迁移是否合法（未知状态一律拒绝）。"""

    return target in _ALLOWED_TRANSITIONS.get(current, frozenset())


def assert_transition(current: str, target: str) -> None:
    """断言迁移合法。"""

    if not can_transition(current, target):
        raise InvalidLeaveTransition(f"请假状态不能从 {current} 迁移到 {target}")