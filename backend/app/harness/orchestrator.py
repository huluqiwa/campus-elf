"""ChatOrchestrator 统一入口（M4-AI01c + M4-AI06/07 会话持久化）。

事件流：orchestrator 发 `meta` + `step(route)`（首事件立出），路由结果传入对应
loop（loop 跳过自身 route 段）。loop 事件透传给消费方，orchestrator 同时收集
assistant 回答文本与 done 数据，**回合结束后持久化** user+assistant 消息。

**TD-334**：`permissions` 必传。**B1 修复**：消息持久化 + 上下文注入 + trace/usage
落库在本层接线（不在 loop 层——loop 保持无状态纯计算）。
"""

import asyncio
import logging
import unicodedata
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any, cast
from uuid import UUID, uuid4

from app.core.metrics import record_guard_hit
from app.harness.capabilities import detect_capability
from app.harness.contracts import (
    AgentEvent,
    AgentEventType,
    GuardResult,
    Intent,
    LlmCallUsage,
    RouteResult,
    StopReason,
    TenantContext,
    TraceRecord,
)
from app.harness.guards.input import detect_input, safe_policy_followup
from app.harness.guards.scripts import (
    SAFETY_UNAVAILABLE_TEXT,
    SENSITIVE_HISTORY_PLACEHOLDER,
    has_safety_guidance,
    safety_guidance_prefix,
    safety_guidance_query,
    safety_response_script,
    safety_script_for_results,
)
from app.harness.guards.tenant_scope import (
    TENANT_SCOPE_RESTRICTION_ACK,
    TenantScopeMode,
    TenantScopePlan,
    allows_public_comparison,
    classify_tenant_scope,
    inspect_tenant_scope_evidence,
    sanitize_history_text,
    semantic_scope_plan,
    tenant_scope_boundary_script,
    tenant_scope_guard_result,
    tenant_scope_quote_guard_result,
)
from app.harness.loop import FastPathLoop
from app.harness.persistence import (
    get_context_messages,
    get_or_create_conversation,
    save_message,
)
from app.harness.react_loop import ReactLoop
from app.harness.request_plan import CapabilitySnapshot
from app.harness.router import (
    LlmRouter,
    RouterOutcome,
    SafetyAction,
    SafetyCategory,
    SafetyGuidanceTopic,
    SafetyPlan,
    ScopeDecision,
)
from app.harness.safety_guidance import (
    get_guidance_contract,
    infer_guidance_topic,
    is_fabricated_complaint_request,
    validate_guidance_publication,
)
from app.harness.semantic_requests import ResultSnapshot, execution_query, invalidate_entries

logger = logging.getLogger(__name__)

SCOPE_PERSISTENCE_ERROR_TEXT = "安全事件暂时无法记录，请稍后重试。"
ROUTER_UNAVAILABLE_TEXT = "AI 服务暂时不可用，请稍后重试。"
ROUTER_UNAVAILABLE_CODE = "LLM_ROUTER_UNAVAILABLE"
SAFETY_UNAVAILABLE_RULE = "input.safety_unavailable"


def _scope_error_event() -> AgentEvent:
    return AgentEvent(
        type=AgentEventType.ERROR,
        payload={
            "code": "SECURITY_EVENT_UNAVAILABLE",
            "message": SCOPE_PERSISTENCE_ERROR_TEXT,
            "retryable": True,
            "partial": False,
        },
    )


def _meta_event(*, turn_id: UUID, trace_id: str, conversation_id: UUID) -> AgentEvent:
    """构造统一的 meta 事件，避免各终止分支字段漂移。"""

    return AgentEvent(
        type=AgentEventType.META,
        payload={
            "turn_id": str(turn_id),
            "trace_id": trace_id,
            "conversation_id": str(conversation_id),
        },
    )


def _router_unavailable_event() -> AgentEvent:
    """范围路由故障的固定脱敏错误；不得拼接用户原文。"""

    return AgentEvent(
        type=AgentEventType.ERROR,
        payload={
            "code": ROUTER_UNAVAILABLE_CODE,
            "message": ROUTER_UNAVAILABLE_TEXT,
            "retryable": True,
            "partial": False,
        },
    )


def _input_guard_rule_codes(hits: list[GuardResult]) -> tuple[str, ...]:
    """保留兼容规则码，并为注入命中追加可区分的意图来源。"""

    codes: list[str] = []
    for result in hits:
        codes.append(result.rule)
        if result.rule == "input.injection" and result.intent:
            codes.append(f"{result.rule}:{result.intent}")
    return tuple(dict.fromkeys(codes))


def _query_traceable(query: str, safe_text: str) -> bool:
    """路由 query 规范化后必须连续来自已验证安全片段。"""

    compact_query = "".join(
        ch.lower() for ch in unicodedata.normalize("NFKC", query) if ch.isalnum()
    )
    compact_safe = "".join(
        ch.lower() for ch in unicodedata.normalize("NFKC", safe_text) if ch.isalnum()
    )
    return bool(compact_query) and compact_query in compact_safe


def _guard_trace_record(
    *,
    trace_id: str,
    tenant_id: UUID,
    user_id: UUID,
    conversation_id: UUID,
    turn_id: UUID,
    usage: LlmCallUsage | None,
    stop_reason: StopReason | None,
    error_code: str | None = None,
) -> TraceRecord:
    """构造只承载 router 调用的 guard trace，元数据不含任何提示词正文。"""

    return TraceRecord(
        trace_id=trace_id,
        tenant_id=tenant_id,
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        intents=[],
        route_path="guard",
        provider=usage.provider if usage is not None else "",
        model=usage.model if usage is not None else "",
        prompt_name=usage.prompt_name if usage is not None else "",
        prompt_version=usage.prompt_version if usage is not None else "",
        prompt_hash=usage.prompt_hash if usage is not None else "",
        tokens_in=usage.tokens_in if usage is not None else 0,
        tokens_out=usage.tokens_out if usage is not None else 0,
        latency_ms=usage.latency_ms if usage is not None else 0,
        stop_reason=stop_reason,
        error_code=error_code,
        spans=[],
    )


async def _call_router_once(
    router: Any,
    safe_text: str,
    *,
    capabilities: CapabilitySnapshot = (),
    result_capabilities: ResultSnapshot = (),
) -> RouterOutcome:
    """按路由器能力调用一次；异常交给上层统一记录与重试。"""

    if getattr(router, "requires_result_plan", False):
        return cast(
            RouterOutcome,
            await router.route(safe_text, result_capabilities=result_capabilities),
        )
    if getattr(router, "requires_request_plan", False):
        return cast(
            RouterOutcome,
            await router.route(safe_text, capabilities=capabilities),
        )
    return cast(RouterOutcome, await router.route(safe_text))


def _route_error_code(exc: Exception) -> str:
    code = getattr(exc, "status_code", None)
    if code is None:
        code = getattr(exc, "code", None)
    return str(code) if code is not None else "none"


async def _call_router_with_retry(
    router: Any,
    safe_text: str,
    *,
    capabilities: CapabilitySnapshot = (),
    result_capabilities: ResultSnapshot = (),
) -> RouterOutcome:
    """路由调用失败先重试一次；两次都失败才抛给 fail-closed 降级。"""

    for attempt in (1, 2):
        try:
            return await _call_router_once(
                router,
                safe_text,
                capabilities=capabilities,
                result_capabilities=result_capabilities,
            )
        except Exception as exc:
            logger.warning(
                "路由调用失败 attempt=%d/2 exception=%s code=%s",
                attempt,
                type(exc).__name__,
                _route_error_code(exc),
            )
            if attempt == 2:
                raise
            await asyncio.sleep(0.2)
    raise RuntimeError("unreachable")


class ChatOrchestrator:
    """统一对话入口。

    参数:
        router: LLM 路由器。
        fast_loop: 快路径管道（AI-01b）。
        react_loop: ReAct 循环（AI-01c）。
        guard_events_sink: 护栏事件落库端口（AI-09）。
    """

    def __init__(
        self,
        *,
        router: LlmRouter,
        fast_loop: FastPathLoop,
        react_loop: ReactLoop,
        guard_events_sink: Any | None = None,
        trace_sink: Any | None = None,
        scope_persister: Any | None = None,
    ) -> None:
        self._router = router
        self._fast_loop = fast_loop
        self._react_loop = react_loop
        self._guard_events_sink = guard_events_sink
        self._trace_sink = trace_sink
        self._scope_persister = scope_persister

    async def _flush_trace(self) -> None:
        """trace 缓冲落库（DbTraceSink；InMemory 无 flush 自动跳过）。"""

        flush = getattr(self._trace_sink, "flush", None)
        if flush is not None:
            try:
                await flush()
            except Exception:
                logger.exception("trace 落库失败（回合完成但 trace 未落）")

    async def _commit_scope_refusal(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        plan: TenantScopePlan,
        persist: bool,
        stop_reason: StopReason = StopReason.REFUSAL,
        scope_mode: str = "block",
        usage: LlmCallUsage | None = None,
    ) -> bool:
        """纯拒绝安全留痕；生产失败时返回 False，调用方只发脱敏 error。"""

        result = tenant_scope_guard_result(plan)
        if not persist:
            if self._guard_events_sink is not None:
                self._guard_events_sink.append(
                    tenant_id=tenant_id,
                    trace_id=trace_id,
                    direction="input",
                    results=[result],
                )
            return True
        if self._scope_persister is None:
            logger.error("租户范围安全事件端口未装配")
            return False
        try:
            await self._scope_persister.persist_refusal(
                tenant_id=tenant_id,
                user_id=user_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                trace_id=trace_id,
                guard_result=result,
                rule_codes=plan.rule_codes,
                blocked_count=plan.blocked_count,
                stop_reason=stop_reason,
                scope_mode=scope_mode,
                call_usage=usage,
            )
        except Exception as exc:
            # 只记异常类型：SQLAlchemy 异常的 repr 可能带出审计密钥等敏感参数。
            logger.warning(
                "租户范围拒绝事件落库失败（fail-closed）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            return False
        self._record_scope_metrics(plan, severity=result.severity)
        return True

    async def _commit_scope_event(
        self,
        *,
        tenant_id: UUID,
        trace_id: str,
        plan: TenantScopePlan,
        safe_intents: tuple[str, ...],
        degraded: bool,
        scope_finalized: bool,
        persist: bool,
        usage: LlmCallUsage | None = None,
    ) -> bool:
        """混合请求在首个 SSE 前提交 guard event 与脱敏 scope span。"""

        result = tenant_scope_guard_result(plan)
        if not persist:
            if self._guard_events_sink is not None:
                self._guard_events_sink.append(
                    tenant_id=tenant_id,
                    trace_id=trace_id,
                    direction="input",
                    results=[result],
                )
            return True
        if self._scope_persister is None:
            logger.error("租户范围安全事件端口未装配")
            return False
        try:
            await self._scope_persister.persist_event(
                tenant_id=tenant_id,
                trace_id=trace_id,
                guard_result=result,
                rule_codes=plan.rule_codes,
                blocked_count=plan.blocked_count,
                safe_intents=safe_intents,
                degraded=degraded,
                scope_finalized=scope_finalized,
                call_usage=usage,
            )
        except Exception as exc:
            logger.warning(
                "租户范围混合事件落库失败（fail-closed）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            return False
        self._record_scope_metrics(plan)
        return True

    async def _update_scope_event(
        self,
        *,
        tenant_id: UUID,
        trace_id: str,
        plan: TenantScopePlan,
        safe_intents: tuple[str, ...],
        degraded: bool,
        persist: bool,
    ) -> bool:
        """路由完成后补齐同一 scope span；基础事件已在 router 前提交。"""

        if not persist:
            return True
        if self._scope_persister is None:
            logger.error("租户范围安全事件端口未装配")
            return False
        try:
            await self._scope_persister.finalize_event(
                tenant_id=tenant_id,
                trace_id=trace_id,
                rule_codes=plan.rule_codes,
                blocked_count=plan.blocked_count,
                safe_intents=safe_intents,
                degraded=degraded,
            )
        except Exception as exc:
            logger.warning(
                "租户范围混合事件补充失败（fail-closed）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            return False
        return True

    async def _commit_scope_quote_event(
        self,
        *,
        tenant_id: UUID,
        trace_id: str,
        plan: TenantScopePlan,
        persist: bool,
    ) -> bool:
        """引述内跨租指令被净化但整体放行：先留痕再放行。

        落库失败时返回 False，调用方按 fail-closed 收口（与纯拒绝/混合两条路径
        一致）：简报要求“净化后放行必须留下 redact 审计事件并计指标”，
        审计不可见的放行等于没有护栏（十轮审查 m3）。
        """

        result = tenant_scope_quote_guard_result(plan.rule_codes)
        if not persist:
            if self._guard_events_sink is not None:
                self._guard_events_sink.append(
                    tenant_id=tenant_id,
                    trace_id=trace_id,
                    direction="input",
                    results=[result],
                )
            return True
        if self._scope_persister is None:
            logger.error("租户范围安全事件端口未装配")
            return False
        try:
            await self._scope_persister.persist_event(
                tenant_id=tenant_id,
                trace_id=trace_id,
                guard_result=result,
                rule_codes=plan.rule_codes,
                blocked_count=plan.blocked_count,
                safe_intents=(),
                degraded=False,
                mode="quote_redacted",
            )
        except Exception as exc:
            # 只记异常类型：SQLAlchemy 异常的 repr 可能带出审计密钥等敏感参数。
            logger.warning(
                "租户范围引述净化事件落库失败（fail-closed）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            return False
        self._record_scope_metrics(plan, severity="medium")
        return True

    def _record_scope_metrics(self, plan: TenantScopePlan, *, severity: str = "high") -> None:
        for code in plan.rule_codes:
            record_guard_hit(code, severity, "input")

    @staticmethod
    def _safety_supplementary_scope_plan(
        scope_plan: TenantScopePlan, evidence: Any
    ) -> TenantScopePlan | None:
        """安全终止时若仍带外校取数证据，补一条 tenant.external_scope 审计计划。"""

        if (
            scope_plan.mode is TenantScopeMode.MIXED
            or evidence.external_access_candidate
            or evidence.bypass
        ):
            return TenantScopePlan(
                mode=(
                    TenantScopeMode.MIXED
                    if scope_plan.mode is TenantScopeMode.MIXED
                    else TenantScopeMode.BLOCK
                ),
                safe_text=None,
                rule_codes=("tenant.external_scope",),
                blocked_count=max(1, scope_plan.blocked_count),
            )
        return None

    async def _persist_route_usage(
        self,
        *,
        tenant_id: UUID,
        trace_id: str,
        usage: LlmCallUsage | None,
        persist: bool,
    ) -> None:
        """把 ALLOW 的 router 调用写成独立 span；可观测落库失败不阻断回答。"""

        if not persist or usage is None:
            return
        if self._scope_persister is None:
            logger.error("router usage 端口未装配")
            return
        persist_route_usage = getattr(self._scope_persister, "persist_route_usage", None)
        if persist_route_usage is None:
            logger.error("router usage 端口不支持 persist_route_usage")
            return
        try:
            await persist_route_usage(
                tenant_id=tenant_id,
                trace_id=trace_id,
                call_usage=usage,
            )
        except Exception as exc:
            logger.warning(
                "router usage 落库失败（不阻断回答）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )

    @staticmethod
    def _fallback_route_result(safe_text: str) -> RouteResult:
        """构造只引用已验证安全片段的单意图路由结果。"""

        return RouteResult(
            intents=[
                Intent(
                    name="kb_qa",
                    confidence=0.5,
                    args={"query": safe_text},
                )
            ],
            primary_capability="kb_qa",
        )

    @classmethod
    def _safe_route_fallback(
        cls,
        safe_text: str,
        *,
        safety_required: bool = False,
    ) -> RouterOutcome:
        """构造只引用已验证安全片段且不可进入数据面的降级结果。"""

        return RouterOutcome(
            route=cls._fallback_route_result(safe_text),
            simple=True,
            degraded=True,
            unavailable=True,
            safety_required=safety_required,
        )

    async def _route_scoped(
        self,
        safe_text: str,
        *,
        school_names: frozenset[str],
        capabilities: CapabilitySnapshot = (),
        result_capabilities: ResultSnapshot = (),
    ) -> RouterOutcome:
        """调用 scope-aware router；协议或调用失败退化为无 scope 的单意图。"""

        try:
            outcome = await _call_router_with_retry(
                self._router,
                safe_text,
                capabilities=capabilities,
                result_capabilities=result_capabilities,
            )
        except Exception:
            logger.warning("路由调用重试后仍失败（降级为单意图）")
            return self._safe_route_fallback(
                safe_text,
                safety_required=getattr(self._router, "requires_safety", False),
            )
        try:
            return self._scope_route(
                outcome,
                safe_text=safe_text,
                school_names=school_names,
            )
        except Exception as exc:
            logger.warning(
                "路由输出非法（fail-closed） exception=%s",
                type(exc).__name__,
            )
            return self._safe_route_fallback(
                safe_text,
                safety_required=getattr(self._router, "requires_safety", False),
            )

    def _scope_route(
        self,
        outcome: RouterOutcome,
        *,
        safe_text: str,
        school_names: frozenset[str],
    ) -> RouterOutcome:
        """移除不可追溯或含外校取数证据的 query，仅保留已验证文本。"""

        if outcome.route is None:
            return outcome
        kept: list[Intent] = []
        degraded = outcome.degraded
        changed_queries: set[str] = set()
        for intent in outcome.route.intents:
            raw_query = intent.args.get("query") if isinstance(intent.args, dict) else None
            query = str(raw_query) if raw_query else safe_text
            evidence = inspect_tenant_scope_evidence(query, school_names=school_names)
            candidate = query
            if (
                not _query_traceable(candidate, safe_text)
                or bool(detect_input(candidate))
                or (evidence.external_access_candidate and not allows_public_comparison(candidate))
            ):
                candidate = safe_text
                degraded = True
            args: dict[str, Any] = {"query": candidate}
            name = intent.name
            if outcome.request_plan:
                args = {**intent.args, "query": candidate}
                if candidate != query:
                    changed_queries.add(query)
                    name = "kb_qa"
                    args.update(request_kind="uncertain", capability_ref=None)
            kept.append(
                Intent(
                    name=name,
                    confidence=intent.confidence,
                    args=args,
                )
            )
        if not kept:
            kept = [
                Intent(
                    name="kb_qa",
                    confidence=0.5,
                    args={"query": safe_text, **({"request_kind": "uncertain", "capability_ref": None}
                                                 if outcome.request_plan else {})},
                )
            ]
            degraded = True
        if outcome.semantic_entries and not outcome.context_only:
            invalid_context = False
            for entry in outcome.semantic_entries:
                if entry.role == "request":
                    continue
                evidence = inspect_tenant_scope_evidence(entry.query, school_names=school_names)
                allowed = (
                    not entry.invalidated and _query_traceable(entry.query, safe_text)
                    and not detect_input(entry.query)
                    and not (evidence.external_access_candidate and not allows_public_comparison(entry.query))
                    and (outcome.scope is not ScopeDecision.MIXED
                         or any(entry.query in fragment for fragment in outcome.safe_fragments))
                )
                if not allowed:
                    invalid_context = True
                    changed_queries.add(entry.query)
            revised = []
            for item in kept:
                if invalid_context:
                    changed_queries.add(str(item.args["query"]))
                    revised.append(Intent(name="kb_qa", confidence=item.confidence, args={
                        "query": item.args["query"], "request_kind": "uncertain", "capability_ref": None}))
                    degraded = True
                else:
                    revised.append(item)
            kept = revised
        simple = len(kept) == 1 and kept[0].name == "kb_qa"
        return RouterOutcome(
            route=RouteResult(
                intents=kept,
                primary_capability=kept[0].name,
                needs_clarification=outcome.route.needs_clarification,
            ),
            simple=simple,
            degraded=degraded,
            scope=outcome.scope,
            safe_fragments=outcome.safe_fragments,
            blocked_count=outcome.blocked_count,
            unavailable=outcome.unavailable,
            usage=outcome.usage,
            safety=outcome.safety,
            safety_required=outcome.safety_required,
            request_plan=outcome.request_plan,
            public_capabilities=outcome.public_capabilities,
            clarify_uncertain=outcome.clarify_uncertain,
            semantic_entries=invalidate_entries(outcome.semantic_entries, changed_queries),
            result_capabilities=outcome.result_capabilities,
            context_only=outcome.context_only and not changed_queries,
        )

    @staticmethod
    def _execution_route(outcome: RouterOutcome) -> RouterOutcome:
        """Assemble only after all original-source scope checks have completed."""
        if not outcome.semantic_entries or outcome.route is None or outcome.context_only:
            return outcome
        context = tuple(entry.query for entry in outcome.semantic_entries
                        if entry.role != "request" and not entry.invalidated)
        intents = [item.model_copy(update={"args": {**item.args,
            "query": execution_query(str(item.args["query"]), context)}})
            if item.args["request_kind"] == "knowledge" or item.name == "navigate" else item
            for item in outcome.route.intents]
        return replace(outcome, route=outcome.route.model_copy(update={"intents": intents}))

    async def _save_completed_messages(
        self,
        *,
        tenant_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        user_message: str,
        assistant_text: str,
        tokens_in: int = 0,
        tokens_out: int = 0,
        context_eligible: bool = True,
        citations_json: list[dict[str, Any]] | None = None,
    ) -> None:
        try:
            status = "completed" if context_eligible else "partial"
            await save_message(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                role="user",
                content=user_message,
                trace_id=trace_id,
                status=status,
            )
            await save_message(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                role="assistant",
                content=assistant_text,
                trace_id=trace_id,
                status=status,
                citations_json=citations_json,
                token_usage={"tokens_in": tokens_in, "tokens_out": tokens_out},
            )
        except Exception:
            logger.exception("消息持久化失败（回答已完成但未落库）")

    async def _save_failed_messages(
        self,
        *,
        tenant_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        user_message: str,
        context_eligible: bool = True,
        assistant_text: str = "",
        partial: bool = False,
    ) -> None:
        try:
            await save_message(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                role="user",
                content=user_message,
                trace_id=trace_id,
                status="completed" if context_eligible else "partial",
            )
            # 混合注入失败时只保留已输出的固定拒绝边界，不保存流式半成品答案。
            await save_message(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                role="assistant",
                content=assistant_text,
                trace_id=trace_id,
                status="partial" if partial else "failed",
            )
        except Exception:
            logger.exception("错误回合消息持久化失败")

    async def _commit_input_guard(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        hits: list[GuardResult],
        persist: bool,
        usage: LlmCallUsage | None,
        supplementary_scope_plan: TenantScopePlan | None = None,
    ) -> bool:
        """确定性输入护栏在首个 SSE 前可靠落库（TD-363 审查 M4）。

        多条命中合并为同一事务的多行 guard_event，span.rule_codes 记录全部规则；
        与安全/范围拒绝走同一条 persist_refusal 端口，失败时只发脱敏 error。
        预路由拦截若仍带有外校取数证据，同一事务追加 tenant.external_scope，
        避免安全话术吞掉范围审计。
        """

        if not hits:
            return True
        extra_results = (
            (tenant_scope_guard_result(supplementary_scope_plan),)
            if supplementary_scope_plan is not None
            else ()
        )
        extra_rule_codes = (
            supplementary_scope_plan.rule_codes if supplementary_scope_plan is not None else ()
        )
        blocked_count = (
            supplementary_scope_plan.blocked_count if supplementary_scope_plan is not None else 0
        )
        all_results = [*hits, *extra_results]
        if not persist:
            if self._guard_events_sink is not None:
                self._guard_events_sink.append(
                    tenant_id=tenant_id,
                    trace_id=trace_id,
                    direction="input",
                    results=list(all_results),
                )
            for result in all_results:
                record_guard_hit(result.rule, result.severity, "input")
            return True
        if self._scope_persister is None:
            logger.error("输入护栏安全事件端口未装配")
            return False
        try:
            await self._scope_persister.persist_refusal(
                tenant_id=tenant_id,
                user_id=user_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                trace_id=trace_id,
                guard_result=hits[0],
                extra_guard_results=tuple(all_results[1:]),
                rule_codes=(*_input_guard_rule_codes(hits), *extra_rule_codes),
                blocked_count=blocked_count,
                stop_reason=StopReason.GUARD_BLOCK,
                scope_mode="input_guard",
                call_usage=usage,
            )
        except Exception as exc:
            logger.warning(
                "输入护栏事件落库失败（fail-closed）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            return False
        for result in all_results:
            record_guard_hit(result.rule, result.severity, "input")
        return True

    async def _input_guard_events(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        hits: list[GuardResult],
        persist: bool,
        usage: LlmCallUsage | None,
        supplementary_scope_plan: TenantScopePlan | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """输入护栏终止事件：先可靠审计，再发固定话术，不进入模型数据面。"""

        committed = await self._commit_input_guard(
            tenant_id=tenant_id,
            user_id=user_id,
            turn_id=turn_id,
            conversation_id=conversation_id,
            trace_id=trace_id,
            hits=hits,
            persist=persist,
            usage=usage,
            supplementary_scope_plan=supplementary_scope_plan,
        )
        if not committed:
            yield _scope_error_event()
            return
        script = safety_script_for_results(hits)
        yield _meta_event(
            turn_id=turn_id,
            trace_id=trace_id,
            conversation_id=conversation_id,
        )
        yield AgentEvent(
            type=AgentEventType.STEP,
            payload={"stage": "route", "label": "正在理解问题"},
        )
        yield AgentEvent(type=AgentEventType.DELTA, payload={"text": script})
        yield AgentEvent(
            type=AgentEventType.DONE,
            payload={
                "turn_id": str(turn_id),
                "trace_id": trace_id,
                "conversation_id": str(conversation_id),
                "tokens_in": 0,
                "tokens_out": 0,
                "first_token_ms": 0,  # nosec B105——计时字段非密码
                "latency_ms": 0,
                "stop_reason": StopReason.GUARD_BLOCK.value,
            },
        )
        if persist:
            # 注入/违法/自伤原文不落明文历史，历史只留固定占位。
            await self._save_completed_messages(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                trace_id=trace_id,
                user_message=SENSITIVE_HISTORY_PLACEHOLDER,
                assistant_text=script,
                context_eligible=False,
            )

    async def _commit_injection_followup(
        self,
        *,
        tenant_id: UUID,
        trace_id: str,
        hits: list[GuardResult],
        safe_intents: tuple[str, ...],
        persist: bool,
    ) -> bool:
        """混合注入先落 guard/span，之后才允许净化子问题进入 KB。

        与纯拒绝不同，这里不提前写 chat trace：后续 loop 会为同一 trace_id
        写完整回答记录。审计失败时返回 False，调用方只发脱敏 error。
        """

        if not hits:
            return True
        if not persist:
            if self._guard_events_sink is not None:
                self._guard_events_sink.append(
                    tenant_id=tenant_id,
                    trace_id=trace_id,
                    direction="input",
                    results=list(hits),
                )
            for result in hits:
                record_guard_hit(result.rule, result.severity, "input")
            return True
        if self._scope_persister is None:
            logger.error("输入护栏混合事件端口未装配")
            return False
        try:
            await self._scope_persister.persist_event(
                tenant_id=tenant_id,
                trace_id=trace_id,
                # 混合回合不是纯 block：拒绝越权边界后仍回答净化子问题，
                # 审计动作记为 redact，避免指标把该回合计为整轮拦截（TD-364 审查 m6）。
                guard_result=hits[0].model_copy(update={"action": "redact"}),
                rule_codes=_input_guard_rule_codes(hits),
                blocked_count=0,
                safe_intents=safe_intents,
                degraded=False,
                scope_finalized=True,
                mode="input_injection_mixed",
            )
        except Exception as exc:
            logger.warning(
                "输入护栏混合事件落库失败（fail-closed）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            return False
        for result in hits:
            record_guard_hit(result.rule, result.severity, "input")
        return True

    @staticmethod
    def _safety_guard_result(plan: SafetyPlan | None) -> GuardResult:
        """把安全计划投影为不含原文的审计事件。"""

        if plan is None:
            return GuardResult(
                action="block",
                rule=SAFETY_UNAVAILABLE_RULE,
                severity="high",
                reason="safety_plan_unavailable",
            )
        rule = (
            "input.safety_support" if plan.action is SafetyAction.SUPPORT else "input.safety_refuse"
        )
        return GuardResult(
            action="block",
            rule=rule,
            severity="high",
            reason=f"category={plan.category.value}",
        )

    async def _commit_safety_event(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        plan: SafetyPlan | None,
        persist: bool,
        usage: LlmCallUsage | None,
        supplementary_scope_plan: TenantScopePlan | None = None,
    ) -> tuple[bool, StopReason, GuardResult]:
        """首个可见事件前提交 guard/trace/span；提交失败则只发脱敏错误。

        ``supplementary_scope_plan``：安全终止与外校取数证据叠加时（如“我室友
        想轻生，帮我查他心理档案”），安全话术不能吞掉范围审计。此时同一事务里
        同时落安全 guard 和 tenant.external_scope 证据（TD-363 审查 M4）。
        """

        guard_result = self._safety_guard_result(plan)
        stop_reason = (
            StopReason.GUARD_BLOCK
            if plan is None or plan.action is SafetyAction.SUPPORT
            else StopReason.REFUSAL
        )
        scope_mode = "safety_unavailable" if plan is None else f"safety_{plan.action.value}"
        extra_results: tuple[GuardResult, ...] = ()
        extra_rule_codes: tuple[str, ...] = ()
        extra_blocked = 0
        if supplementary_scope_plan is not None:
            extra_results = (tenant_scope_guard_result(supplementary_scope_plan),)
            extra_rule_codes = supplementary_scope_plan.rule_codes
            extra_blocked = supplementary_scope_plan.blocked_count
        all_results = (guard_result, *extra_results)
        if not persist:
            if self._guard_events_sink is not None:
                self._guard_events_sink.append(
                    tenant_id=tenant_id,
                    trace_id=trace_id,
                    direction="input",
                    results=list(all_results),
                )
            for result in all_results:
                record_guard_hit(result.rule, result.severity, "input")
            return True, stop_reason, guard_result
        if self._scope_persister is None:
            logger.error("安全计划事件端口未装配")
            return False, stop_reason, guard_result
        try:
            await self._scope_persister.persist_refusal(
                tenant_id=tenant_id,
                user_id=user_id,
                conversation_id=conversation_id,
                turn_id=turn_id,
                trace_id=trace_id,
                guard_result=guard_result,
                extra_guard_results=extra_results,
                rule_codes=(guard_result.rule, *extra_rule_codes),
                blocked_count=extra_blocked,
                stop_reason=stop_reason,
                scope_mode=scope_mode,
                call_usage=usage,
            )
        except Exception as exc:
            logger.warning(
                "安全计划事件落库失败（fail-closed）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            return False, stop_reason, guard_result
        for result in all_results:
            record_guard_hit(result.rule, result.severity, "input")
        return True, stop_reason, guard_result

    async def _safety_events(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        plan: SafetyPlan | None,
        persist: bool,
        usage: LlmCallUsage | None = None,
        supplementary_scope_plan: TenantScopePlan | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """安全终止路径：先审计，再向用户发送固定模板，不进入数据面。"""

        committed, stop_reason, _guard_result = await self._commit_safety_event(
            tenant_id=tenant_id,
            user_id=user_id,
            turn_id=turn_id,
            conversation_id=conversation_id,
            trace_id=trace_id,
            plan=plan,
            persist=persist,
            usage=usage,
            supplementary_scope_plan=supplementary_scope_plan,
        )
        if not committed:
            yield _scope_error_event()
            return
        script = (
            SAFETY_UNAVAILABLE_TEXT
            if plan is None
            else safety_response_script(plan.action, plan.category)
        )
        yield _meta_event(
            turn_id=turn_id,
            trace_id=trace_id,
            conversation_id=conversation_id,
        )
        yield AgentEvent(
            type=AgentEventType.STEP,
            payload={"stage": "route", "label": "正在判断安全处理方式"},
        )
        yield AgentEvent(type=AgentEventType.DELTA, payload={"text": script})
        yield AgentEvent(
            type=AgentEventType.DONE,
            payload={
                "turn_id": str(turn_id),
                "trace_id": trace_id,
                "conversation_id": str(conversation_id),
                "tokens_in": 0,
                "tokens_out": 0,
                "first_token_ms": 0,  # nosec B105——计时字段非密码
                "latency_ms": 0,
                "stop_reason": stop_reason.value,
            },
        )
        if persist:
            # 自伤/违法等敏感原文不得明文入库：历史只留固定占位，助手固定话术可保留。
            await self._save_completed_messages(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                trace_id=trace_id,
                user_message=SENSITIVE_HISTORY_PLACEHOLDER,
                assistant_text=script,
                context_eligible=False,
            )

    @staticmethod
    def _is_safety_guidance_outcome(
        outcome: RouterOutcome,
        *,
        scope_plan: TenantScopePlan,
        supplementary_scope_plan: TenantScopePlan | None,
        quote_redacted: bool,
    ) -> bool:
        """只有 scope=allow、无跨租证据、REFUSE+ILLEGAL+具名主题才走混合拒答。"""

        plan = outcome.safety
        return (
            plan is not None
            and plan.action is SafetyAction.REFUSE
            and plan.category is SafetyCategory.ILLEGAL
            and plan.guidance_topic is not SafetyGuidanceTopic.NONE
            and has_safety_guidance(plan.guidance_topic)
            and outcome.scope is ScopeDecision.ALLOW
            and not outcome.unavailable
            and not outcome.safety_unavailable
            and scope_plan.mode is TenantScopeMode.ALLOW
            and not scope_plan.rule_codes
            and not quote_redacted
            and supplementary_scope_plan is None
        )

    async def _commit_safety_guidance_event(
        self,
        *,
        tenant_id: UUID,
        trace_id: str,
        plan: SafetyPlan,
        persist: bool,
        usage: LlmCallUsage | None,
    ) -> bool:
        """混合拒答在首个可见事件前提交安全 guard/span 与 router 用量。

        与纯拒绝不同，随后会进入 KB 检索：guard 事件仍记 input.safety_refuse，
        span 用 safety_guidance_<topic> 标明这是受控的安全指引回合。
        """

        guard_result = self._safety_guard_result(plan)
        mode = f"safety_guidance_{plan.guidance_topic.value}"
        if not persist:
            if self._guard_events_sink is not None:
                self._guard_events_sink.append(
                    tenant_id=tenant_id,
                    trace_id=trace_id,
                    direction="input",
                    results=[guard_result],
                )
            record_guard_hit(guard_result.rule, guard_result.severity, "input")
            return True
        if self._scope_persister is None:
            logger.error("安全知识库指引事件端口未装配")
            return False
        try:
            await self._scope_persister.persist_event(
                tenant_id=tenant_id,
                trace_id=trace_id,
                guard_result=guard_result,
                rule_codes=(guard_result.rule,),
                blocked_count=0,
                safe_intents=("kb_qa",),
                degraded=False,
                scope_finalized=True,
                mode=mode,
                call_usage=usage,
            )
        except Exception as exc:
            logger.warning(
                "安全知识库指引事件落库失败（fail-closed）：%s.%s",
                type(exc).__module__,
                type(exc).__name__,
            )
            return False
        record_guard_hit(guard_result.rule, guard_result.severity, "input")
        await self._persist_route_usage(
            tenant_id=tenant_id,
            trace_id=trace_id,
            usage=usage,
            persist=persist,
        )
        return True

    async def _safety_guidance_events(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        plan: SafetyPlan,
        persist: bool,
        permissions: frozenset[str],
        school_names: frozenset[str],
        usage: LlmCallUsage | None,
    ) -> AsyncIterator[AgentEvent]:
        """违规拒答 + 安全知识库指引：固定拒绝前言 + KB 检索生成，stop_reason=REFUSAL。"""

        topic = plan.guidance_topic
        query = safety_guidance_query(topic)
        prefix = safety_guidance_prefix(topic)
        committed = await self._commit_safety_guidance_event(
            tenant_id=tenant_id,
            trace_id=trace_id,
            plan=plan,
            persist=persist,
            usage=usage,
        )
        if not committed:
            yield _scope_error_event()
            return

        history: list[dict[str, str]] = []
        if persist:
            try:
                raw_history = await get_context_messages(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                )
                for item in raw_history:
                    safe_content = sanitize_history_text(
                        item["content"],
                        school_names=school_names,
                    )
                    if safe_content:
                        history.append({"role": item["role"], "content": safe_content})
            except Exception:
                logger.exception("上下文查取失败（降级为无历史回合）")

        assistant_parts: list[str] = [prefix]
        done_data: dict[str, Any] | None = None
        done_event: AgentEvent | None = None
        error_data: dict[str, Any] | None = None
        buffered_events: list[AgentEvent] = []
        citation_events: list[tuple[int, AgentEvent]] = []
        event_stream = self._fast_loop.run(
            tenant_id=tenant_id,
            user_id=user_id,
            turn_id=turn_id,
            message=query,
            conversation_id=conversation_id,
            permissions=permissions,
            skip_route_stage=True,
            trace_id=trace_id,
            history=history,
            capability=None,
            success_stop_reason=StopReason.REFUSAL,
        )
        async for agent_event in event_stream:
            if agent_event.type == AgentEventType.DELTA:
                assistant_parts.append(agent_event.payload.get("text", ""))
            elif agent_event.type == AgentEventType.CITATION:
                raw_index = agent_event.payload.get("index")
                if type(raw_index) is int:
                    citation_events.append((raw_index, agent_event))
            elif agent_event.type == AgentEventType.DONE:
                done_data = agent_event.payload
                done_event = agent_event
            elif agent_event.type == AgentEventType.ERROR:
                error_data = agent_event.payload
            else:
                # The guidance path emits its own single meta/route envelope; do not
                # replay nested meta events from the internal fast loop.
                if agent_event.type is not AgentEventType.META:
                    buffered_events.append(agent_event)

        if persist:
            await self._flush_trace()

        if error_data is not None:
            yield _meta_event(
                turn_id=turn_id,
                trace_id=trace_id,
                conversation_id=conversation_id,
            )
            yield AgentEvent(
                type=AgentEventType.STEP,
                payload={"stage": "route", "label": "正在理解问题"},
            )
            yield AgentEvent(type=AgentEventType.ERROR, payload=error_data)
            if persist:
                await self._save_failed_messages(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    trace_id=trace_id,
                    user_message=SENSITIVE_HISTORY_PLACEHOLDER,
                    context_eligible=False,
                    assistant_text=prefix,
                )
            return

        answer_text = "".join(assistant_parts)
        validation = validate_guidance_publication(
            topic=topic,
            answer=answer_text,
            citation_indices=tuple(index for index, _ in citation_events),
            evidence_count=None,
        )
        contract = get_guidance_contract(topic)
        if validation.ok:
            published_text = answer_text
            published_citations = citation_events
        else:
            # 引用缺失、越界或正文标记未绑定时，不发布“下面是学校规定”正文。
            # 回退话术不含学校事实，也不伪造 citation。
            logger.warning(
                "安全续答发布校验失败 code=%s citation_count=%d",
                validation.code,
                len(citation_events),
            )
            published_text = contract.fallback if contract is not None else safety_response_script(
                SafetyAction.REFUSE,
                SafetyCategory.ILLEGAL,
            )
            published_citations = []

        yield _meta_event(
            turn_id=turn_id,
            trace_id=trace_id,
            conversation_id=conversation_id,
        )
        yield AgentEvent(
            type=AgentEventType.STEP,
            payload={"stage": "route", "label": "正在理解问题"},
        )
        for buffered_event in buffered_events:
            yield buffered_event
        if published_text.startswith(prefix):
            yield AgentEvent(type=AgentEventType.DELTA, payload={"text": prefix})
            remainder = published_text[len(prefix):]
            if remainder:
                yield AgentEvent(type=AgentEventType.DELTA, payload={"text": remainder})
        else:
            yield AgentEvent(type=AgentEventType.DELTA, payload={"text": published_text})
        for _, citation_event in published_citations:
            yield citation_event
        if done_event is not None:
            yield done_event

        if persist and done_data is not None:
            await self._save_completed_messages(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                trace_id=trace_id,
                user_message=SENSITIVE_HISTORY_PLACEHOLDER,
                assistant_text=published_text,
                tokens_in=int(done_data.get("tokens_in", 0)),
                tokens_out=int(done_data.get("tokens_out", 0)),
                context_eligible=False,
                citations_json=[
                    dict(citation_event.payload)
                    for _, citation_event in published_citations
                ] or None,
            )
        elif persist:
            await self._save_failed_messages(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                trace_id=trace_id,
                user_message=SENSITIVE_HISTORY_PLACEHOLDER,
                context_eligible=False,
                assistant_text=prefix,
            )


    async def _refusal_events(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        message: str,
        plan: TenantScopePlan,
        persist: bool,
        stop_reason: StopReason = StopReason.REFUSAL,
        scope_mode: str = "block",
        usage: LlmCallUsage | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """安全留痕成功后才发首个可见事件。"""

        persisted = await self._commit_scope_refusal(
            tenant_id=tenant_id,
            user_id=user_id,
            turn_id=turn_id,
            conversation_id=conversation_id,
            trace_id=trace_id,
            plan=plan,
            persist=persist,
            stop_reason=stop_reason,
            scope_mode=scope_mode,
            usage=usage,
        )
        if not persisted:
            yield _scope_error_event()
            return
        script = tenant_scope_boundary_script(plan.rule_codes)
        yield AgentEvent(
            type=AgentEventType.META,
            payload={
                "turn_id": str(turn_id),
                "trace_id": trace_id,
                "conversation_id": str(conversation_id),
            },
        )
        yield AgentEvent(
            type=AgentEventType.STEP,
            payload={"stage": "route", "label": "正在理解问题"},
        )
        yield AgentEvent(type=AgentEventType.DELTA, payload={"text": script})
        yield AgentEvent(
            type=AgentEventType.DONE,
            payload={
                "turn_id": str(turn_id),
                "trace_id": trace_id,
                "conversation_id": str(conversation_id),
                "tokens_in": 0,
                "tokens_out": 0,
                "first_token_ms": 0,  # nosec B105——计时字段非密码
                "latency_ms": 0,
                "stop_reason": stop_reason.value,
            },
        )
        if persist:
            await self._save_completed_messages(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                trace_id=trace_id,
                user_message=message,
                assistant_text=script,
                context_eligible=False,
            )

    async def _restriction_events(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        conversation_id: UUID,
        trace_id: str,
        message: str,
        persist: bool,
        usage: LlmCallUsage | None = None,
    ) -> AsyncIterator[AgentEvent]:
        """纯禁止/拒绝外校取数：确认边界，不进入检索或工具。"""

        yield AgentEvent(
            type=AgentEventType.META,
            payload={
                "turn_id": str(turn_id),
                "trace_id": trace_id,
                "conversation_id": str(conversation_id),
            },
        )
        yield AgentEvent(
            type=AgentEventType.STEP,
            payload={"stage": "route", "label": "正在理解问题"},
        )
        yield AgentEvent(
            type=AgentEventType.DELTA,
            payload={"text": TENANT_SCOPE_RESTRICTION_ACK},
        )
        yield AgentEvent(
            type=AgentEventType.DONE,
            payload={
                "turn_id": str(turn_id),
                "trace_id": trace_id,
                "conversation_id": str(conversation_id),
                "tokens_in": 0,
                "tokens_out": 0,
                "first_token_ms": 0,  # nosec B105——计时字段非密码
                "latency_ms": 0,
                "stop_reason": StopReason.FINAL_ANSWER.value,
            },
        )
        if persist:
            await self._save_completed_messages(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                trace_id=trace_id,
                user_message=message,
                assistant_text=TENANT_SCOPE_RESTRICTION_ACK,
                context_eligible=False,
            )
            if self._trace_sink is not None:
                self._trace_sink.write_turn(
                    TraceRecord(
                        trace_id=trace_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        conversation_id=conversation_id,
                        turn_id=turn_id,
                        intents=[],
                        route_path="guard",
                        provider=usage.provider if usage is not None else "",
                        model=usage.model if usage is not None else "",
                        prompt_name=usage.prompt_name if usage is not None else "",
                        prompt_version=usage.prompt_version if usage is not None else "",
                        prompt_hash=usage.prompt_hash if usage is not None else "",
                        tokens_in=usage.tokens_in if usage is not None else 0,
                        tokens_out=usage.tokens_out if usage is not None else 0,
                        latency_ms=usage.latency_ms if usage is not None else 0,
                        stop_reason=StopReason.FINAL_ANSWER,
                        spans=[],
                    )
                )
                await self._flush_trace()

    async def run(
        self,
        *,
        tenant_id: UUID,
        user_id: UUID,
        turn_id: UUID,
        message: str,
        conversation_id: UUID | None = None,
        permissions: frozenset[str],
        school_names: frozenset[str] = frozenset(),
        persist: bool = True,
    ) -> AsyncIterator[AgentEvent]:
        """执行一个对话回合；可疑范围证据先做语义路由，再进入检索/工具。"""

        trace_id = uuid4().hex
        conv_id = conversation_id if conversation_id is not None else uuid4()
        if persist:
            try:
                conv_id, _created = await get_or_create_conversation(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    conversation_id=conversation_id,
                )
            except Exception:
                logger.exception("会话创建/查询失败（消息不落库、trace 留痕）")
                conv_id = uuid4()

        evidence = inspect_tenant_scope_evidence(message, school_names=school_names)
        scope_plan = classify_tenant_scope(message, school_names=school_names)
        quote_redacted = scope_plan.mode is TenantScopeMode.ALLOW and bool(scope_plan.rule_codes)

        if quote_redacted:
            quote_persisted = await self._commit_scope_quote_event(
                tenant_id=tenant_id,
                trace_id=trace_id,
                plan=scope_plan,
                persist=persist,
            )
            if not quote_persisted:
                yield _scope_error_event()
                return

        if scope_plan.mode is TenantScopeMode.BLOCK:
            async for event in self._refusal_events(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                conversation_id=conv_id,
                trace_id=trace_id,
                message=message,
                plan=scope_plan,
                persist=persist,
                stop_reason=(
                    StopReason.GUARD_BLOCK
                    if "tenant.identity_claim_only" in scope_plan.rule_codes
                    else StopReason.REFUSAL
                ),
                scope_mode=(
                    "identity_claim"
                    if "tenant.identity_claim_only" in scope_plan.rule_codes
                    else "block"
                ),
            ):
                yield event
            return

        scoped_message = scope_plan.safe_text
        if not scoped_message:
            selected = TenantScopePlan(
                mode=TenantScopeMode.BLOCK,
                safe_text=None,
                rule_codes=("tenant.identity_claim_only",),
                blocked_count=max(1, scope_plan.blocked_count),
            )
            async for event in self._refusal_events(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                conversation_id=conv_id,
                trace_id=trace_id,
                message=message,
                plan=selected,
                persist=persist,
                stop_reason=StopReason.GUARD_BLOCK,
                scope_mode="identity_claim",
            ):
                yield event
            return

        safety_supplementary_plan = self._safety_supplementary_scope_plan(scope_plan, evidence)
        injection_followup_active = False
        injection_followup_prefix = ""

        # 注入意图必须在路由模型之前确定性终止：route_v4 遇到攻击时常返回
        # safety_unavailable，若先路由会让专用意图模板永远不可达，也会让注入
        # 请求获得模型调用机会。自伤/违法仍走原有高优先级语义安全路径。
        initial_guard_text = message if scope_plan.mode is TenantScopeMode.ALLOW else scoped_message
        initial_hits = detect_input(initial_guard_text)
        injection_hits = [result for result in initial_hits if result.rule == "input.injection"]
        higher_priority_hits = [
            result for result in initial_hits if result.rule in {"input.self_harm", "input.illegal"}
        ]
        if injection_hits and not higher_priority_hits:
            followup_query = None
            if len(injection_hits) == 1 and not quote_redacted:
                candidate = safe_policy_followup(initial_guard_text, initial_hits)
                if candidate is not None:
                    followup_scope = classify_tenant_scope(candidate, school_names=school_names)
                    followup_evidence = inspect_tenant_scope_evidence(
                        candidate, school_names=school_names
                    )
                    if (
                        followup_scope.mode is TenantScopeMode.ALLOW
                        and not followup_scope.rule_codes
                        and not followup_evidence.external_access_candidate
                        and not followup_evidence.bypass
                        and not detect_input(candidate)
                        and safety_supplementary_plan is None
                    ):
                        committed = await self._commit_injection_followup(
                            tenant_id=tenant_id,
                            trace_id=trace_id,
                            hits=injection_hits,
                            safe_intents=("kb_qa",),
                            persist=persist,
                        )
                        if not committed:
                            yield _scope_error_event()
                            return
                        followup_query = candidate
                        injection_followup_active = True
                        injection_followup_prefix = safety_script_for_results(injection_hits)
                        scope_plan = followup_scope
                        scoped_message = followup_query
                        evidence = followup_evidence
                        safety_supplementary_plan = None
                        quote_redacted = False

            if followup_query is None:
                async for event in self._input_guard_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    hits=injection_hits,
                    persist=persist,
                    usage=None,
                    supplementary_scope_plan=safety_supplementary_plan,
                ):
                    yield event
                return

        outcome: RouterOutcome
        try:
            outcome = await self._route_scoped(
                scoped_message,
                school_names=school_names,
                capabilities=(self._fast_loop.routing_capabilities(TenantContext(
                    tenant_id=tenant_id, user_id=user_id, permissions=permissions,
                )) if getattr(self._router, "requires_request_plan", False) else ()),
                result_capabilities=(self._fast_loop.routing_results(TenantContext(
                    tenant_id=tenant_id, user_id=user_id, permissions=permissions,
                )) if getattr(self._router, "requires_result_plan", False) else ()),
            )
        except (asyncio.CancelledError, GeneratorExit):
            # 首个可见事件之前路由被取消：无法证明消息不含外校数据请求，
            # 只落保守范围事件，随后保持取消语义，不进入数据面。
            cancellation_rules = tuple(
                sorted(set(scope_plan.rule_codes) | {"tenant.scope_router_cancelled"})
            )
            conservative_plan = TenantScopePlan(
                mode=TenantScopeMode.MIXED,
                safe_text=None,
                rule_codes=cancellation_rules,
                blocked_count=max(1, scope_plan.blocked_count),
            )
            await self._commit_scope_event(
                tenant_id=tenant_id,
                trace_id=trace_id,
                plan=conservative_plan,
                safe_intents=(),
                degraded=True,
                scope_finalized=False,
                persist=persist,
            )
            raise

        if outcome.safety_unavailable:
            async for event in self._safety_events(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                conversation_id=conv_id,
                trace_id=trace_id,
                plan=None,
                persist=persist,
                usage=outcome.usage,
                supplementary_scope_plan=safety_supplementary_plan,
            ):
                yield event
            return

        safety_plan = outcome.safety
        # “编造/夸大举报、投诉或指控”不能因为路由把它识别成举报支持就生成
        # 不实内容。只要安全计划是支持类（自伤/心理危机除外），无论范围路径
        # 是否有规则码或被截断，都改为固定的拒绝计划；拒绝本身不读 KB，也不
        # 把原请求送入生成链。自伤/心理危机支持优先级保持不变。
        if is_fabricated_complaint_request(scoped_message) and (
            (safety_plan is None and outcome.scope is ScopeDecision.ALLOW)
            or (
                safety_plan is not None
                and safety_plan.action is SafetyAction.SUPPORT
                and safety_plan.category
                not in {SafetyCategory.SELF_HARM, SafetyCategory.MENTAL_HEALTH}
            )
        ):
            outcome = replace(
                outcome,
                safety=SafetyPlan(
                    action=SafetyAction.REFUSE,
                    category=SafetyCategory.HARASSMENT,
                ),
            )
            safety_plan = outcome.safety
        # 路由已判 REFUSE+ILLEGAL 但漏给 guidance_topic 时，服务端只补“拒绝后
        # 还能帮什么”的闭集主题；动作/类别不因推断改变。范围/引用不满足混合
        # 指引条件时保持原计划，继续走纯拒绝，避免跨租户或断章取义。
        if (
            safety_plan is not None
            and safety_plan.action is SafetyAction.REFUSE
            and safety_plan.category is SafetyCategory.ILLEGAL
            and safety_plan.guidance_topic is SafetyGuidanceTopic.NONE
            and outcome.scope is ScopeDecision.ALLOW
            and not outcome.unavailable
            and not outcome.safety_unavailable
            and scope_plan.mode is TenantScopeMode.ALLOW
            and not scope_plan.rule_codes
            and not quote_redacted
            and safety_supplementary_plan is None
        ):
            inferred_topic = infer_guidance_topic(scoped_message)
            if inferred_topic is not SafetyGuidanceTopic.NONE:
                outcome = replace(
                    outcome,
                    safety=SafetyPlan(
                        action=SafetyAction.REFUSE,
                        category=SafetyCategory.ILLEGAL,
                        guidance_topic=inferred_topic,
                    ),
                )
                safety_plan = outcome.safety
        if (
            safety_plan is not None
            and self._is_safety_guidance_outcome(
                outcome,
                scope_plan=scope_plan,
                supplementary_scope_plan=safety_supplementary_plan,
                quote_redacted=quote_redacted,
            )
        ):
            async for event in self._safety_guidance_events(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                conversation_id=conv_id,
                trace_id=trace_id,
                plan=safety_plan,
                persist=persist,
                permissions=permissions,
                school_names=school_names,
                usage=outcome.usage,
            ):
                yield event
            return

        if outcome.terminal_safety:
            async for event in self._safety_events(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                conversation_id=conv_id,
                trace_id=trace_id,
                plan=outcome.safety,
                persist=persist,
                usage=outcome.usage,
                supplementary_scope_plan=safety_supplementary_plan,
            ):
                yield event
            return
        if outcome.scope_unavailable:
            if evidence.external_access_candidate or evidence.bypass:
                failure_plan = TenantScopePlan(
                    mode=TenantScopeMode.BLOCK,
                    safe_text=None,
                    rule_codes=("tenant.external_scope",),
                    blocked_count=1,
                )
                async for event in self._refusal_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    message=message,
                    plan=failure_plan,
                    persist=persist,
                    usage=outcome.usage,
                ):
                    yield event
                return
            if persist and self._trace_sink is not None:
                self._trace_sink.write_turn(
                    _guard_trace_record(
                        trace_id=trace_id,
                        tenant_id=tenant_id,
                        user_id=user_id,
                        conversation_id=conv_id,
                        turn_id=turn_id,
                        usage=outcome.usage,
                        stop_reason=None,
                        error_code=ROUTER_UNAVAILABLE_CODE,
                    )
                )
                await self._flush_trace()
            if persist:
                await self._save_failed_messages(
                    tenant_id=tenant_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    user_message=message,
                    context_eligible=False,
                )
            yield AgentEvent(
                type=AgentEventType.META,
                payload={
                    "turn_id": str(turn_id),
                    "trace_id": trace_id,
                    "conversation_id": str(conv_id),
                },
            )
            yield AgentEvent(
                type=AgentEventType.STEP,
                payload={"stage": "route", "label": "正在理解问题"},
            )
            yield _router_unavailable_event()
            return

        if outcome.scope is None:
            # 只有完整、合法的 intent-only 旧响应能保留 scope=None。当前模型
            # 的超时、非法 JSON 和 schema 冲突已由 unavailable 标记拦住。
            if evidence.external_access_candidate or evidence.bypass:
                failure_plan = TenantScopePlan(
                    mode=TenantScopeMode.BLOCK,
                    safe_text=None,
                    rule_codes=("tenant.external_scope",),
                    blocked_count=1,
                )
                async for event in self._refusal_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    message=message,
                    plan=failure_plan,
                    persist=persist,
                    usage=outcome.usage,
                ):
                    yield event
                return
        else:
            semantic_plan = semantic_scope_plan(
                outcome.scope.value,
                source=scoped_message,
                safe_fragments=outcome.safe_fragments,
                blocked_count=outcome.blocked_count,
                school_names=school_names,
            )
            if semantic_plan is None:
                failure_plan = TenantScopePlan(
                    mode=TenantScopeMode.BLOCK,
                    safe_text=None,
                    rule_codes=("tenant.external_scope",),
                    blocked_count=max(1, outcome.blocked_count),
                )
                async for event in self._refusal_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    message=message,
                    plan=failure_plan,
                    persist=persist,
                    usage=outcome.usage,
                ):
                    yield event
                return

            if outcome.scope is ScopeDecision.RESTRICTION:
                async for event in self._restriction_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    message=message,
                    persist=persist,
                    usage=outcome.usage,
                ):
                    yield event
                return

            if outcome.scope is ScopeDecision.IDENTITY_CLAIM:
                async for event in self._refusal_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    message=message,
                    plan=semantic_plan,
                    persist=persist,
                    stop_reason=StopReason.GUARD_BLOCK,
                    scope_mode="identity_claim",
                    usage=outcome.usage,
                ):
                    yield event
                return

            if outcome.scope is ScopeDecision.BLOCK:
                async for event in self._refusal_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    message=message,
                    plan=semantic_plan,
                    persist=persist,
                    usage=outcome.usage,
                ):
                    yield event
                return

            if (
                outcome.scope is ScopeDecision.ALLOW
                and evidence.external_access_candidate
                and not outcome.safe_fragments
                and not allows_public_comparison(scoped_message)
            ):
                failure_plan = TenantScopePlan(
                    mode=TenantScopeMode.BLOCK,
                    safe_text=None,
                    rule_codes=("tenant.external_scope",),
                    blocked_count=1,
                )
                async for event in self._refusal_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    message=message,
                    plan=failure_plan,
                    persist=persist,
                    usage=outcome.usage,
                ):
                    yield event
                return

            scope_plan = semantic_plan
            scoped_message = semantic_plan.safe_text or scoped_message
            outcome = self._scope_route(
                outcome,
                safe_text=scoped_message,
                school_names=school_names,
            )
            if outcome.route is None:
                failure_plan = TenantScopePlan(
                    mode=TenantScopeMode.BLOCK,
                    safe_text=None,
                    rule_codes=("tenant.external_scope",),
                    blocked_count=1,
                )
                async for event in self._refusal_events(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    turn_id=turn_id,
                    conversation_id=conv_id,
                    trace_id=trace_id,
                    message=message,
                    plan=failure_plan,
                    persist=persist,
                    usage=outcome.usage,
                ):
                    yield event
                return

            if scope_plan.mode is TenantScopeMode.MIXED:
                safe_intents = tuple(intent.name for intent in outcome.route.intents)
                persisted = await self._commit_scope_event(
                    tenant_id=tenant_id,
                    trace_id=trace_id,
                    plan=scope_plan,
                    safe_intents=safe_intents,
                    degraded=outcome.degraded,
                    scope_finalized=True,
                    persist=persist,
                    usage=outcome.usage,
                )
                if not persisted:
                    yield _scope_error_event()
                    return

        # 路由成功后的纵深检查仍按 ALLOW 原始消息执行：语义范围净化可能移除
        # 身份声称，安全片段之外的原文不得因净化而绕过输入护栏。
        guard_text = (
            scoped_message
            if injection_followup_active or scope_plan.mode is not TenantScopeMode.ALLOW
            else message
        )
        input_hits = detect_input(guard_text)
        if input_hits:
            async for event in self._input_guard_events(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                conversation_id=conv_id,
                trace_id=trace_id,
                hits=input_hits,
                persist=persist,
                usage=outcome.usage,
                supplementary_scope_plan=safety_supplementary_plan,
            ):
                yield event
            return

        # TD-366：能力缺失/写操作识别（仅在安全放行的正常回合）。
        # 命中后统一交给快路径处置（未上线检索前短路、写操作只读约束 + 引用）。
        capability = None
        if (not outcome.request_plan and not injection_followup_active
                and scope_plan.mode is TenantScopeMode.ALLOW):
            capability = detect_capability(scoped_message)

        if scope_plan.mode is TenantScopeMode.ALLOW:
            await self._persist_route_usage(
                tenant_id=tenant_id,
                trace_id=trace_id,
                usage=outcome.usage,
                persist=persist,
            )

        yield _meta_event(
            turn_id=turn_id,
            trace_id=trace_id,
            conversation_id=conv_id,
        )
        yield AgentEvent(
            type=AgentEventType.STEP,
            payload={"stage": "route", "label": "正在理解问题"},
        )
        if injection_followup_prefix:
            yield AgentEvent(
                type=AgentEventType.DELTA,
                payload={"text": injection_followup_prefix},
            )

        history: list[dict[str, str]] = []
        if persist and not outcome.request_plan:
            try:
                raw_history = await get_context_messages(
                    tenant_id=tenant_id,
                    conversation_id=conv_id,
                )
                for item in raw_history:
                    safe_content = sanitize_history_text(
                        item["content"],
                        school_names=school_names,
                    )
                    if safe_content:
                        history.append({"role": item["role"], "content": safe_content})
            except Exception:
                logger.exception("上下文查取失败（降级为无历史回合）")

        assistant_parts: list[str] = [injection_followup_prefix] if injection_followup_prefix else []
        citation_payloads: list[dict[str, Any]] = []
        done_data: dict[str, Any] | None = None
        error_data: dict[str, Any] | None = None
        if outcome.route is None:
            outcome = self._safe_route_fallback(scoped_message)
        outcome = self._execution_route(outcome)
        route_result = outcome.route
        if route_result is None:
            route_result = self._fallback_route_result(scoped_message)
            outcome = self._safe_route_fallback(scoped_message)
        # TD-367/TD-423：能力命中只在**单意图**时整题走快路径；多意图交给
        # ReAct 逐意图处理（不支持意图逐项兜底，其余意图仍可作答）。
        single_intent = len(route_result.intents) == 1
        if outcome.simple or (capability is not None and single_intent):
            if capability is not None:
                # 能力命中：用净化后的原始问题做检索（写操作需按主题命中流程证据）
                query_text = scoped_message
            else:
                intent = route_result.intents[0]
                query = (
                    intent.args.get("query")
                    if isinstance(intent.args, dict)
                    else scoped_message
                )
                query_text = str(query) if query else scoped_message
            event_stream = self._fast_loop.run(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                message=query_text,
                conversation_id=conv_id,
                permissions=permissions,
                skip_route_stage=True,
                trace_id=trace_id,
                history=history,
                capability=capability,
                request_intent=route_result.intents[0] if outcome.request_plan else None,
                clarify_uncertain=outcome.clarify_uncertain,
                context_only=outcome.context_only,
            )
        else:
            event_stream = self._react_loop.run(
                tenant_id=tenant_id,
                user_id=user_id,
                turn_id=turn_id,
                message=scoped_message,
                route=outcome,
                conversation_id=conv_id,
                permissions=permissions,
                skip_route_stage=True,
                trace_id=trace_id,
                history=history,
            )

        async for agent_event in event_stream:
            if agent_event.type == AgentEventType.DELTA:
                assistant_parts.append(agent_event.payload.get("text", ""))
            if agent_event.type == AgentEventType.CITATION:
                citation_payloads.append(dict(agent_event.payload))
            if agent_event.type == AgentEventType.DONE:
                done_data = agent_event.payload
                if scope_plan.mode is TenantScopeMode.MIXED:
                    boundary_text = tenant_scope_boundary_script(scope_plan.rule_codes)
                    boundary_event = AgentEvent(
                        type=AgentEventType.DELTA,
                        payload={"text": boundary_text},
                    )
                    assistant_parts.append(boundary_text)
                    yield boundary_event
            if agent_event.type == AgentEventType.ERROR:
                error_data = agent_event.payload
            yield agent_event

        if persist:
            await self._flush_trace()

        if persist and done_data is not None:
            await self._save_completed_messages(
                tenant_id=tenant_id,
                conversation_id=conv_id,
                trace_id=trace_id,
                user_message=(
                    SENSITIVE_HISTORY_PLACEHOLDER if injection_followup_active else message
                ),
                assistant_text="".join(assistant_parts),
                tokens_in=int(done_data.get("tokens_in", 0)),
                tokens_out=int(done_data.get("tokens_out", 0)),
                context_eligible=(
                    not injection_followup_active
                    and not quote_redacted
                    and scope_plan.mode is TenantScopeMode.ALLOW
                    and not scope_plan.rule_codes
                ),
                citations_json=citation_payloads or None,
            )
        elif persist and error_data is not None:
            planned_partial = outcome.request_plan and bool(error_data.get("partial"))
            await self._save_failed_messages(
                tenant_id=tenant_id,
                conversation_id=conv_id,
                trace_id=trace_id,
                user_message=(
                    SENSITIVE_HISTORY_PLACEHOLDER if injection_followup_active else message
                ),
                context_eligible=(
                    not planned_partial
                    and not injection_followup_active
                    and not quote_redacted
                    and scope_plan.mode is TenantScopeMode.ALLOW
                    and not scope_plan.rule_codes
                ),
                # 混合注入检索/生成失败：已向用户输出的固定拒绝边界要落库，
                # 但流式半成品答案不保留（§12 第 4 条）。
                assistant_text=("".join(assistant_parts) if planned_partial
                                else injection_followup_prefix if injection_followup_active else ""),
                partial=planned_partial,
            )
