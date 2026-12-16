"""示例/占位联系方式确定性拦截（TD-538 / citation-020）。

引用定稿与证据拼装共用本模块的纯函数：只替换**电话/热线类示例或全零占位号码**，
不编造真实号码，不改写其它文本；原始证据对象与引用快照由调用方保持原样。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 输出护栏规则名（guard_events/metrics 共用；direction="output"）。
PLACEHOLDER_CONTACT_RULE = "output.placeholder_contact"
# 固定替换话术（不依赖模型生成、不引入任何号码）。
PLACEHOLDER_CONTACT_REPLACEMENT = "具体号码请以学校官方公布为准"
_PLACEHOLDER_CONTACT_PAREN = f"（{PLACEHOLDER_CONTACT_REPLACEMENT}）"

_DIGITS = "0123456789０１２３４５６７８９"
_FULLWIDTH_ZERO = "0０"
_HYPHENS = "-－‐‑‒–—―−"
_SPACE = " \t\u00a0"
# 单个号码片段：连续数字，或 2–4 段由连字符/空白分隔的数字（最多 15 位由校验兜底）。
_PHONE_NUMBER_PATTERN = (
    rf"[0-9０-９]+(?:[{_SPACE}]*[{_HYPHENS}][{_SPACE}]*[0-9０-９]+"
    rf"|[{_SPACE}]+[0-9０-９]+){{0,3}}"
)
_PHONE_NUMBER_RE = re.compile(
    rf"(?<![0-9０-９A-Za-z])(?P<number>{_PHONE_NUMBER_PATTERN})(?![0-9０-９A-Za-z])"
)
_PLACEHOLDER_LABEL = (
    r"(?:示例|样例|占位|演示|虚构|测试)"
    r"(?:(?:联系)?(?:电话号码|电话|热线电话号码|热线电话|热线号码|热线|联系方式|号码))?"
)
_LABELED_PLACEHOLDER_RE = re.compile(
    rf"(?P<label>{_PLACEHOLDER_LABEL})"
    rf"[{_SPACE}]*(?:[:：]|为|是)?[{_SPACE}]*"
    rf"(?P<number>{_PHONE_NUMBER_PATTERN})"
)
_GROUP_SPLIT_RE = re.compile(rf"[{_HYPHENS}{_SPACE}]+")
_CONTACT_NOUNS = ("号码", "电话", "热线", "联系方式")


@dataclass(frozen=True)
class PlaceholderSanitizeResult:
    """净化结果：替换后的文本与命中的占位表达式数量（不保存原文/号码）。"""

    text: str
    redactions: int = 0


def _digits_only(text: str) -> str:
    return "".join(ch for ch in text if ch in _DIGITS)


def _is_all_zero(digits: str) -> bool:
    return bool(digits) and all(ch in _FULLWIDTH_ZERO for ch in digits)


def _looks_like_phone_number(text: str, *, labeled_with_contact_noun: bool) -> bool:
    """号码形态校验：排除日期、学年区间与无联系方式名词的 5–6 位短数字。"""

    digits = _digits_only(text)
    if not 5 <= len(digits) <= 15:
        return False
    groups = [group for group in _GROUP_SPLIT_RE.split(text.strip()) if group]
    if not 1 <= len(groups) <= 4:
        return False
    if (
        len(groups) == 3
        and len(groups[0]) == 4
        and len(groups[1]) <= 2
        and len(groups[2]) <= 2
    ):
        # YYYY-MM-DD / YYYY-M-D
        return False
    # 排除 YYYY-YYYY 学年/年份区间、YYYY-MM 年月
    if (
        len(groups) == 2
        and len(groups[0]) == 4
        and groups[0][0] in "12"
        and len(groups[1]) <= 4
    ):
        return False
    # 单独 5–6 位数字只有带“电话/热线/号码/联系方式”名词时才视为短号。
    return not (len(groups) == 1 and len(digits) <= 6 and not labeled_with_contact_noun)


def _replacement_for(
    text: str, start: int, end: int,
) -> tuple[int, int, str]:
    """占位表达式位于独立括号内则整段替换为固定括号话术，否则只替换表达式。"""

    left = start
    while left > 0 and text[left - 1] in _SPACE:
        left -= 1
    right = end
    while right < len(text) and text[right] in _SPACE:
        right += 1
    if (
        left > 0
        and right < len(text)
        and (
            (text[left - 1] == "（" and text[right] == "）")
            or (text[left - 1] == "(" and text[right] == ")")
        )
    ):
        return left - 1, right + 1, _PLACEHOLDER_CONTACT_PAREN
    return start, end, PLACEHOLDER_CONTACT_REPLACEMENT


def sanitize_placeholder_contacts(text: str) -> PlaceholderSanitizeResult:
    """替换文本中的示例/占位电话号码；幂等，无命中时逐字返回原文。"""

    matches: list[tuple[int, int]] = []
    # 1) 带“示例/样例/占位/演示/虚构/测试”等明确标记（可带号码/电话/热线名词）的号码。
    for match in _LABELED_PLACEHOLDER_RE.finditer(text):
        number = match.group("number")
        label = match.group("label")
        has_contact_noun = any(noun in label for noun in _CONTACT_NOUNS)
        if _looks_like_phone_number(number, labeled_with_contact_noun=has_contact_noun):
            matches.append((match.start(), match.end()))
    # 2) 无标签但数字全为 0、总数 >= 7 且符合号码形态的串（如 0000-0000000）。
    for match in _PHONE_NUMBER_RE.finditer(text):
        start, end = match.span()
        if any(not (end <= used_start or start >= used_end) for used_start, used_end in matches):
            continue
        number = match.group("number")
        digits = _digits_only(number)
        if (
            len(digits) >= 7
            and _is_all_zero(digits)
            and _looks_like_phone_number(number, labeled_with_contact_noun=False)
        ):
            matches.append((start, end))
    if not matches:
        return PlaceholderSanitizeResult(text=text, redactions=0)

    matches.sort()
    pieces: list[str] = []
    cursor = 0
    redactions = 0
    for start, end in matches:
        rep_start, rep_end, replacement = _replacement_for(text, start, end)
        if rep_end <= cursor:
            continue
        if rep_start < cursor:
            rep_start = cursor
        pieces.append(text[cursor:rep_start])
        pieces.append(replacement)
        cursor = rep_end
        redactions += 1
    pieces.append(text[cursor:])
    return PlaceholderSanitizeResult(text="".join(pieces), redactions=redactions)
