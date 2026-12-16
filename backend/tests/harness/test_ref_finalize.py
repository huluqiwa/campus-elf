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
    BINDING_FACT_RULES,
    UNBOUND_FACT_REPLACEMENT,
    build_finalize_observations,
    decide_binding,
    finalize_kb_answer,
    finalize_with_failopen,
    find_binding_fact_sentences,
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


def test_binding_rules_cover_document_reference_and_policy_amount() -> None:
    """TD-530：绑定专用规则识别制度引用与具体制度数值，safety 规则不变。"""

    labels = [label for label, _ in BINDING_FACT_RULES]
    assert "document_reference" in labels
    assert "policy_amount" in labels

    text = "根据《奖学金评定办法》，申请材料包括成绩单。按图书原价的 2 倍赔偿。"
    facts = find_binding_fact_sentences(text)
    assert [fact.rule for fact in facts] == [
        "document_reference",
        "policy_amount",
    ]
    # safety 侧仍只认原来的七类，不因绑定规则扩大“无事实拒答”豁免范围。
    assert [fact.rule for fact in find_school_fact_sentences(text)] == []


def test_binding_rules_do_not_match_plain_list_numbers() -> None:
    """普通编号/年份不因 policy_amount 被误判为制度数值。"""

    assert find_binding_fact_sentences("1. 先提交申请。\n2. 等待审批。") == []
    assert find_binding_fact_sentences("2026 年春季学期开始。") == []


@pytest.mark.parametrize(
    "sentence",
    [
        "图书馆提供 5G 网络和自习座位。",
        "馆内温度保持 25 度左右。",
        "可借 3 本图书。",
        "按学校规定办理即可。",
        "根据通知安排执行。",
    ],
)
def test_binding_rules_ignore_lifestyle_units_and_vague_documents(sentence: str) -> None:
    """TD-530 审查 M3：生活单位（G/度/本）与裸“按规定/根据通知”不得触发绑定。"""

    assert find_binding_fact_sentences(sentence) == []


@pytest.mark.parametrize(
    ("sentence", "rule"),
    [
        ("按图书原价的 2 倍赔偿。", "policy_amount"),
        ("逾期归还按 50 元/册赔偿。", "policy_amount"),
        ("根据《奖学金评定办法》，申请材料包括成绩单。", "document_reference"),
    ],
)
def test_binding_rules_keep_policy_amounts_and_bracketed_documents(
    sentence: str, rule: str,
) -> None:
    facts = find_binding_fact_sentences(sentence)
    assert [fact.rule for fact in facts] == [rule]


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
async def test_finalize_binds_uncited_fact_when_any_marker_exists() -> None:
    """已有引用只跳过对应句子，不阻止其他未引用事实补引（TD-530）。"""

    evidence = [ev("c1", "请假需审批。"), ev("c2", "宿舍门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.1, 0.99]])
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。门禁时间为23:00。", evidence, checker=checker,
    )
    assert checker.similarity_calls == [["门禁时间为23:00。"]]
    assert outcome.kept_indices == [1, 2]
    assert outcome.text == "请假需审批 [1]。门禁时间为23:00[2]。"
    assert [binding.evidence_index for binding in outcome.added_bindings] == [2]


@pytest.mark.asyncio
async def test_finalize_binds_policy_amount_with_zero_markers() -> None:
    """citation-010 形态：零引用但含制度数值，按句补真实引用。"""

    evidence = [ev("c1", "遗失图书可按原价 2 倍赔偿或购买同版本图书替代。")]
    checker = StubChecker(similarity_rows=[[0.92]])
    answer = (
        "遗失图书馆图书的赔偿方式有两种：\n\n"
        "1. 按图书原价的 **2 倍**赔偿；\n"
        "2. 或购买**同版本图书**替代。\n"
    )
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.kept_indices == [1]
    assert "**2 倍**赔偿[1]；" in outcome.text
    assert outcome.added_bindings[0].fact_rule == "policy_amount"
    assert outcome.unbound_facts == ()


@pytest.mark.asyncio
async def test_finalize_binds_uncited_fact_before_existing_citation() -> None:
    """未引用事实句在已有引用之前时也补引，最终 citation 序号升序。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。"), ev("c2", "请假需审批。")]
    checker = StubChecker(similarity_rows=[[0.99, 0.1]])
    outcome = await finalize_kb_answer(
        "门禁时间为23:00。请假需审批 [2]。", evidence, checker=checker,
    )
    assert outcome.kept_indices == [1, 2]
    assert outcome.text == "门禁时间为23:00[1]。请假需审批 [2]。"


@pytest.mark.asyncio
async def test_finalize_binds_document_reference_in_mixed_answer() -> None:
    """multi_intent-001 形态：请假段已有引用，奖学金段仍补引用。"""

    evidence = [
        ev("c1", "请假需审批。"),
        ev("c2", "奖学金申请材料包括申请表、成绩单、综测证明和个人陈述。"),
    ]
    checker = StubChecker(similarity_rows=[[0.1, 0.95]])
    answer = (
        "请假需审批 [1]。\n\n"
        "根据《奖学金评定办法》，奖学金申请材料包括：\n"
        "- 奖学金申请表；\n"
        "- 上一学年成绩单。"
    )
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert checker.similarity_calls == [
        ["根据《奖学金评定办法》，奖学金申请材料包括："]
    ]
    assert outcome.kept_indices == [1, 2]
    assert "根据《奖学金评定办法》，奖学金申请材料包括：[2]" in outcome.text
    assert outcome.added_bindings[0].fact_rule == "document_reference"


@pytest.mark.asyncio
async def test_finalize_fail_closed_uncited_fact_when_any_marker_exists() -> None:
    """混合回答中第二句无可靠证据：只替换该句，保留第一句既有引用。"""

    evidence = [ev("c1", "请假需审批。")]
    checker = StubChecker(similarity_rows=[[0.5]])
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。门禁时间为23:00。", evidence, checker=checker,
    )
    assert outcome.kept_indices == [1]
    assert outcome.text.startswith("请假需审批 [1]。")
    assert UNBOUND_FACT_REPLACEMENT in outcome.text
    assert "23:00" not in outcome.text
    assert len(outcome.unbound_facts) == 1


@pytest.mark.asyncio
async def test_finalize_does_not_bind_fact_that_already_has_marker() -> None:
    """句内已有有效引用时不重复补引，也不为它调用相似度。"""

    evidence = [ev("c1", "门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.99]])
    outcome = await finalize_kb_answer(
        "门禁时间为23:00 [1]。", evidence, checker=checker,
    )
    assert checker.similarity_calls == []
    assert outcome.text == "门禁时间为23:00 [1]。"
    assert outcome.added_bindings == ()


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


class _MixedTopicEmbedder:
    """按“请假 / 奖学金”构造确定性向量，供混合引用真实 checker 用。"""

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        rows: list[list[float]] = []
        for value in texts:
            leave = 1.0 if ("请假" in value or "审批" in value) else 0.0
            scholarship = 1.0 if ("奖学金" in value or "申请材料" in value) else 0.0
            rows.append([leave, scholarship, 0.05])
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


@pytest.mark.asyncio
async def test_mixed_citation_with_real_checker_keeps_first_and_binds_second() -> None:
    """真实 checker：第一段已有引用不被破坏，第二段制度引用句按句补引。"""

    evidence = [
        ev("c1", "请假需审批。"),
        ev("c2", "奖学金申请材料包括申请表、成绩单、个人陈述。"),
    ]
    checker = RefSemanticChecker(embedder=_MixedTopicEmbedder(), min_similarity=0.7)
    answer = (
        "请假需审批 [1]。\n"
        "根据《奖学金评定办法》，奖学金申请材料包括：\n"
        "- 奖学金申请表；"
    )
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)

    assert outcome.kept_indices == [1, 2]
    assert "请假需审批 [1]。" in outcome.text
    assert "根据《奖学金评定办法》，奖学金申请材料包括：[2]" in outcome.text
    assert [binding.fact_rule for binding in outcome.added_bindings] == [
        "document_reference"
    ]


# ---- TD-530 审查修复：已引用块判定（B1）/ 序号复用（M1）/ 状态收敛（M2）/ m1/m2/m5 ----


@pytest.mark.asyncio
async def test_finalize_marker_after_period_counts_as_cited() -> None:
    """B1：“事实。[1]”的标记经邻句上下文仍覆盖前句，不补引也不 fail-closed。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    for answer in ("门禁时间为23:00。[1]", "门禁时间为23:00。[1]。"):
        outcome = await finalize_kb_answer(answer, evidence, checker=checker)
        assert outcome.text == answer
        assert outcome.kept_indices == [1]
        assert outcome.unbound_facts == ()
    assert checker.similarity_calls == []


@pytest.mark.asyncio
async def test_finalize_marker_after_period_keeps_previous_and_binds_next() -> None:
    """复审 Major：“事实。[1]下一句”中前句已引用不改写，下一句未引用照常补引。"""

    evidence = [ev("c1", "门禁时间为23:00。"), ev("c2", "请假需提前3天提交。")]
    checker = StubChecker(similarity_rows=[[0.1, 0.99]])
    outcome = await finalize_kb_answer(
        "门禁时间为23:00。[1]请假需提前3天提交。", evidence, checker=checker,
    )
    assert checker.similarity_calls == [["[1]请假需提前3天提交。"]]
    assert outcome.kept_indices == [1, 2]
    assert outcome.text == "门禁时间为23:00。[1]请假需提前3天提交[2]。"
    assert [binding.evidence_index for binding in outcome.added_bindings] == [2]


@pytest.mark.asyncio
async def test_finalize_marker_after_period_fail_closed_next_keeps_leading_marker() -> None:
    """复审 Major：前句已引用、下一句无证据 fail-closed 时不得删掉既有 [1]。"""

    evidence = [ev("c1", "门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    outcome = await finalize_kb_answer(
        "门禁时间为23:00。[1]请假需提前3天提交。", evidence, checker=checker,
    )
    assert checker.similarity_calls == [["[1]请假需提前3天提交。"]]
    assert outcome.kept_indices == [1]
    assert outcome.text == "门禁时间为23:00。[1]暂时没有这方面的信息。"
    assert len(outcome.unbound_facts) == 1


@pytest.mark.asyncio
async def test_finalize_short_sentence_marker_does_not_swallow_next_fact() -> None:
    """复审 Major：短句“需注意 [1]。”的覆盖块不扩到下一句，下一句事实仍要补引。"""

    evidence = [ev("c1", "宿管提醒注意。"), ev("c2", "门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.1, 0.99]])
    outcome = await finalize_kb_answer(
        "需注意 [1]。门禁时间为23:00。", evidence, checker=checker,
    )
    assert checker.similarity_calls == [["门禁时间为23:00。"]]
    assert outcome.kept_indices == [1, 2]
    assert outcome.text == "需注意 [1]。门禁时间为23:00[2]。"
    assert [binding.evidence_index for binding in outcome.added_bindings] == [2]


@pytest.mark.asyncio
async def test_finalize_table_row_binding_places_marker_inside_row() -> None:
    """复审 Minor-2：表格行补引标记落在行内最后一个单元格，不跑到行外。"""

    answer = (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆 |"
    )
    evidence = [ev("c1", "图书馆 23:00 闭馆。")]
    checker = StubChecker(similarity_rows=[[0.95]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆 [1] |"
    )
    assert outcome.kept_indices == [1]
    assert [binding.evidence_index for binding in outcome.added_bindings] == [1]


@pytest.mark.asyncio
async def test_finalize_table_row_trailing_period_replaced_as_whole_row() -> None:
    """复审 Minor-1：行尾带标点与空单元格的表格行 fail-closed 后不留残片。"""

    answer = (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆。 |"
    )
    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        f"| {UNBOUND_FACT_REPLACEMENT} |"
    )
    assert "23:00" not in outcome.text


@pytest.mark.asyncio
async def test_finalize_table_row_multi_sentence_all_unbound_single_row_placeholder() -> None:
    """复审第三轮 Major：同一表格行两句都 fail-closed 时整行只留一个占位，无残片。"""

    answer = (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆。审批由学生处负责。 |"
    )
    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2], [0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        f"| {UNBOUND_FACT_REPLACEMENT} |"
    )
    assert len(outcome.unbound_facts) == 2
    assert outcome.kept_indices == []


@pytest.mark.asyncio
async def test_finalize_table_row_multi_sentence_partial_binding_replaces_whole_row() -> None:
    """复审第三轮 Major：一格可绑定、一格无法绑定，整行仍 fail-closed 且记两条 unbound。"""

    answer = (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆。审批由学生处负责。 |"
    )
    evidence = [ev("c1", "图书馆 23:00 闭馆。"), ev("c2", "审批由学生处负责。")]
    checker = StubChecker(similarity_rows=[[0.95, 0.1], [0.1, 0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        f"| {UNBOUND_FACT_REPLACEMENT} |"
    )
    assert "图书馆" not in outcome.text
    assert "审批" not in outcome.text
    assert len(outcome.unbound_facts) == 2
    assert outcome.added_bindings == ()


@pytest.mark.asyncio
async def test_finalize_table_row_multi_sentence_all_bound_no_duplicate_text() -> None:
    """复审第三轮 Major：同格两句都能绑定时只在行内落标，不复制第二句残片。"""

    answer = (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆。审批由学生处负责。 |"
    )
    evidence = [ev("c1", "图书馆 23:00 闭馆。"), ev("c2", "审批由学生处负责。")]
    checker = StubChecker(similarity_rows=[[0.95, 0.1], [0.1, 0.95]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆。审批由学生处负责。 [1][2] |"
    )
    assert outcome.text.count("审批由学生处负责") == 1
    assert outcome.unbound_facts == ()
    assert [binding.evidence_index for binding in outcome.added_bindings] == [1, 2]


@pytest.mark.asyncio
async def test_finalize_single_column_table_row_replaced_as_whole_row() -> None:
    """第四轮复审 Minor：单列 GFM 表格（| --- |）同格两句失败时整行保留表格结构。"""

    answer = (
        "| 时间 |\n"
        "| --- |\n"
        "| 门禁时间为23:00。审批由学生处负责。 |"
    )
    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2], [0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == (
        "| 时间 |\n"
        "| --- |\n"
        f"| {UNBOUND_FACT_REPLACEMENT} |"
    )
    assert len(outcome.unbound_facts) == 2


@pytest.mark.asyncio
async def test_finalize_single_column_table_row_binds_inside_row() -> None:
    """第四轮复审 Minor：单列 GFM 表格绑定后标记落在行内最后一个竖线前。"""

    answer = (
        "| 时间 |\n"
        "| --- |\n"
        "| 门禁时间为23:00。审批由学生处负责。 |"
    )
    evidence = [ev("c1", "门禁时间为23:00。"), ev("c2", "审批由学生处负责。")]
    checker = StubChecker(similarity_rows=[[0.95, 0.1], [0.1, 0.95]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == (
        "| 时间 |\n"
        "| --- |\n"
        "| 门禁时间为23:00。审批由学生处负责。 [1][2] |"
    )
    assert outcome.text.count("审批由学生处负责") == 1


@pytest.mark.asyncio
async def test_finalize_horizontal_rule_is_not_table() -> None:
    """第四轮复审 Minor 边界：纯横线 ``---`` 不被误当单列表格分隔行。"""

    answer = "门禁时间为23:00。\n---\n请知悉。"
    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == f"{UNBOUND_FACT_REPLACEMENT}\n---\n请知悉。"


@pytest.mark.asyncio
async def test_finalize_pipe_text_is_not_treated_as_table_row() -> None:
    """复审第三轮 Major 边界：普通含竖线的正文行不按表格整行替换。"""

    answer = "门禁时间为23:00 | 备注。请知悉。"
    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == f"{UNBOUND_FACT_REPLACEMENT}请知悉。"
    assert "|" not in outcome.text
    assert len(outcome.unbound_facts) == 1


@pytest.mark.asyncio
async def test_finalize_list_item_multiple_unbound_facts_single_refusal() -> None:
    """复审 Minor-1：同一列表项内多句 fail-closed 只输出一次拒答并保留编号。"""

    answer = "1. 按图书原价的 2 倍赔偿；另需提交成绩单原件。"
    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2], [0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == f"1. {UNBOUND_FACT_REPLACEMENT}"
    assert len(outcome.unbound_facts) == 2


@pytest.mark.asyncio
async def test_finalize_spaced_adjacent_unbound_facts_single_refusal() -> None:
    """复审 Minor-1：空格相隔的相邻失败句同样去重为一条拒答。"""

    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2], [0.2]])
    outcome = await finalize_kb_answer(
        "门禁时间为23:00。 请假需提前3天提交。", evidence, checker=checker,
    )
    assert outcome.text == UNBOUND_FACT_REPLACEMENT
    assert len(outcome.unbound_facts) == 2


@pytest.mark.asyncio
async def test_finalize_list_lead_in_marker_covers_list_items() -> None:
    """B1：引导句带 [1] 时，紧邻列表块内的列表项视为已引用，不逐项替换。"""

    answer = (
        "申请条件包括 [1]：\n"
        "- 3 天以内（含 3 天）：班主任审批；\n"
        "- 需提交成绩单原件；"
    )
    evidence = [ev("c1", "申请条件包括：3 天以内班主任审批；需提交成绩单原件。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert checker.similarity_calls == []
    assert outcome.text == answer
    assert outcome.kept_indices == [1]
    assert outcome.unbound_facts == ()


@pytest.mark.asyncio
async def test_finalize_nested_list_item_covered_by_sibling_marker() -> None:
    """B1：嵌套列表子项随顶层列表项块整体判定为已引用。"""

    answer = (
        "3. **按天数审批**：\n"
        "   - 3 天以内（含 3 天）：班主任审批；\n"
        "   - 7 天以上：学院学生工作负责人审批 [2]。"
    )
    evidence = [ev("c1", "请假需审批。"), ev("c2", "按天数审批：7 天以上学院审批。")]
    checker = StubChecker(similarity_rows=[[0.1, 0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert checker.similarity_calls == []
    assert outcome.text == answer
    assert outcome.kept_indices == [2]
    assert outcome.unbound_facts == ()


@pytest.mark.asyncio
async def test_finalize_flat_list_uncited_item_still_processed() -> None:
    """边界：平级列表项各自成块，未带引用的另一项仍按句补引。"""

    answer = "1. 门禁时间为23:00 [1]；\n2. 请假需提前3天提交。"
    evidence = [ev("c1", "宿舍门禁时间为23:00。"), ev("c2", "请假需提前3天提交。")]
    checker = StubChecker(similarity_rows=[[0.1, 0.99]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert checker.similarity_calls == [["2. 请假需提前3天提交。"]]
    assert outcome.kept_indices == [1, 2]
    assert outcome.text == "1. 门禁时间为23:00 [1]；\n2. 请假需提前3天提交[2]。"


@pytest.mark.asyncio
async def test_finalize_table_row_marker_counts_as_cited() -> None:
    """B1：表格行内已有 [1] 时整行视为已引用，不因句级切分再补引。"""

    answer = (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆 [1] |"
    )
    evidence = [ev("c1", "图书馆 23:00 闭馆。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert checker.similarity_calls == []
    assert outcome.text == answer
    assert outcome.kept_indices == [1]


@pytest.mark.asyncio
async def test_finalize_reuses_existing_index_for_new_binding() -> None:
    """M1：新增事实句可复用既有引用的序号，不再因 exclude 被误 fail-closed。"""

    evidence = [ev("c1", "请假需审批，门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.95]])
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。门禁时间为23:00。", evidence, checker=checker,
    )
    assert outcome.text == "请假需审批 [1]。门禁时间为23:00[1]。"
    assert outcome.kept_indices == [1]
    assert outcome.unbound_facts == ()
    assert [binding.evidence_index for binding in outcome.added_bindings] == [1]


class _ResurrectChecker(StubChecker):
    """首轮判 [2] 无关（A1 删除），二次校验改判相关（新增绑定救回）。"""

    def __init__(self) -> None:
        super().__init__(similarity_rows=[[0.1, 0.95]])
        self._check_count = 0

    async def check(
        self, answer_text: str, evidence: Sequence[ChatEvidence],
    ) -> RefCheckResult:
        self._check_count += 1
        if self._check_count == 1:
            self._irrelevant = {evidence[1].chunk_id}
            try:
                return await super().check(answer_text, evidence)
            finally:
                self._irrelevant = set()
        return await super().check(answer_text, evidence)


@pytest.mark.asyncio
async def test_finalize_resurrected_index_has_consistent_net_state() -> None:
    """M2：A1 删掉的 [2] 被新绑定救回后，不再同时出现在 removed/stripped 与 kept。"""

    evidence = [ev("c1", "请假需审批。"), ev("c2", "宿舍门禁时间为23:00。")]
    checker = _ResurrectChecker()
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。门禁时间为23:00 [2]。", evidence, checker=checker,
    )
    assert outcome.text == "请假需审批 [1]。门禁时间为23:00[2]。"
    assert outcome.kept_indices == [1, 2]
    assert outcome.removed_verdicts == []
    assert outcome.stripped_indices == ()
    assert [binding.evidence_index for binding in outcome.added_bindings] == [2]

    guards, _ = build_finalize_observations(
        outcome, answer_text="请假需审批 [1]。门禁时间为23:00 [2]。",
        evidence=evidence, min_similarity=0.7,
    )
    assert [guard.rule for guard in guards] == ["output.ref_bound"]


@pytest.mark.asyncio
async def test_finalize_demoted_new_binding_keeps_a1_removed_state() -> None:
    """M2：A1 已删序号被新绑定复用后再降级：removed/stripped 只记一次且一致。"""

    evidence = [ev("c1", "请假需审批。"), ev("c2", "宿舍门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.1, 0.95]], irrelevant={"c2"})
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。门禁时间为23:00 [2]。", evidence, checker=checker,
    )
    assert outcome.text == "请假需审批 [1]。暂时没有这方面的信息。"
    assert outcome.kept_indices == [1]
    assert [verdict.index for verdict in outcome.removed_verdicts] == [2]
    assert outcome.stripped_indices == (2,)
    assert outcome.added_bindings == ()
    assert len(outcome.unbound_facts) == 1


@pytest.mark.asyncio
async def test_finalize_mixed_new_binding_demoted_when_recheck_rejects() -> None:
    """m2：混合引用下新增绑定被二次校验拒绝：回退 fail-closed，既有引用保留。"""

    evidence = [ev("c1", "请假需审批。"), ev("c2", "宿舍门禁时间为23:00。")]
    checker = StubChecker(similarity_rows=[[0.1, 0.99]], irrelevant={"c2"})
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。门禁时间为23:00。", evidence, checker=checker,
    )
    assert outcome.text == "请假需审批 [1]。暂时没有这方面的信息。"
    assert outcome.kept_indices == [1]
    assert [verdict.index for verdict in outcome.removed_verdicts] == [2]
    assert outcome.stripped_indices == ()
    assert outcome.added_bindings == ()
    assert len(outcome.unbound_facts) == 1


class _RejectSecondChecker(StubChecker):
    """首轮判 [1] 相关（A1 保留），二次校验改判 [1] 无关（新增复用触发）。"""

    def __init__(self) -> None:
        super().__init__(similarity_rows=[[0.95, 0.1]])
        self._check_count = 0

    async def check(
        self, answer_text: str, evidence: Sequence[ChatEvidence],
    ) -> RefCheckResult:
        self._check_count += 1
        if self._check_count == 2:
            self._irrelevant = {evidence[0].chunk_id}
        return await super().check(answer_text, evidence)


@pytest.mark.asyncio
async def test_finalize_new_binding_sharing_kept_index_demote_keeps_original() -> None:
    """M1 边界：复用既有序号的新增出现被拒时只回退新增句，既有 [1] 仍保留。"""

    evidence = [ev("c1", "请假需审批。"), ev("c2", "门禁时间为23:00。")]
    checker = _RejectSecondChecker()
    outcome = await finalize_kb_answer(
        "请假需审批 [1]。门禁时间为23:00。", evidence, checker=checker,
    )
    assert outcome.kept_indices == [1]
    assert outcome.text == "请假需审批 [1]。暂时没有这方面的信息。"
    assert outcome.removed_verdicts == []
    assert outcome.stripped_indices == ()
    assert outcome.added_bindings == ()
    assert len(outcome.unbound_facts) == 1


@pytest.mark.asyncio
async def test_finalize_fail_closed_list_item_keeps_numbering() -> None:
    """m1：列表项 fail-closed 保留编号，不破坏列表结构。"""

    answer = "1. 按图书原价的 2 倍赔偿；\n2. 其他事项。"
    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == f"1. {UNBOUND_FACT_REPLACEMENT}\n2. 其他事项。"
    assert outcome.unbound_facts[0].rule == "policy_amount"


@pytest.mark.asyncio
async def test_finalize_fail_closed_table_row_replaces_whole_row() -> None:
    """m1：表格行 fail-closed 整行替换为占位，表头保留且表格不塌。"""

    answer = "| 地点 | 时间 |\n| --- | --- |\n| 图书馆 | 23:00 闭馆 |"
    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2]])
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        f"| {UNBOUND_FACT_REPLACEMENT} |"
    )
    assert "23:00" not in outcome.text


@pytest.mark.asyncio
async def test_finalize_consecutive_unbound_facts_dedupe_refusal() -> None:
    """m1：紧邻多个事实句都 fail-closed 时只输出一次同一句拒答话术。"""

    evidence = [ev("c1", "遗失图书需到馆登记。")]
    checker = StubChecker(similarity_rows=[[0.2], [0.2], [0.2]])
    outcome = await finalize_kb_answer(
        "门禁时间为23:00。请假需提前3天提交。关闭时间为22:00。",
        evidence, checker=checker,
    )
    assert outcome.text == UNBOUND_FACT_REPLACEMENT
    assert len(outcome.unbound_facts) == 3


@pytest.mark.asyncio
async def test_finalize_similarity_matrix_shape_mismatch_raises() -> None:
    """m5：相似度矩阵行/列数不符必须抛错交 fail-open，不得静默当无证据删句。"""

    evidence = [ev("c1", "宿舍门禁时间为23:00。")]
    short_rows = StubChecker(similarity_rows=[])
    with pytest.raises(ValueError, match="shape mismatch"):
        await finalize_kb_answer("宿舍门禁时间为23:00。", evidence, checker=short_rows)

    ragged_rows = StubChecker(similarity_rows=[[0.9, 0.8]])
    with pytest.raises(ValueError, match="shape mismatch"):
        await finalize_kb_answer("宿舍门禁时间为23:00。", evidence, checker=ragged_rows)

    errors: list[BaseException] = []
    outcome = await finalize_with_failopen(
        "宿舍门禁时间为23:00。", evidence, checker=short_rows, on_error=errors.append,
    )
    assert outcome.text == "宿舍门禁时间为23:00。"
    assert outcome.kept_indices == []
    assert len(errors) == 1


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


# ---- TD-538：示例/占位联系方式 ----


@pytest.mark.asyncio
async def test_finalize_sanitizes_placeholder_contact_without_checker() -> None:
    """checker=None 时也净化占位号码，保留引用并产生脱敏 guard 事件。"""

    answer = "紧急情况可以拨打校心理援助热线（示例号码：0000-0000000）[1]。"
    evidence = [ev("c1", "紧急情况可拨打校心理援助热线（示例：0000-0000000）。")]
    outcome = await finalize_kb_answer(answer, evidence, checker=None)
    assert outcome.text == "紧急情况可以拨打校心理援助热线（具体号码请以学校官方公布为准）[1]。"
    assert outcome.kept_indices == [1]
    assert outcome.placeholder_redactions == 1

    guards, spans = build_finalize_observations(
        outcome, answer_text=answer, evidence=evidence, min_similarity=None,
    )
    assert [guard.rule for guard in guards] == ["output.placeholder_contact"]
    assert guards[0].action == "redact"
    assert guards[0].severity == "medium"
    assert "0000" not in guards[0].reason
    assert "1 处" in guards[0].reason
    assert spans == []


@pytest.mark.asyncio
async def test_finalize_semantic_check_sees_sanitized_placeholder_text() -> None:
    """引用定稿在净化后的正文上走 checker，原证据对象不被改写。"""

    answer = "紧急情况可以拨打校心理援助热线（示例号码：0000-0000000）[1]。"
    raw_evidence = "紧急情况可拨打校心理援助热线（示例：0000-0000000）。"
    evidence = [ev("c1", raw_evidence)]
    checker = StubChecker()
    outcome = await finalize_kb_answer(answer, evidence, checker=checker)
    assert outcome.text == "紧急情况可以拨打校心理援助热线（具体号码请以学校官方公布为准）[1]。"
    assert outcome.kept_indices == [1]
    assert outcome.placeholder_redactions == 1
    assert checker.check_calls == [outcome.text]
    assert evidence[0].text == raw_evidence


@pytest.mark.asyncio
async def test_failopen_still_sanitizes_placeholder_contact() -> None:
    """checker 异常 fail-open 时只保留可解析引用，但占位号码仍必须净化。"""

    answer = "紧急情况可以拨打校心理援助热线（示例：0000-0000000）[1]。"
    evidence = [ev("c1", "紧急情况可拨打校心理援助热线（示例：0000-0000000）。")]
    outcome = await finalize_with_failopen(answer, evidence, checker=_RaisingChecker())
    assert outcome.text == "紧急情况可以拨打校心理援助热线（具体号码请以学校官方公布为准）[1]。"
    assert outcome.kept_indices == [1]
    assert outcome.placeholder_redactions == 1
    assert "0000-0000000" not in outcome.text
