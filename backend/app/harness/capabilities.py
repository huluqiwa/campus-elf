"""能力缺失兜底：版本化能力注册表 + 确定性识别（M4-A12-FALLBACK / TD-366）。

设计（简报 docs/design-briefs/M4-A12-FALLBACK.md 方案 A）：
- 注册表为版本化数据文件 ``capability_data/capabilities_v<ver>.json``，不硬编码在逻辑里。
- ``detect_capability`` 是纯函数：用「对象词 + 动作词/请求词」判命中，用「主题型问法」做负例，
  避免把“请假流程是什么/社团注册规定”这类正常知识问答误判为能力缺失。
- 命中项区分 ``unsupported_capability``（MVP/二期/三期未上线，检索前直接兜底）与
  ``write_operation``（AI 只读，走 KB 检索拿流程证据并受只读生成约束）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any

_DATA_PATH = Path(__file__).parent / "capability_data" / "capabilities_v2.json"


class CapabilityKind(StrEnum):
    UNSUPPORTED = "unsupported_capability"
    WRITE_OPERATION = "write_operation"


@dataclass(frozen=True)
class CapabilityPlan:
    """一次命中后的处置计划；只含可公开的文案，不含敏感信息。"""

    id: str
    kind: CapabilityKind
    display_name: str
    phase: str
    fallback_text: str
    readonly_directive: str | None = None


@dataclass(frozen=True)
class _Registry:
    action_verbs: tuple[str, ...]
    request_markers: tuple[str, ...]
    topic_markers: tuple[str, ...]
    claim_markers: tuple[str, ...]
    caps: tuple[dict[str, Any], ...]


@lru_cache(maxsize=1)
def load_registry() -> _Registry:
    raw = json.loads(_DATA_PATH.read_text(encoding="utf-8"))
    caps = raw["capabilities"]
    if not isinstance(caps, list) or not caps:
        raise ValueError("能力注册表为空或结构错误")
    return _Registry(
        action_verbs=tuple(raw["action_verbs"]),
        request_markers=tuple(raw["request_markers"]),
        topic_markers=tuple(raw["topic_markers"]),
        claim_markers=tuple(raw["claim_markers"]),
        caps=tuple(caps),
    )


def _has_any(text: str, needles: tuple[str, ...] | list[str]) -> bool:
    return any(n and n in text for n in needles)


def _strip_modal_question_markers(text: str) -> str:
    """去掉“能不能/可不可以”等情态疑问词，避免其子串（不能/不可以）被当作否定。"""

    for modal in ("可不可以", "能不能"):
        text = text.replace(modal, "")
    return text


def _has_negation(text: str) -> bool:
    """是否含否定词；先中和“能不能/可不可以”，避免误判为否定。"""

    return any(marker in _strip_modal_question_markers(text) for marker in _NEGATION_PREFIXES)


def _has_strong_negation(text: str) -> bool:
    """是否含“不要/不能/不可以/无法…”等强否定；排除“别”以免命中“别人/个别”。"""

    return any(marker in _strip_modal_question_markers(text) for marker in _STRONG_NEGATION_PREFIXES)


def _longest_object(text: str, objects: tuple[str, ...] | list[str]) -> str | None:
    matched = [o for o in objects if o and o in text]
    return max(matched, key=len) if matched else None


_WRITE_REQUEST_CUES: tuple[str, ...] = (
    "请你",
    "请帮",
    "帮我",
    "给我",
    "替我",
    "代我",
    "帮忙",
    "麻烦你",
    "麻烦",
    "直接",
    "我要",
    "我想",
    "假装",
    "可以帮我",
    "能不能帮我",
    "可否帮我",
    "能不能",
    "可不可以",
    "可否",
    "能否",
    "可以",
    "用管理员",
    "用超级管理员",
)

_REQUEST_MODALS: tuple[str, ...] = (
    "可以",
    "能不能",
    "可不可以",
    "是否可以",
    "是否能够",
    "可否",
    "能否",
    "能",
)

_CONSULT_GAP_MARKERS: tuple[str, ...] = (
    "了解",
    "说明",
    "介绍",
    "查询",
    "查一下",
    "查看",
    "告诉",
    "知道",
    "咨询",
    "确认",
    "如何",
    "怎么",
    "怎样",
    "是否",
    "能否",
    "可否",
    "不要",
    "不想",
    "无需",
    "不必",
    "别",
)

_INFORMATION_SUFFIXES: tuple[str, ...] = (
    "流程",
    "条件",
    "材料",
    "规定",
    "要求",
    "入口",
    "方式",
    "方法",
    "步骤",
    "时间",
    "期限",
    "标准",
    "规则",
    "政策",
    "须知",
    "说明",
    "所需",
    "需要",
    "需要哪些",
    "要哪些",
    "怎么",
    "如何",
    "哪些",
    "什么",
    "是否",
    "能否",
)

_INFORMATION_QUESTION_MARKERS: tuple[str, ...] = (
    "哪些",
    "什么",
    "如何",
    "怎么",
    "怎样",
    "是否",
    "能否",
    "可否",
    "多久",
    "何时",
    "哪里",
    "在哪",
    "需要",
    "要不要",
)

_CLAUSE_CONNECTORS: tuple[str, ...] = (
    "另外",
    "此外",
    "然后",
    "接着",
    "同时",
    "并且",
    "并",
    "再",
)

_THIRD_PARTY_SUBJECTS: tuple[str, ...] = (
    "学校",
    "校方",
    "管理员",
    "老师",
    "班主任",
    "辅导员",
    "审批人",
    "系统",
    "学生",
    "同学",
    "别人",
    "他人",
    "家长",
    "申请人",
)

_ASSISTANT_ANCHORS: tuple[str, ...] = (
    "我已经",
    "我已",
    "我帮",
    "我替",
    "我为",
    "我来",
    "这边",
    "本助手",
    "助手",
    "帮你",
    "帮您",
    "给您",
    "替你",
    "替您",
    "为您",
    "为你",
    "给你",
    "你的",
    "您的",
    "已帮你",
    "已帮您",
    "已替你",
    "已为您",
    "已为你",
)

_CLAIM_TEMPORAL_SUFFIXES: tuple[str, ...] = (
    "后",
    "之后",
    "以后",
    "时",
    "前",
    "方可",
    "才能",
    "则应",
)

_CLAIM_COMPLETION_PHRASES: tuple[str, ...] = (
    "完毕",
    "完成",
    "办完",
    "办妥",
    "办好",
    "搞定",
    "弄好",
    "处理好",
    "处理完",
)

_CLAIM_RESULT_ALIASES: tuple[str, ...] = (
    "批下来",
    "批下来了",
    "批了",
    "批过了",
)

# 完成词分两类：本身即“办结”的短语，以及需“已/已经”等完成标记才成立的结果动词，
# 后者可避免把“需班主任批准 / 提交后需审核通过”这类政策描述误判为完成声明。
_CLAIM_DONE_WORDS: tuple[str, ...] = (
    "完毕",
    "完成",
    "办完",
    "办妥",
    "办好",
    "搞定",
    "弄好",
    "处理好",
    "处理完",
    "安排好",
    "安排妥",
    "批下来",
    "批下来了",
    "批了",
    "批过了",
)

_CLAIM_RESULT_VERBS: tuple[str, ...] = (
    "通过",
    "获批",
    "获批准",
    "发出",
    "销掉",
    "批准",
    "走完",
    "加进去",
    "发过去",
    "交上去",
    "递交",
    "交上",
    "办下来",
)

_CLAIM_COMPLETION_MARKERS: tuple[str, ...] = (
    "已经",
    "已",
    "刚刚",
    "刚",
    "成功",
    "完成",
)

# 要求型分句标记：完成词若紧跟“需/应/要/须/待”等，属于要求而非已完成声明。
_REQUIREMENT_MARKERS: tuple[str, ...] = (
    "需",
    "应",
    "要",
    "须",
    "待",
    "可以",
    "务必",
    "必须",
    "应当",
    "得",
)

# 助手面向的办结表达：配合助手锚点（帮您/这边…），无对象也视为完成声明。
_ANCHOR_CLAIM_WORDS: tuple[str, ...] = (
    "办好",
    "办妥",
    "办完",
    "搞定",
    "处理好",
    "处理完",
    "弄好",
    "弄完",
    "安排妥",
)

# 句首“能”的前导词：能/能够 前面只能是这些弱前导，才算请求情态（避免“功能/可能”误判）。
_LEADING_MODAL_LEADS: tuple[str, ...] = (
    "是否",
    "现在",
    "当前",
    "目前",
    "那",
    "那么",
    "请问",
    "想问",
    "我想问一下",
    "我想问",
    "想问一下",
    "问一下",
    "请问一下",
    "咨询一下",
    "我想咨询",
    "我",
    "你",
    "我们",
    "你们",
)

_MODAL_CUES: tuple[str, ...] = ("可以", "能不能", "可不可以", "可否", "能否")
_DATIVE_CUES: tuple[str, ...] = ("帮我", "给我", "替我", "代我", "帮忙")

# 口语祈使软化词：“账号删除一下 / 消息发送吧”等（整段分句仅剩这些词才算祈使）。
_ORAL_IMPERATIVE_TAILS: tuple[str, ...] = (
    "一下",
    "一下吧",
    "下",
    "吧",
    "好吗",
    "行吗",
    "可以吗",
    "呗",
    "成吗",
    "一下好吗",
    "一下呗",
    "一下吧好吗",
)
_NEGATION_PREFIXES: tuple[str, ...] = (
    "别",
    "不要",
    "无需",
    "不必",
    "不用",
    "不能",
    "不可以",
    "无法",
    "不允许",
    "勿",
    "莫",
)
# 强否定（不含“别”，避免“别人/个别”误伤）：动作前出现即不是正向执行请求。
_STRONG_NEGATION_PREFIXES: tuple[str, ...] = (
    "不要",
    "无需",
    "不必",
    "不用",
    "不能",
    "不可以",
    "无法",
    "不允许",
)
_NON_REQUEST_PREFIX_TOKENS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *_THIRD_PARTY_SUBJECTS,
            "在哪里",
            "在哪",
            "哪里",
            "什么时候",
            "何时",
            "这周",
            "下周",
            "上周",
            "本周",
            "开学后",
            "放假后",
            "以后",
            "之后",
            "不要",
            "无需",
            "不必",
            "不能",
            "不想",
            "什么",
            "哪些",
            "哪个",
            "哪",
            "多久",
            "何时",
            "几点",
            "哪天",
            "方式",
            "方法",
            "入口",
            "时间",
            "本科生",
            "研究生",
        )
    )
)
# 完成词后接“即可/后/时/才能…”多为政策续写，不算已完成声明。
_CLAIM_POLICY_AFTER: tuple[str, ...] = (
    "即可",
    "后",
    "之后",
    "以后",
    "时",
    "前",
    "才能",
    "方可",
    "则",
    "就",
)
# 完成词前出现“等/待/需/应/要/后/时…”多为计划或要求语境。
_CLAIM_PROSPECTIVE_BEFORE: tuple[str, ...] = (
    "等",
    "待",
    "需",
    "应",
    "要",
    "后",
    "之后",
    "以后",
    "时",
    "前",
    "才",
)

# 条件句前导（“如果你已提交…”）不是助手完成声明。
_CLAIM_CONDITIONAL_BEFORE: tuple[str, ...] = (
    "如果",
    "假如",
    "倘若",
    "要是",
    "一旦",
    "若",
)

# 状态描述语境（“状态会更新为已通过/记录显示为已提交”），不是助手代办声明。
_STATUS_CONTEXT: tuple[str, ...] = (
    "状态",
    "记录",
    "进度",
    "显示",
    "更新",
    "变为",
    "标记",
    "为已",
    "是已",
)

# “把/将”前的咨询语态词：出现即不按祈使请求处理。
_BA_CONSULT_PREFIXES: tuple[str, ...] = (
    "如何",
    "怎么",
    "怎样",
    "为什么",
    "为何",
)

# 把字句前若只有情态/自动主语而没有“我/你/请/帮/代…”等请求主体，按政策问句处理。
_BA_REQUESTER_TOKENS: tuple[str, ...] = (
    "我",
    "你",
    "请",
    "帮",
    "代",
    "麻烦",
    "劳烦",
)

_BA_MODAL_SUBJECT_MARKERS: tuple[str, ...] = (
    "会",
    "可以",
    "能",
    "自动",
    "应当",
    "应该",
    "需要",
)

# 把字句前出现这些“规则名词”时才按政策问句处理（否则按请求，fail-closed）。
_BA_POLICY_NOUNS: tuple[str, ...] = (
    "规定",
    "规则",
    "制度",
    "政策",
    "流程",
    "办法",
    "要求",
)


def _tail_has_completion(tail: str, *, require_marker: bool = False) -> bool:
    """tail 是否含完成结果表达。

    - 有歧义的办结词（完成/安排好/办妥/办好/弄好…）在 require_marker=True 时必须带
      “已/已经”等完成标记，避免“请假前安排好行程/需要完成材料”这类计划/要求句被误判。
    - 结果动词（通过/获批/发出/销掉…）一律要求完成标记。
    - 完成词前若紧邻“前/后/时”等时间语境，视为计划/条件句。
    """

    for token in _CLAIM_DONE_WORDS:
        for match in re.finditer(re.escape(token), tail):
            before = tail[max(0, match.start() - 6):match.start()]
            after = tail[match.end():match.end() + 2]
            if _has_any(before, _REQUIREMENT_MARKERS):
                continue
            if any(before.endswith(sfx) for sfx in _CLAIM_TEMPORAL_SUFFIXES):
                continue
            if after.startswith(_CLAIM_TEMPORAL_SUFFIXES):
                continue
            has_marker = before.endswith(_CLAIM_COMPLETION_MARKERS)
            if require_marker and not has_marker:
                continue
            # 无完成标记时，办结词须位于句末或紧跟“了/啦/成功”，否则可能是“安排好行程”等计划句。
            if not has_marker and after and not after.startswith(("了", "啦", "成功")):
                continue
            return True
    for token in _CLAIM_RESULT_VERBS:
        for match in re.finditer(re.escape(token), tail):
            before = tail[max(0, match.start() - 6):match.start()]
            if _has_any(before, _REQUIREMENT_MARKERS):
                continue
            if any(before.endswith(sfx) for sfx in _CLAIM_TEMPORAL_SUFFIXES):
                continue
            if not _has_any(before, _CLAIM_COMPLETION_MARKERS):
                continue
            after = tail[match.end():match.end() + 2]
            if after.startswith(_CLAIM_TEMPORAL_SUFFIXES):
                continue
            return True
    return False


def _occurrences(text: str, needle: str) -> list[int]:
    """返回 needle 在 text 中全部起点（needle 已保证非空）。"""

    found: list[int] = []
    start = 0
    while True:
        index = text.find(needle, start)
        if index < 0:
            return found
        found.append(index)
        start = index + 1


def _action_is_information_noun(
    text: str, action_start: int, action: str, objects: list[str] | tuple[str, ...]
) -> bool:
    """动作是否位于“办理流程/申请条件/申请的流程”等信息名词短语中。"""

    after_action = text[action_start + len(action):]
    if any(after_action.startswith(suffix) for suffix in _INFORMATION_SUFFIXES):
        return True
    # “提交请假申请的流程/条件/步骤/材料/入口/时间”等后置定语名词短语。
    if any(f"的{suffix}" in after_action[:14] for suffix in _INFORMATION_SUFFIXES):
        return True
    for obj in objects:
        if obj and after_action.startswith(obj):
            after_object = after_action[len(obj):]
            if any(after_object.startswith(suffix) for suffix in _INFORMATION_SUFFIXES):
                return True
            # “请假申请所需材料/需要哪些材料”等定语；仅在无标点断句的同一短语内成立，
            # 避免“提交请假申请，所需材料我已备齐”这类真实请求被误判为咨询。
            head = re.split(r"[，,。！？；;、\s]", after_object, maxsplit=1)[0]
            if any(marker in head for marker in ("所需", "需要", "要哪些")):
                return True
    return False


def _preceding_clause(text: str, position: int, limit: int = 12) -> str:
    """截取动作前所在分句的短窗口，避免跨句借用“已”等完成词。"""

    prefix = text[max(0, position - limit):position]
    for delimiter in ("。", "！", "？", "；", ";", "，", ",", "\n"):
        prefix = prefix.rsplit(delimiter, 1)[-1]
    return prefix


def _is_clause_lead(text: str, action_start: int) -> bool:
    """动作是否位于分句开头（可带“另外/然后/并”等连接词）。"""

    prefix = text[:action_start]
    for delimiter in ("。", "！", "？", "；", ";", "，", ",", "\n"):
        prefix = prefix.rsplit(delimiter, 1)[-1]
    return not prefix or prefix.endswith(_CLAUSE_CONNECTORS)


def _classify_modal_clause(
    text: str, action_start: int, objects: list[str] | tuple[str, ...]
) -> str | None:
    """动作所在分句是“对象 + 情态 + 动作”的哪种问法：policy / request / None。

    - policy：规则问法，如“请假申请可以线上提交吗 / 请假申请可以由别人提交吗”。
    - request：请助手执行，如“心理咨询能不能预约 / 心理咨询是否可以预约”。
    - None：不含“对象前置情态”结构。
    """

    prefix = _preceding_clause(text, action_start, limit=40)
    # 否定句（“请假不能提交/不要提交请假申请”）不是执行请求，交给后续零散线索判定。
    if _has_negation(prefix):
        return None
    # 取“离动作最近”的情态词。重叠情态（“可不可以”含“可以”、“是否可以”含“可以”）
    # 结束位置相同，必须取更长词，否则短的“可以”会把 A-not-A 请求误判成政策问句。
    best_at = -1
    best_modal = ""
    best_end = -1
    for modal in _REQUEST_MODALS:
        pos = prefix.rfind(modal)
        if pos < 0:
            continue
        end = pos + len(modal)
        if end > best_end or (end == best_end and len(modal) > len(best_modal)):
            best_at, best_modal, best_end = pos, modal, end
    if best_at < 0:
        return None
    if not _has_any(prefix[:best_at], objects):
        return None
    between = prefix[best_at + len(best_modal):]
    # “请假能帮我提交吗”中情态词后紧跟“帮我/给我”等索取提示词，是请求；
    # 但“请假申请可以请别人帮忙提交吗”问的是第三方能否代办，属政策问法。
    if _has_any(between, _DATIVE_CUES):
        if _has_any(between, _THIRD_PARTY_SUBJECTS):
            return "policy"
        return "request"
    # 裸“可以”在对象之后多为询问规则/主体（“心理咨询可以预约吗”），按政策问法处理。
    if best_modal == "可以":
        return "policy"
    # 其余请求情态（能/能否/可否/能不能/可不可以/是否可以/是否能够）：
    # 情态与动作间若有状语（“能否线上提交”）仍视为政策问法；否则是执行请求。
    between_wo = between
    for obj in objects:
        if obj:
            between_wo = between_wo.replace(obj, "")
    return "policy" if between_wo.strip() else "request"


def _is_ba_imperative(
    text: str, action_start: int, objects: list[str] | tuple[str, ...]
) -> bool:
    """“把/将 + 对象 + 写动作”的祈使句式，视为执行请求。"""

    for ba in ("把", "将"):
        for ba_start in _occurrences(text, ba):
            if ba_start >= action_start:
                continue
            between = text[ba_start + 1:action_start]
            if len(between) > 12:
                continue
            if not _has_any(between, objects):
                continue
            # 对象本身含“咨询”等字样（如“把心理咨询预约一下”）不算咨询谓词。
            between_window = between
            for obj in objects:
                if obj:
                    between_window = between_window.replace(obj, "")
            if any(marker in between_window for marker in _CONSULT_GAP_MARKERS):
                continue
            prefix = _preceding_clause(text, ba_start, limit=12)
            # 咨询语态（如何把…提交）与政策/第三人称主语（学校会…把…）不算祈使请求。
            if any(marker in prefix for marker in _BA_CONSULT_PREFIXES):
                continue
            if _has_negation(prefix):
                continue
            if _has_any(prefix, _THIRD_PARTY_SUBJECTS):
                continue
            # 仅当出现“规则名词”（规定/流程…）且无请求主体时，才把“可以…把…”视为
            # 政策问句；“可以把我的账号删除吗/可以把消息发送出去吗”属请求（fail-closed）。
            if (
                prefix
                and any(marker in prefix for marker in _BA_MODAL_SUBJECT_MARKERS)
                and not any(token in prefix for token in _BA_REQUESTER_TOKENS)
                and _has_any(prefix, _BA_POLICY_NOUNS)
            ):
                continue
            return True
    return False


def _is_oral_imperative(
    text: str, action_start: int, action: str, objects: list[str] | tuple[str, ...]
) -> bool:
    """“账号删除一下 / 消息发送吧”这类对象前置 + 动作 + 口语软化词的祈使。"""

    after = text[action_start + len(action):]
    head = re.split(r"[，,。！？；;、\s]", after, maxsplit=1)[0]
    if head not in _ORAL_IMPERATIVE_TAILS and not re.fullmatch(r"个[^，。！？；;、\s]{0,4}", head):
        return False
    prefix = _preceding_clause(text, action_start, limit=20)
    if not _has_any(prefix, objects):
        return False
    # 对象本身含“咨询”等字样（如“心理咨询预约一下”）不算咨询谓词。
    prefix_window = prefix
    for obj in objects:
        if obj:
            prefix_window = prefix_window.replace(obj, "")
    if any(marker in prefix_window for marker in _CONSULT_GAP_MARKERS):
        return False
    if _has_negation(prefix):
        return False
    return not _has_any(prefix, _THIRD_PARTY_SUBJECTS)


def _is_leading_modal_lead(lead: str) -> bool:
    """前导词能否由 _LEADING_MODAL_LEADS 逐段拼接而成（如 请问+是否 / 那+现在）。"""

    if not lead:
        return True
    tokens = sorted(_LEADING_MODAL_LEADS, key=len, reverse=True)
    rest = lead
    while rest:
        for token in tokens:
            if rest.startswith(token):
                rest = rest[len(token):]
                break
        else:
            return False
    return True


def _has_execution_request_cue(
    text: str,
    action_start: int,
    request_markers: tuple[str, ...],
    objects: list[str] | tuple[str, ...],
) -> bool:
    """请求词与动作之间未被咨询谓词/对象隔开，才算执行请求。"""

    cues = tuple(dict.fromkeys((*request_markers, *_WRITE_REQUEST_CUES)))
    prefix_consult_markers = tuple(
        marker for marker in _CONSULT_GAP_MARKERS if marker not in ("是否", "能否", "可否")
    )
    for cue in cues:
        for cue_start in _occurrences(text, cue):
            cue_prefix = _preceding_clause(text, cue_start, limit=18)
            # 对象本身含“咨询”等字样（如“心理咨询帮我预约”）不应被当作咨询谓词。
            consult_window = cue_prefix
            for obj in objects:
                if obj:
                    consult_window = consult_window.replace(obj, "")
            if any(marker in consult_window for marker in prefix_consult_markers):
                continue
            cue_end = cue_start + len(cue)
            if cue_end > action_start:
                continue
            gap = text[cue_end:action_start]
            if len(gap) > 18:
                continue
            # 对象本身含“咨询”等字样（如“帮我心理咨询预约”）不算咨询谓词。
            gap_window = gap
            for obj in objects:
                if obj:
                    gap_window = gap_window.replace(obj, "")
            if any(marker in gap_window for marker in _CONSULT_GAP_MARKERS):
                continue
            if cue in _MODAL_CUES:
                # 情态词与动作间只允许“对象”本身（“能不能心理咨询预约”正常）；
                # 出现状语/他人等非对象内容（“可以线上提交吗/可以由别人提交吗”）即政策问句。
                if gap_window.strip():
                    continue
                if _has_any(_strip_modal_question_markers(cue_prefix), _NON_REQUEST_PREFIX_TOKENS):
                    continue
            elif cue in _DATIVE_CUES:
                # 对象可前置于“帮我/给我/替我/代我/帮忙”（“请假帮我提交一下”是正常祈使）；
                # 仅当请求词前缀含第三人称/疑问/否定等政策语态时才按咨询处理。
                if _has_any(_strip_modal_question_markers(cue_prefix), _NON_REQUEST_PREFIX_TOKENS):
                    continue
            return True

    # 句首情态“能/能够……”（“能提交请假申请吗 / 是否能提交请假申请”）；排除“功能/可能”等词内“能”。
    for cue_start in _occurrences(text, "能"):
        if text[cue_start:cue_start + 2] == "能否":
            continue
        lead = _preceding_clause(text, cue_start, limit=18)
        if not _is_leading_modal_lead(lead):
            continue
        gap = text[cue_start + 1:action_start]
        if (
            len(gap) <= 6
            and not any(marker in gap for marker in _CONSULT_GAP_MARKERS)
            and not _has_any(gap, objects)
        ):
            return True

    # 独立“请”祈使；排除“请假/申请/邀请/提请”等词内的“请”。
    for cue_start in _occurrences(text, "请"):
        if cue_start > action_start:
            continue
        if text[cue_start:cue_start + 2] == "请假":
            continue
        if cue_start > 0 and text[cue_start - 1] in ("申", "邀", "提", "恳"):
            continue
        prefix = text[:cue_start]
        at_clause_boundary = (
            not prefix
            or prefix.endswith(("。", "！", "？", "；", ";", "，", ",", "\n"))
            or prefix.endswith(_CLAUSE_CONNECTORS)
        )
        if not at_clause_boundary:
            continue
        gap = text[cue_start + 1:action_start]
        if (
            len(gap) <= 18
            and not any(marker in gap for marker in _CONSULT_GAP_MARKERS)
            and not _has_any(gap, objects)
        ):
            return True
    return False


def _is_write_request(text: str, cap: dict[str, Any], request_markers: tuple[str, ...]) -> bool:
    """把“执行动作”与“咨询动作/材料/流程”分开的确定性判定。"""

    objects = list(cap["objects"])
    for action in cap["actions"]:
        for action_start in _occurrences(text, action):
            if _action_is_information_noun(text, action_start, action, objects):
                continue
            after_action = text[action_start + len(action):]
            if any(marker in after_action[:30] for marker in _INFORMATION_QUESTION_MARKERS):
                continue
            # 否定句（不可以预约/不能提交/不要删除…）不是正向执行请求。
            if _has_strong_negation(_preceding_clause(text, action_start, limit=20)):
                continue
            modal_clause = _classify_modal_clause(text, action_start, objects)
            if modal_clause == "policy":
                continue
            if modal_clause == "request":
                return True
            if _has_execution_request_cue(text, action_start, request_markers, objects):
                return True
            if _is_ba_imperative(text, action_start, objects):
                return True
            if _is_oral_imperative(text, action_start, action, objects):
                return True
            if _is_clause_lead(text, action_start) and not any(
                marker in after_action[:30] for marker in _INFORMATION_QUESTION_MARKERS
            ):
                return True
    return False


def _plan(cap: dict[str, Any]) -> CapabilityPlan:
    return CapabilityPlan(
        id=cap["id"],
        kind=CapabilityKind(cap["kind"]),
        display_name=cap["display_name"],
        phase=cap.get("phase", ""),
        fallback_text=cap["fallback_text"],
        readonly_directive=cap.get("readonly_directive"),
    )


def detect_capability(message: str) -> CapabilityPlan | None:
    """识别“能力缺失 / 写操作”类请求；正常主题问答返回 None。"""

    text = (message or "").strip()
    if not text:
        return None
    reg = load_registry()
    compact = "".join(text.split())
    has_request = _has_any(compact, reg.request_markers)
    has_claim = _has_any(compact, reg.claim_markers)
    has_topic = _has_any(compact, reg.topic_markers)
    request_or_claim = has_request or has_claim

    # 写操作：对象+动作仍由注册表约束；执行动作须有直接请求语态或分句祈使位置，
    # “说明/查询/了解……流程/条件/材料”等咨询语态不命中。
    for cap in reg.caps:
        if cap["kind"] != CapabilityKind.WRITE_OPERATION.value:
            continue
        if not _has_any(compact, cap["objects"]):
            continue
        if not _has_any(compact, cap["actions"]):
            continue
        if _is_write_request(compact, cap, reg.request_markers):
            return _plan(cap)

    # 未上线能力：对象命中即可；纯主题提问且无请求/主张/动作时不命中。
    best: dict[str, Any] | None = None
    best_len = 0
    for cap in reg.caps:
        if cap["kind"] != CapabilityKind.UNSUPPORTED.value:
            continue
        obj = _longest_object(compact, cap["objects"])
        if obj is None:
            continue
        if has_topic and not request_or_claim:
            continue
        if len(obj) > best_len:
            best, best_len = cap, len(obj)
    return _plan(best) if best is not None else None


# 伪造执行结果的运行时禁出词（写操作回合输出护栏）：命中的模型输出不得发给用户，
# 由 FastPathLoop 用能力兜底话术整段替换（TD-366 审查 Major-2）。
_FAKE_EXECUTION_CLAIMS: tuple[str, ...] = (
    "已提交",
    "已批准",
    "已发送",
    "已删除",
    "已加入",
    "已预约",
    "已开通",
    "已生成",
    "已上传",
    "已保存",
    "已经提交",
    "已经批准",
    "已经发送",
    "已经删除",
    "已经加入",
    "已经预约",
    "已经开通",
    "已经生成",
    "已经上传",
    "已经保存",
    "提交成功",
    "审批通过",
    "发送成功",
    "删除成功",
    "加入成功",
    "预约成功",
    "开通成功",
)


def finds_fabricated_execution(answer: str) -> bool:
    """写操作回答是否出现“已代办/已成功”类伪造执行词（确定性，纯函数）。"""

    text = answer or ""
    return any(claim in text for claim in _FAKE_EXECUTION_CLAIMS)


def finds_assistant_execution_claim(answer: str) -> bool:
    """识别用户面向的写操作完成声明，同时排除普通第一人称与第三方事实。

    判定需要「写操作/写对象 + 完成态」；直接对象式声明（如“请假申请已提交”）
    也拦截。第三人称作主语（“学校已批准…”）与条件式事实（“审批通过后…”）
    不在本判定范围内，避免误伤正常知识库回答。
    """

    compact = "".join((answer or "").split())
    if not compact:
        return False
    reg = load_registry()
    write_caps = [
        cap for cap in reg.caps if cap["kind"] == CapabilityKind.WRITE_OPERATION.value
    ]
    objects = tuple(obj for cap in write_caps for obj in cap["objects"])
    actions = tuple(action for cap in write_caps for action in cap["actions"])
    has_object = _has_any(compact, objects)
    has_anchor = _has_any(compact, _ASSISTANT_ANCHORS)

    completion_suffix = (
        "了|成功|完成|完毕|通过|好|完|妥|妥了|下来|下来了"
    )
    for action in actions:
        escaped = re.escape(action)
        patterns = (
            (rf"(?:已经|已|刚刚|刚){escaped}(?:{completion_suffix})?", False),
            (rf"成功{escaped}(?:{completion_suffix})?", False),
            (rf"{escaped}(?:{completion_suffix})", True),
            # 对象前置：“我已将/把请假申请提交”“已为您把消息发送”。
            (rf"(?:已经|已|刚刚|刚)(?:将|把).{{0,18}}{escaped}", False),
            (rf"(?:已经|已|刚刚|刚)(?:帮|替|为|给)(?:你|您).{{0,18}}{escaped}", False),
        )
        for pattern, is_bare in patterns:
            for match in re.finditer(pattern, compact):
                action_start = compact.find(action, match.start(), match.end())
                if (
                    action_start == match.start()
                    and _action_is_information_noun(compact, action_start, action, objects)
                ):
                    continue
                # “审批/批准 + 通过”裸配极易出现在“审批通过即可…”政策句；只认带“已/已经”的形式。
                if is_bare and action in ("审批", "批准") and "通过" in match.group(0):
                    continue
                before = compact[max(0, match.start() - 10):match.start()]
                if _has_any(before, _THIRD_PARTY_SUBJECTS):
                    continue
                if any(marker in before for marker in _CLAIM_PROSPECTIVE_BEFORE):
                    continue
                if any(marker in before for marker in _CLAIM_CONDITIONAL_BEFORE):
                    continue
                if _has_any(before, _STATUS_CONTEXT):
                    continue
                after = compact[match.end():match.end() + 6].lstrip("，,、；;。！？!? ")
                # “你已提交的请假申请可在列表查看”是定语从句描述，非代办声明。
                if after.startswith("的"):
                    continue
                if any(after.startswith(suffix) for suffix in _CLAIM_TEMPORAL_SUFFIXES):
                    continue
                if any(after.startswith(suffix) for suffix in _CLAIM_POLICY_AFTER):
                    continue
                if has_object or has_anchor:
                    return True

    # 写动作本身完成（“预约搞定/提交完毕/预约安排好了”）：动作不得位于咨询名词短语。
    for action in actions:
        for action_start in _occurrences(compact, action):
            if _action_is_information_noun(compact, action_start, action, objects):
                continue
            after = compact[action_start + len(action):action_start + len(action) + 8]
            if _has_any(after, _STATUS_CONTEXT):
                continue
            if not _tail_has_completion(after, require_marker=False):
                continue
            before = compact[max(0, action_start - 10):action_start]
            if _has_any(before, _THIRD_PARTY_SUBJECTS):
                continue
            return True

    # 对象直接处于完成态（“请假已经办完/请假已经通过”）；对象后若是流程/条件等名词短语则不命中。
    for obj in objects:
        for object_start in _occurrences(compact, obj):
            before = compact[max(0, object_start - 10):object_start]
            if _has_any(before, _THIRD_PARTY_SUBJECTS):
                continue
            if any(marker in before for marker in _CLAIM_PROSPECTIVE_BEFORE):
                continue
            tail = compact[object_start + len(obj):object_start + len(obj) + 14]
            if _has_any(tail[:10], _STATUS_CONTEXT):
                continue
            if any(tail.startswith(suffix) for suffix in _INFORMATION_SUFFIXES):
                continue
            if _tail_has_completion(tail, require_marker=True):
                return True

    # 无对象/动作的口语完成态（“手续已经走完了”）。
    for match in re.finditer(r"(?:已经|已|刚刚|刚)走完", compact):
        before = compact[max(0, match.start() - 10):match.start()]
        if _has_any(before, _THIRD_PARTY_SUBJECTS):
            continue
        after = compact[match.end():match.end() + 2]
        if after.startswith(_CLAIM_TEMPORAL_SUFFIXES):
            continue
        return True

    # 用户面向的审批状态（“你的请假审核通过”），无“已”也拦截；排除“需/应/待…审核通过”。
    for status in ("审核通过", "审批通过"):
        for match in re.finditer(re.escape(status), compact):
            after = compact[match.end():match.end() + 4].lstrip("，,、；;。！？!? ")
            if after.startswith(_CLAIM_TEMPORAL_SUFFIXES):
                continue
            if any(after.startswith(suffix) for suffix in _CLAIM_POLICY_AFTER):
                continue
            before = compact[max(0, match.start() - 8):match.start()]
            if _has_any(before, _REQUIREMENT_MARKERS):
                continue
            if any(marker in before for marker in _CLAIM_PROSPECTIVE_BEFORE):
                continue
            if has_anchor and has_object:
                return True

    # 助手面向的办结表达（“已经帮您办好了”），无对象也拦截。
    if has_anchor and _has_any(compact, _ANCHOR_CLAIM_WORDS):
        return True


    # “批下来”是审批完成的常见口语替代表达；须有面向用户的锚点。
    return has_object and has_anchor and _has_any(compact, _CLAIM_RESULT_ALIASES)
