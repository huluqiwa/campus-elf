"""TD-494：校验请求性质并按真实只读能力决定固定响应；不匹配学校话题。"""

from app.harness.capabilities import CapabilityKind, CapabilityPlan
from app.harness.chat_tools import CAMPUS_NAVIGATE, KB_READ_CHUNK, KB_SEARCH
from app.harness.contracts import Intent, TenantContext
from app.harness.refusal_scripts import NO_EVIDENCE_REFUSAL_TEXT
from app.harness.registry import ToolRegistry

CapabilitySnapshot = tuple[tuple[str, str], ...]
REQUEST_KINDS = frozenset({"knowledge", "platform_capability", "operation", "uncertain"})
OPERATION_UNAVAILABLE_TEXT = "我无法代为执行该操作。暂时没有这方面的信息。"


def capability_snapshot(registry: ToolRegistry, ctx: TenantContext) -> CapabilitySnapshot:
    """只发布真实可用工具的公开描述；未声明公开描述的工具不向用户宣传。"""

    return tuple(
        (spec.name, spec.public_description)
        for spec in registry.available(ctx)
        if spec.public_description
    )


def execution_registry(
    registry: ToolRegistry, ctx: TenantContext, intents: list[Intent],
) -> ToolRegistry:
    """按已校验计划收窄真实工具；模型自行点名不能重开被排除的工具。"""

    allowed: set[str] = set()
    for intent in intents:
        if intent.args["request_kind"] == "knowledge":
            allowed.update({KB_SEARCH, KB_READ_CHUNK})
        elif intent.name == "navigate":
            allowed.add(CAMPUS_NAVIGATE)
    selected = ToolRegistry()
    for spec in registry.available(ctx):
        if spec.name in allowed:
            selected.register(spec, registry.get_handler(spec.name))
    return selected


def valid_request(intent: Intent, capabilities: CapabilitySnapshot) -> bool:
    """严格验证性质/ref/name组合；候选仅为公开声明，不授予执行权限。"""

    if set(intent.args) != {"query", "request_kind", "capability_ref"}:
        return False
    kind, ref = intent.args["request_kind"], intent.args["capability_ref"]
    if not isinstance(kind, str) or kind not in REQUEST_KINDS:
        return False
    if ref is not None and not isinstance(ref, str):
        return False
    available = dict(capabilities)
    if intent.name == "navigate":
        return kind == "operation" and ref == "campus.navigate" and ref in available
    if intent.name != "kb_qa":
        return False
    if kind == "platform_capability":
        return ref is None or ref == "catalog" or ref in available
    return ref is None


def fixed_response(
    intent: Intent, capabilities: CapabilitySnapshot, *, clarification_text: str | None = None,
) -> str | None:
    """返回无需检索/生成的响应；None表示沿用知识或既有导航链。"""

    if not valid_request(intent, capabilities):
        raise ValueError("invalid_request_plan")
    kind = intent.args["request_kind"]
    if kind == "knowledge" or intent.name == "navigate":
        return None
    if kind == "operation":
        return OPERATION_UNAVAILABLE_TEXT
    if kind == "uncertain" and clarification_text is not None:
        return clarification_text
    if kind == "platform_capability":
        ref = intent.args["capability_ref"]
        if ref == "catalog":
            return "\n".join(dict.fromkeys(text for _, text in capabilities)) or NO_EVIDENCE_REFUSAL_TEXT
        if ref is not None:
            return dict(capabilities)[ref]
    return NO_EVIDENCE_REFUSAL_TEXT


def planned_capability(
    intent: Intent, capabilities: CapabilitySnapshot, index: int, *, clarification_text: str | None = None,
) -> CapabilityPlan | None:
    """适配逐项响应槽位，仅消费已校验计划，不重新匹配用户话题。"""

    response = fixed_response(intent, capabilities, clarification_text=clarification_text)
    if response is None:
        return None
    kind = intent.args["request_kind"]
    return CapabilityPlan(
        id=f"request_{kind}",
        kind=CapabilityKind.WRITE_OPERATION if kind == "operation" else CapabilityKind.UNSUPPORTED,
        display_name=f"第 {index + 1} 个问题", phase="", fallback_text=response,
    )
