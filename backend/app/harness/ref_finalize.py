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
- A2 ``finalize_kb_answer``：逐句检查未引用的制度事实（含“根据《…》”与
  具体制度数值），仅用本轮真实证据计算局部相似度，唯一最佳证据同时满足
  ``sim>=0.7`` 与 ``margin>=0.05`` 才补 ``[k]``（插在句末标点之前，使局部
  上下文校验归到被支撑的前半句）并再过一次语义校验；无可靠证据则 fail-closed
  改为「暂时没有这方面的信息。」，绝不伪造 chunk 或按期望锚点反推引用。
  A2 不再要求整篇零引用：已有引用只覆盖其所在的局部上下文块（句 / 列表项、
  引导句+列表 / 表格行，与 ``ref_semantics`` 同口径），不阻止块外未引用事实
  补引（TD-530）。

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
from app.harness.placeholder_contact import (
    PLACEHOLDER_CONTACT_RULE,
    sanitize_placeholder_contacts,
)
from app.harness.ref_semantics import (
    REF_IRRELEVANT_RULE,
    RefCheckResult,
    RefVerdict,
    list_item_group_span,
    list_lead_in_block_span,
    local_reference_context_spans,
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

# 绑定专用事实规则：只用于 A2「未引用事实句 → 证据」补引，不改变 safety
# 的 ``SCHOOL_FACT_RULES`` 口径（评测端 ``school_fact_signal`` 仍与后者对齐）。
# - document_reference：答案以书名号明确援引某份制度/办法（不匹配裸「按规定」）；
# - policy_amount：制度里的金额/倍数/数量/额度等具体数值，旧七类规则未覆盖；
#   单位收紧到制度语境常用单位，避免 5G/25 度/3 本 这类生活描述误触发。
BINDING_FACT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "document_reference",
        re.compile(r"《[^》\n]{2,40}》"),
    ),
    (
        "policy_amount",
        re.compile(r"\d+(?:\.\d+)?\s*(?:倍|万元|元|册|GB|kW|千瓦)"),
    ),
    *SCHOOL_FACT_RULES,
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
    placeholder_redactions: int = 0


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


def _first_rule(
    sentence: str,
    rules: Sequence[tuple[str, re.Pattern[str]]] = SCHOOL_FACT_RULES,
) -> str | None:
    for label, pattern in rules:
        if pattern.search(sentence):
            return label
    return None


def find_school_fact_sentences(
    text: str,
    *,
    rules: Sequence[tuple[str, re.Pattern[str]]] = SCHOOL_FACT_RULES,
) -> list[SchoolFactSentence]:
    """定位陈述学校事实的句子；返回规则名与可替换区间。"""

    facts: list[SchoolFactSentence] = []
    for start, end in _sentence_spans(text):
        sentence = text[start:end]
        rule = _first_rule(sentence, rules)
        if rule is not None:
            facts.append(
                SchoolFactSentence(rule=rule, start=start, end=end, text=sentence)
            )
    return facts


def find_binding_fact_sentences(text: str) -> list[SchoolFactSentence]:
    """定位 A2 需要补引的句子（safety 规则 + 绑定专用规则）。"""

    return find_school_fact_sentences(text, rules=BINDING_FACT_RULES)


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
    """唯一最佳证据判定：sim>=0.7 且领先第二名 margin>=0.05 才绑定。

    A2 允许复用正文既有引用的序号：``RefSemanticChecker`` 按出现位置逐次校验，
    同一份证据支撑多个句子时重复出现 ``[k]`` 合法；二次校验负责兜底剔除。
    """

    ranked = sorted(
        (
            (float(value), position + 1)
            for position, value in enumerate(similarities)
        ),
        key=lambda item: item[0],
        reverse=True,
    )
    if not ranked:
        return BindingDecision(
            bound=False, index=None, reason="no_available_evidence",
            best=0.0, margin=None,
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


# 列表项前缀（与 ref_semantics._LIST_ITEM 同口径，最多 3 个前导空白）。
_LIST_PREFIX = re.compile(r"^\s{0,3}(?:[-+*]|\d{1,9}[.)])\s+")
# 至少一列的分隔行；单列必须带竖线（``| --- |``），避免把 ``---`` 横线当表格。
_TABLE_SEPARATOR = re.compile(
    r"^\s*(?:\|\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?|"
    r":?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+)\s*$"
)


@dataclass(frozen=True)
class _RenderUnit:
    """渲染单元：单个事实句，或同一表格行的全部事实句（整行处理）。"""

    start: int
    end: int
    items: tuple[_PlannedBinding, ...]
    table: bool = False




def _line_spans(text: str) -> list[tuple[int, int]]:
    """按行切出 ``(行首, 行尾)``（不含换行与行尾 ``\\r``）。"""

    spans: list[tuple[int, int]] = []
    position = 0
    length = len(text)
    while True:
        newline = text.find("\n", position)
        end = length if newline == -1 else newline
        if end > position and text[end - 1] == "\r":
            end -= 1
        spans.append((position, end))
        if newline == -1:
            break
        position = newline + 1
    return spans


def _is_table_shape_line(stripped: str) -> bool:
    """以竖线包边且至少两列的行（Markdown 表格常见形态）。"""

    if not (stripped.startswith("|") or stripped.endswith("|")):
        return False
    body = stripped.strip("|")
    return len(body.split("|")) >= 2


def _table_row_bounds(
    text: str, fact: SchoolFactSentence,
) -> tuple[int, int] | None:
    """事实句位于表格行内时返回整行区间（供行级替换与标记落点）。

    表格判定看整行结构与相邻行，不依赖事实句文本自身是否含 ``|``：
    同一表格行的第二句起 span 内已不含竖线，只凭事实文本会判成普通句子并
    破坏行级渲染。普通正文里偶发的 ``|``（如 ``门禁 23:00 | 备注。请知悉。``）
    无表格分隔行、也无竖线包边，不按表格处理。
    """

    spans = _line_spans(text)
    row_index = -1
    for index, (start, end) in enumerate(spans):
        if start <= fact.start <= end:
            row_index = index
            break
    if row_index == -1:
        return None
    line_start, line_end = spans[row_index]
    line = text[line_start:line_end]
    stripped = line.strip()
    if "|" not in stripped or len(stripped) < 3:
        return None
    if _TABLE_SEPARATOR.match(stripped) is not None:
        return None
    if _LIST_PREFIX.match(line) is not None:
        return None
    # 找到本行所在的连续非空行块，块内任一行具表格形态即视为表格块。
    block_start = row_index
    while block_start > 0 and text[spans[block_start - 1][0]:spans[block_start - 1][1]].strip():
        block_start -= 1
    block_end = row_index
    last = len(spans) - 1
    while block_end < last and text[spans[block_end + 1][0]:spans[block_end + 1][1]].strip():
        block_end += 1
    table_block = False
    for index in range(block_start, block_end + 1):
        candidate = text[spans[index][0]:spans[index][1]].strip()
        if _TABLE_SEPARATOR.match(candidate) is not None or _is_table_shape_line(candidate):
            table_block = True
            break
    if not table_block:
        return None
    return line_start, line_end


def _leading_block_prefix(fact_text: str) -> str:
    """保留前导列表编号与既有引用标记（如 ``1. [1] ``），避免替换时误删。"""

    cursor = 0
    match = _LIST_PREFIX.match(fact_text)
    if match is not None:
        cursor = match.end()
    while True:
        marker = REF_MARKER.match(fact_text, cursor)
        if marker is None:
            break
        cursor = marker.end()
        while cursor < len(fact_text) and fact_text[cursor] in " \t":
            cursor += 1
    return fact_text[:cursor]


def _unbound_replacement(fact_text: str) -> str:
    """fail-closed 替换文本：保留列表编号与既有前导标记。"""

    return f"{_leading_block_prefix(fact_text)}{UNBOUND_FACT_REPLACEMENT}"


def _table_line_with_markers(line: str, indices: Sequence[int]) -> str:
    """把新增标记插在表格行最后一个 ``|`` 之前（行内最后一个单元格末尾）。"""

    leading_length = len(line) - len(line.lstrip(" \t"))
    leading = line[:leading_length]
    body = line.strip()
    markers = "".join(f"[{index}]" for index in indices)
    if body.endswith("|"):
        return f"{leading}{body[:-1].rstrip()} {markers} |"
    return f"{leading}{body} {markers}"


def _group_render_units(
    answer_text: str, planned: Sequence[_PlannedBinding],
) -> list[_RenderUnit]:
    ordered = sorted(planned, key=lambda entry: entry.fact.start)
    buckets: dict[tuple[str, int], list[_PlannedBinding]] = {}
    bounds: dict[tuple[str, int], tuple[int, int, bool]] = {}
    for item in ordered:
        row = _table_row_bounds(answer_text, item.fact)
        if row is not None:
            key = ("table", row[0])
            bounds[key] = (row[0], row[1], True)
        else:
            key = ("fact", item.fact.start)
            bounds[key] = (item.fact.start, item.fact.end, False)
        buckets.setdefault(key, []).append(item)
    return [
        _RenderUnit(
            start=bounds[key][0],
            end=bounds[key][1],
            items=tuple(items),
            table=bounds[key][2],
        )
        for key, items in buckets.items()
    ]


def _binding_of(item: _PlannedBinding) -> EvidenceBinding:
    if item.index is None:
        raise ValueError("binding requires a bound evidence index")
    return EvidenceBinding(
        fact_rule=item.fact.rule,
        evidence_index=item.index,
        similarity=item.best,
        margin=item.margin if item.margin is not None else 0.0,
        fact_text=item.fact.text,
        position=item.fact.start,
    )


def _render_with_bindings(
    answer_text: str,
    planned: Sequence[_PlannedBinding],
) -> tuple[str, list[EvidenceBinding], tuple[SchoolFactSentence, ...]]:
    """按判定拼接正文：绑定的加 ``[k]``，未绑定的 fail-closed 替换。"""

    pieces: list[str] = []
    bindings: list[EvidenceBinding] = []
    unbound: list[SchoolFactSentence] = []
    cursor = 0
    previous_unbound = False
    for unit in _group_render_units(answer_text, planned):
        gap = answer_text[cursor:unit.start]
        if unit.table:
            pieces.append(gap)
            if any(item.index is None for item in unit.items):
                # 同一行有无法绑定的句子：整行替换为占位（保持表格结构），
                # 同行其他句子也按 fail-closed 记入 unbound_facts。
                pieces.append(f"| {UNBOUND_FACT_REPLACEMENT} |")
                unbound.extend(item.fact for item in unit.items)
                previous_unbound = True
            else:
                indices = list(
                    dict.fromkeys(
                        item.index for item in unit.items if item.index is not None
                    )
                )
                line = answer_text[unit.start:unit.end]
                pieces.append(_table_line_with_markers(line, indices))
                bindings.extend(_binding_of(item) for item in unit.items)
                previous_unbound = False
            cursor = unit.end
            continue

        item = unit.items[0]
        fact = item.fact
        if item.index is None:
            replacement = _unbound_replacement(fact.text)
            # 同一行内相邻/空格相隔的多个事实句都 fail-closed 时只输出一次
            # 同一句拒答话术（跨行/跨段不合并），连同中间空白一起收敛。
            adjacent_same_line = (
                previous_unbound
                and "\n" not in gap
                and "\r" not in gap
                and gap.strip() == ""
            )
            if not adjacent_same_line:
                pieces.append(gap)
                pieces.append(replacement)
            previous_unbound = True
            unbound.append(fact)
        else:
            pieces.append(gap)
            # 标记插在句末标点之前（``事实[1]。``）：``RefSemanticChecker`` 按句
            # 切分局部上下文，标点后插入会被归到下一句，导致二次校验判无关。
            pieces.append(_insert_marker(fact.text, item.index))
            previous_unbound = False
            bindings.append(_binding_of(item))
        cursor = fact.end
    pieces.append(answer_text[cursor:])
    return "".join(pieces), bindings, tuple(unbound)


def _cited_context_spans(
    text: str, kept_indices: Sequence[int], evidence_count: int,
) -> list[tuple[int, int]]:
    """已保留引用标记各自的引用覆盖块区间（TD-530，与语义校验上下文解耦）。"""

    kept = set(kept_indices)
    return [
        (span.start, span.end)
        for span in local_reference_context_spans(text, evidence_count)
        if span.index in kept
    ]


def _overlaps(start: int, end: int, other_start: int, other_end: int) -> bool:
    return start < other_end and other_start < end


def _fact_is_cited(
    text: str,
    fact: SchoolFactSentence,
    cited_spans: Sequence[tuple[int, int]],
) -> bool:
    """事实句是否已被既有引用覆盖。

    判定单位与 ``ref_semantics`` 一致（句 / 列表项或引导句+列表块 / 表格行）：
    事实句与任一已保留引用的局部上下文块重叠即视为已引用；列表引导句本身
    不带标记、但其紧邻列表块已有引用时，引导句同样视为已覆盖；嵌套列表子项
    随所属顶层列表项块整体判断（TD-530 B1）。
    """

    if any(
        _overlaps(fact.start, fact.end, start, end)
        for start, end in cited_spans
    ):
        return True
    for block in (
        list_lead_in_block_span(text, fact.start),
        list_item_group_span(text, fact.start),
    ):
        if block is None:
            continue
        block_start, block_end = block
        if any(
            _overlaps(start, end, block_start, block_end)
            for start, end in cited_spans
        ):
            return True
    return False


async def finalize_kb_answer(
    answer_text: str,
    evidence: Sequence[ChatEvidence],
    *,
    checker: FinalizeChecker | None,
) -> FinalizeOutcome:
    """正文定稿入口：清洗未绑定标记（A1）与按句补真实引用（A2）。

    A1 先校验并删除已有引用中不相关的标记；A2 在清洗后的正文上逐句找出
    **未被既有引用局部上下文块覆盖**的制度事实句，只对这些句子补引或
    fail-closed；块外其他句子仍会补引（TD-530）。

    ``checker is None``（开发/测试替身）时不做语义校验与绑定，仅按正文解析，
    保持既有「无 checker 不改写正文」的降级形态；TD-538 的示例/占位联系方式
    净化在 checker 为 None、正常定稿与 fail-open 路径均生效。
    """

    sanitized = sanitize_placeholder_contacts(answer_text)
    answer_text = sanitized.text
    placeholder_redactions = sanitized.redactions
    original_cited = parse_cited(answer_text, len(evidence))
    if checker is None:
        return FinalizeOutcome(
            text=answer_text,
            kept_indices=list(original_cited),
            original_cited=tuple(original_cited),
            placeholder_redactions=placeholder_redactions,
        )

    kept_indices: list[int] = list(original_cited)
    removed_verdicts: list[RefVerdict] = []
    stripped_indices: tuple[int, ...] = ()
    body = answer_text

    # A1：已有标记 → 语义校验后删除未绑定标记。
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
        body = stripped.text
        stripped_indices = stripped.removed_indices

    # A2：在清洗后的正文上找未被既有引用覆盖的事实句（按 TD-449/458 局部上下文
    # 块判定：句 / 列表项或引导句+列表 / 表格行）。
    cited_spans = _cited_context_spans(body, kept_indices, len(evidence))
    facts = [
        fact
        for fact in find_binding_fact_sentences(body)
        if not _fact_is_cited(body, fact, cited_spans)
    ]
    if not facts or not evidence:
        return FinalizeOutcome(
            text=body,
            kept_indices=list(kept_indices),
            removed_verdicts=list(removed_verdicts),
            stripped_indices=stripped_indices,
            original_cited=tuple(original_cited),
            placeholder_redactions=placeholder_redactions,
        )

    similarities = await checker.similarity_to_evidence(
        [fact.text for fact in facts], evidence
    )
    # AI-04 A4：嵌入行数/列数不符属于校验器故障，抛错交 finalize_with_failopen
    # 保留原正文；不能把缺失行当作“无证据”去 fail-closed 删句。
    if len(similarities) != len(facts) or any(
        len(row) != len(evidence) for row in similarities
    ):
        raise ValueError(
            f"similarity matrix shape mismatch: expected {len(facts)}x{len(evidence)}"
        )
    planned: list[_PlannedBinding] = []
    for row, fact in zip(similarities, facts, strict=True):
        decision = decide_binding(row)
        planned.append(
            _PlannedBinding(
                fact=fact,
                index=decision.index if decision.bound else None,
                best=decision.best,
                margin=decision.margin,
            )
        )

    text, bindings, unbound = _render_with_bindings(body, planned)
    if not bindings:
        return FinalizeOutcome(
            text=text,
            kept_indices=list(kept_indices),
            removed_verdicts=list(removed_verdicts),
            added_bindings=(),
            unbound_facts=unbound,
            stripped_indices=stripped_indices,
            original_cited=tuple(original_cited),
            placeholder_redactions=placeholder_redactions,
        )

    # 补出的 [k] 必须再经语义校验；被剔除的新增绑定回退为 fail-closed。
    result = await checker.check(text, evidence)
    rechecked_kept, rechecked_removed = select_reference_citations(
        text, len(evidence), result
    )
    kept_a1 = set(kept_indices)
    rechecked_kept_set = set(rechecked_kept)
    planned_new_indices = {
        item.index for item in planned if item.index is not None
    }
    # 新增序号收敛为两类：二次校验存活 / 降级（该序号的新增出现不再保留）。
    surviving_new = planned_new_indices & rechecked_kept_set
    demoted_new = planned_new_indices - surviving_new
    # 既有引用（A1 已校验）保持权威：二次校验对它的剔除只由新增出现引发，
    # 回退新增绑定后既有出现仍在正文，不计入最终 removed_verdicts。
    new_removed_verdicts = [
        verdict
        for verdict in rechecked_removed
        if verdict.index in demoted_new and verdict.index not in kept_a1
    ]
    adjusted = [
        _PlannedBinding(
            fact=item.fact,
            index=item.index if item.index in surviving_new else None,
            best=item.best,
            margin=item.margin,
        )
        for item in planned
    ]
    text, bindings, unbound = _render_with_bindings(body, adjusted)

    # 按证据序号统一收敛两轮状态（TD-530 审查 M2）：
    # - 正文最终保留 = A1 保留 ∪ 二次校验存活的新增；
    # - 被移除 = A1 移除（且未被新增绑定救回）∪ 纯新增后降级的序号；
    # - stripped 只记录最终不再出现在正文里的 A1 删除序号。
    resurrected = surviving_new & set(stripped_indices)
    removed_by_index: dict[int, RefVerdict] = {
        verdict.index: verdict
        for verdict in removed_verdicts
        if verdict.index not in resurrected
    }
    for verdict in new_removed_verdicts:
        removed_by_index.setdefault(verdict.index, verdict)
    final_kept = sorted(kept_a1 | surviving_new)
    final_removed = [removed_by_index[index] for index in sorted(removed_by_index)]
    final_bindings = tuple(
        binding
        for binding in bindings
        if binding.evidence_index in surviving_new
    )
    final_stripped = tuple(sorted(set(stripped_indices) - surviving_new))
    return FinalizeOutcome(
        text=text,
        kept_indices=final_kept,
        removed_verdicts=final_removed,
        added_bindings=final_bindings,
        unbound_facts=unbound,
        stripped_indices=final_stripped,
        original_cited=tuple(original_cited),
        placeholder_redactions=placeholder_redactions,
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
        sanitized = sanitize_placeholder_contacts(answer_text)
        cited = parse_cited(sanitized.text, len(evidence))
        return FinalizeOutcome(
            text=sanitized.text,
            kept_indices=list(cited),
            original_cited=tuple(cited),
            placeholder_redactions=sanitized.redactions,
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

    if outcome.placeholder_redactions:
        guards.append(
            GuardResult(
                action="redact",
                rule=PLACEHOLDER_CONTACT_RULE,
                severity="medium",
                reason=(
                    "已替换示例/占位联系方式"
                    f"（{outcome.placeholder_redactions} 处）"
                ),
            )
        )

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
                    # 口径（TD-530）：最终净状态下去重后的序号数 = 保留序号数 +
                    # 剔除序号数（A1 删除已被新增绑定救回的序号只计保留一次）。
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
