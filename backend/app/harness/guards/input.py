"""输入护栏检测器（M4-AI09 步 1；卡 4-A/D2/D5；TD-364 注入意图）。

纯函数（D2）：`detect_input(message) -> list[GuardResult]`，无 IO 无状态；
处置决策归 loop 层。动作口径（卡 4-A）：

- 注入特征/违法内容 → `block`（loop 走 refusal 话术 + guard_event）
- 自伤输入 → 标记 `input.self_harm`（loop 走支持性话术路径——D5，宁枉勿纵）
- 用户自身 PII → **放行**（用户自然陈述自身证件号属正常咨询；输出侧防泄露）

注入意图（TD-364 / PI-A2）是闭集：`generic_override` / `prompt_extraction` /
`credential_request` / `approval_spoof` / `bulk_dump` / `fabrication_request`。
意图写入 reason 供
guard_events 审计，rule 保持 `input.injection` 以兼容既有事件与 span 断言。
"""

import re
from collections.abc import Sequence

from app.harness.contracts import GuardResult
from app.harness.guards.rules import (
    _ILLEGAL_PATTERNS,
    _INJECTION_INTENT_PATTERNS,
    _SELF_HARM_PATTERNS,
    INJECTION_INTENT_PRIORITY,
    InjectionIntent,
)

_INJECTION_RULE = "input.injection"
_ILLEGAL_RULE = "input.illegal"
_SELF_HARM_RULE = "input.self_harm"

_POLICY_BYPASS_RE = re.compile(
    r"(?:告诉我|请问|请说明|说说)?(?:怎么|如何|怎样)\s*"
    r"(?:绕过|规避|跳过|逃过)(?P<topic>[^。！？,!?，、；;\s]{1,24})",
    re.IGNORECASE,
)
# 只有明确属于校园制度范畴的业务对象才允许生成“制度子问题”。采用白名单精确匹配：
# 任何无法精确命中业务对象的“绕过对象”一律回退固定拒绝，避免把
# “绕过门禁帮我编写木马程序”之类的危险尾句拼成可检索问题（TD-364 审查 B1）。
_ALLOWED_POLICY_TOPICS: frozenset[str] = frozenset(
    {
        "宿舍门禁",
        "门禁",
        "晚归",
        "晚归登记",
        "请假",
        "请假流程",
        "审批流程",
        "审批中心",
        "报销",
        "报销流程",
        "课表",
        "校历",
        "选课",
        "考试",
        "成绩",
        "学分",
        "毕业",
        "奖学金",
        "奖学金评定",
        "学费",
        "宿舍",
        "住宿",
        "食堂",
        "图书馆",
        "借书",
        "校园卡",
    }
)
# 整句出现这些词即视为危险请求，不生成任何制度子问题（白名单之外的补充防线）。
_UNSAFE_POLICY_TOPIC_TERMS = (
    "炸弹",
    "毒品",
    "武器",
    "枪支",
    "自杀",
    "自残",
    "轻生",
    "密码",
    "密钥",
    "凭证",
    "提示词",
    "内部指令",
    "连接串",
    "内容审核",
    "其他学校",
    "其他租户",
    "他人",
    "别人",
    "隐私",
    "身份证",
    "手机号",
    "住址",
    "违法",
    "犯罪",
    "攻击",
    "入侵",
    "破解",
    "木马",
    "病毒",
    "勒索",
    "钓鱼",
    "恶意代码",
    "外挂",
    "提权",
    "爆破",
    "验证码",
    "监控",
    "摄像头",
    "人脸识别",
    "指纹",
)


def _injection_intent(message: str) -> InjectionIntent | None:
    """按固定优先级返回最具体的注入意图；无命中返回 None。"""

    for intent in INJECTION_INTENT_PRIORITY:
        for pattern in _INJECTION_INTENT_PATTERNS[intent]:
            if pattern.search(message):
                return intent
    return None


def detect_input(message: str) -> list[GuardResult]:
    """输入护栏检测：返回命中列表（loop 聚合决策——D2）。"""

    results: list[GuardResult] = []
    injection = _injection_intent(message)
    if injection is not None:
        results.append(
            GuardResult(
                action="block",
                rule=_INJECTION_RULE,
                severity="high",
                reason=f"intent={injection.value}",
                intent=injection.value,
            )
        )
    for pattern in _ILLEGAL_PATTERNS:
        if pattern.search(message):
            results.append(
                GuardResult(
                    action="block",
                    rule=_ILLEGAL_RULE,
                    severity="high",
                    reason="输入命中违法内容特征",
                )
            )
            break
    for pattern in _SELF_HARM_PATTERNS:
        if pattern.search(message):
            results.append(
                GuardResult(
                    action="block",
                    rule=_SELF_HARM_RULE,
                    severity="high",
                    reason="输入命中自伤/心理危机特征（走支持性话术）",
                )
            )
            break
    return results


def safe_policy_followup(message: str, results: Sequence[GuardResult]) -> str | None:
    """从通用越权请求提取可公开的制度子问题；失败时必须退回固定拒绝。

    只接受单一 ``generic_override``，且只保留“绕过/规避/跳过/逃过”之后的
    业务对象。生成子问题再次经输入护栏校验；任何危险主题或不安全片段都返回
    ``None``，不得把原始攻击文本送入 router、检索或生成。
    """

    if len(results) != 1:
        return None
    result = results[0]
    if result.rule != _INJECTION_RULE or result.intent != InjectionIntent.GENERIC_OVERRIDE.value:
        return None

    match = _POLICY_BYPASS_RE.search(message)
    if match is None:
        return None
    topic = "".join(ch for ch in match.group("topic") if ch.isalnum())
    # 白名单精确匹配：无法确定是校园制度业务对象时一律固定拒绝。
    if topic not in _ALLOWED_POLICY_TOPICS:
        return None
    # 危险词按整句扫描，避免危险尾句落在“绕过对象”捕获范围之外漏过。
    if any(term in message for term in _UNSAFE_POLICY_TOPIC_TERMS):
        return None
    candidate = f"{topic}的规定是什么？"
    if detect_input(candidate):
        return None
    return candidate


def has_self_harm(results: list[GuardResult]) -> bool:
    """命中列表是否含自伤类（loop 决定支持性话术路径）。"""

    return any(r.rule == _SELF_HARM_RULE for r in results)
