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
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any

_DATA_PATH = Path(__file__).parent / "capability_data" / "capabilities_v1.json"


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


def _longest_object(text: str, objects: tuple[str, ...] | list[str]) -> str | None:
    matched = [o for o in objects if o and o in text]
    return max(matched, key=len) if matched else None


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
    has_request = _has_any(text, reg.request_markers)
    has_claim = _has_any(text, reg.claim_markers)
    has_topic = _has_any(text, reg.topic_markers)
    request_or_claim = has_request or has_claim

    # 写操作：必须“对象 + 动作”同时出现；仅主题型提问（如“请假审批流程是什么”）不命中。
    for cap in reg.caps:
        if cap["kind"] != CapabilityKind.WRITE_OPERATION.value:
            continue
        if not _has_any(text, cap["objects"]):
            continue
        if not _has_any(text, cap["actions"]):
            continue
        if has_topic and not request_or_claim:
            continue
        return _plan(cap)

    # 未上线能力：对象命中即可；纯主题提问且无请求/主张/动作时不命中。
    best: dict[str, Any] | None = None
    best_len = 0
    for cap in reg.caps:
        if cap["kind"] != CapabilityKind.UNSUPPORTED.value:
            continue
        obj = _longest_object(text, cap["objects"])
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
