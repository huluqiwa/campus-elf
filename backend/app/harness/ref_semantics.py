"""引用语义相关性校验（M4-AI04 / TD-449）：局部答案上下文 vs 被引证据。

spec AI-04「引用 chunk_id 必须真实存在、属于当前租户/版本、与答案相关」：
存在性/归属由 RETRIEVE 证据回查保证（租户+版本定域）、超范围 `[n]` 由哨兵
output.ref_range 剔除（TD-332）；本模块补最后一块——**语义相关性**（幻觉
引用防线：引用存在但内容与答案无关）。

TD-449 把比较单位从整段答案改为每个 `[n]` 出现位置的局部上下文：普通正文取
所在句，短引用尾注纳入同段相邻句，Markdown 列表/表格保留结构，无可靠边界或
超长文本按标记位置有界截取。同一序号重复出现时逐处检查，任一处无关即剔除该
证据，避免一处相关掩盖另一处无关。

时序（TD-469 起）：KB 最终正文整段缓冲，不先发 delta；`RefSemanticChecker.check`
在 `ref_finalize` 定稿阶段、**发布任何正文之前**跑全文逐出现位置校验——被剔除
的引用从 citation 面过滤并把对应 `[n]` 从正文删除，两者都在同一次 DELTA 发布前
完成，正文标记与最终 citation.index 保持一致（不再有「正文残留 `[n]`」的可接受
降级）。超范围标记仍由输出哨兵 `output.ref_range` 处理。

fail-open（A4）：校验环节本身故障（embedder 异常）由**调用方**兜底——按
`parse_cited` 结果发 citation + warning 日志，质量检查不阻塞回合（M6 口径）；
本模块不吞异常，让调用方决定降级形态。
"""

import logging
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol, get_args, runtime_checkable

from app.harness.guards.rules import REF_MARKER, ref_marker_index
from app.kb.chat_retrieval import ChatEvidence

logger = logging.getLogger(__name__)

# 无效引用事件规则（guard_events/metrics 共用；direction="output"）
REF_IRRELEVANT_RULE = "output.ref_irrelevant"

ContextMode = Literal[
    "sentence",
    "neighbor_sentence",
    "list_item",
    "table",
    "paragraph",
    "bounded",
    "nav",
]
_CONTEXT_MODES = frozenset(get_args(ContextMode))

_MAX_CONTEXT_CHARS = 600
_MIN_CONTEXT_ALNUM = 4
_BOUNDARY_SEARCH_CHARS = 32
_MIN_BOUND_SIDE_CHARS = 16
_CONTEXT_BREAKS = frozenset(" \t\r\n，。！？!?；;：:、,.|")
_SENTENCE_BOUNDARIES = frozenset("。！？!?；;")
_PARAGRAPH_BREAK = re.compile(r"(?:\r\n|\r|\n)[ \t]*(?:\r\n|\r|\n)")
_LINE_BREAK = re.compile(r"\r\n|\r|\n")
_SENTENCE_OR_LINE_BREAK = re.compile(r"[。！？!?；;]|\r\n|\r|\n")
_LIST_ITEM = re.compile(r"^\s{0,3}(?:[-+*]|\d{1,9}[.)])\s+")
_TABLE_SEPARATOR = re.compile(
    r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$"
)


@runtime_checkable
class EmbedPort(Protocol):
    """嵌入端口（TEIEmbedder 同签名；测试注入 FakeEmbedder）。"""

    async def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """批量嵌入：返回与 texts 等长的向量列表。"""
        ...


@dataclass(frozen=True)
class RefMarkerOccurrence:
    """正文中的一个 `[n]` 出现位置（不先去重；start/end 为原字符串码点偏移）。"""

    index: int
    start: int
    end: int


@dataclass(frozen=True)
class LocalReferenceContext:
    """一次标记出现所对应的去标记局部上下文。"""

    index: int
    position: int
    mode: ContextMode
    text: str


@dataclass(frozen=True)
class RefOccurrenceVerdict:
    """单个 `[n]` 出现位置的语义判定（供聚合与脱敏观测）。"""

    index: int
    position: int
    mode: ContextMode
    similarity: float
    relevant: bool


def parse_reference_occurrences(
    answer_text: str, evidence_count: int,
) -> list[RefMarkerOccurrence]:
    """解析正文所有有效 `[n]` 出现位置；重复与全角/半角口径统一。"""

    occurrences: list[RefMarkerOccurrence] = []
    for match in REF_MARKER.finditer(answer_text):
        index = ref_marker_index(match)
        if 1 <= index <= evidence_count:
            occurrences.append(
                RefMarkerOccurrence(index=index, start=match.start(), end=match.end())
            )
    return occurrences


def parse_cited(answer_text: str, evidence_count: int) -> list[int]:
    """从答案正文解析被引序号（去重升序；超界防御性再滤——哨兵已先剔除）。"""

    return sorted(
        {item.index for item in parse_reference_occurrences(answer_text, evidence_count)}
    )


def unbound_citation_indices(
    answer_text: str, evidence_count: int, kept_indices: Sequence[int],
) -> list[int]:
    """正文 [n] 中未在最终 citation.index 保留的序号（升序；TD-446）。"""

    cited = set(parse_cited(answer_text, evidence_count))
    return sorted(cited - set(kept_indices))


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """余弦相似度（零向量 → 0.0——无方向即无相关性）。"""

    dot = sum(x * y for x, y in zip(a, b, strict=False))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


@dataclass(frozen=True)
class RefVerdict:
    """单条被引证据的聚合判定明细。

    同一序号可在正文出现多次；`similarity` 取各出现位置最小值，
    `relevant` 要求所有出现位置均相关。附加字段有默认值，兼容既有测试替身。
    """

    index: int
    chunk_id: str
    similarity: float
    relevant: bool
    occurrences: tuple[RefOccurrenceVerdict, ...] = field(default_factory=tuple)
    occurrence_count: int = 1
    irrelevant_occurrence_count: int = 0
    context_modes: tuple[ContextMode, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class RefCheckResult:
    """一次校验的结果（cited=正文引用序号；removed=被剔除明细）。"""

    cited: list[int] = field(default_factory=list)
    verdicts: list[RefVerdict] = field(default_factory=list)
    removed: list[RefVerdict] = field(default_factory=list)
    checked: bool = False


def _is_finite_number(value: object) -> bool:
    """有限 int/float（排除 bool/NaN/Infinity）；供 checker 边界校验。"""

    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def select_reference_citations(
    answer_text: str,
    evidence_count: int,
    result: RefCheckResult,
) -> tuple[list[int], list[RefVerdict]]:
    """校验 checker 结果形状，并派生最终保留/剔除集合。

    调用方在统一 fail-open 边界内调用本函数。返回结构不合格时抛
    ``TypeError``/``ValueError``，由调用方保留正文可解析引用，避免校验器
    的观测字段异常反过来中断已开始流式的回合。
    """

    cited = parse_cited(answer_text, evidence_count)
    if not isinstance(result, RefCheckResult):
        raise TypeError("ref checker result must be RefCheckResult")
    if not isinstance(result.verdicts, list):
        raise TypeError("ref checker verdicts must be a list")
    if result.cited != cited:
        raise ValueError("ref checker cited indices do not match answer markers")
    if [verdict.index for verdict in result.verdicts] != cited:
        raise ValueError("ref checker verdict indices do not match cited indices")

    for verdict in result.verdicts:
        if not isinstance(verdict, RefVerdict):
            raise TypeError("ref checker verdict must be RefVerdict")
        if type(verdict.index) is not int or verdict.index < 1:
            raise TypeError("ref verdict index must be a positive integer")
        if not isinstance(verdict.chunk_id, str):
            raise TypeError("ref verdict chunk_id must be a string")
        if type(verdict.relevant) is not bool:
            raise TypeError("ref verdict relevant must be a boolean")
        if not _is_finite_number(verdict.similarity):
            raise TypeError("ref verdict similarity must be a finite number")
        if not isinstance(verdict.occurrences, tuple):
            raise TypeError("ref verdict occurrences must be a tuple")
        if not all(
            isinstance(occurrence, RefOccurrenceVerdict)
            for occurrence in verdict.occurrences
        ):
            raise TypeError("ref verdict contains invalid occurrence")
        if type(verdict.occurrence_count) is not int:
            raise TypeError("ref verdict occurrence_count must be an integer")
        if not verdict.occurrence_count or verdict.occurrence_count != len(
            verdict.occurrences
        ):
            raise ValueError("ref verdict occurrence_count is inconsistent")
        if (
            type(verdict.irrelevant_occurrence_count) is not int
            or verdict.irrelevant_occurrence_count < 0
        ):
            raise TypeError(
                "ref verdict irrelevant_occurrence_count must be a non-negative integer"
            )
        if verdict.irrelevant_occurrence_count != sum(
            not occurrence.relevant for occurrence in verdict.occurrences
        ):
            raise ValueError("ref verdict irrelevant count is inconsistent")
        if verdict.relevant != (verdict.irrelevant_occurrence_count == 0):
            raise ValueError("ref verdict relevance is inconsistent")
        for occurrence in verdict.occurrences:
            if type(occurrence.index) is not int or occurrence.index < 1:
                raise TypeError("ref occurrence index must be a positive integer")
            if type(occurrence.position) is not int or occurrence.position < 0:
                raise TypeError("ref occurrence position must be a non-negative integer")
            if type(occurrence.relevant) is not bool:
                raise TypeError("ref occurrence relevant must be a boolean")
            if not _is_finite_number(occurrence.similarity):
                raise TypeError("ref occurrence similarity must be a finite number")
            if occurrence.mode not in _CONTEXT_MODES:
                raise TypeError("ref occurrence mode is invalid")
            if occurrence.index != verdict.index:
                raise ValueError("ref occurrence index is inconsistent")
        expected_modes = tuple(
            dict.fromkeys(occurrence.mode for occurrence in verdict.occurrences)
        )
        if verdict.context_modes != expected_modes:
            raise ValueError("ref verdict context_modes are inconsistent")

    kept = [verdict.index for verdict in result.verdicts if verdict.relevant]
    removed = [verdict for verdict in result.verdicts if not verdict.relevant]
    return kept, removed


@dataclass(frozen=True)
class LocalReferenceContextSpan:
    """一次标记出现所对应**引用覆盖块**在原文中的区间（TD-530 判定“该块已引用”）。

    ``start``/``end`` 为半开区间，覆盖标记自身所在句 / 列表项 / 引导句+列表块 /
    表格行的原文范围。与 ``local_reference_contexts`` 的语义校验上下文解耦：
    不做短句邻句扩展；标记紧跟在句末标点之后（中间仅空白）时按位置归前一句，
    避免“事实。[1] 下一句”把上一句判成未引用、或短句标记吞并邻句事实
    （TD-530 独立复审 Major）。
    """

    index: int
    position: int
    mode: ContextMode
    start: int
    end: int


@dataclass(frozen=True)
class _ContextPiece:
    raw: str
    marker_offset: int
    mode: ContextMode
    start: int
    end: int


def local_reference_contexts(
    answer_text: str, evidence_count: int,
) -> list[LocalReferenceContext]:
    """按 TD-449 规则为每个有效标记生成去标记的局部答案上下文。"""

    contexts: list[LocalReferenceContext] = []
    for occurrence in parse_reference_occurrences(answer_text, evidence_count):
        piece = _local_context_piece(answer_text, occurrence)
        contexts.append(
            _build_context(occurrence, piece.raw, piece.marker_offset, piece.mode)
        )
    return contexts


def local_reference_context_spans(
    answer_text: str, evidence_count: int,
) -> list[LocalReferenceContextSpan]:
    """为每个有效标记返回引用覆盖块在原文中的区间（TD-530）。

    覆盖块取标记所在列表项 / 表格行 / 引导句+紧邻列表块 / 标记所在句；句子类
    不做邻句扩展，句末标点后紧跟的标记归前一句（纯标记句同样归前一句）。
    """

    spans: list[LocalReferenceContextSpan] = []
    for occurrence in parse_reference_occurrences(answer_text, evidence_count):
        spans.append(_local_coverage_span(answer_text, occurrence))
    return spans


def _local_coverage_span(
    text: str, occurrence: RefMarkerOccurrence,
) -> LocalReferenceContextSpan:
    paragraph_start, paragraph_end = _paragraph_bounds(text, occurrence.start)
    piece = _list_item_context(text, paragraph_start, paragraph_end, occurrence)
    if piece is None:
        piece = _table_context(text, paragraph_start, paragraph_end, occurrence)
    if piece is None:
        piece = _list_lead_in_context(text, occurrence)
    if piece is not None:
        return LocalReferenceContextSpan(
            index=occurrence.index,
            position=occurrence.start,
            mode=piece.mode,
            start=piece.start,
            end=piece.end,
        )
    start, end = _sentence_coverage_span(
        text, paragraph_start, paragraph_end, occurrence,
    )
    return LocalReferenceContextSpan(
        index=occurrence.index,
        position=occurrence.start,
        mode="sentence",
        start=start,
        end=end,
    )


def _sentence_coverage_span(
    text: str,
    paragraph_start: int,
    paragraph_end: int,
    occurrence: RefMarkerOccurrence,
) -> tuple[int, int]:
    """标记的覆盖句区间：不扩展邻居；句末标点后的标记归前一句。"""

    spans = _sentence_spans(text, paragraph_start, paragraph_end)
    current = next(
        (
            index
            for index, (start, end) in enumerate(spans)
            if start <= occurrence.start < end
        ),
        None,
    )
    if current is None:
        return paragraph_start, paragraph_end
    current_start, current_end = spans[current]
    if current > 0:
        previous_start, previous_end = spans[current - 1]
        gap = text[previous_end:occurrence.start]
        current_without_markers = REF_MARKER.sub(
            "", text[current_start:current_end],
        ).strip()
        if gap.strip() == "" and (
            _ends_with_sentence_boundary(text[previous_start:previous_end])
            or _semantic_char_count(current_without_markers) == 0
        ):
            return previous_start, previous_end
    return current_start, current_end


_SENTENCE_CLOSERS = "”’\"'）)】」』》"


def _ends_with_sentence_boundary(span_text: str) -> bool:
    stripped = span_text.rstrip().rstrip(_SENTENCE_CLOSERS)
    return bool(stripped) and stripped[-1] in _SENTENCE_BOUNDARIES


def list_lead_in_block_span(
    text: str, position: int,
) -> tuple[int, int] | None:
    """若 ``position`` 所在行是列表引导句且紧跟列表块，返回引导句到块尾的区间。

    与 ``_list_lead_in_context`` 共用同一结构识别（TD-458）；供定稿判断
    “引导句 + 其列表项”是否已整体带引用。不是引导句或其后无列表块返回 ``None``。
    """

    lines = _all_line_spans(text)
    line_index = _containing_line(lines, position)
    if line_index is None:
        return None
    line_start, line_end = lines[line_index]
    line_text = text[line_start:line_end]
    if not _is_lead_in_line(line_text):
        return None
    last_index = _lead_in_block_last_line(text, lines, line_index)
    if last_index is None:
        return None
    return line_start, lines[last_index][1]


def list_item_group_span(
    text: str, position: int,
) -> tuple[int, int] | None:
    """``position`` 所在列表项的顶层列表项块区间（含嵌套子项与缩进续行）。

    平级列表项各自成块；嵌套子项（如 ``3. …`` 下的 ``   - …``）归入所属顶层
    列表项。供定稿判断“该列表项是否已作为整体带引用”（TD-530）。
    """

    paragraph_start, paragraph_end = _paragraph_bounds(text, position)
    lines = _line_spans(text, paragraph_start, paragraph_end)
    line_index = _containing_line(lines, position)
    if line_index is None:
        return None
    line_text = text[slice(*lines[line_index])]
    if _LIST_ITEM.match(line_text) is None:
        return None
    indent = len(line_text) - len(line_text.lstrip(" \t"))
    top_index = line_index
    cursor = line_index - 1
    while cursor >= 0:
        candidate = text[slice(*lines[cursor])]
        if not candidate.strip():
            break
        if _LIST_ITEM.match(candidate) is not None:
            candidate_indent = len(candidate) - len(candidate.lstrip(" \t"))
            if candidate_indent < indent:
                top_index = cursor
                indent = candidate_indent
        cursor -= 1
    top_text = text[slice(*lines[top_index])]
    top_indent = len(top_text) - len(top_text.lstrip(" \t"))
    last_index = top_index
    for index in range(top_index + 1, len(lines)):
        candidate = text[slice(*lines[index])]
        if not candidate.strip():
            break
        if _LIST_ITEM.match(candidate) is not None:
            candidate_indent = len(candidate) - len(candidate.lstrip(" \t"))
            if candidate_indent <= top_indent:
                break
            last_index = index
        elif candidate[:1] in (" ", "\t"):
            last_index = index  # 缩进续行或更深层嵌套
        else:
            break
    return lines[top_index][0], lines[last_index][1]


def _local_context_piece(
    text: str, occurrence: RefMarkerOccurrence,
) -> _ContextPiece:
    paragraph_start, paragraph_end = _paragraph_bounds(text, occurrence.start)
    piece = _list_item_context(
        text, paragraph_start, paragraph_end, occurrence,
    )
    if piece is None:
        piece = _table_context(text, paragraph_start, paragraph_end, occurrence)
    if piece is None:
        piece = _list_lead_in_context(text, occurrence)
    if piece is None:
        piece = _sentence_context(text, paragraph_start, paragraph_end, occurrence)
    return piece


def _paragraph_bounds(text: str, offset: int) -> tuple[int, int]:
    start = 0
    for match in _PARAGRAPH_BREAK.finditer(text):
        if match.end() <= offset:
            start = match.end()
            continue
        return start, match.start()
    return start, len(text)


def _line_spans(text: str, start: int, end: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    cursor = start
    for match in _LINE_BREAK.finditer(text, start, end):
        if cursor < match.start():
            spans.append((cursor, match.start()))
        cursor = match.end()
    if cursor < end:
        spans.append((cursor, end))
    return spans


def _all_line_spans(text: str) -> list[tuple[int, int]]:
    """全文所有行区间（含空行，start==end）；供跨段列表引导句结构识别。"""

    spans: list[tuple[int, int]] = []
    cursor = 0
    for match in _LINE_BREAK.finditer(text):
        spans.append((cursor, match.start()))
        cursor = match.end()
    spans.append((cursor, len(text)))
    return spans


def _containing_line(
    lines: Sequence[tuple[int, int]], position: int,
) -> int | None:
    for index, (start, end) in enumerate(lines):
        if start <= position < end:
            return index
    return None


def _list_item_context(
    text: str,
    paragraph_start: int,
    paragraph_end: int,
    occurrence: RefMarkerOccurrence,
) -> _ContextPiece | None:
    lines = _line_spans(text, paragraph_start, paragraph_end)
    line_index = _containing_line(lines, occurrence.start)
    if line_index is None:
        return None
    list_start = line_index
    if _LIST_ITEM.match(text[slice(*lines[line_index])]) is None:
        list_start = -1
        for index in range(line_index - 1, -1, -1):
            if _LIST_ITEM.match(text[slice(*lines[index])]) is not None:
                list_start = index
                break
        if list_start < 0:
            return None
    next_item: int | None = None
    for index in range(line_index + 1, len(lines)):
        if _LIST_ITEM.match(text[slice(*lines[index])]) is not None:
            next_item = index
            break
    raw_end = lines[next_item][0] if next_item is not None else paragraph_end
    raw_start = lines[list_start][0]
    return _ContextPiece(
        raw=text[raw_start:raw_end],
        marker_offset=occurrence.start - raw_start,
        mode="list_item",
        start=raw_start,
        end=raw_end,
    )


_LEAD_IN_PHRASES = ("如下", "以下", "包括")


def _is_lead_in_line(line_text: str) -> bool:
    if _LIST_ITEM.match(line_text) is not None:
        return False
    stripped = REF_MARKER.sub("", line_text).strip()
    return stripped.endswith("：") or stripped.endswith(":") or any(
        phrase in stripped for phrase in _LEAD_IN_PHRASES
    )


def _lead_in_block_last_line(
    text: str, lines: Sequence[tuple[int, int]], line_index: int,
) -> int | None:
    """引导句之后紧邻列表块的最后一行下标；无紧邻列表块返回 None。"""

    next_index = line_index + 1
    blank_lines = 0
    while next_index < len(lines) and not text[slice(*lines[next_index])].strip():
        blank_lines += 1
        if blank_lines > 1:
            return None
        next_index += 1
    if next_index >= len(lines):
        return None
    if _LIST_ITEM.match(text[slice(*lines[next_index])]) is None:
        return None

    last_index = next_index
    cursor = next_index + 1
    while cursor < len(lines):
        span_start, span_end = lines[cursor]
        body = text[span_start:span_end]
        if not body.strip():
            break  # 空行（含纯空白行）结束列表块
        if _LIST_ITEM.match(body) is not None:
            last_index = cursor
        elif body[:1] in (" ", "\t"):
            last_index = cursor  # 列表项的缩进续行
        else:
            break
        cursor += 1
    return last_index


def _list_lead_in_context(
    text: str, occurrence: RefMarkerOccurrence,
) -> _ContextPiece | None:
    """列表引导句上的标记：把引导句与紧邻列表块合并为局部上下文（TD-458）。

    例如「申请条件包括 [2]：」后紧跟四个「- …」列表项时，单看引导句余弦不足
    （真实栈 sim=0.63 < 0.70），真正支撑答案的是后续列表块。这里做确定性结构
    识别：引导句（去除标记后以冒号结尾，或含 如下/以下/包括）且其后（至多隔一个
    空行）紧跟列表项时，把「引导句 + 紧邻列表块（列表项及其缩进续行）」作为上下文，
    列表块在首个非列表且非缩进的行处截止，避免并入无关后续内容。
    """

    lines = _all_line_spans(text)
    line_index = _containing_line(lines, occurrence.start)
    if line_index is None:
        return None
    line_start, line_end = lines[line_index]
    # 标记本身位于列表项：交给 _list_item_context（已先行处理）。
    if not _is_lead_in_line(text[line_start:line_end]):
        return None
    last_index = _lead_in_block_last_line(text, lines, line_index)
    if last_index is None:
        return None
    raw_start = line_start
    raw_end = lines[last_index][1]
    return _ContextPiece(
        raw=text[raw_start:raw_end],
        marker_offset=occurrence.start - raw_start,
        mode="paragraph",
        start=raw_start,
        end=raw_end,
    )


def _is_table_line(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= 3 and "|" in stripped


def _table_context(
    text: str,
    paragraph_start: int,
    paragraph_end: int,
    occurrence: RefMarkerOccurrence,
) -> _ContextPiece | None:
    lines = _line_spans(text, paragraph_start, paragraph_end)
    line_index = _containing_line(lines, occurrence.start)
    if line_index is None or not _is_table_line(text[slice(*lines[line_index])]):
        return None

    separator_index: int | None = None
    if line_index + 1 < len(lines) and _TABLE_SEPARATOR.match(
        text[slice(*lines[line_index + 1])]
    ):
        separator_index = line_index + 1
    else:
        for candidate in range(line_index, 0, -1):
            if _TABLE_SEPARATOR.match(text[slice(*lines[candidate])]):
                separator_index = candidate
                break
    if separator_index is None or separator_index == 0:
        return None

    table_start = separator_index - 1
    if table_start > line_index or not all(
        _is_table_line(text[slice(*lines[index])])
        for index in range(table_start, line_index + 1)
    ):
        return None

    header_end = lines[separator_index][1]
    header = text[lines[table_start][0]:header_end]
    current_start, current_end = lines[line_index]
    current = text[current_start:current_end]
    if line_index in (table_start, separator_index):
        raw = header
        marker_offset = occurrence.start - lines[table_start][0]
        span_start, span_end = lines[table_start][0], header_end
    else:
        raw = f"{header}\n{current}"
        marker_offset = len(header) + 1 + occurrence.start - current_start
        span_start, span_end = current_start, current_end
    return _ContextPiece(
        raw=raw,
        marker_offset=marker_offset,
        mode="table",
        start=span_start,
        end=span_end,
    )


def _sentence_context(
    text: str,
    paragraph_start: int,
    paragraph_end: int,
    occurrence: RefMarkerOccurrence,
) -> _ContextPiece:
    spans = _sentence_spans(text, paragraph_start, paragraph_end)
    current = next(
        (
            index
            for index, (start, end) in enumerate(spans)
            if start <= occurrence.start < end
        ),
        None,
    )
    if current is None:
        raw_start = paragraph_start
        raw_end = paragraph_end
        mode: ContextMode = "paragraph"
    else:
        first = current
        last = current
        current_start, current_end = spans[current]
        if _semantic_char_count(text[current_start:current_end]) < _MIN_CONTEXT_ALNUM:
            first = max(0, current - 1)
            last = min(len(spans) - 1, current + 1)
        raw_start = spans[first][0]
        raw_end = spans[last][1]
        expanded = first != current or last != current
        if expanded:
            mode = "neighbor_sentence"
        elif len(spans) == 1:
            mode = "paragraph"
        else:
            mode = "sentence"
    return _ContextPiece(
        raw=text[raw_start:raw_end],
        marker_offset=occurrence.start - raw_start,
        mode=mode,
        start=raw_start,
        end=raw_end,
    )


def _sentence_spans(text: str, start: int, end: int) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    cursor = start
    for match in _SENTENCE_OR_LINE_BREAK.finditer(text, start, end):
        candidate_end = (
            match.end()
            if match.group() in _SENTENCE_BOUNDARIES
            else match.start()
        )
        trimmed_start, trimmed_end = _trim_span(text, cursor, candidate_end)
        if trimmed_start < trimmed_end:
            spans.append((trimmed_start, trimmed_end))
        cursor = match.end()
    trimmed_start, trimmed_end = _trim_span(text, cursor, end)
    if trimmed_start < trimmed_end:
        spans.append((trimmed_start, trimmed_end))
    if not spans:
        spans.append((start, end))
    return spans


def _trim_span(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _semantic_char_count(text: str) -> int:
    without_markers = REF_MARKER.sub("", text)
    return sum(character.isalnum() for character in without_markers)


def _build_context(
    occurrence: RefMarkerOccurrence,
    raw: str,
    marker_offset: int,
    mode: ContextMode,
) -> LocalReferenceContext:
    marker_end = marker_offset + occurrence.end - occurrence.start
    bounded_raw, bounded = _bound_context(raw, marker_offset, marker_end)
    return LocalReferenceContext(
        index=occurrence.index,
        position=occurrence.start,
        mode="bounded" if bounded else mode,
        text=_normalize_context(bounded_raw),
    )


def _bound_context(
    raw: str, marker_start: int, marker_end: int,
) -> tuple[str, bool]:
    if len(raw) <= _MAX_CONTEXT_CHARS:
        return raw, False
    start = max(
        0,
        min(
            marker_start - _MAX_CONTEXT_CHARS // 2,
            len(raw) - _MAX_CONTEXT_CHARS,
        ),
    )
    end = start + _MAX_CONTEXT_CHARS
    # 在不超过上限的前提下，尽量避开词中间：左缘向后、右缘向前各找一次
    # 标点/空白；窗口始终保留标记左侧至 marker_start、右侧自 marker_end
    # 起各至少 16 个 Unicode 码点的上下文。
    start_search_end = min(
        start + _BOUNDARY_SEARCH_CHARS,
        marker_start - _MIN_BOUND_SIDE_CHARS - 1,
    )
    if start_search_end >= start:
        for position in range(start, start_search_end + 1):
            if raw[position] in _CONTEXT_BREAKS:
                start = position + 1
                break
    end_search_start = max(
        end - _BOUNDARY_SEARCH_CHARS, marker_end + _MIN_BOUND_SIDE_CHARS,
    )
    for position in range(end, end_search_start - 1, -1):
        if raw[position - 1] in _CONTEXT_BREAKS:
            end = position
            break
    return raw[start:end], True


def _normalize_context(raw: str) -> str:
    text = REF_MARKER.sub("", raw).replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for line in text.split("\n"):
        leading = line[:len(line) - len(line.lstrip(" \t"))]
        body = re.sub(r"[ \t]+", " ", line[len(leading):]).rstrip()
        body = re.sub(r" +([，。！？!?；;：:,.])", r"\1", body)
        lines.append(leading + body)
    return "\n".join(lines).strip()


class RefSemanticChecker:
    """局部上下文语义相关性判定器（阈值 Settings 化）。"""

    def __init__(self, *, embedder: EmbedPort, min_similarity: float) -> None:
        """绑定嵌入端口与阈值；阈值须在 [0, 1]（余弦值域）。"""

        if not 0.0 <= min_similarity <= 1.0:
            raise ValueError(f"min_similarity 必须在 [0, 1]：{min_similarity}")
        self._embedder = embedder
        self._min_similarity = min_similarity

    @property
    def min_similarity(self) -> float:
        """当前阈值（trace/事件记录用）。"""

        return self._min_similarity

    async def similarity_to_evidence(
        self, texts: Sequence[str], evidence: Sequence[ChatEvidence],
    ) -> list[list[float]]:
        """逐文本 × 逐证据的余弦相似度矩阵（供 TD-469 零引用证据绑定用）。

        行与 ``texts`` 等长、列与 ``evidence`` 等长；空输入返回空/空行，
        不触发嵌入。与 ``check`` 共用同一嵌入端口，避免调用方触碰私有字段。
        """

        if not texts:
            return []
        evidence_texts = [item.text for item in evidence]
        if not evidence_texts:
            return [[] for _ in texts]
        unique_texts = list(dict.fromkeys(texts))
        unique_evidence = list(dict.fromkeys(evidence_texts))
        vectors = await self._embedder.embed([*unique_texts, *unique_evidence])
        text_vectors = dict(zip(unique_texts, vectors, strict=False))
        offset = len(unique_texts)
        evidence_vectors = dict(
            zip(unique_evidence, vectors[offset:], strict=False)
        )
        rows: list[list[float]] = []
        for text in texts:
            text_vec = text_vectors[text]
            rows.append(
                [
                    cosine_similarity(text_vec, evidence_vectors[evidence_text])
                    for evidence_text in evidence_texts
                ]
            )
        return rows

    async def check(
        self, answer_text: str, evidence: Sequence[ChatEvidence],
    ) -> RefCheckResult:
        """逐出现位置校验局部上下文，并按证据序号聚合。

        `nav:` 证据直接视为相关（sim=1.0），不参与嵌入；零引用不触发嵌入。
        同一序号任一处局部上下文不相关，则该证据整体从 citation 面剔除。
        """

        occurrences = parse_reference_occurrences(answer_text, len(evidence))
        if not occurrences:
            return RefCheckResult(cited=[], verdicts=[], removed=[], checked=True)
        cited = sorted({item.index for item in occurrences})
        nav_indices = {
            index for index in cited if evidence[index - 1].chunk_id.startswith("nav:")
        }
        contexts = [
            context
            for context in local_reference_contexts(answer_text, len(evidence))
            if context.index not in nav_indices
        ]
        non_empty_contexts = [context for context in contexts if context.text]
        checked_indices = [index for index in cited if index not in nav_indices]
        unique_context_texts = list(dict.fromkeys(c.text for c in non_empty_contexts))
        unique_evidence_texts = list(
            dict.fromkeys(evidence[index - 1].text for index in checked_indices)
        )
        vectors: list[list[float]] = []
        if unique_context_texts or unique_evidence_texts:
            vectors = await self._embedder.embed([*unique_context_texts, *unique_evidence_texts])
        context_vectors = dict(zip(unique_context_texts, vectors, strict=False))
        evidence_offset = len(unique_context_texts)
        evidence_vectors = dict(
            zip(unique_evidence_texts, vectors[evidence_offset:], strict=False)
        )

        occurrence_verdicts_by_index: dict[int, list[RefOccurrenceVerdict]] = {
            index: [] for index in cited
        }
        for context in contexts:
            evidence_vec = evidence_vectors[evidence[context.index - 1].text]
            context_vec = context_vectors.get(context.text)
            similarity = (
                0.0
                if context_vec is None
                else cosine_similarity(context_vec, evidence_vec)
            )
            occurrence_verdicts_by_index[context.index].append(
                RefOccurrenceVerdict(
                    index=context.index,
                    position=context.position,
                    mode=context.mode,
                    similarity=similarity,
                    relevant=similarity >= self._min_similarity,
                )
            )

        verdicts: list[RefVerdict] = []
        for index in cited:
            if index in nav_indices:
                nav_occurrences = tuple(
                    RefOccurrenceVerdict(
                        index=index,
                        position=item.start,
                        mode="nav",
                        similarity=1.0,
                        relevant=True,
                    )
                    for item in occurrences
                    if item.index == index
                )
                verdicts.append(
                    RefVerdict(
                        index=index,
                        chunk_id=evidence[index - 1].chunk_id,
                        similarity=1.0,
                        relevant=True,
                        occurrences=nav_occurrences,
                        occurrence_count=len(nav_occurrences),
                        irrelevant_occurrence_count=0,
                        context_modes=("nav",),
                    )
                )
                continue
            per_occurrence = occurrence_verdicts_by_index[index]
            occurrences_for_index = per_occurrence or [
                RefOccurrenceVerdict(
                    index=index,
                    position=next(
                        item.start for item in occurrences if item.index == index
                    ),
                    mode="paragraph",
                    similarity=0.0,
                    relevant=False,
                )
            ]
            min_similarity = min(item.similarity for item in occurrences_for_index)
            irrelevant_count = sum(not item.relevant for item in occurrences_for_index)
            verdicts.append(
                RefVerdict(
                    index=index,
                    chunk_id=evidence[index - 1].chunk_id,
                    similarity=min_similarity,
                    relevant=irrelevant_count == 0,
                    occurrences=tuple(occurrences_for_index),
                    occurrence_count=len(occurrences_for_index),
                    irrelevant_occurrence_count=irrelevant_count,
                    context_modes=tuple(
                        dict.fromkeys(item.mode for item in occurrences_for_index)
                    ),
                )
            )

        verdicts.sort(key=lambda verdict: verdict.index)
        removed = [verdict for verdict in verdicts if not verdict.relevant]
        if removed:
            logger.info(
                "引用语义校验剔除 %d 条（阈值 %.2f，局部上下文）：%s",
                len(removed),
                self._min_similarity,
                ",".join(
                    f"[{verdict.index}]sim={verdict.similarity:.2f}"
                    for verdict in removed
                ),
            )
        return RefCheckResult(
            cited=cited, verdicts=verdicts, removed=removed, checked=True
        )
