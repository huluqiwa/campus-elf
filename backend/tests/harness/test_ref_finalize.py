"""M4-A12 / TD-469：正文引用定稿纯函数与入口单测（无外部依赖）。

覆盖设计简报方案 A：
- A1：只删除不在最终 citation.index 的正文标记（半角/全角、重复、行内/句末）。
- A2：零引用且有学校事实时，唯一最佳真实证据（sim≥0.7 且 margin≥0.05）补引用；
  无可靠证据 fail-closed，绝不伪造。
- 快慢两路径共用的 async 定稿入口。
"""

from collections.abc import Sequence

import pytest

from app.harness.ref_finalize import (
    BIND_MIN_MARGIN,
    BIND_MIN_SIMILARITY,
    UNBOUND_FACT_REPLACEMENT,
    build_finalize_observations,
    decide_binding,
    finalize_kb_answer,
    finalize_with_failopen,
    find_school_fact_sentences,
    strip_unkept_markers,
)
from app.harness.ref_semantics import (
    RefCheckResult,
    RefOccurrenceVerdict,
    RefSemanticChecker,
    RefVerdict,
    local_reference_contexts,
    parse_cited,
    parse_reference_occurrences,
)
from app.kb.chat_retrieval import ChatEvidence


def ev(chunk_id: str, text: str) -> ChatEvidence:
    return ChatEvidence(
        chunk_id=chunk_id, score=0.9, text=text, doc_title="规定",
        section_path="第一章", page_start=1, page_end=1, chunk_type="text",
        version_id="v1",
    )


class StubChecker:
    """可控 checker：相似度行 + 可配置剔除 chunk_id；记录调用。"""

    def __init__(
        self,
        *,
        similarity_rows: list[list[float]] | None = None,
        irrelevant: set[str] | None = None,
    ) -> None:
        self._rows = similarity_rows or []
        self._irrelevant = irrelevant or set()
        self.min_similarity = BIND_MIN_SIMILARITY
        self.similarity_calls: list[list[str]] = []
        self.check_calls: list[str] = []

    async def similarity_to_evidence(
        self, texts: list[str], evidence: Sequence[ChatEvidence],
    ) -> list[list[float]]:
        self.similarity_calls.append(list(texts))
        return self._rows

    async def check(
        self, answer_text: str, evidence: Sequence[ChatEvidence],
    ) -> RefCheckResult:
        self.check_calls.append(answer_text)
        cited = parse_cited(answer_text, len(evidence))
        verdicts = []
        removed = []
        for index in cited:
            item = evidence[index - 1]
            relevant = item.chunk_id not in self._irrelevant
            occurrences = tuple(
                RefOccurrenceVerdict(
                    index=index,
                    position=occurrence.start,
                    mode="sentence",
                    similarity=0.9 if relevant else 0.1,
                    relevant=relevant,
                )
                for occurrence in parse_reference_occurrences(answer_text, len(evidence))
                if occurrence.index == index
            )
            verdict = RefVerdict(
                index=index,
                chunk_id=item.chunk_id,
                similarity=0.9 if relevant else 0.1,
                relevant=relevant,
                occurrences=occurrences,
                occurrence_count=len(occurrences),
                irrelevant_occurrence_count=0 if relevant else len(occurrences),
                context_modes=("sentence",),
            )
            verdicts.append(verdict)
            if not relevant:
                removed.append(verdict)
        return RefCheckResult(cited=cited, verdicts=verdicts, removed=removed, checked=True)


# ---- A1：标记清洗 ----


def test_strip_removes_only_unkept_and_normalizes_space() -> None:
    """半角 [2] 被删；保留的 [1] 与全角 ［3］ 原样；标记前空白收敛。"""

    result = strip_unkept_markers(
        "请假需审批 [1]。考勤见 [2]。三天内提交 ［3］。",
        evidence_count=3,
        kept_indices=[1, 3],
    )
    assert result.removed_indices == (2,)
    assert "[1]" in result.text
    assert "［3］" in result.text
    assert "[2]" not in result.text
    assert "考勤见。" in result.text
    assert "  " not in result.text


def test_strip_removes_all_and_duplicates() -> None:
    """无保留项时删除全部（含同一序号重复出现）。"""

    result = strip_unkept_markers("a[1]b[2]c[1]d", evidence_count=2, kept_indices=[])
    assert result.removed_indices == (1, 2)
    assert result.text == "abcd"


def test_strip_ignores_out_of_range_marker() -> None:
    """超范围标记由哨兵 output.ref_range 处理，本函数不重复处置。"""

    result = strip_unkept_markers("见 [5]。", evidence_count=2, kept_indices=[])
    assert result.removed_indices == ()
    assert "[5]" in result.text


def test_strip_no_removal_preserves_markdown_verbatim() -> None:
    """没有需要删除的标记时，正文逐字不变（不折叠缩进/表格/硬换行）。"""

    text = (
        "```python\n"
        "    return 1  # 4 空格缩进\n"
        "```\n"
        "\n"
        "| 项目 | 金额 |\n"
        "|------|------|\n"
        "| 差旅 | 100  |\n"
        "\n"
        "行末两空格  \n"
        "下一行仍引用 [1]。"
    )
    result = strip_unkept_markers(text, evidence_count=1, kept_indices=[1])
    assert result.removed_indices == ()
    assert result.text == text


def test_strip_only_touches_whitespace_near_removed_marker() -> None:
    """删除标记只在附近收敛空白；代码缩进、表格对齐、硬换行原样保留。"""

    text = (
        "```\n"
        "    indented\n"
        "```\n"
        "\n"
        "| a | b |\n"
        "|---|---|\n"
        "| 1 | 2 |\n"
        "\n"
        "考勤见 [2]。\n"
        "\n"
        "结尾硬换行  \n"
        "下一行。"
    )
    result = strip_unkept_markers(text, evidence_count=2, kept_indices=[])
    assert result.removed_indices == (2,)
    assert "[2]" not in result.text
    assert "考勤见。" in result.text
    assert "\n    indented\n" in result.text  # 4 空格缩进未被压成 1 空格
    assert "| a | b |" in result.text and "|---|---|" in result.text
    assert "结尾硬换行  \n" in result.text  # 两空格硬换行保留


# ---- 事实句识别 ----


def test_find_school_fact_sentences_labels_and_spans() -> None:
    """只挑出命中学校事实载体的句子，并给出规则名与可替换区间。"""

    text = "食堂今天正常开放。门禁时间为23:00。请假需提前3天提交申请。"
    facts = find_school_fact_sentences(text)
    labels = [fact.rule for fact in facts]
    assert "clock_time" in labels
    assert "time_limit" in labels
    assert len(facts) == 2
    for fact in facts:
        assert text[fact.start:fact.end] == fact.text


def test_find_school_fact_sentences_ignores_neutral_text() -> None:
    assert find_school_fact_sentences("这里没有任何具体学校事实。") == []


# ---- 证据绑定判定 ----


def test_decide_binding_unique_best() -> None:
    decision = decide_binding([0.8, 0.5])
    assert decision.bound is True
    assert decision.index == 1
    assert decision.reason == "bound"


def test_decide_binding_below_threshold() -> None:
    decision = decide_binding([BIND_MIN_SIMILARITY - 0.01, 0.2])
    assert decision.bound is False
    assert decision.reason == "below_threshold"


def test_decide_binding_margin_too_small() -> None:
    decision = decide_binding([0.8, 0.8 - BIND_MIN_MARGIN / 2])
    assert decision.bound is False
    assert decision.reason == "ambiguous_margin"


def test_decide_binding_tie_is_ambiguous() -> None:
    assert decide_binding([0.8, 0.8]).bound is False


def test_decide_binding_single_evidence() -> None:
    decision = decide_binding([0.75])
    assert decision.bound is True
    assert decision.index == 1


# ---- async 定稿入口 ----


@pytest.mark.asyncio
async def test_finalize_binds_unique_evidence_when_zero_markers() -> None:
    """零引用 + 学校事实 + 唯一可靠证据 → 句末补真实 [1] 并保留 citation。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。"), ev("c2", "食堂开放时间。")]
    checker = StubChecker(similarity_rows=[[0.92, 0.18]])
    outcome = await finalize_kb_answer(
        "宿舍门禁时间为23:00。", evidence, checker=checker,
    )
    assert "[1]" in outcome.text
    assert "[2]" not in outcome.text
    assert outcome.kept_indices == [1]
    assert len(outcome.added_bindings) == 1
    binding = outcome.added_bindings[0]
    assert binding.evidence_index == 1
    assert binding.similarity == pytest.approx(0.92)
    assert binding.margin == pytest.approx(0.74)
    assert binding.fact_rule == "clock_time"
    assert outcome.unbound_facts == ()
    assert outcome.original_cited == ()


@pytest.mark.asyncio
async def test_finalize_fail_closed_when_no_reliable_evidence() -> None:
    """零引用 + 学校事实 + 无可靠证据 → 事实句改明确说明，不伪造引用。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.6]])
    outcome = await finalize_kb_answer(
        "宿舍门禁时间为23:00。", evidence, checker=checker,
    )
    assert UNBOUND_FACT_REPLACEMENT in outcome.text
    assert "23:00" not in outcome.text
    assert "[1]" not in outcome.text
    assert outcome.kept_indices == []
    assert len(outcome.unbound_facts) == 1


@pytest.mark.asyncio
async def test_finalize_strips_marker_removed_by_semantic_check() -> None:
    """已有标记经语义剔除后，同步从正文删除该标记。"""

    evidence = [ev("c1", "请假需审批。"), ev("c2", "考勤时间。")]
    checker = StubChecker(irrelevant={"c2"})
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。考勤见 [2]。", evidence, checker=checker,
    )
    assert outcome.kept_indices == [1]
    assert "[2]" not in outcome.text
    assert "[1]" in outcome.text
    assert outcome.stripped_indices == (2,)
    assert len(outcome.removed_verdicts) == 1
    assert checker.similarity_calls == []  # 已有标记时不触发 A2 绑定


@pytest.mark.asyncio
async def test_finalize_skips_binding_when_any_marker_exists() -> None:
    """正文已有有效标记时，不进入 A2（哪怕还有未标记事实句）。"""

    evidence = [ev("c1", "请假需审批。")]
    checker = StubChecker(similarity_rows=[[0.99]])
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。门禁时间为23:00。", evidence, checker=checker,
    )
    assert checker.similarity_calls == []
    assert outcome.added_bindings == ()
    assert "23:00" in outcome.text


@pytest.mark.asyncio
async def test_finalize_without_checker_leaves_answer_unchanged() -> None:
    """未注入 checker（开发/测试替身）时不绑定也不 fail-closed，仅按正文解析。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。")]
    outcome = await finalize_kb_answer(
        "宿舍门禁时间为23:00。", evidence, checker=None,
    )
    assert outcome.text == "宿舍门禁时间为23:00。"
    assert outcome.kept_indices == []
    assert outcome.added_bindings == ()


@pytest.mark.asyncio
async def test_finalize_binding_demoted_when_recheck_rejects() -> None:
    """补出的 [1] 若再校验被判无关，则回退 fail-closed（不留伪造引用）。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.95]], irrelevant={"c1"})
    outcome = await finalize_kb_answer(
        "宿舍门禁时间为23:00。", evidence, checker=checker,
    )
    assert outcome.kept_indices == []
    assert outcome.added_bindings == ()
    assert UNBOUND_FACT_REPLACEMENT in outcome.text
    assert "[1]" not in outcome.text
    assert len(outcome.unbound_facts) == 1


class _KeywordEmbedder:
    """按主题关键词构造确定性向量（门禁 vs 请假），供真实 checker 用。"""

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        rows: list[list[float]] = []
        for value in texts:
            dorm = 1.0 if ("门禁" in value or "23:00" in value) else 0.0
            leave = 1.0 if ("请假" in value or "3天" in value) else 0.0
            rows.append([dorm, leave, 0.1])
        return rows


@pytest.mark.asyncio
async def test_consecutive_school_facts_bind_to_their_own_sentence() -> None:
    """连续两句学校事实：补出的 [k] 落在各自句末标点前，局部上下文不串句。

    回归独立审查 Major-1：标记放在句末标点之后会被 ``RefSemanticChecker``
    归到下一句，导致第一条事实的二次校验误判无关并被 fail-closed。
    """

    evidence = [
        ev("c1", "宿舍门禁时间为23:00。"),
        ev("c2", "请假需提前3天提交。"),
    ]
    checker = RefSemanticChecker(embedder=_KeywordEmbedder(), min_similarity=0.7)
    answer = "宿舍门禁时间为23:00。请假需提前3天提交申请。"
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)

    # 标记在句末标点之前，且两句各自绑定到对应证据。
    assert outcome.text == "宿舍门禁时间为23:00[1]。请假需提前3天提交申请[2]。"
    assert outcome.kept_indices == [1, 2]
    assert [binding.evidence_index for binding in outcome.added_bindings] == [1, 2]
    assert outcome.unbound_facts == ()

    # 真实分句逻辑下，[1] 的局部上下文只含门禁句，[2] 只含请假句。
    contexts = {
        context.index: context
        for context in local_reference_contexts(outcome.text, len(evidence))
    }
    assert "门禁" in contexts[1].text and "请假" not in contexts[1].text
    assert "请假" in contexts[2].text and "门禁" not in contexts[2].text


# ---- fail-open 包装 ----


class _RaisingChecker:
    """check / similarity 都抛异常，用于验证 fail-open 降级。"""

    min_similarity = BIND_MIN_SIMILARITY

    async def similarity_to_evidence(
        self, texts: list[str], evidence: Sequence[ChatEvidence],
    ) -> list[list[float]]:
        raise RuntimeError("similarity boom")

    async def check(
        self, answer_text: str, evidence: Sequence[ChatEvidence],
    ) -> RefCheckResult:
        raise RuntimeError("check boom")


@pytest.mark.asyncio
async def test_failopen_keeps_text_and_citations_on_check_error() -> None:
    """已有引用时 checker 抛异常：保留原正文与正文可解析 citation，并回调告警。"""

    evidence = [ev("c1", "请假需审批。"), ev("c2", "考勤时间。")]
    errors: list[BaseException] = []
    outcome = await finalize_with_failopen(
        "请假需审批 [1]。考勤见 [2]。",
        evidence,
        checker=_RaisingChecker(),
        on_error=errors.append,
    )
    assert outcome.text == "请假需审批 [1]。考勤见 [2]。"
    assert outcome.kept_indices == [1, 2]
    assert len(errors) == 1


@pytest.mark.asyncio
async def test_failopen_keeps_text_on_similarity_error() -> None:
    """零引用事实句在相似度计算阶段异常：fail-open 保留原正文，不 fail-closed。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。")]
    outcome = await finalize_with_failopen(
        "宿舍门禁时间为23:00。", evidence, checker=_RaisingChecker(),
    )
    assert outcome.text == "宿舍门禁时间为23:00。"
    assert outcome.kept_indices == []
    assert outcome.added_bindings == ()
    assert outcome.unbound_facts == ()


# ---- 观测生成 ----


@pytest.mark.asyncio
async def test_observations_for_strip_and_irrelevant() -> None:
    """标记删除 + 语义剔除：生成 ref_stripped/ref_irrelevant 事件与 ref_semantics span。"""

    evidence = [ev("c1", "请假需审批。"), ev("c2", "考勤时间。")]
    checker = StubChecker(irrelevant={"c2"})
    answer = "请假需审批 [1]。考勤见 [2]。"
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    guards, spans = build_finalize_observations(
        outcome, answer_text=answer, evidence=evidence, min_similarity=0.7,
    )
    assert [g.rule for g in guards] == ["output.ref_stripped", "output.ref_irrelevant"]
    assert [name for name, _ in spans] == ["ref_semantics"]
    attrs = spans[0][1]
    assert attrs["removed"] == 1
    assert attrs["removed_indices"] == "2"
    assert attrs["min_similarity"] == 0.7


@pytest.mark.asyncio
async def test_observations_for_bind_and_unbound() -> None:
    """补引用路径：生成 ref_bound 事件与 ref_bind span（unbound=0）。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。"), ev("c2", "食堂开放时间。")]
    checker = StubChecker(similarity_rows=[[0.92, 0.18]])
    answer = "宿舍门禁时间为23:00。"
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    guards, spans = build_finalize_observations(
        outcome, answer_text=answer, evidence=evidence, min_similarity=0.7,
    )
    assert [g.rule for g in guards] == ["output.ref_bound"]
    assert guards[0].action == "allow"
    assert [name for name, _ in spans] == ["ref_bind"]
    attrs = spans[0][1]
    assert attrs["bound_count"] == 1
    assert attrs["bound_indices"] == "1"
    assert attrs["unbound_fact_count"] == 0


@pytest.mark.asyncio
async def test_observations_for_unbound_fact() -> None:
    """fail-closed 路径：生成 ref_unbound_fact 事件与 ref_bind span（bound=0）。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.6]])
    answer = "宿舍门禁时间为23:00。"
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    guards, spans = build_finalize_observations(
        outcome, answer_text=answer, evidence=evidence, min_similarity=0.7,
    )
    assert [g.rule for g in guards] == ["output.ref_unbound_fact"]
    assert guards[0].action == "redact"
    assert [name for name, _ in spans] == ["ref_bind"]
    attrs = spans[0][1]
    assert attrs["bound_count"] == 0
    assert attrs["unbound_fact_count"] == 1
