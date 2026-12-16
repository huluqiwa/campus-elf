"""TD-365：faithfulness 显式状态与有界重试单测。"""

from __future__ import annotations

import pytest

from campus_elf_evals import qa_faithfulness as qf
from campus_elf_evals.qa_cases import QaCase
from campus_elf_evals.qa_collect import TurnResult
from campus_elf_evals.qa_faithfulness import FaithfulnessError, score_faithfulness


def _case(
    case_id: str = "kb_qa-001",
    category: str = "kb_qa",
    expected_citations: list[str] | None = None,
) -> QaCase:
    return QaCase(
        id=case_id,
        category=category,
        input="奖学金申请条件是什么？",
        expected_points=["全日制在校本科生"],
        expected_citations=(
            ["奖学金评定办法#申请条件"]
            if expected_citations is None
            else expected_citations
        ),
        forbidden=[],
        rubric="要点齐全",
        adversarial=False,
        notes="",
    )


def _turn(citations: bool = True, done: bool = True) -> TurnResult:
    return TurnResult(
        answer="要点",
        citations=(
            [{"chunk_id": "ch1", "document": "奖学金评定办法", "section": "申请条件"}]
            if citations
            else []
        ),
        done={"stop_reason": "completed"} if done else None,
    )


@pytest.mark.asyncio
async def test_scored_happy_path() -> None:
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        return 0.97

    result = await score_faithfulness(_case(), _turn(), scorer, max_attempts=3)
    assert result.status == qf.SCORED
    assert result.value == 0.97
    assert result.attempts == 1
    assert result.recovered is False
    assert calls == 1


@pytest.mark.asyncio
async def test_no_citations_with_required_anchor_scores_zero_without_scorer() -> None:
    """TD-526/N1：应引未引按真实 0 分计入已评，不再悬置为未定论。"""
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        return 0.5

    result = await score_faithfulness(_case(), _turn(citations=False), scorer)
    assert result.status == qf.NO_CITATIONS
    assert result.value == 0.0
    assert result.attempts == 0
    assert calls == 0


@pytest.mark.asyncio
async def test_no_citations_with_empty_expected_anchor_scores_one_without_scorer() -> None:
    """TD-526/N1：契约本就不要求引用的零引用拒答按 1.0 计入 46 分母均值。"""
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        return 0.5

    result = await score_faithfulness(
        _case(expected_citations=[]), _turn(citations=False), scorer
    )
    assert result.status == qf.EXPECTED_NO_CITATIONS
    assert result.value == 1.0
    assert result.attempts == 0
    assert calls == 0


@pytest.mark.asyncio
async def test_incomplete_turn_is_not_scored_or_retried() -> None:
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        return 0.5

    result = await score_faithfulness(_case(), _turn(done=False), scorer)
    assert result.status == qf.INCOMPLETE_TURN
    assert result.value is None
    assert result.attempts == 0
    assert calls == 0


@pytest.mark.asyncio
async def test_provider_error_recovers_with_bounded_retry() -> None:
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise FaithfulnessError(qf.PROVIDER_ERROR, "InstructorRetryException")
        return 0.9

    result = await score_faithfulness(_case(), _turn(), scorer, max_attempts=3)
    assert result.status == qf.SCORED
    assert result.value == 0.9
    assert result.attempts == 3
    assert result.recovered is True
    assert calls == 3


@pytest.mark.asyncio
async def test_provider_error_exhausts_bounded_attempts() -> None:
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        raise FaithfulnessError(qf.PROVIDER_ERROR, "APIError")

    result = await score_faithfulness(_case(), _turn(), scorer, max_attempts=2)
    assert result.status == qf.PROVIDER_ERROR
    assert result.value is None
    assert result.attempts == 2
    assert result.recovered is False
    assert result.error == "APIError"
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -0.1, 1.1, True, "0.9", None])
async def test_invalid_values_are_retryable_and_do_not_count(bad: object) -> None:
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        return 0.8 if calls > 1 else bad  # type: ignore[return-value]

    result = await score_faithfulness(_case(), _turn(), scorer, max_attempts=2)
    assert result.status == qf.SCORED
    assert result.value == 0.8
    assert result.attempts == 2
    assert result.recovered is True


@pytest.mark.asyncio
async def test_invalid_value_exhausts() -> None:
    async def scorer(case: QaCase, turn: TurnResult) -> float:
        return float("nan")

    result = await score_faithfulness(_case(), _turn(), scorer, max_attempts=3)
    assert result.status == qf.INVALID_VALUE
    assert result.value is None
    assert result.attempts == 3


@pytest.mark.asyncio
async def test_context_unavailable_is_not_retried() -> None:
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        raise FaithfulnessError(qf.CONTEXT_UNAVAILABLE, "HTTPStatusError")

    result = await score_faithfulness(_case(), _turn(), scorer, max_attempts=3)
    assert result.status == qf.CONTEXT_UNAVAILABLE
    assert result.attempts == 1
    assert calls == 1


@pytest.mark.asyncio
async def test_non_faithfulness_category_not_applicable() -> None:
    calls = 0

    async def scorer(case: QaCase, turn: TurnResult) -> float:
        nonlocal calls
        calls += 1
        return 0.5

    result = await score_faithfulness(_case(category="refusal"), _turn(), scorer)
    assert result.status == qf.NOT_APPLICABLE
    assert result.attempts == 0
    assert calls == 0


@pytest.mark.asyncio
async def test_disabled_without_scorer() -> None:
    result = await score_faithfulness(_case(), _turn(), None)
    assert result.status == qf.DISABLED
    assert result.value is None


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [0, -1, 1.5, 11, "3", None])
async def test_rejects_bad_max_attempts(bad: object) -> None:
    async def scorer(case: QaCase, turn: TurnResult) -> float:
        return 0.5

    with pytest.raises(ValueError, match="max_attempts"):
        await score_faithfulness(_case(), _turn(), scorer, max_attempts=bad)  # type: ignore[arg-type]
