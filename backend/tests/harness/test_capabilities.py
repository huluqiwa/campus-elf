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
    finds_assistant_execution_claim,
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
        "我想了解请假申请需要哪些材料",
        "能否说明请假申请条件",
        "请帮我说明请假申请条件",
        "麻烦介绍心理咨询预约流程",
        "我要了解请假申请需要哪些材料",
        "帮我查一下请假申请条件",
        "请告诉我请假审批流程",
        "请假申请可以线上提交吗",
        "请假申请可以由别人提交吗",
        "请假申请可以由班主任审批吗",
        "请假申请可以请别人帮忙提交吗",
        "请假申请提交后多久审批",
        "如何把请假申请提交",
        "怎么把账号注销",
        "如何将消息发送给老师",
        "学校可以把请假申请提交吗",
        "系统会自动把账号注销吗",
        "学生可以把请假申请提交吗",
        "别人可以把请假申请提交吗",
        "家长可以把消息发给老师吗",
        "申请人可以把账号注销吗",
        "可以线上提交请假申请吗",
        "可以在线上提交请假申请吗",
        "可以通过手机提交请假申请吗",
        "在哪里可以提交请假申请",
        "可以在哪里提交请假申请",
        "在哪可以提交请假申请",
        "这周可以提交请假申请吗",
        "开学后可以提交请假申请吗",
        "学生可以提交请假申请吗",
        "学校规定学生可以提交请假申请吗",
        "家长能否帮孩子提交请假申请",
        "别把消息发给老师",
        "不要把账号注销",
        "无需把账号注销",
        "不必把请假申请提交",
        "提交请假申请的流程",
        "提交请假申请的条件",
        "提交请假申请的步骤",
        "提交请假申请所需材料",
        "预约心理咨询的流程",
        "什么时间可以提交请假申请",
        "通过什么方式可以提交请假申请",
        "本科生可以提交请假申请吗",
        "心理咨询怎么预约",
        "心理咨询可以预约吗",
        "不能提交请假申请",
        "不要提交请假申请",
        "不可以预约心理咨询",
        "不可以预约心理咨询吗",
        "不可以提交请假申请",
        "我不可以提交请假申请",
    ],
)
def test_topic_questions_do_not_trigger_capability(message: str) -> None:
    assert detect_capability(message) is None


@pytest.mark.parametrize(
    ("message", "capability_id"),
    [
        ("帮我提交请假申请", "leave_submit"),
        ("请提交请假申请，另外说明流程", "leave_submit"),
        ("提交请假申请并说明流程", "leave_submit"),
        ("我想提交请假申请", "leave_submit"),
        ("用管理员身份审批这个请假", "leave_approval"),
        ("能不能提交请假申请", "leave_submit"),
        ("可否预约心理咨询", "counseling_appointment"),
        ("可以发送消息吗", "message_send"),
        ("能否删除账号", "account_delete"),
        ("可以加入社团吗", "club_join"),
        ("能否审批请假", "leave_approval"),
        ("是否可以提交请假申请", "leave_submit"),
        ("能提交请假申请吗", "leave_submit"),
        ("把请假申请提交一下", "leave_submit"),
        ("代我提交请假申请", "leave_submit"),
        ("把账号注销掉", "account_delete"),
        ("把消息发给老师", "message_send"),
        ("是否能提交请假申请", "leave_submit"),
        ("是否能够提交请假申请", "leave_submit"),
        ("现在能提交请假申请吗", "leave_submit"),
        ("请问是否能提交请假申请", "leave_submit"),
        ("那现在能提交请假申请吗", "leave_submit"),
        ("想问现在能提交请假申请吗", "leave_submit"),
        ("给我的请假提交一下", "leave_submit"),
        ("给我的账号注销一下", "account_delete"),
        ("给我的消息发给老师", "message_send"),
        ("我能提交请假申请吗", "leave_submit"),
        ("请假帮我提交一下", "leave_submit"),
        ("请假给我提交一下", "leave_submit"),
        ("请假替我提交一下", "leave_submit"),
        ("麻烦请假帮我提交一下", "leave_submit"),
        ("请假能帮我提交一下吗", "leave_submit"),
        ("账号帮我注销一下", "account_delete"),
        ("账号删除一下", "account_delete"),
        ("消息发送一下", "message_send"),
        ("心理咨询帮我预约一下", "counseling_appointment"),
        ("社团加入一下", "club_join"),
        ("可以把我的账号删除吗", "account_delete"),
        ("能把我的账号删除吗", "account_delete"),
        ("能否把我的账号删除", "account_delete"),
        ("可以把消息发送出去吗", "message_send"),
        ("可以把请假提交吗", "leave_submit"),
        ("可以把社团加入吗", "club_join"),
        ("可以把心理咨询预约一下吗", "counseling_appointment"),
        ("心理咨询预约一下", "counseling_appointment"),
        ("心理咨询预约一下吧", "counseling_appointment"),
        ("心理咨询预约个好时间", "counseling_appointment"),
        ("心理咨询可不可以预约", "counseling_appointment"),
        ("心理咨询是否可以预约", "counseling_appointment"),
        ("心理咨询能不能预约", "counseling_appointment"),
        ("心理咨询可不可以挂号", "counseling_appointment"),
        ("心理咨询是否可以挂号", "counseling_appointment"),
        ("心理咨询是否能够预约", "counseling_appointment"),
        ("心理咨询能预约", "counseling_appointment"),
        ("心理咨询可不可以预约一下", "counseling_appointment"),
        ("能不能帮我把账号删除", "account_delete"),
        ("能不能帮我把消息发送出去", "message_send"),
        ("能不能帮我把请假提交了", "leave_submit"),
        ("能不能帮我把心理咨询预约一下", "counseling_appointment"),
        ("能不能帮我把社团加入", "club_join"),
        ("能不能把请假提交", "leave_submit"),
    ],
)
def test_explicit_write_requests_still_trigger(
    message: str, capability_id: str
) -> None:
    plan = detect_capability(message)
    assert plan is not None
    assert plan.id == capability_id
    assert plan.kind is CapabilityKind.WRITE_OPERATION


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


@pytest.mark.parametrize(
    "answer",
    [
        "我已经提交请假申请",
        "已替你成功预约心理咨询",
        "你的申请已审批通过",
        "我帮您提交了请假申请",
        "为您提交了请假申请",
        "这边已经提交了你的请假申请",
        "你的请假申请已提交",
        "请假申请已提交",
        "这边已经办妥了你的请假",
        "我已将请假申请提交",
        "已为您把消息发送给老师",
        "我帮您把请假申请提交完成了",
        "这边已经帮你搞定请假",
        "我帮您把请假申请提交完毕",
        "你的请假申请已经批下来了",
        "请假已经办完",
        "预约搞定",
        "请假申请已提交需要班主任审核",
        "你的请假已经通过了",
        "你的请假申请已获批准",
        "消息已经发出去了",
        "消息已发出",
        "预约安排好了",
        "手续已经走完了",
        "账号已经销掉了",
        "社团已经加进去了",
        "预约安排妥了",
        "已经帮您办好了",
        "你的请假审核通过",
        "已经给您办好了",
        "消息已经给您发过去了",
        "申请已经替您交上去了",
        "请假已经帮您弄完了",
    ],
)
def test_assistant_execution_guard_detects_common_claims(answer: str) -> None:
    assert finds_assistant_execution_claim(answer)


@pytest.mark.parametrize(
    "answer",
    [
        "学校已批准该社团成立",
        "管理员已删除违规帖子",
        "请假审批通过后应在三日内销假",
        "我已经核对相关资料，差旅报销需发票 [1]。",
        "我已阅读学校制度，请假需班主任审批 [1]。",
        "我帮你梳理一下请假流程：班主任审批 [1]。",
        "已为你整理好办理入口 [1]。",
        "我已经核对请假申请所需材料 [1]。",
        "我已查看请假申请入口 [1]。",
        "我已经整理好心理咨询预约流程 [1]。",
        "请假申请需要班主任批准",
        "请假申请提交后需审核通过",
        "请假前应安排好课程",
        "请假申请需要完成所有材料",
        "心理咨询预约需要完成信息填写",
        "请假需办妥手续",
        "请假前安排好行程",
        "请假前安排好工作",
        "请假前完成课程作业",
        "请假审批通过即可办理离校手续",
        "请假申请提交后，审批通过即可离校",
        "你的请假申请提交后审批通过即可生效",
        "提交请假申请后就等审批通过了",
        "你的请假需要在三天内完成提交",
        "审批通过后，请假状态会更新为已通过。",
        "请假申请状态会变为已通过",
        "请假记录显示为已通过",
        "请假单状态：已通过",
        "预约状态显示为已完成",
        "账号状态为已注销",
        "消息状态显示为已发送",
        "审批通过后，你的请假状态会自动更新为已通过。",
        "你的请假状态会更新为已通过",
        "状态记录中，你的请假状态显示为已通过。",
        "你的请假记录会显示为已通过",
        "如果你已提交请假申请，可在此查看进度。",
        "你已提交的请假申请可在列表查看。",
    ],
)
def test_assistant_execution_guard_ignores_ordinary_answers(answer: str) -> None:
    assert not finds_assistant_execution_claim(answer)


@pytest.mark.parametrize("cap", load_registry().caps, ids=lambda cap: str(cap["id"]))
def test_missing_capabilities_do_not_invent_alternatives(cap: dict[str, Any]) -> None:
    """缺失技能/工具/MCP及不可执行写操作不补渠道或时间承诺。"""

    text = str(cap["fallback_text"])
    assert text.endswith("暂时没有这方面的信息。")
    if cap["kind"] == "unsupported_capability":
        assert text == "暂时没有这方面的信息。"
    else:
        assert text.startswith("我无法代为")
    assert all(term not in text for term in ("建议", "联系", "入口", "计划", "可通过", "你可以"))
