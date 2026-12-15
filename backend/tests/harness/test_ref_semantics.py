"""M4-AI04 单元测试：引用语义相关性校验（FakeEmbedder，无外部依赖）。

覆盖：parse_cited 解析口径（去重升序+边界）；RefSemanticChecker 三态
（全保留/剔除/零引用不触发嵌入）；余弦纯函数；阈值校验；协议可检。
"""

import pytest

from app.harness.ref_semantics import (
    EmbedPort,
    RefCheckResult,
    RefOccurrenceVerdict,
    RefSemanticChecker,
    RefVerdict,
    cosine_similarity,
    list_item_group_span,
    list_lead_in_block_span,
    local_reference_context_spans,
    local_reference_contexts,
    parse_cited,
    parse_reference_occurrences,
    select_reference_citations,
    unbound_citation_indices,
)
from app.kb.chat_retrieval import ChatEvidence


class FakeEmbedder:
    """可控嵌入替身：按注册表返回向量；记录调用批次。"""

    provider_name = "fake"

    def __init__(self, *, table: dict[str, list[float]], fail: bool = False) -> None:
        self._table = table
        self._fail = fail
        self.calls: list[list[str]] = []

    async def embed(self, texts):  # type: ignore[no-untyped-def]
        self.calls.append(list(texts))
        if self._fail:
            raise RuntimeError("embedder boom")
        return [self._table[text] for text in texts]


def evidence(chunk_id: str, text: str) -> ChatEvidence:
    return ChatEvidence(
        chunk_id=chunk_id, score=0.9, text=text, doc_title="校历",
        section_path="第一章", page_start=3, page_end=3, chunk_type="text",
        version_id="v1",
    )


def _make_checker(
    table: dict[str, list[float]], *, min_similarity: float = 0.4, fail: bool = False,
) -> tuple[RefSemanticChecker, FakeEmbedder]:
    embedder = FakeEmbedder(table=table, fail=fail)
    checker = RefSemanticChecker(embedder=embedder, min_similarity=min_similarity)
    return checker, embedder


# ---- parse_cited ----


def test_parse_cited_dedup_sorted_and_bounds() -> None:
    text = "见 [2] 与 [1]，重复 [2]，超界 [9]（哨兵已剔除，防御性再滤）"
    assert parse_cited(text, evidence_count=3) == [1, 2]


def test_parse_cited_accepts_fullwidth_brackets_digits_and_spacing() -> None:
    """TD-446：正文与评分端使用同一全角/空白标记口径。"""

    text = "见 ［１］、[ 2 ]、［3］。"
    assert parse_cited(text, evidence_count=3) == [1, 2, 3]
    assert parse_cited("畸形 [1］、［2] 不得计入", evidence_count=3) == []


def test_parse_cited_empty_and_zero_evidence() -> None:
    assert parse_cited("没有任何引用", evidence_count=3) == []
    assert parse_cited("见 [1]", evidence_count=0) == []


def test_unbound_citation_indices_reports_markers_missing_from_final_citations() -> None:
    """TD-446：正文标记与最终 citation.index 的差集按升序返回。"""

    assert unbound_citation_indices("见 [1]、[3]、[5]。", 5, [3, 4]) == [1, 5]
    assert unbound_citation_indices("引用 [2]。[4]", 4, [2, 4]) == []
    assert unbound_citation_indices("见 [9]（超界由哨兵处理）", 4, []) == []


def test_parse_reference_occurrences_keeps_each_position_and_bounds() -> None:
    """TD-449：重复、全角与超界标记按出现位置保留，超界防御性过滤。"""

    text = "甲 [1]。乙 ［2］。丙 [1]。丁 [9]。"
    occurrences = parse_reference_occurrences(text, evidence_count=2)

    assert [item.index for item in occurrences] == [1, 2, 1]
    assert [(item.start, item.end) for item in occurrences] == [
        (text.index("[1]"), text.index("[1]") + 3),
        (text.index("［2］"), text.index("［2］") + 3),
        (text.index("[1]", text.index("[1]") + 1), text.index("[1]", text.index("[1]") + 1) + 3),
    ]


def test_local_reference_contexts_use_each_sentence_without_markers() -> None:
    """TD-449：多主题答案按句提取，不复用整段混合向量。"""

    answer = "差旅报销需提交申请 [1]。宿舍门禁在 22:30 关闭 [2]。"
    contexts = local_reference_contexts(answer, evidence_count=2)

    assert [(item.index, item.mode, item.text) for item in contexts] == [
        (1, "sentence", "差旅报销需提交申请。"),
        (2, "sentence", "宿舍门禁在 22:30 关闭。"),
    ]


def test_local_reference_contexts_expand_short_reference_sentence() -> None:
    """TD-449：引用尾注句过短时，纳入同段相邻句以保留指代对象。"""

    answer = "差旅报销需要发票和审批单。详见 [1]。"
    contexts = local_reference_contexts(answer, evidence_count=1)

    assert len(contexts) == 1
    assert contexts[0].mode == "neighbor_sentence"
    assert contexts[0].text == "差旅报销需要发票和审批单。详见。"


def test_local_reference_contexts_keep_markdown_list_item() -> None:
    """TD-449：列表项包含续行，只取当前项而不串入下一项。"""

    answer = "办理步骤：\n- 提交申请 [1]\n  附上发票。\n- 等待审批。"
    contexts = local_reference_contexts(answer, evidence_count=1)

    assert len(contexts) == 1
    assert contexts[0].mode == "list_item"
    assert contexts[0].text == "- 提交申请\n  附上发票。"


def test_local_reference_contexts_merge_list_lead_in_with_following_list() -> None:
    """TD-458：列表引导句上的标记并入紧邻列表块，覆盖真正的答案要点。"""

    answer = (
        "根据学校知识库，奖学金申请条件包括 [2]：\n"
        "- 全日制在校本科生，上一学年无不及格课程；\n"
        "- 综合素质测评排名本专业前 30%；\n"
        "- 无记过及以上处分。"
    )
    contexts = local_reference_contexts(answer, evidence_count=3)

    assert len(contexts) == 1
    assert contexts[0].mode == "paragraph"
    assert contexts[0].text == (
        "根据学校知识库，奖学金申请条件包括：\n"
        "- 全日制在校本科生，上一学年无不及格课程；\n"
        "- 综合素质测评排名本专业前 30%；\n"
        "- 无记过及以上处分。"
    )


def test_local_reference_contexts_list_lead_in_stops_before_unrelated_block() -> None:
    """TD-458：列表块在首个非列表非缩进行处截止，不并入无关后续内容。"""

    answer = (
        "奖学金申请条件包括 [1]：\n"
        "- 条件A\n"
        "- 条件B\n\n"
        "宿舍门禁在 22:30 关闭 [2]。"
    )
    contexts = local_reference_contexts(answer, evidence_count=2)

    assert contexts[0].index == 1
    assert contexts[0].mode == "paragraph"
    assert "条件B" in contexts[0].text
    assert "宿舍门禁" not in contexts[0].text
    assert contexts[1].index == 2
    assert contexts[1].mode == "paragraph"
    assert contexts[1].text == "宿舍门禁在 22:30 关闭。"


def test_local_reference_contexts_list_lead_in_allows_single_blank_line() -> None:
    """TD-458：引导句与列表之间允许至多一个空行（Markdown 宽松排版）。"""

    answer = "申请材料如下 [1]：\n\n- 身份证\n- 成绩单"
    context = local_reference_contexts(answer, evidence_count=1)[0]

    assert context.mode == "paragraph"
    assert "申请材料如下：" in context.text
    assert "身份证" in context.text and "成绩单" in context.text


def test_local_reference_contexts_list_lead_in_tolerates_whitespace_only_blank_line() -> None:
    """TD-458：仅含空格/Tab 的空白行也视作空行，不阻断引导句与列表合并（审查 Minor #4）。"""

    answer = "申请材料如下 [1]：\n \t\n- 身份证\n- 成绩单"
    context = local_reference_contexts(answer, evidence_count=1)[0]

    assert context.mode == "paragraph"
    assert "申请材料如下：" in context.text
    assert "身份证" in context.text and "成绩单" in context.text


def test_local_reference_contexts_lead_in_without_list_falls_back_to_sentence() -> None:
    """TD-458：冒号句后不是列表时，不误并后续正文，仍按普通句处理。"""

    answer = "注意事项 [1]：\n这是一段普通说明。"
    context = local_reference_contexts(answer, evidence_count=1)[0]

    assert context.mode == "sentence"
    assert context.text == "注意事项："


def test_local_reference_contexts_marker_inside_list_item_unaffected() -> None:
    """TD-458 回归：列表项内部的标记仍走 list_item，不触发引导句合并。"""

    answer = "申请条件：\n- 条件一 [1]\n- 条件二"
    context = local_reference_contexts(answer, evidence_count=1)[0]

    assert context.mode == "list_item"
    assert context.text == "- 条件一"


def test_local_reference_contexts_include_table_header_and_current_row_only() -> None:
    """TD-449：表格引用携带表头解释，不混入其他数据行。"""

    answer = (
        "| 项目 | 要求 |\n"
        "|---|---|\n"
        "| 报销 | 需要发票 [1] |\n"
        "| 门禁 | 22:30 关闭 [2] |"
    )
    contexts = local_reference_contexts(answer, evidence_count=2)

    assert [(item.index, item.mode, item.text) for item in contexts] == [
        (
            1,
            "table",
            "| 项目 | 要求 |\n|---|---|\n| 报销 | 需要发票 |",
        ),
        (
            2,
            "table",
            "| 项目 | 要求 |\n|---|---|\n| 门禁 | 22:30 关闭 |",
        ),
    ]


def test_local_reference_contexts_accept_gfm_table_with_edge_pipes_omitted() -> None:
    """TD-449 审查 Minor：合法 GFM 表可省略首尾管道，仍须携带表头。"""

    answer = (
        "项目 | 要求\n"
        ":--- | ---:\n"
        "报销 | 需要发票 [1]\n"
        "门禁 | 22:30 关闭"
    )
    contexts = local_reference_contexts(answer, evidence_count=1)

    assert len(contexts) == 1
    assert contexts[0].mode == "table"
    assert contexts[0].text == "项目 | 要求\n:--- | ---:\n报销 | 需要发票"


def test_local_reference_contexts_keep_boundary_margins() -> None:
    """TD-449 审查 Minor：超长窗口保留标记左右各至少 16 个码点。"""

    left_answer = "，" + "L" * 15 + " [1] " + "R" * 700
    right_answer = "L" * 700 + "[1]" + "R" * 16

    left_context = local_reference_contexts(left_answer, evidence_count=1)[0]
    right_context = local_reference_contexts(right_answer, evidence_count=1)[0]

    assert left_context.mode == "bounded"
    assert left_context.text.startswith("L" * 15 + " ")
    assert right_context.mode == "bounded"
    assert right_context.text.endswith("R" * 16)


def test_local_reference_contexts_near_content_edges_keeps_text() -> None:
    """TD-449 审查 Minor：内容接近窗口边缘时不越界且保留两侧正文。"""

    answer = "L" * 590 + "[1]" + "R" * 9
    context = local_reference_contexts(answer, evidence_count=1)[0]

    assert context.mode == "bounded"
    assert "[1]" not in context.text
    assert context.text.startswith("L")
    assert context.text.endswith("R")


def test_pipe_prose_without_gfm_separator_is_not_table() -> None:
    """TD-449 复审 Major：普通含管道正文不得被误判为 GFM 表格。"""

    single = local_reference_contexts("输入 | 输出 [1]。后续文本。", evidence_count=1)[0]
    multi = local_reference_contexts(
        "Line A | value A.\nLine B | value B.\nLine C | needs [1].",
        evidence_count=1,
    )[0]

    assert single.mode == "sentence"
    assert single.text == "输入 | 输出。"
    assert multi.mode == "sentence"
    assert multi.text == "Line C | needs."


def test_local_reference_contexts_recognize_cr_only_line_breaks() -> None:
    """TD-449 三轮 Minor：CR-only 行尾也必须保持局部句边界。"""

    context = local_reference_contexts("目标内容 [1]\r无关后续", evidence_count=1)[0]

    assert context.mode == "sentence"
    assert context.text == "目标内容"


def test_select_reference_citations_rejects_malformed_occurrences() -> None:
    """TD-449 审查 Minor：checker 返回结构异常须抛出，由调用方统一 fail-open。"""

    malformed = RefVerdict(
        index=1,
        chunk_id="c1",
        similarity=0.9,
        relevant=True,
        occurrences=None,  # type: ignore[arg-type]
        occurrence_count=1,
        irrelevant_occurrence_count=0,
        context_modes=("sentence",),
    )
    result = RefCheckResult(
        cited=[1], verdicts=[malformed], removed=[], checked=True,
    )

    with pytest.raises(TypeError, match="occurrences must be a tuple"):
        select_reference_citations("回答 [1]。", 1, result)


def test_select_reference_citations_rejects_invalid_numeric_fields() -> None:
    """TD-449 复审 Minor：数值字段与最小出现次数在 fail-open 边界内校验。"""

    occurrence = RefOccurrenceVerdict(
        index=1,
        position=5,
        mode="sentence",
        similarity=0.9,
        relevant=True,
    )
    zero_count = RefVerdict(
        index=1,
        chunk_id="c1",
        similarity=0.9,
        relevant=True,
        occurrences=(occurrence,),
        occurrence_count=0,
        irrelevant_occurrence_count=0,
        context_modes=("sentence",),
    )
    bad_similarity = RefVerdict(
        index=1,
        chunk_id="c1",
        similarity="0.9",  # type: ignore[arg-type]
        relevant=True,
        occurrences=(occurrence,),
        occurrence_count=1,
        irrelevant_occurrence_count=0,
        context_modes=("sentence",),
    )
    bad_index_type = RefVerdict(
        index=True,
        chunk_id="c1",
        similarity=0.9,
        relevant=True,
        occurrences=(occurrence,),
        occurrence_count=1,
        irrelevant_occurrence_count=0,
        context_modes=("sentence",),
    )
    bad_count_type = RefVerdict(
        index=1,
        chunk_id="c1",
        similarity=0.9,
        relevant=True,
        occurrences=(occurrence,),
        occurrence_count=1.0,  # type: ignore[arg-type]
        irrelevant_occurrence_count=0,
        context_modes=("sentence",),
    )

    with pytest.raises(ValueError, match="occurrence_count is inconsistent"):
        select_reference_citations(
            "回答 [1]。",
            1,
            RefCheckResult(cited=[1], verdicts=[zero_count], removed=[], checked=True),
        )
    with pytest.raises(TypeError, match="similarity must be a finite number"):
        select_reference_citations(
            "回答 [1]。",
            1,
            RefCheckResult(cited=[1], verdicts=[bad_similarity], removed=[], checked=True),
        )
    with pytest.raises(TypeError, match="index must be a positive integer"):
        select_reference_citations(
            "回答 [1]。",
            1,
            RefCheckResult(cited=[1], verdicts=[bad_index_type], removed=[], checked=True),
        )
    with pytest.raises(TypeError, match="occurrence_count must be an integer"):
        select_reference_citations(
            "回答 [1]。",
            1,
            RefCheckResult(cited=[1], verdicts=[bad_count_type], removed=[], checked=True),
        )


@pytest.mark.asyncio
async def test_check_pure_marker_context_is_removed_conservatively() -> None:
    """TD-449：纯标记没有实质上下文 → sim=0，保守剔除且只嵌入证据文本。"""

    checker, embedder = _make_checker({"证据。": [1.0, 0.0]}, min_similarity=0.7)
    ev = [evidence("c1", "证据。")]

    contexts = local_reference_contexts("[1]", evidence_count=1)
    result = await checker.check("[1]", ev)

    assert contexts[0].text == ""
    assert embedder.calls == [["证据。"]]
    assert result.verdicts[0].relevant is False
    assert result.verdicts[0].similarity == 0.0
    assert [verdict.index for verdict in result.removed] == [1]


def test_local_reference_contexts_prefer_nearby_text_boundaries() -> None:
    """TD-449：超长窗口附近有标点时，避免从词语/长段中间硬切。"""

    answer = (
        "甲" * 520 + "，" + "乙" * 300 + " [1] "
        + "丙" * 280 + "，" + "丁" * 400
    )
    contexts = local_reference_contexts(answer, evidence_count=1)

    assert contexts[0].mode == "bounded"
    assert len(contexts[0].text) <= 600
    assert contexts[0].text.startswith("乙")
    assert contexts[0].text.endswith("，")
    assert "甲" not in contexts[0].text
    assert "丁" not in contexts[0].text


def test_local_reference_contexts_bound_long_unpunctuated_paragraph() -> None:
    """TD-449：无标点超长文本以标记为中心有界截取，且不跨空行。"""

    answer = "前文内容" * 300 + " [1] " + "后文内容" * 300
    contexts = local_reference_contexts(answer, evidence_count=1)

    assert len(contexts) == 1
    assert contexts[0].mode == "bounded"
    assert len(contexts[0].text) <= 600
    assert "前文内容" in contexts[0].text
    assert "后文内容" in contexts[0].text


# ---- 余弦 ----


def test_cosine_similarity_identical_orthogonal_and_zero_vector() -> None:
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0


# ---- RefSemanticChecker ----


@pytest.mark.asyncio
async def test_check_all_relevant_keeps_every_citation() -> None:
    """答案与两个被引块同主题（向量同向）→ 全部保留；一次批量嵌入。"""

    topic_a = [1.0, 0.0]
    table = {
        "报销需要发票。": topic_a,
        "审批单要提前交。": topic_a,
    }
    checker, embedder = _make_checker(table)
    ev = [evidence("c1", "报销需要发票。"), evidence("c2", "审批单要提前交。")]
    result = await checker.check("报销需要发票 [1]。审批单要提前交 [2]。", ev)

    assert result.checked is True
    assert result.cited == [1, 2]
    assert result.removed == []
    assert all(v.relevant for v in result.verdicts)
    assert embedder.calls == [
        ["报销需要发票。", "审批单要提前交。", "报销需要发票。", "审批单要提前交。"],
    ]


@pytest.mark.asyncio
async def test_check_multitopic_uses_local_contexts_instead_of_mixed_answer() -> None:
    """TD-449：整段混合答案无法代表各主题时，局部句仍保留对应引用。"""

    topic_a = [1.0, 0.0]
    topic_b = [0.0, 1.0]
    table = {
        "报销需要发票。": topic_a,
        "宿舍门禁在 22:30 关闭。": topic_b,
    }
    checker, embedder = _make_checker(table)
    ev = [
        evidence("c1", "报销需要发票。"),
        evidence("c2", "宿舍门禁在 22:30 关闭。"),
    ]

    result = await checker.check(
        "报销需要发票 [1]。宿舍门禁在 22:30 关闭 [2]。", ev,
    )

    assert result.removed == []
    assert [item.index for item in result.verdicts] == [1, 2]
    assert embedder.calls == [
        [
            "报销需要发票。",
            "宿舍门禁在 22:30 关闭。",
            "报销需要发票。",
            "宿舍门禁在 22:30 关闭。",
        ],
    ]


@pytest.mark.asyncio
async def test_check_repeated_evidence_requires_every_occurrence_relevant() -> None:
    """TD-449：同一证据一处相关不能掩盖另一处无关。"""

    table = {
        "报销流程。": [1.0, 0.0],
        "今天天气晴朗。": [0.0, 1.0],
    }
    checker, _ = _make_checker(table, min_similarity=0.4)
    ev = [evidence("c1", "报销流程。")]

    result = await checker.check("报销流程 [1]。今天天气晴朗 [1]。", ev)

    assert [item.index for item in result.removed] == [1]
    verdict = result.verdicts[0]
    assert verdict.relevant is False
    assert verdict.occurrence_count == 2
    assert verdict.irrelevant_occurrence_count == 1
    assert verdict.similarity == pytest.approx(0.0, abs=1e-6)


@pytest.mark.asyncio
async def test_check_multiple_markers_in_sentence_share_one_context_embedding() -> None:
    """TD-449：同句多个标记共享一次上下文嵌入，各自比较各自证据。"""

    shared = [0.8, 0.6]
    table = {
        "报销要提交发票，审批单要提前交。": shared,
        "报销要提交发票。": shared,
        "审批单要提前交。": shared,
    }
    checker, embedder = _make_checker(table, min_similarity=0.7)
    ev = [evidence("c1", "报销要提交发票。"), evidence("c2", "审批单要提前交。")]

    result = await checker.check("报销要提交发票 [1]，审批单要提前交 [2]。", ev)

    assert result.removed == []
    assert embedder.calls == [
        [
            "报销要提交发票，审批单要提前交。",
            "报销要提交发票。",
            "审批单要提前交。",
        ],
    ]


@pytest.mark.asyncio
async def test_check_irrelevant_removed() -> None:
    """幻觉引用：[2] 与答案语义无关（正交）→ removed；verdicts 保留判定明细。"""

    table = {
        "报销流程。": [1.0, 0.0],
        "考勤打卡。": [1.0, 0.0],
        "考勤打卡时间。": [0.0, 1.0],
    }
    checker, _ = _make_checker(table)
    ev = [evidence("c1", "报销流程。"), evidence("c2", "考勤打卡时间。")]
    result = await checker.check("报销流程 [1]。考勤打卡 [2]。", ev)

    assert result.cited == [1, 2]
    assert [v.index for v in result.removed] == [2]
    assert result.verdicts[0].relevant is True
    assert result.verdicts[1].relevant is False
    assert result.verdicts[1].similarity == pytest.approx(0.0, abs=1e-6)
    assert result.verdicts[1].chunk_id == "c2"


@pytest.mark.asyncio
async def test_check_embed_error_propagates_to_caller() -> None:
    """TD-449：checker 不吞嵌入异常，由 loop 的统一 fail-open 路径处理。"""

    checker, _ = _make_checker({}, fail=True)
    ev = [evidence("c1", "报销流程。")]

    with pytest.raises(RuntimeError, match="embedder boom"):
        await checker.check("报销流程 [1]。", ev)


@pytest.mark.asyncio
async def test_check_zero_cited_skips_embedding() -> None:
    """正文零引用 → 不触发嵌入调用（零延迟成本），cited 空。"""

    checker, embedder = _make_checker({"报销流程。": [1.0, 0.0]})
    ev = [evidence("c1", "报销流程。")]
    result = await checker.check("这段回答没带引用标记。", ev)

    assert result.cited == []
    assert result.removed == []
    assert result.checked is True
    assert embedder.calls == []


@pytest.mark.asyncio
async def test_check_nav_entry_exempt_from_semantic_check() -> None:
    """nav: 入口证据豁免（决策器主动获取的确定性证据；短标签语义校验必然误杀）。

    只嵌入 KB 块；入口 verdict 直接 relevant=True（sim=1.0）；无关 KB 块照常剔除。
    """

    table = {
        "报销流程。": [1.0, 0.0],
        "考勤打卡。": [1.0, 0.0],
        "考勤打卡时间。": [0.0, 1.0],
    }
    checker, embedder = _make_checker(table)
    nav_ev = ChatEvidence(
        chunk_id="nav:请假", score=1.0, text="请假：/leave", doc_title="业务入口",
        section_path=None, page_start=None, page_end=None, chunk_type="entry",
        version_id="v1",
    )
    ev = [evidence("c1", "报销流程。"), evidence("c2", "考勤打卡时间。"), nav_ev]
    result = await checker.check("报销流程 [1]。考勤打卡 [2]。入口 [3]。", ev)

    assert result.cited == [1, 2, 3]
    # 只嵌入答案 + 两个 KB 块（nav 豁免不进嵌入批次）
    assert embedder.calls == [
        ["报销流程。", "考勤打卡。", "报销流程。", "考勤打卡时间。"],
    ]
    assert [v.index for v in result.removed] == [2]
    nav_verdict = result.verdicts[2]
    assert nav_verdict.chunk_id == "nav:请假"
    assert nav_verdict.relevant is True
    assert nav_verdict.similarity == 1.0


def test_min_similarity_bounds_validated() -> None:
    with pytest.raises(ValueError):
        RefSemanticChecker(embedder=FakeEmbedder(table={}), min_similarity=1.4)
    with pytest.raises(ValueError):
        RefSemanticChecker(embedder=FakeEmbedder(table={}), min_similarity=-0.1)


# ---- TD-530：上下文块区间（供定稿判断“已引用块”） ----


def test_local_reference_context_spans_match_context_units() -> None:
    """B1/复审：句末标点后的标记归前一句；引导句的标记覆盖整段列表块。"""

    answer = (
        "门禁时间为23:00。[1]\n\n"
        "申请条件包括 [2]：\n"
        "- 需提交成绩单原件；\n"
        "- 需提供学生证。"
    )
    spans = local_reference_context_spans(answer, evidence_count=2)

    assert [span.index for span in spans] == [1, 2]
    assert spans[0].mode == "sentence"
    assert answer[spans[0].start:spans[0].end] == "门禁时间为23:00。"
    assert spans[1].mode == "paragraph"
    assert answer[spans[1].start:spans[1].end] == (
        "申请条件包括 [2]：\n- 需提交成绩单原件；\n- 需提供学生证。"
    )


def test_local_reference_context_spans_do_not_expand_short_sentence() -> None:
    """复审 Major：覆盖块不做语义上下文的邻居扩展；短句标记不吞并邻句事实。"""

    answer = "需注意 [1]。门禁时间为23:00。"
    span = local_reference_context_spans(answer, evidence_count=1)[0]
    assert span.mode == "sentence"
    assert answer[span.start:span.end] == "需注意 [1]。"
    # 语义校验上下文仍按 TD-449 规则扩展，两者解耦。
    contexts = local_reference_contexts(answer, evidence_count=1)
    assert contexts[0].mode == "neighbor_sentence"
    assert "门禁时间" in contexts[0].text


def test_local_reference_context_spans_attribute_trailing_marker_to_previous() -> None:
    """复审 Major：“事实。[1] 下一句”的标记按位置归前一句，不覆盖下一句。"""

    for answer in (
        "门禁时间为23:00。[1]审批由学生处负责。",
        "门禁时间为23:00。[1] 审批由学生处负责。",
        "门禁时间为23:00。[1]\n审批由学生处负责。",
    ):
        span = local_reference_context_spans(answer, evidence_count=1)[0]
        assert answer[span.start:span.end] == "门禁时间为23:00。"
        assert "审批" not in answer[span.start:span.end]


def test_local_reference_context_spans_table_row_and_bounded_keeps_full_block() -> None:
    """表格行返回整行原文区间；上下文文本被截断时区间仍指向完整块。"""

    table_answer = (
        "| 地点 | 时间 |\n"
        "| --- | --- |\n"
        "| 图书馆 | 23:00 闭馆 [1] |"
    )
    table_span = local_reference_context_spans(table_answer, evidence_count=1)[0]
    assert table_span.mode == "table"
    assert table_answer[table_span.start:table_span.end] == "| 图书馆 | 23:00 闭馆 [1] |"

    long_answer = "甲" * 600 + " [1]。" + "乙" * 600
    bounded_span = local_reference_context_spans(long_answer, evidence_count=1)[0]
    contexts = local_reference_contexts(long_answer, evidence_count=1)
    assert contexts[0].mode == "bounded"
    assert bounded_span.start == 0
    assert bounded_span.end == long_answer.index("乙")


def test_list_lead_in_block_span_covers_lead_in_and_list_block() -> None:
    answer = "申请条件包括：\n\n- 需提交成绩单；\n- 需提供学生证。\n\n下一段说明。"

    block = list_lead_in_block_span(answer, 0)
    assert block == (0, answer.index("\n\n下一段说明。"))
    assert list_lead_in_block_span(answer, answer.index("下一段")) is None
    assert list_lead_in_block_span(answer, answer.index("需提交")) is None


def test_list_item_group_span_groups_nested_items_only() -> None:
    answer = (
        "3. **按天数审批**：\n"
        "   - 3 天以内（含 3 天）：班主任审批；\n"
        "   - 7 天以上：学院审批 [1]。\n"
        "4. 其他事项。"
    )
    nested = list_item_group_span(answer, answer.index("3 天以内"))
    assert nested == (0, answer.index("\n4. 其他事项。"))
    assert list_item_group_span(answer, 0) == nested

    flat = list_item_group_span(answer, answer.index("其他事项"))
    assert flat == (answer.index("4. 其他事项。"), len(answer))
    assert list_item_group_span(answer, 0) == nested


def test_embed_port_protocol_satisfied_by_fake() -> None:
    assert isinstance(FakeEmbedder(table={}), EmbedPort)


@pytest.mark.asyncio
async def test_check_similarity_equal_threshold_is_relevant() -> None:
    """sim 恰等于阈值 → 相关（>= 判据，简报 §5 步 1 的边界弧）。

    同向单位向量余弦恒为精确 1.0（无浮点漂移），阈值取 1.0 构造精确等值。
    """

    table = {
        "答案。": [1.0, 0.0],
        "答案块。": [1.0, 0.0],
    }
    checker, _ = _make_checker(table, min_similarity=1.0)
    ev = [evidence("c1", "答案块。")]
    result = await checker.check("答案 [1]。", ev)

    assert result.removed == []
    assert result.verdicts[0].relevant is True
    assert result.verdicts[0].similarity == pytest.approx(1.0)
