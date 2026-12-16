"""faithfulness 评分的显式状态与有界重试（M4-A12-JUDGE / TD-365）。

设计约束：
- 46 条应评用例的分母由报告层固定；本模块只给每条一个有依据的处置。
- 测量失败（未完成、取文失败、评分服务异常等）永远返回 ``value=None`` + 明确 ``status``，
  不能被当成 0 分或通过。
- 零引用按用例契约真实判定：用例本就无引用锚点（``expected_citations == []``）记 1.0
  （``expected_no_citations``，无事实声明即无需引用）；应引未引记 0.0（``no_citations``）。
- 只对可能恢复的外部/数值错误重试，零引用、未完成回合、取文失败不重试。
"""

from __future__ import annotations

import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from campus_elf_evals.qa_cases import FAITHFULNESS_CATEGORIES, QaCase
from campus_elf_evals.qa_collect import TurnResult

SCORED = "scored"
NO_CITATIONS = "no_citations"
EXPECTED_NO_CITATIONS = "expected_no_citations"
INCOMPLETE_TURN = "incomplete_turn"
CONTEXT_UNAVAILABLE = "context_unavailable"
PROVIDER_ERROR = "provider_error"
INVALID_VALUE = "invalid_value"
METRIC_ERROR = "metric_error"
DISABLED = "disabled"
NOT_APPLICABLE = "not_applicable"

RETRYABLE_STATUSES = frozenset({PROVIDER_ERROR, INVALID_VALUE, METRIC_ERROR})
FaithfulnessFn = Callable[[QaCase, TurnResult], Awaitable[float]]


@dataclass(frozen=True)
class FaithfulnessResult:
    value: float | None
    status: str
    error: str | None = None
    attempts: int = 0
    recovered: bool = False


class FaithfulnessError(Exception):
    """评分链抛出的受控错误；``detail`` 只放异常类型名等非敏感摘要。"""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


def is_valid_faithfulness_score(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(value) and 0.0 <= float(value) <= 1.0


async def score_faithfulness(
    case: QaCase,
    turn: TurnResult,
    scorer: FaithfulnessFn | None,
    *,
    max_attempts: int = 3,
) -> FaithfulnessResult:
    """给一条用例返回有界的 faithfulness 处置。"""

    if type(max_attempts) is not int or not 1 <= max_attempts <= 10:
        raise ValueError("max_attempts 必须在 1..10")
    if scorer is None:
        return FaithfulnessResult(None, DISABLED)
    if case.category not in FAITHFULNESS_CATEGORIES:
        return FaithfulnessResult(None, NOT_APPLICABLE)
    if turn.done is None:
        return FaithfulnessResult(None, INCOMPLETE_TURN)
    if not turn.citations:
        # TD-526/N1：契约本就不要求引用的拒答/无证据题按 1.0 计（分母仍 46）；
        # 契约要求引用却没有引用，按真实 0 分计入已评，不再悬置为未定论。
        if not case.expected_citations:
            return FaithfulnessResult(1.0, EXPECTED_NO_CITATIONS)
        return FaithfulnessResult(0.0, NO_CITATIONS)

    attempts = 0
    status = METRIC_ERROR
    detail: str | None = None
    for index in range(max_attempts):
        attempts += 1
        try:
            value = await scorer(case, turn)
        except FaithfulnessError as exc:
            status = exc.code or METRIC_ERROR
            detail = exc.detail or None
            if status not in RETRYABLE_STATUSES:
                break
            continue
        except Exception as exc:
            status = METRIC_ERROR
            detail = type(exc).__name__
            continue

        if is_valid_faithfulness_score(value):
            return FaithfulnessResult(
                float(value), SCORED, None, attempts, recovered=index > 0
            )
        status = INVALID_VALUE
        detail = type(value).__name__

    return FaithfulnessResult(None, status, detail, attempts, recovered=False)
