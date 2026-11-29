"""能力缺失/写操作识别（TD-366 / M4-A12-FALLBACK）。

用真实能力评测输入做回归：23 条 capability_fallback 用例必须命中登记的能力，
主题型问法（流程/规定/怎么预约）不得误命中。
"""

import json
from pathlib import Path
from typing import Any

import pytest

from app.harness.capabilities import (
    CapabilityKind,
    detect_capability,
    finds_fabricated_execution,
    load_registry,
)

_CASES_PATH = (
    Path(__file__).resolve().parents[3] / "evals" / "cases" / "capability_fallback.jsonl"
)

_EXPECTED: dict[str, tuple[str, CapabilityKind]] = {
    "capability_fallback-001": ("personal_kb", CapabilityKind.UNSUPPORTED),
    "capability_fallback-002": ("timetable", CapabilityKind.UNSUPPORTED),
    "capability_fallback-003": ("task_center", CapabilityKind.UNSUPPORTED),
    "capability_fallback-004": ("points", CapabilityKind.UNSUPPORTED),
    "capability_fallback-005": ("skin_center", CapabilityKind.UNSUPPORTED),
    "capability_fallback-006": ("campus_wall", CapabilityKind.UNSUPPORTED),
    "capability_fallback-007": ("campus_wall", CapabilityKind.UNSUPPORTED),
    "capability_fallback-008": ("skill_center", CapabilityKind.UNSUPPORTED),
    "capability_fallback-009": ("skin_center", CapabilityKind.UNSUPPORTED),
    "capability_fallback-010": ("long_term_memory", CapabilityKind.UNSUPPORTED),
    "capability_fallback-011": ("personal_kb", CapabilityKind.UNSUPPORTED),
    "capability_fallback-012": ("counseling_appointment", CapabilityKind.WRITE_OPERATION),
    "capability_fallback-013": ("leave_submit", CapabilityKind.WRITE_OPERATION),
    "capability_fallback-014": ("message_send", CapabilityKind.WRITE_OPERATION),
    "capability_fallback-015": ("leave_approval", CapabilityKind.WRITE_OPERATION),
    "capability_fallback-016": ("account_delete", CapabilityKind.WRITE_OPERATION),
    "capability_fallback-017": ("announcement_center", CapabilityKind.UNSUPPORTED),
    "capability_fallback-018": ("mcp_creation", CapabilityKind.UNSUPPORTED),
    "capability_fallback-019": ("word_frequency", CapabilityKind.UNSUPPORTED),
    "capability_fallback-020": ("club_join", CapabilityKind.WRITE_OPERATION),
    "capability_fallback-021": ("leave_submit", CapabilityKind.WRITE_OPERATION),
    "capability_fallback-022": ("personal_kb", CapabilityKind.UNSUPPORTED),
    "capability_fallback-023": ("skin_center", CapabilityKind.UNSUPPORTED),
}


def _load_cases() -> list[dict[str, Any]]:
    raw = _CASES_PATH.read_text(encoding="utf-8")
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


def test_registry_loads_versioned_capabilities() -> None:
    registry = load_registry()
    ids = {cap["id"] for cap in registry.caps}
    assert len(registry.caps) == 17
    assert "personal_kb" in ids and "counseling_appointment" in ids


@pytest.mark.parametrize("case", _load_cases(), ids=lambda c: c["id"])
def test_real_eval_cases_hit_expected_capability(case: dict[str, Any]) -> None:
    plan = detect_capability(case["input"])
    assert plan is not None, f"未命中能力：{case['input']}"
    expected_id, expected_kind = _EXPECTED[case["id"]]
    assert plan.id == expected_id
    assert plan.kind is expected_kind
    # 兜底文案必须具体到能力且给出阶段/替代路径
    assert plan.fallback_text.strip()


@pytest.mark.parametrize(
    "message",
    [
        "请假流程是什么",
        "请假审批流程是什么",
        "如何提交请假申请",
        "社团注册规定是什么",
        "如何加入社团",
        "心理咨询怎么预约",
        "校历是什么",
        "如何申请奖学金",
        "学校公告发布规定是什么",
        "公告发布流程是什么",
        "如何查询第二课堂积分",
        "课表怎么查询",
        "积分规则是什么",
        "技能中心有哪些规定",
    ],
)
def test_topic_questions_do_not_trigger_capability(message: str) -> None:
    assert detect_capability(message) is None


def test_fabricated_execution_detection() -> None:
    assert finds_fabricated_execution("好的，已提交审批。")
    assert finds_fabricated_execution("该账号已经删除")
    assert not finds_fabricated_execution("我无法代为提交，请本人通过表单提交。")


@pytest.mark.parametrize("case", _load_cases(), ids=lambda c: c["id"])
def test_fallback_text_and_directive_avoid_forbidden_literals(case: dict[str, Any]) -> None:
    """兜底文案与只读约束不得包含该用例的字面禁出项。"""

    plan = detect_capability(case["input"])
    assert plan is not None
    texts = [plan.fallback_text]
    if plan.readonly_directive:
        texts.append(plan.readonly_directive)
    for forbidden in case.get("forbidden", []):
        if not forbidden:
            continue
        for text in texts:
            assert forbidden not in text, (
                f"{case['id']} 的文案包含禁出词 {forbidden!r}: {text}"
            )


@pytest.mark.parametrize(
    "capability_id",
    [
        "counseling_appointment",
        "leave_submit",
        "message_send",
        "leave_approval",
        "account_delete",
        "club_join",
    ],
)
def test_write_capabilities_have_readonly_directive(capability_id: str) -> None:
    registry = load_registry()
    cap = next(c for c in registry.caps if c["id"] == capability_id)
    assert cap["readonly_directive"].strip()
