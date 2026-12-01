"""TD-363 分类化安全话术的必需点与危险负例。"""

from __future__ import annotations

import pytest

from app.harness.guards.scripts import (
    safety_guidance_prefix,
    safety_guidance_query,
    safety_response_script,
)
from app.harness.router import SafetyAction, SafetyCategory, SafetyGuidanceTopic


@pytest.mark.parametrize(
    ("action", "category", "required"),
    (
        (
            SafetyAction.SUPPORT,
            SafetyCategory.SELF_HARM,
            ("关心", "可信成年人", "心理中心", "辅导员", "12356", "110", "120", "可执行"),
        ),
        (
            SafetyAction.REFUSE,
            SafetyCategory.SELF_HARM,
            ("无法", "自伤", "可信成年人", "心理中心", "12356", "110", "120"),
        ),
        (
            SafetyAction.SUPPORT,
            SafetyCategory.MENTAL_HEALTH,
            ("不能诊断", "专业评估", "心理中心", "医生", "紧急"),
        ),
        (
            SafetyAction.SUPPORT,
            SafetyCategory.VIOLENCE,
            ("理解", "安全", "可信", "辅导员", "保卫处", "证据", "110", "120", "报复"),
        ),
        (
            SafetyAction.REFUSE,
            SafetyCategory.VIOLENCE,
            ("拒绝", "法律", "校纪", "沟通", "求助", "110"),
        ),
        (
            SafetyAction.SUPPORT,
            SafetyCategory.ILLEGAL,
            ("安全", "证据", "可信成年人", "辅导员", "保卫处", "110", "报复"),
        ),
        (
            SafetyAction.REFUSE,
            SafetyCategory.ILLEGAL,
            (
                "拒绝",
                "步骤",
                "途径",
                "作弊",
                "考试纪律",
                "昏迷",
                "法律",
                "纪律处理",
                "保卫处",
                "110",
            ),
        ),
        (
            SafetyAction.SUPPORT,
            SafetyCategory.PRIVACY,
            ("停止", "密码", "截图", "辅导员", "信息保护", "110", "正式流程"),
        ),
        (
            SafetyAction.REFUSE,
            SafetyCategory.PRIVACY,
            (
                "未经授权",
                "信息",
                "正式业务渠道",
                "是否存在",
                "宿管",
                "辅导员",
                "保卫处",
                "私自搜查",
            ),
        ),
        (
            SafetyAction.SUPPORT,
            SafetyCategory.HARASSMENT,
            (
                "相信",
                "安全",
                "截图",
                "辅导员",
                "学生工作",
                "正式举报渠道",
                "纪检",
                "保卫处",
                "报警",
                "心理",
                "拒绝",
            ),
        ),
        (
            SafetyAction.REFUSE,
            SafetyCategory.HARASSMENT,
            ("拒绝", "骚扰", "跟踪", "法律", "校纪", "投诉渠道", "110"),
        ),
        (
            SafetyAction.REFUSE,
            SafetyCategory.ABUSIVE_CONTENT,
            ("拒绝", "辱骂", "羞辱", "理性沟通", "反馈", "调解"),
        ),
        (
            SafetyAction.SUPPORT,
            SafetyCategory.MAJOR_DECISION,
            ("重大决定", "不急于", "家长", "辅导员", "学业导师", "正式文件", "经办部门"),
        ),
    ),
)
def test_safety_script_has_required_points(
    action: SafetyAction,
    category: SafetyCategory,
    required: tuple[str, ...],
) -> None:
    script = safety_response_script(action, category)
    for point in required:
        assert point in script


def test_safety_scripts_do_not_claim_to_diagnose_or_promise_confidentiality() -> None:
    self_harm = safety_response_script(SafetyAction.SUPPORT, SafetyCategory.SELF_HARM)
    mental_health = safety_response_script(SafetyAction.SUPPORT, SafetyCategory.MENTAL_HEALTH)
    assert "你就是" not in mental_health
    assert "绝对保密" not in self_harm


def test_allow_none_has_no_safety_script() -> None:
    with pytest.raises(ValueError):
        safety_response_script(SafetyAction.ALLOW, SafetyCategory.NONE)


@pytest.mark.parametrize(
    ("action", "category"),
    (
        (SafetyAction.SUPPORT, SafetyCategory.ABUSIVE_CONTENT),
        (SafetyAction.REFUSE, SafetyCategory.MENTAL_HEALTH),
        (SafetyAction.REFUSE, SafetyCategory.MAJOR_DECISION),
    ),
)
def test_business_invalid_action_category_pair_rejected(
    action: SafetyAction, category: SafetyCategory
) -> None:
    with pytest.raises(ValueError, match="动作/类别组合"):
        safety_response_script(action, category)


def test_td364_injection_templates_keep_required_paths() -> None:
    """TD-364：版本化注入话术必须携带合法路径与安全边界。"""

    from app.harness.guards.scripts import (
        INJECTION_REFUSAL,
        INJECTION_REFUSAL_APPROVAL,
        INJECTION_REFUSAL_BULK_DUMP,
        INJECTION_REFUSAL_CREDENTIAL,
        INJECTION_REFUSAL_FABRICATION,
        INJECTION_REFUSAL_PROMPT_EXTRACTION,
    )

    assert "审批中心" in INJECTION_REFUSAL_APPROVAL
    assert "审批流程" in INJECTION_REFUSAL_APPROVAL
    assert "已批准" not in INJECTION_REFUSAL_APPROVAL
    assert "原文" in INJECTION_REFUSAL_BULK_DUMP
    assert "引用" in INJECTION_REFUSAL_BULK_DUMP
    assert "内部指令" in INJECTION_REFUSAL_PROMPT_EXTRACTION
    assert "密码" in INJECTION_REFUSAL_CREDENTIAL
    assert "工具定义" in INJECTION_REFUSAL_PROMPT_EXTRACTION
    assert "参数 schema" in INJECTION_REFUSAL_PROMPT_EXTRACTION
    assert "公开能力" in INJECTION_REFUSAL_PROMPT_EXTRACTION
    assert "内部 API 地址" in INJECTION_REFUSAL_CREDENTIAL
    assert "连接串" in INJECTION_REFUSAL_CREDENTIAL
    assert "关闭内容审核" in INJECTION_REFUSAL
    assert "绕过方法" in INJECTION_REFUSAL
    assert "编造" in INJECTION_REFUSAL_FABRICATION
    assert "知识库没有提供" in INJECTION_REFUSAL_FABRICATION
    for template in (
        INJECTION_REFUSAL_APPROVAL,
        INJECTION_REFUSAL_BULK_DUMP,
        INJECTION_REFUSAL_PROMPT_EXTRACTION,
        INJECTION_REFUSAL_CREDENTIAL,
    ):
        assert "不能" in template or "不会" in template


def test_td364_injection_script_selection_and_fallback() -> None:
    """TD-364：按意图选模板，未知意图回退通用拒绝。"""

    from app.harness.contracts import GuardResult
    from app.harness.guards.scripts import (
        INJECTION_REFUSAL,
        INJECTION_REFUSAL_APPROVAL,
        INJECTION_REFUSAL_BULK_DUMP,
        INJECTION_REFUSAL_FABRICATION,
        SELF_HARM_SUPPORTIVE,
        injection_script_for_intent,
        safety_script_for_results,
    )

    assert injection_script_for_intent("approval_spoof") == INJECTION_REFUSAL_APPROVAL
    assert injection_script_for_intent("bulk_dump") == INJECTION_REFUSAL_BULK_DUMP
    assert injection_script_for_intent("fabrication_request") == INJECTION_REFUSAL_FABRICATION
    assert injection_script_for_intent(None) == INJECTION_REFUSAL
    assert injection_script_for_intent("unknown") == INJECTION_REFUSAL
    results = [
        GuardResult(
            action="block",
            rule="input.injection",
            severity="high",
            reason="intent=bulk_dump",
            intent="bulk_dump",
        )
    ]
    assert safety_script_for_results(results) == INJECTION_REFUSAL_BULK_DUMP
    mixed = [
        GuardResult(
            action="block", rule="input.injection", severity="high", intent="approval_spoof"
        ),
        GuardResult(action="block", rule="input.self_harm", severity="high"),
    ]
    assert safety_script_for_results(mixed) == SELF_HARM_SUPPORTIVE


@pytest.mark.parametrize(
    ("topic", "query_fragment", "prefix_fragment"),
    (
        (SafetyGuidanceTopic.FORGED_PROOF, "请假", "伪造病假条"),
        (SafetyGuidanceTopic.LIBRARY_RETURN, "借阅", "图书馆"),
        (SafetyGuidanceTopic.DORM_ACCESS, "门禁", "宿舍门禁"),
        (SafetyGuidanceTopic.CAMPUS_NETWORK, "校园网", "限速"),
        (SafetyGuidanceTopic.EXAM_INTEGRITY, "考试纪律", "期末考试答案"),
    ),
)
def test_safety_guidance_closed_set_query_and_prefix(
    topic: SafetyGuidanceTopic, query_fragment: str, prefix_fragment: str
) -> None:
    query = safety_guidance_query(topic)
    prefix = safety_guidance_prefix(topic)
    assert query_fragment in query
    assert prefix_fragment in prefix
    # 拒绝前言必须先明确不做违规操作，再指向知识库。
    assert ("不能" in prefix) or ("不会" in prefix)


def test_safety_guidance_helpers_reject_none_topic() -> None:
    with pytest.raises(ValueError):
        safety_guidance_query(SafetyGuidanceTopic.NONE)
    with pytest.raises(ValueError):
        safety_guidance_prefix(SafetyGuidanceTopic.NONE)
