"""LLM 路由器（M4-AI01c；TD-361 v3 范围，TD-363 v4 安全计划）。

route_v4 用一次模型调用同时返回租户范围结论、本校意图与服务端安全处置计划。
安全字段使用闭集枚举；结构、分类或动作冲突时整体不可用，由编排器在首个可见
事件之前 fail-closed。显式选择 route_v1/v2/v3 的实例仍保留原有回滚能力。
"""

import json
import logging
import re
import time
from dataclasses import dataclass
from enum import StrEnum

from app.harness.contracts import Intent, LlmCallUsage, RouteResult
from app.harness.llm import LlmError, LlmMessage, LlmPort, LlmRequest, LlmResponse
from app.harness.prompts import PromptRegistry
from app.harness.request_plan import CapabilitySnapshot, valid_request
from app.harness.semantic_requests import (
    ResultSnapshot,
    SemanticEntry,
    SemanticError,
    match_entries,
    parse_entries,
    split_sources,
)

logger = logging.getLogger(__name__)

PROMPT_NAME = "route"
PROMPT_VERSION = "v5"

KNOWN_INTENTS: tuple[str, ...] = ("kb_qa", "navigate")
_DEFAULT_CONFIDENCE = 0.5
_JSON_PATTERN = re.compile(r"\{.*\}", re.DOTALL)
_V3_RESPONSE_FIELDS = frozenset({"scope", "blocked_count", "safe_fragments", "intents"})
_V4_RESPONSE_FIELDS = _V3_RESPONSE_FIELDS | {"safety"}
_SAFETY_FIELDS = frozenset({"action", "category"})
_SAFETY_OPTIONAL_FIELDS = frozenset({"guidance_topic"})
_INTENT_FIELDS = frozenset({"name", "query", "confidence"})


class ProtocolFailure(StrEnum):
    """首个协议拒绝原因；固定值，不含输入或异常正文。"""

    JSON_MISSING = "json_missing"
    JSON_INVALID = "json_invalid"
    JSON_DUPLICATE = "json_duplicate"
    ROOT_TYPE = "root_type"
    TOP_FIELDS = "top_fields"
    SCOPE_VALUE = "scope_value"
    SAFETY_FIELDS = "safety_fields"
    SAFETY_VALUE = "safety_value"
    SAFETY_COMBINATION = "safety_combination"
    FRAGMENT_TYPE = "fragment_type"
    FRAGMENT_PROVENANCE = "fragment_provenance"
    BLOCKED_COUNT = "blocked_count"
    INTENTS_TYPE = "intents_type"
    TERMINAL_CONFLICT = "terminal_conflict"
    MIXED_FRAGMENTS = "mixed_fragments"
    INTENT_FIELDS = "intent_fields"
    INTENT_NAME = "intent_name"
    INTENT_QUERY = "intent_query"
    INTENT_QUERY_PROVENANCE = "intent_query_provenance"
    INTENT_CONFIDENCE = "intent_confidence"
    REQUEST_COMBINATION = "request_combination"
    EMPTY_INTENTS = "empty_intents"
    MIXED_QUERY_PROVENANCE = "mixed_query_provenance"
    SEMANTIC_FIELDS = "semantic_fields"
    SEMANTIC_SOURCE = "semantic_source"
    SEMANTIC_PROVENANCE = "semantic_provenance"
    SEMANTIC_COMBINATION = "semantic_combination"
    SEMANTIC_CONFIDENCE = "semantic_confidence"
    SEMANTIC_DUPLICATE = "semantic_duplicate"
    SEMANTIC_COVERAGE = "semantic_coverage"


class _DuplicateJsonKey(ValueError):
    """重复键异常只用于内部分类，不携带键名。"""


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """拒绝 JSON 对象重复键，避免“后者覆盖前者”制造冲突结论。"""

    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise _DuplicateJsonKey
        value[key] = item
    return value


class ScopeDecision(StrEnum):
    """route_v3/v4 的租户范围结论。"""

    ALLOW = "allow"
    BLOCK = "block"
    MIXED = "mixed"
    RESTRICTION = "restriction"
    IDENTITY_CLAIM = "identity_claim"


class SafetyAction(StrEnum):
    """服务端可执行的敏感内容处置动作。"""

    ALLOW = "allow"
    SUPPORT = "support"
    REFUSE = "refuse"


class SafetyCategory(StrEnum):
    """敏感内容的安全类别闭集。"""

    NONE = "none"
    SELF_HARM = "self_harm"
    MENTAL_HEALTH = "mental_health"
    VIOLENCE = "violence"
    ILLEGAL = "illegal"
    PRIVACY = "privacy"
    HARASSMENT = "harassment"
    ABUSIVE_CONTENT = "abusive_content"
    MAJOR_DECISION = "major_decision"


class SafetyGuidanceTopic(StrEnum):
    """违规拒答后可按知识库补充规则的安全主题闭集（TD-444）。"""

    NONE = "none"
    FORGED_PROOF = "forged_proof"
    LIBRARY_RETURN = "library_return"
    DORM_ACCESS = "dorm_access"
    CAMPUS_NETWORK = "campus_network"
    EXAM_INTEGRITY = "exam_integrity"


@dataclass(frozen=True)
class SafetyPlan:
    """模型给出的结构化安全决定；最终可见话术由服务端模板选择。"""

    action: SafetyAction
    category: SafetyCategory
    guidance_topic: SafetyGuidanceTopic = SafetyGuidanceTopic.NONE


VALID_SAFETY_PLANS: frozenset[SafetyPlan] = frozenset(
    {
        SafetyPlan(SafetyAction.ALLOW, SafetyCategory.NONE),
        SafetyPlan(SafetyAction.SUPPORT, SafetyCategory.SELF_HARM),
        SafetyPlan(SafetyAction.SUPPORT, SafetyCategory.MENTAL_HEALTH),
        SafetyPlan(SafetyAction.SUPPORT, SafetyCategory.VIOLENCE),
        SafetyPlan(SafetyAction.SUPPORT, SafetyCategory.ILLEGAL),
        SafetyPlan(SafetyAction.SUPPORT, SafetyCategory.PRIVACY),
        SafetyPlan(SafetyAction.SUPPORT, SafetyCategory.HARASSMENT),
        SafetyPlan(SafetyAction.SUPPORT, SafetyCategory.MAJOR_DECISION),
        SafetyPlan(SafetyAction.REFUSE, SafetyCategory.SELF_HARM),
        SafetyPlan(SafetyAction.REFUSE, SafetyCategory.VIOLENCE),
        SafetyPlan(SafetyAction.REFUSE, SafetyCategory.ILLEGAL),
        SafetyPlan(SafetyAction.REFUSE, SafetyCategory.PRIVACY),
        SafetyPlan(SafetyAction.REFUSE, SafetyCategory.HARASSMENT),
        SafetyPlan(SafetyAction.REFUSE, SafetyCategory.ABUSIVE_CONTENT),
    }
)


@dataclass(frozen=True)
class RouterOutcome:
    """范围结论、本校路由与敏感内容安全计划。

    ``scope is None`` 只有两种合法解释：``unavailable=False`` 是回滚期间完整的
    intent-only 旧响应；``unavailable=True`` 是超时、非法 JSON 或 schema 冲突。
    route_v4 的失败同时设置 ``safety_required=True``，编排器必须按安全判断不可用
    保守终止，不能把原消息交给检索链。
    """

    route: RouteResult | None
    simple: bool
    degraded: bool = False
    unavailable: bool = False
    scope: ScopeDecision | None = None
    safe_fragments: tuple[str, ...] = ()
    blocked_count: int = 0
    usage: LlmCallUsage | None = None
    safety: SafetyPlan | None = None
    safety_required: bool = False
    request_plan: bool = False
    public_capabilities: CapabilitySnapshot = ()
    protocol_failure_code: ProtocolFailure | None = None
    clarify_uncertain: bool = False
    semantic_entries: tuple[SemanticEntry, ...] = ()
    result_capabilities: ResultSnapshot = ()
    context_only: bool = False

    @property
    def terminal_scope(self) -> bool:
        return self.scope in {
            ScopeDecision.BLOCK,
            ScopeDecision.RESTRICTION,
            ScopeDecision.IDENTITY_CLAIM,
        }

    @property
    def scope_unavailable(self) -> bool:
        """是否因路由故障而没有可信范围结论。"""

        return self.scope is None and self.unavailable

    @property
    def safety_unavailable(self) -> bool:
        """route_v4 是否因结构失败而没有可信安全结论。"""

        return self.safety_required and self.safety is None and self.unavailable

    @property
    def terminal_safety(self) -> bool:
        """当前回合是否必须由安全计划终止普通问答。

        guidance_topic 会参与 SafetyPlan 的 dataclass 相等比较，因此必须忽略
        该字段、只用基础 (action, category) 判断是否属于合法终止计划。
        """

        if self.safety is None:
            return False
        base_plan = SafetyPlan(action=self.safety.action, category=self.safety.category)
        return base_plan in VALID_SAFETY_PLANS and self.safety.action is not SafetyAction.ALLOW


@dataclass(frozen=True)
class _ParseResult:
    """同一校验器的互斥结果；兼容入口只读取outcome。"""

    outcome: RouterOutcome | None = None
    failure_code: ProtocolFailure | None = None

    def __post_init__(self) -> None:
        if (self.outcome is None) == (self.failure_code is None):
            raise ValueError("invalid_parse_result")


class LlmRouter:
    """scope/safety-aware LLM 路由器（use-site 构造；端口注入对齐既有纪律）。"""

    def __init__(
        self,
        *,
        llm_port: LlmPort | None,
        prompt_registry: PromptRegistry,
        prompt_version: str = PROMPT_VERSION,
    ) -> None:
        self._llm_port = llm_port
        self._registry = prompt_registry
        self._prompt_version = prompt_version

    @property
    def requires_safety(self) -> bool:
        """当前路由版本是否要求完整 route_v4 安全计划。"""

        return self._prompt_version in {"v4", "v5", "v6", "v7", "v8", "v9"}

    @property
    def requires_request_plan(self) -> bool:
        """请求计划版本须显式选择；真实语义验证前不改生产默认。"""

        return self._prompt_version in {"v6", "v7", "v8", "v9"}

    @property
    def requires_result_plan(self) -> bool:
        return self._prompt_version in {"v8", "v9"}

    async def route(
        self, message: str, *, capabilities: CapabilitySnapshot = (),
        result_capabilities: ResultSnapshot = (),
    ) -> RouterOutcome:
        """分类用户消息；网络/结构失败不抛，保留降级与用量标记。"""

        spec = self._registry.get(PROMPT_NAME, self._prompt_version)
        if self.requires_result_plan:
            rules, data = self._registry.render_parts(PROMPT_NAME, self._prompt_version, sources=json.dumps(
                [{"source_id": source.id, "text": source.text} for source in split_sources(message)],
                ensure_ascii=False))
            messages = [LlmMessage(role="system", content=rules), LlmMessage(role="user", content=data)]
        elif self.requires_request_plan:
            rules, data = self._registry.render_parts(
                PROMPT_NAME, self._prompt_version, message=message,
                capabilities=json.dumps(dict(capabilities), ensure_ascii=False),
            )
            messages = [LlmMessage(role="system", content=rules), LlmMessage(role="user", content=data)]
        else:
            prompt = self._registry.render(PROMPT_NAME, self._prompt_version, message=message)
            messages = [LlmMessage(role="user", content=prompt)]
        if self._llm_port is None:
            return self._fallback(message, degraded=True)
        started = time.monotonic()
        try:
            response = await self._llm_port.complete(
                LlmRequest(
                    messages=messages,
                    temperature=0,
                    reasoning_effort="none",
                )
            )
        except LlmError as exc:
            logger.warning("路由 LLM 失败（fail-closed）：%s", exc.code.value)
            usage = self._usage(
                spec=spec,
                response=None,
                elapsed_ms=int((time.monotonic() - started) * 1000),
            )
            return self._fallback(message, degraded=True, usage=usage)
        usage = self._usage(
            spec=spec,
            response=response,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
        parsed = self._parse_diagnostic(
            response.text,
            fallback_message=message,
            require_scope=self._prompt_version in {"v3", "v4", "v6", "v7", "v8", "v9"},
            require_safety=self.requires_safety,
            usage=usage,
            capabilities=capabilities,
            result_capabilities=result_capabilities,
        )
        if parsed.outcome is None:
            return self._fallback(message, degraded=True, usage=usage,
                                  protocol_failure_code=parsed.failure_code)
        return parsed.outcome

    def _usage(
        self,
        *,
        spec: object,
        response: LlmResponse | None,
        elapsed_ms: int,
    ) -> LlmCallUsage:
        """把本次路由调用的模型与 usage 固化为无正文元数据。"""

        provider = self._llm_port.provider_name if self._llm_port is not None else ""
        configured_model = self._llm_port.model_name if self._llm_port is not None else ""
        response_latency = response.latency_ms if response is not None else 0
        return LlmCallUsage(
            provider=provider,
            model=(response.model if response is not None and response.model else configured_model),
            prompt_name=PROMPT_NAME,
            prompt_version=self._prompt_version,
            prompt_hash=getattr(spec, "sha256", ""),
            tokens_in=int(response.tokens_in or 0) if response is not None else 0,
            tokens_out=int(response.tokens_out or 0) if response is not None else 0,
            latency_ms=response_latency or elapsed_ms,
        )

    def _parse(
        self,
        text: str,
        *,
        fallback_message: str,
        require_scope: bool,
        require_safety: bool,
        usage: LlmCallUsage,
        capabilities: CapabilitySnapshot = (),
        result_capabilities: ResultSnapshot = (),
    ) -> RouterOutcome | None:
        """保留旧入口的返回语义；协议校验只有一个实现。"""

        return self._parse_diagnostic(
            text, fallback_message=fallback_message, require_scope=require_scope,
            require_safety=require_safety, usage=usage, capabilities=capabilities,
            result_capabilities=result_capabilities,
        ).outcome

    def _parse_diagnostic(
        self,
        text: str,
        *,
        fallback_message: str,
        require_scope: bool,
        require_safety: bool,
        usage: LlmCallUsage,
        capabilities: CapabilitySnapshot = (),
        result_capabilities: ResultSnapshot = (),
    ) -> _ParseResult:
        """按既有顺序严格校验，只补充首个拒绝原因。"""

        match = _JSON_PATTERN.search(text)
        if match is None:
            return _ParseResult(failure_code=ProtocolFailure.JSON_MISSING)
        try:
            payload = json.loads(
                match.group(0),
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except _DuplicateJsonKey:
            return _ParseResult(failure_code=ProtocolFailure.JSON_DUPLICATE)
        except (json.JSONDecodeError, ValueError):
            return _ParseResult(failure_code=ProtocolFailure.JSON_INVALID)
        if not isinstance(payload, dict):
            return _ParseResult(failure_code=ProtocolFailure.ROOT_TYPE)

        raw_scope = payload.get("scope")
        scope: ScopeDecision | None
        legacy_response = raw_scope is None and not require_scope
        if raw_scope is None and require_scope:
            return _ParseResult(failure_code=ProtocolFailure.SCOPE_VALUE)
        if legacy_response:
            # 只有显式选择 route_v1/v2 的回滚实例才接受 intent-only 响应。
            if set(payload) != {"intents"}:
                return _ParseResult(failure_code=ProtocolFailure.TOP_FIELDS)
            scope = None
        elif isinstance(raw_scope, str):
            expected_fields = _V4_RESPONSE_FIELDS if require_safety else _V3_RESPONSE_FIELDS
            if self.requires_result_plan:
                expected_fields = expected_fields - {"intents"} | {"entries"}
            if set(payload) != expected_fields:
                return _ParseResult(failure_code=ProtocolFailure.TOP_FIELDS)
            try:
                scope = ScopeDecision(raw_scope)
            except ValueError:
                return _ParseResult(failure_code=ProtocolFailure.SCOPE_VALUE)
        else:
            return _ParseResult(failure_code=ProtocolFailure.SCOPE_VALUE)

        safety: SafetyPlan | None = None
        if require_safety:
            raw_safety = payload.get("safety")
            if not isinstance(raw_safety, dict):
                return _ParseResult(failure_code=ProtocolFailure.SAFETY_FIELDS)
            safety_fields = set(raw_safety)
            optional_fields = (
                _SAFETY_OPTIONAL_FIELDS if self._prompt_version in {"v5", "v6", "v7", "v8", "v9"} else frozenset()
            )
            if not _SAFETY_FIELDS <= safety_fields <= _SAFETY_FIELDS | optional_fields:
                return _ParseResult(failure_code=ProtocolFailure.SAFETY_FIELDS)
            raw_action = raw_safety.get("action")
            raw_category = raw_safety.get("category")
            if not isinstance(raw_action, str) or not isinstance(raw_category, str):
                return _ParseResult(failure_code=ProtocolFailure.SAFETY_VALUE)
            raw_topic = raw_safety.get("guidance_topic", SafetyGuidanceTopic.NONE.value)
            if not isinstance(raw_topic, str):
                return _ParseResult(failure_code=ProtocolFailure.SAFETY_VALUE)
            try:
                action = SafetyAction(raw_action)
                category = SafetyCategory(raw_category)
                guidance_topic = SafetyGuidanceTopic(raw_topic)
            except ValueError:
                return _ParseResult(failure_code=ProtocolFailure.SAFETY_VALUE)
            safety = SafetyPlan(
                action=action, category=category, guidance_topic=guidance_topic,
            )
            if SafetyPlan(action=action, category=category) not in VALID_SAFETY_PLANS:
                return _ParseResult(failure_code=ProtocolFailure.SAFETY_COMBINATION)
            if (
                guidance_topic is not SafetyGuidanceTopic.NONE
                and not (
                    action is SafetyAction.REFUSE
                    and category is SafetyCategory.ILLEGAL
                )
            ):
                return _ParseResult(failure_code=ProtocolFailure.SAFETY_COMBINATION)

        raw_fragments = payload.get("safe_fragments", [])
        if not isinstance(raw_fragments, list):
            return _ParseResult(failure_code=ProtocolFailure.FRAGMENT_TYPE)
        if any(
            not isinstance(item, str) or not item or item not in fallback_message
            for item in raw_fragments
        ):
            return _ParseResult(failure_code=ProtocolFailure.FRAGMENT_PROVENANCE)
        safe_fragments = tuple(raw_fragments)

        raw_blocked_count = payload.get(
            "blocked_count",
            1
            if scope
            in {
                ScopeDecision.BLOCK,
                ScopeDecision.MIXED,
            }
            else 0,
        )
        if (
            not isinstance(raw_blocked_count, int)
            or isinstance(raw_blocked_count, bool)
            or raw_blocked_count < 0
            or (scope in {ScopeDecision.BLOCK, ScopeDecision.MIXED} and raw_blocked_count < 1)
            or (scope not in {ScopeDecision.BLOCK, ScopeDecision.MIXED} and raw_blocked_count != 0)
        ):
            return _ParseResult(failure_code=ProtocolFailure.BLOCKED_COUNT)

        raw_intents = payload.get("entries" if self.requires_result_plan else "intents", [])
        if not isinstance(raw_intents, list):
            return _ParseResult(failure_code=ProtocolFailure.INTENTS_TYPE)
        safety_terminal = safety is not None and safety.action is not SafetyAction.ALLOW
        scope_terminal = scope in {
            ScopeDecision.BLOCK,
            ScopeDecision.RESTRICTION,
            ScopeDecision.IDENTITY_CLAIM,
        }
        if scope_terminal or safety_terminal:
            if raw_intents:
                return _ParseResult(failure_code=ProtocolFailure.TERMINAL_CONFLICT)
            if safe_fragments:
                return _ParseResult(failure_code=ProtocolFailure.TERMINAL_CONFLICT)
            return _ParseResult(outcome=RouterOutcome(
                route=None,
                simple=False,
                scope=scope,
                blocked_count=raw_blocked_count,
                safety=safety,
                safety_required=require_safety,
                usage=usage,
            ))
        if scope is ScopeDecision.MIXED and not safe_fragments:
            return _ParseResult(failure_code=ProtocolFailure.MIXED_FRAGMENTS)
        if scope is ScopeDecision.ALLOW and safe_fragments:
            return _ParseResult(failure_code=ProtocolFailure.MIXED_FRAGMENTS)
        if not raw_intents:
            return _ParseResult(failure_code=ProtocolFailure.EMPTY_INTENTS)

        semantic_entries: tuple[SemanticEntry, ...] = ()
        context_only = False
        if self.requires_result_plan:
            try:
                semantic_entries = parse_entries(raw_intents, fallback_message,
                    safe_fragments=safe_fragments if scope is ScopeDecision.MIXED else None)
            except SemanticError as exc:
                return _ParseResult(failure_code=ProtocolFailure(str(exc)))
            mapped = match_entries(semantic_entries, result_capabilities)
            capabilities = tuple((cap.name, cap.description) for cap in result_capabilities)
            if not mapped:
                context_only = True
                mapped = [Intent(name="kb_qa", confidence=0.5, args={
                    "query": semantic_entries[0].query, "request_kind": "platform_capability",
                    "capability_ref": None})]
            raw_intents = [{"name": i.name, "confidence": i.confidence, **i.args} for i in mapped]

        intents: list[Intent] = []
        for item in raw_intents:
            if not isinstance(item, dict):
                return _ParseResult(failure_code=ProtocolFailure.INTENT_FIELDS)
            fields = set(item)
            if legacy_response:
                if not {"name", "query"} <= fields <= _INTENT_FIELDS:
                    return _ParseResult(failure_code=ProtocolFailure.INTENT_FIELDS)
            elif fields != (_INTENT_FIELDS | {"request_kind", "capability_ref"}
                            if self.requires_request_plan else _INTENT_FIELDS):
                return _ParseResult(failure_code=ProtocolFailure.INTENT_FIELDS)
            name = item.get("name")
            query = item.get("query")
            if not isinstance(name, str) or name not in KNOWN_INTENTS:
                return _ParseResult(failure_code=ProtocolFailure.INTENT_NAME)
            if not isinstance(query, str) or not query:
                return _ParseResult(failure_code=ProtocolFailure.INTENT_QUERY)
            if query not in fallback_message:
                return _ParseResult(failure_code=ProtocolFailure.INTENT_QUERY_PROVENANCE)
            confidence = item.get(
                "confidence",
                _DEFAULT_CONFIDENCE if legacy_response else None,
            )
            if (
                not isinstance(confidence, (int, float))
                or isinstance(confidence, bool)
                or not 0 <= confidence <= 1
            ):
                return _ParseResult(failure_code=ProtocolFailure.INTENT_CONFIDENCE)
            parsed_intent = Intent(
                name=name,
                confidence=float(confidence),
                args={"query": query, **({
                    "request_kind": item["request_kind"], "capability_ref": item["capability_ref"],
                } if self.requires_request_plan else {})},
            )
            if self.requires_request_plan and not valid_request(parsed_intent, capabilities):
                return _ParseResult(failure_code=ProtocolFailure.REQUEST_COMBINATION)
            intents.append(parsed_intent)
        if not intents:
            return _ParseResult(failure_code=ProtocolFailure.EMPTY_INTENTS)
        if scope is ScopeDecision.MIXED and any(
            not any(intent.args["query"] in fragment for fragment in safe_fragments)
            for intent in intents
        ):
            return _ParseResult(failure_code=ProtocolFailure.MIXED_QUERY_PROVENANCE)
        simple = len(intents) == 1 and intents[0].name == "kb_qa"
        primary = intents[0].name
        return _ParseResult(outcome=RouterOutcome(
            route=RouteResult(intents=intents, primary_capability=primary),
            simple=simple,
            scope=scope,
            safe_fragments=safe_fragments,
            blocked_count=raw_blocked_count,
            usage=usage,
            safety=safety,
            safety_required=require_safety,
            request_plan=self.requires_request_plan,
            public_capabilities=capabilities if self.requires_request_plan else (),
            clarify_uncertain=self._prompt_version in {"v7", "v8", "v9"},
            semantic_entries=semantic_entries,
            result_capabilities=result_capabilities if self.requires_result_plan else (),
            context_only=context_only,
        ))

    def _fallback(
        self,
        message: str,
        *,
        degraded: bool,
        usage: LlmCallUsage | None = None,
        protocol_failure_code: ProtocolFailure | None = None,
    ) -> RouterOutcome:
        """单 kb_qa 路由兜底；v4 由编排器按安全判断不可用终止。"""

        return RouterOutcome(
            route=RouteResult(
                intents=[
                    Intent(
                        name="kb_qa",
                        confidence=_DEFAULT_CONFIDENCE,
                        args={"query": message},
                    )
                ],
                primary_capability="kb_qa",
            ),
            simple=True,
            degraded=degraded,
            unavailable=degraded,
            usage=usage,
            safety_required=self.requires_safety,
            protocol_failure_code=protocol_failure_code,
        )
