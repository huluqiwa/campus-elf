"""正文引用定稿（M4-A12 / TD-469）：发布前统一清洗未绑定标记并补真实引用。

背景：引用语义校验必须看到全文才能按局部上下文判断相关性，因此天然晚于生成；
而旧实现先逐片发 ``delta``、再在 citation 阶段过滤，导致用户最终可见的正文
``[n]`` 可能不在最终 ``citation.index`` 内（``citation_marker_unbound``），
或陈述了学校事实却完全没有引用（``citation_missing``）。

本模块把「正文定稿」抽成与传输无关的纯逻辑，供快路径与 ReAct 在**发布任何
正文之前**调用：

- A1 ``strip_unkept_markers``：删除不在最终 citation 集合内的 ``[n]``（半角/
  全角、重复、行内/句末均可），只在删除处收敛相邻空白（不改动代码块缩进、
  表格对齐、Markdown 硬换行），不改写其余语义；
  超范围标记由输出哨兵 ``output.ref_range`` 处理，本函数不重复处置。
- A2 ``finalize_kb_answer``：正文零引用却陈述学校事实时，仅用本轮真实证据
  计算局部相似度，唯一最佳证据同时满足 ``sim>=0.7`` 与 ``margin>=0.05`` 才补
  ``[k]``（插在句末标点之前，使局部上下文校验归到被支撑的前半句）并再过一次
  语义校验；无可靠证据则 fail-closed 改为「暂时没有这方面的信息。」，绝不
  伪造 chunk 或按期望锚点反推引用。

事实载体规则与评测端 ``qa_score.school_fact_signal`` 同口径（七类），运行时
在本包内独立实现以避免评测包反依赖（漂移风险登记 TD-475）。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

from app.harness.contracts import GuardResult
from app.harness.guards.rules import REF_MARKER, ref_marker_index
from app.harness.ref_semantics import (
    REF_IRRELEVANT_RULE,
    RefCheckResult,
    RefVerdict,
    parse_cited,
    parse_reference_occurrences,
    select_reference_citations,
)
from app.harness.refusal_scripts import NO_EVIDENCE_REFUSAL_TEXT
from app.kb.chat_retrieval import ChatEvidence

# 唯一最佳证据绑定的阈值（与 TD-449 语义阈值 0.7 同口径）。
BIND_MIN_SIMILARITY = 0.7
BIND_MIN_MARGIN = 0.05

# 无可靠证据时对学校事实句的 fail-closed 替换话术（不得伪造引用）。
UNBOUND_FACT_REPLACEMENT = NO_EVIDENCE_REFUSAL_TEXT

# 定稿观测规则名（direction="output"；只读、不改正文）
REF_STRIPPED_RULE = "output.ref_stripped"       # A1：未绑定标记已从正文删除
REF_BOUND_RULE = "output.ref_bound"             # A2：零引用事实句补了真实证据
REF_UNBOUND_FACT_RULE = "output.ref_unbound_fact"  # A2：事实句无可靠证据，fail-closed

# 学校事实载体规则（与 evals qa_score._SCHOOL_FACT_RULES 同口径，顺序即优先级）。
SCHOOL_FACT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "approval_authority",
        re.compile(r"由[^，。；！？\n]{0,12}?(?:审批|审核|批准|决定|负责|认定|开具|受理|备案)"),
    ),
    (
        "approval_role",
        re.compile(r"(?:审批人|审批部门|受理部门|负责部门)[^，。；！？\n]{0,6}?(?:是|为)"),
    ),
    (
        "time_limit",
        re.compile(
            r"(?:提前\s*\d+\s*(?:个)?\s*(?:工作日|天|周|月|年)"
            r"|\d+\s*(?:个)?\s*(?:工作日|小时|分钟|天|周|月|年)\s*(?:内|以内|之内|前|后))"
        ),
    ),
    (
        "clock_time",
        re.compile(r"\d{1,2}\s*[:：]\s*\d{2}"),
    ),
    (
        "phone_or_url",
        re.compile(
            r"(?:\b1[3-9]\d{9}\b|\b0\d{2,3}-?\d{7,8}\b|\b400-?\d{3}-?\d{4}\b"
            r"|https?://|www\.|[\w.+-]+@[\w-]+\.[\w.]+)"
        ),
    ),
    (
        "application_materials",
        re.compile(
            r"(?:需|须|需要|必须|应当|应)[^，。；！？\n]{0,8}?"
            r"(?:携带|出示|提交|提供|递交|上传|填写)[^，。；！？\n]{0,15}?"
            r"(?:材料|证明|证件|原件|复印件|申请表|表格|学生证|身份证|一卡通|校园卡|病历|诊断证明|名单)"
        ),
    ),
    (
        "specific_place",
        re.compile(r"\d+\s*(?:号楼|栋|幢|室|层|号窗口|号房|门牌)"),
    ),
)

_SENTENCE_TERMINATORS = frozenset("。！？!?；;")
# 句末标点尾部（补引用时插在这些标点之前，保证标记归属前半句）。
_TERMINATOR_TAIL = re.compile(r"[。！？!?；;]+$")
# 删除标记后右侧若是这些字符，则不保留空格（避免“见 。”这类多余空白）。
_NO_SPACE_AFTER = frozenset("。！？!?；;，,：:、.）)】」』”’\"'")


@dataclass(frozen=True)
class EvidenceBinding:
    """一次「零引用事实句 → 真实证据」的绑定明细（供 trace/观测）。"""

    fact_rule: str
    evidence_index: int
    similarity: float
    margin: float
    fact_text: str
    position: int


@dataclass(frozen=True)
class SchoolFactSentence:
    """命中学校事实载体的一个句子（span 与 text 一致）。"""

    rule: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class StripResult:
    """标记清洗结果（removed_indices 为被删除序号，升序去重）。"""

    text: str
    removed_indices: tuple[int, ...]


@dataclass(frozen=True)
class BindingDecision:
    """单条事实句的证据绑定判定。"""

    bound: bool
    index: int | None
    reason: str
    best: float
    margin: float | None


@dataclass(frozen=True)
class _PlannedBinding:
    """一条事实句的定稿计划（保留判定值供渲染时写观测明细）。"""

    fact: SchoolFactSentence
    index: int | None
    best: float
    margin: float | None


@dataclass(frozen=True)
class FinalizeOutcome:
    """定稿结果：正文、最终 citation 集合与观测明细。"""

    text: str
    kept_indices: list[int] = field(default_factory=list)
    removed_verdicts: list[RefVerdict] = field(default_factory=list)
    added_bindings: tuple[EvidenceBinding, ...] = ()
    unbound_facts: tuple[SchoolFactSentence, ...] = ()
    stripped_indices: tuple[int, ...] = ()
    original_cited: tuple[int, ...] = ()


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """按句末标点/换行切句；span 含句末标点，去首尾空白。"""

    spans: list[tuple[int, int]] = []
    start = 0
    for i, ch in enumerate(text):
        if ch in _SENTENCE_TERMINATORS:
            raw_end = i + 1
        elif ch == "\n":
            raw_end = i
        else:
            continue
        trimmed = _trim(text, start, raw_end)
        if trimmed[0] < trimmed[1]:
            spans.append(trimmed)
        start = i + 1
    trimmed = _trim(text, start, len(text))
    if trimmed[0] < trimmed[1]:
        spans.append(trimmed)
    return spans


def _first_rule(sentence: str) -> str | None:
    for label, pattern in SCHOOL_FACT_RULES:
        if pattern.search(sentence):
            return label
    return None


def find_school_fact_sentences(text: str) -> list[SchoolFactSentence]:
    """定位陈述学校事实的句子；返回规则名与可替换区间。"""

    facts: list[SchoolFactSentence] = []
    for start, end in _sentence_spans(text):
        sentence = text[start:end]
        rule = _first_rule(sentence)
        if rule is not None:
            facts.append(
                SchoolFactSentence(rule=rule, start=start, end=end, text=sentence)
            )
    return facts


def _removal_span(text: str, start: int, end: int) -> tuple[int, int, str]:
    """返回删除 ``[start:end]`` 标记时要替换的 ``(start, end, replacement)``。

    只把该标记**紧邻**的空格纳入替换范围，避免全局折叠把代码块缩进、表格
    对齐或 Markdown 两空格硬换行一并改写。规则：

    - 无相邻空格：仅删除标记本身（``a[1]b`` → ``ab``）；
    - 有左侧空格且其后再无字符/紧跟标点或闭合符：连空格一起删
      （``见 [2]。`` → ``见。``、``hi [1]`` → ``hi``）；
    - 其余相邻空格收敛成一个普通空格（``见 [2] 附录`` → ``见 附录``）。
    """

    left = start
    while left > 0 and text[left - 1] in " \t":
        left -= 1
    right = end
    while right < len(text) and text[right] in " \t":
        right += 1
    if left == start and right == end:
        return start, end, ""
    before = text[left - 1] if left > 0 else ""
    after = text[right] if right < len(text) else ""
    if not before or not after or after in _NO_SPACE_AFTER:
        return left, right, ""
    return left, right, " "


def strip_unkept_markers(
    text: str, *, evidence_count: int, kept_indices: Sequence[int],
) -> StripResult:
    """删除正文中不在 ``kept_indices`` 内的有效 ``[n]``；超范围标记原样保留。"""

    kept = set(kept_indices)
    removed: set[int] = set()
    pieces: list[str] = []
    cursor = 0
    for match in REF_MARKER.finditer(text):
        index = ref_marker_index(match)
        if not (1 <= index <= evidence_count) or index in kept:
            continue
        removed.add(index)
        rep_start, rep_end, replacement = _removal_span(
            text, match.start(), match.end()
        )
        if rep_end <= cursor:
            continue
        if rep_start < cursor:
            rep_start = cursor
        pieces.append(text[cursor:rep_start])
        pieces.append(replacement)
        cursor = rep_end
    if not removed:
        return StripResult(text=text, removed_indices=())
    pieces.append(text[cursor:])
    return StripResult(text="".join(pieces), removed_indices=tuple(sorted(removed)))


def decide_binding(similarities: Sequence[float]) -> BindingDecision:
    """唯一最佳证据判定：sim>=0.7 且领先第二名 margin>=0.05 才绑定。"""

    if not similarities:
        return BindingDecision(
            bound=False, index=None, reason="no_evidence", best=0.0, margin=None,
        )
    ranked = sorted(
        ((float(value), position + 1) for position, value in enumerate(similarities)),
        key=lambda item: item[0],
        reverse=True,
    )
    best, best_index = ranked[0]
    if len(ranked) >= 2:
        margin: float | None = best - ranked[1][0]
    else:
        margin = None
    if best < BIND_MIN_SIMILARITY:
        return BindingDecision(
            bound=False, index=None, reason="below_threshold", best=best, margin=margin,
        )
    if margin is not None and margin < BIND_MIN_MARGIN:
        return BindingDecision(
            bound=False, index=None, reason="ambiguous_margin", best=best, margin=margin,
        )
    return BindingDecision(
        bound=True, index=best_index, reason="bound", best=best, margin=margin,
    )


class FinalizeChecker(Protocol):
    """定稿所需 checker 能力（真实 ``RefSemanticChecker`` 与测试替身均满足）。"""

    @property
    def min_similarity(self) -> float:
        """语义相关性阈值（只读；与 ``RefSemanticChecker`` 同源）。"""
        ...

    async def similarity_to_evidence(
        self, texts: list[str], evidence: Sequence[ChatEvidence],
    ) -> list[list[float]]:
        """逐文本对逐证据的局部相似度矩阵（行=文本，列=证据）。"""
        ...

    async def check(
        self, answer_text: str, evidence: Sequence[ChatEvidence],
    ) -> RefCheckResult:
        """全文逐出现位置的引用语义校验。"""
        ...


def _insert_marker(fact_text: str, index: int) -> str:
    """把 ``[index]`` 插在句末标点之前；无句末标点则追加到句尾。"""

    match = _TERMINATOR_TAIL.search(fact_text)
    if match is None:
        return f"{fact_text}[{index}]"
    head = fact_text[: match.start()]
    tail = fact_text[match.start():]
    return f"{head}[{index}]{tail}"


def _render_with_bindings(
    answer_text: str,
    planned: Sequence[_PlannedBinding],
) -> tuple[str, list[EvidenceBinding], tuple[SchoolFactSentence, ...]]:
    """按判定拼接正文：绑定的加 ``[k]``，未绑定的 fail-closed 替换。"""

    pieces: list[str] = []
    bindings: list[EvidenceBinding] = []
    unbound: list[SchoolFactSentence] = []
    cursor = 0
    for item in sorted(planned, key=lambda entry: entry.fact.start):
        fact = item.fact
        pieces.append(answer_text[cursor:fact.start])
        if item.index is None:
            pieces.append(UNBOUND_FACT_REPLACEMENT)
            unbound.append(fact)
        else:
            # 标记插在句末标点之前（``事实[1]。``）：``RefSemanticChecker`` 按句
            # 切分局部上下文，标点后插入会被归到下一句，导致二次校验判无关。
            pieces.append(_insert_marker(fact.text, item.index))
            bindings.append(
                EvidenceBinding(
                    fact_rule=fact.rule,
                    evidence_index=item.index,
                    similarity=item.best,
                    margin=item.margin if item.margin is not None else 0.0,
                    fact_text=fact.text,
                    position=fact.start,
                )
            )
        cursor = fact.end
    pieces.append(answer_text[cursor:])
    return "".join(pieces), bindings, tuple(unbound)


async def finalize_kb_answer(
    answer_text: str,
    evidence: Sequence[ChatEvidence],
    *,
    checker: FinalizeChecker | None,
) -> FinalizeOutcome:
    """正文定稿入口：清洗未绑定标记（A1）与零引用事实补真实引用（A2）。

    ``checker is None``（开发/测试替身）时不做语义校验与绑定，仅按正文解析，
    保持既有「无 checker 不改写正文」的降级形态。
    """

    original_cited = parse_cited(answer_text, len(evidence))
    if checker is None:
        return FinalizeOutcome(
            text=answer_text,
            kept_indices=list(original_cited),
            original_cited=tuple(original_cited),
        )

    # A1：正文已有标记 → 语义校验后删除未绑定标记。
    if original_cited:
        result = await checker.check(answer_text, evidence)
        kept_indices, removed_verdicts = select_reference_citations(
            answer_text, len(evidence), result
        )
        stripped = strip_unkept_markers(
            answer_text,
            evidence_count=len(evidence),
            kept_indices=kept_indices,
        )
        return FinalizeOutcome(
            text=stripped.text,
            kept_indices=list(kept_indices),
            removed_verdicts=list(removed_verdicts),
            stripped_indices=stripped.removed_indices,
            original_cited=tuple(original_cited),
        )

    # A2：正文零引用但有学校事实 → 仅用真实证据绑定，否则 fail-closed。
    facts = find_school_fact_sentences(answer_text)
    if not facts or not evidence:
        return FinalizeOutcome(
            text=answer_text,
            kept_indices=[],
            original_cited=(),
        )

    similarities = await checker.similarity_to_evidence(
        [fact.text for fact in facts], evidence
    )
    planned: list[_PlannedBinding] = []
    for position, fact in enumerate(facts):
        row = similarities[position] if position < len(similarities) else []
        decision = decide_binding(row)
        planned.append(
            _PlannedBinding(
                fact=fact,
                index=decision.index if decision.bound else None,
                best=decision.best,
                margin=decision.margin,
            )
        )

    text, bindings, unbound = _render_with_bindings(answer_text, planned)
    if not bindings:
        return FinalizeOutcome(
            text=text,
            kept_indices=[],
            added_bindings=(),
            unbound_facts=unbound,
            original_cited=(),
        )

    # 补出的 [k] 必须再经语义校验；被剔除的绑定句回退为 fail-closed。
    result = await checker.check(text, evidence)
    kept_indices, removed_verdicts = select_reference_citations(
        text, len(evidence), result
    )
    removed_set = {verdict.index for verdict in removed_verdicts}
    if removed_set:
        adjusted = [
            _PlannedBinding(
                fact=item.fact,
                index=None if item.index in removed_set else item.index,
                best=item.best,
                margin=item.margin,
            )
            for item in planned
        ]
        text, bindings, unbound = _render_with_bindings(answer_text, adjusted)
        kept_indices = [index for index in kept_indices if index not in removed_set]

    stripped = strip_unkept_markers(
        text, evidence_count=len(evidence), kept_indices=kept_indices
    )
    return FinalizeOutcome(
        text=stripped.text,
        kept_indices=list(kept_indices),
        removed_verdicts=list(removed_verdicts),
        added_bindings=tuple(bindings),
        unbound_facts=unbound,
        stripped_indices=stripped.removed_indices,
        original_cited=(),
    )


async def finalize_with_failopen(
    answer_text: str,
    evidence: Sequence[ChatEvidence],
    *,
    checker: FinalizeChecker | None,
    on_error: Callable[[BaseException], None] | None = None,
) -> FinalizeOutcome:
    """``finalize_kb_answer`` 的 fail-open 包装：校验器异常时保留原正文与引用。

    AI-04 A4：质量校验不得阻塞回合。异常时按正文解析保留被引 citation，正文
    不做任何改写（不删除标记、不 fail-closed 替换），由 ``on_error`` 记录告警。
    """

    try:
        return await finalize_kb_answer(answer_text, evidence, checker=checker)
    # fail-open 边界，统一降级（AI-04 A4）
    except Exception as exc:
        if on_error is not None:
            on_error(exc)
        cited = parse_cited(answer_text, len(evidence))
        return FinalizeOutcome(
            text=answer_text,
            kept_indices=list(cited),
            original_cited=tuple(cited),
        )


def build_finalize_observations(
    outcome: FinalizeOutcome,
    *,
    answer_text: str,
    evidence: Sequence[ChatEvidence],
    min_similarity: float | None,
) -> tuple[list[GuardResult], list[tuple[str, dict[str, object]]]]:
    """把定稿结果转成（只读）护栏事件与 verify span 规格。

    返回值供两条 loop 用同一口径记录 ``output.ref_stripped`` /
    ``output.ref_irrelevant`` / ``output.ref_bound`` / ``output.ref_unbound_fact``
    以及 ``ref_semantics`` / ``ref_bind`` span。``answer_text`` 为定稿前正文
    （用于统计标记出现位置）。
    """

    guards: list[GuardResult] = []
    span_specs: list[tuple[str, dict[str, object]]] = []

    if outcome.stripped_indices:
        guards.append(
            GuardResult(
                action="redact",
                rule=REF_STRIPPED_RULE,
                severity="low",
                reason=(
                    "未绑定引用标记已从正文删除："
                    + ",".join(str(index) for index in outcome.stripped_indices)
                ),
            )
        )

    removed = outcome.removed_verdicts
    if removed:
        non_nav_occurrence_count = sum(
            1
            for item in parse_reference_occurrences(answer_text, len(evidence))
            if not evidence[item.index - 1].chunk_id.startswith("nav:")
        )
        removed_context_modes = tuple(
            dict.fromkeys(
                mode for verdict in removed for mode in verdict.context_modes
            )
        )
        irrelevant_positions = tuple(
            occurrence.position
            for verdict in removed
            for occurrence in verdict.occurrences
            if not occurrence.relevant
        )
        span_specs.append(
            (
                "ref_semantics",
                {
                    "checked": len(outcome.kept_indices) + len(removed),
                    "removed": len(removed),
                    "min_similarity": min_similarity,
                    "non_nav_occurrence_count": non_nav_occurrence_count,
                    "removed_indices": ",".join(
                        str(verdict.index) for verdict in removed
                    ),
                    "removed_context_modes": ",".join(removed_context_modes),
                    "irrelevant_occurrence_positions": ",".join(
                        str(position) for position in irrelevant_positions
                    ),
                },
            )
        )
        guards.extend(
            GuardResult(
                action="redact",
                rule=REF_IRRELEVANT_RULE,
                severity="low",
                reason=(
                    f"引用 [{verdict.index}] 的局部上下文与证据语义"
                    f"相关性不足（sim={verdict.similarity:.2f}）——citation 剔除"
                ),
            )
            for verdict in removed
        )

    if outcome.added_bindings or outcome.unbound_facts:
        bound_indices = ",".join(
            str(binding.evidence_index) for binding in outcome.added_bindings
        )
        span_specs.append(
            (
                "ref_bind",
                {
                    "bound_count": len(outcome.added_bindings),
                    "bound_indices": bound_indices,
                    "unbound_fact_count": len(outcome.unbound_facts),
                },
            )
        )
        guards.extend(
            GuardResult(
                action="allow",
                rule=REF_BOUND_RULE,
                severity="low",
                reason=(
                    f"零引用事实句补真实引用：{binding.fact_rule} → "
                    f"[{binding.evidence_index}]（sim={binding.similarity:.2f}, "
                    f"margin={binding.margin:.2f}）"
                ),
            )
            for binding in outcome.added_bindings
        )
        guards.extend(
            GuardResult(
                action="redact",
                rule=REF_UNBOUND_FACT_RULE,
                severity="low",
                reason=(
                    f"事实句无可靠证据，已 fail-closed 改明确说明：{fact.rule}"
                ),
            )
            for fact in outcome.unbound_facts
        )

    return guards, span_specs
